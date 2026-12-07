"""Append-only security audit log (CSV) with an HMAC-SHA256 chain.

Every row's HMAC covers its own fields plus the HMAC of the previous row (empty string for
seq=1), so changing, removing or reordering rows breaks `verify_chain`. Truncating the tail of
the file cannot be detected by the chain alone.

Concurrency: a process-wide `threading.Lock` guards read-last-row + append. Several uvicorn
worker processes writing to the same file would additionally need an OS-level file lock.
"""

import csv
import hashlib
import hmac
import json
import logging
import os
import re
import threading
from datetime import UTC, datetime
from pathlib import Path

from app.core.config import get_settings

logger = logging.getLogger(__name__)

COLUMNS = ["seq", "timestamp_utc", "actor", "ip", "action", "description", "result", "hmac"]
SYSTEM_ACTOR = "system"
RESULTS = ("success", "failure")

_lock = threading.Lock()
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_FORMULA_TRIGGERS = ("=", "+", "-", "@")
_TAIL_BYTES = 64 * 1024


class AuditLogError(Exception):
    """The audit trail could not be written; callers must not swallow this."""


def sanitize_field(value: str, max_length: int | None = None) -> str:
    """Neutralize control chars, spreadsheet formulas; truncate. CSV quoting is done by `csv`."""
    if max_length is None:
        max_length = get_settings().audit_field_max_length
    text = _CONTROL_CHARS.sub(" ", str(value)).strip()
    if text.startswith(_FORMULA_TRIGGERS):
        text = "'" + text
    return text[:max_length]


def compute_hmac(
    seq: int,
    timestamp_utc: str,
    actor: str,
    ip: str,
    action: str,
    description: str,
    result: str,
    prev_hmac: str,
    key: bytes,
) -> str:
    # JSON array of strings is an unambiguous UTF-8 canonical form (no delimiter confusion).
    payload = json.dumps(
        [str(seq), timestamp_utc, actor, ip, action, description, result, prev_hmac],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _last_row(path: Path) -> list[str] | None:
    size = path.stat().st_size if path.exists() else 0
    if size == 0:
        return None
    with path.open("rb") as f:
        f.seek(max(0, size - _TAIL_BYTES))
        lines = [line for line in f.read().decode("utf-8").splitlines() if line.strip()]
    if not lines or lines[-1].startswith(COLUMNS[0] + ","):
        return None
    rows = list(csv.reader([lines[-1]]))
    if len(rows) != 1 or len(rows[0]) != len(COLUMNS):
        raise AuditLogError("Audit log is corrupted: malformed last row")
    return rows[0]


def append_entry(
    actor: str | None,
    ip: str | None,
    action: str,
    description: str,
    result: str,
    *,
    timestamp: datetime | None = None,
) -> None:
    if result not in RESULTS:
        raise ValueError(f"Invalid audit result: {result!r}")
    settings = get_settings()
    path = Path(settings.audit_log_path)
    key = settings.audit_hmac_key.get_secret_value().encode("utf-8")
    limit = settings.audit_field_max_length
    ts = (timestamp or datetime.now(UTC)).astimezone(UTC).isoformat()
    actor_s = sanitize_field(actor or SYSTEM_ACTOR, limit) or SYSTEM_ACTOR
    ip_s = sanitize_field(ip or "", limit)
    action_s = sanitize_field(action, limit)
    description_s = sanitize_field(description, limit)

    try:
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            last = _last_row(path)
            seq = int(last[0]) + 1 if last else 1
            prev = last[-1] if last else ""
            row_hmac = compute_hmac(
                seq, ts, actor_s, ip_s, action_s, description_s, result, prev, key
            )
            is_new = not path.exists() or path.stat().st_size == 0
            with path.open("a", encoding="utf-8", newline="") as f:
                writer = csv.writer(f, lineterminator="\n")
                if is_new:
                    writer.writerow(COLUMNS)
                writer.writerow([seq, ts, actor_s, ip_s, action_s, description_s, result, row_hmac])
                f.flush()
                os.fsync(f.fileno())
    except AuditLogError:
        logger.exception("Audit log write failed")
        raise
    except (OSError, ValueError) as exc:
        logger.exception("Audit log write failed: %s", path)
        raise AuditLogError(f"Cannot write audit log: {exc}") from exc


def verify_chain(path: Path | str, key: bytes) -> int | None:
    """Return None if the whole chain is valid, else the 1-based seq of the first invalid row."""
    prev = ""
    expected = 1
    with Path(path).open(encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if header is not None and header != COLUMNS:
            return 1
        for row in reader:
            if len(row) != len(COLUMNS) or row[0] != str(expected):
                return expected
            seq, ts, actor, ip, action, description, result, stored = row
            computed = compute_hmac(expected, ts, actor, ip, action, description, result, prev, key)
            if result not in RESULTS or not hmac.compare_digest(computed, stored):
                return expected
            prev = stored
            expected += 1
    return None


def read_entries(path: Path | str | None = None) -> list[dict[str, str]]:
    """All rows of the audit CSV (oldest first); empty list if the file does not exist yet."""
    path = Path(path or get_settings().audit_log_path)
    try:
        with _lock, path.open(encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            return [row for row in reader if row.get("seq")]
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.exception("Audit log read failed: %s", path)
        raise AuditLogError(f"Cannot read audit log: {exc}") from exc


def verify_configured_log() -> int | None:
    """`verify_chain` on the configured file; a missing file has nothing to tamper with."""
    settings = get_settings()
    path = Path(settings.audit_log_path)
    key = settings.audit_hmac_key.get_secret_value().encode("utf-8")
    try:
        with _lock:
            return verify_chain(path, key)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.exception("Audit log verification failed: %s", path)
        raise AuditLogError(f"Cannot read audit log: {exc}") from exc


def filter_entries(
    entries: list[dict[str, str]],
    *,
    actor: str | None = None,
    action: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
) -> list[dict[str, str]]:
    """Actor and action are exact, case-sensitive matches; dates are inclusive (UTC)."""
    result = []
    for row in entries:
        if actor and row["actor"] != actor:
            continue
        if action and row["action"] != action:
            continue
        if date_from or date_to:
            ts = datetime.fromisoformat(row["timestamp_utc"])
            if date_from and ts < date_from:
                continue
            if date_to and ts > date_to:
                continue
        result.append(row)
    return result
