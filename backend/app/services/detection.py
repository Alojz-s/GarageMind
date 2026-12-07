"""Detection rules and the alert channel.

Alert channel: every alert is appended to a separate alerts file (CSV, `settings.alerts_log_path`)
AND to the audit log (action "alert", result "failure", so it is part of the HMAC chain).
Failure behaviour: the alerts file is written first; an OSError there is logged with
`logging.exception` and does NOT stop the audit write, so the alert is never lost entirely.
An audit write failure raises `AuditLogError` (not swallowed, as in M3-A) and fails the request.

Rules:
- `bruteforce_account`: >= 5 failed logins on one login within 5 minutes. Source of events: an
  in-process sliding-window store keyed by the attempted login (existing and unknown logins
  alike), with an injectable `now` so tests need no sleeping. The store is per process and is
  lost on restart; the audit CSV remains the durable record of every failure. Dedup/re-arm: after
  an alert fires for a login, no further alert is raised for it while the count in the window
  stays >= threshold; once a later failure finds fewer than 5 attempts left in the window (the
  old ones expired), the login is re-armed and a new burst can alert again.
- `settings_weakened`: see `weakened_fields`. CAPTCHA_ENABLED is not covered: it lives in
  .env and cannot be changed from the application.
"""

import csv
import logging
import threading
from collections import deque
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.services.audit_log import append_entry, sanitize_field

logger = logging.getLogger(__name__)

ALERT_COLUMNS = ["time_utc", "rule", "user", "ip", "description"]
ALERT_ACTION = "alert"

RULE_BRUTEFORCE = "bruteforce_account"
RULE_SETTINGS_WEAKENED = "settings_weakened"
RULE_CANARYTOKEN = "canarytoken_triggered"

BRUTEFORCE_THRESHOLD = 5
BRUTEFORCE_WINDOW = timedelta(minutes=5)
_MAX_TRACKED_LOGINS = 10_000
_MAX_LOGIN_KEY_LENGTH = 256

_alerts_lock = threading.Lock()
_state_lock = threading.Lock()
_failures: dict[str, deque[datetime]] = {}
_alerted: set[str] = set()


def reset_state() -> None:
    """Forget all tracked failures (used by tests)."""
    with _state_lock:
        _failures.clear()
        _alerted.clear()


def raise_alert(
    rule: str,
    actor: str | None,
    ip: str | None,
    description: str,
    *,
    now: datetime | None = None,
) -> None:
    settings = get_settings()
    limit = settings.audit_field_max_length
    timestamp = (now or datetime.now(UTC)).astimezone(UTC)
    row = [
        timestamp.isoformat(),
        sanitize_field(rule, limit),
        sanitize_field(actor or "system", limit) or "system",
        sanitize_field(ip or "", limit),
        sanitize_field(description, limit),
    ]
    path = Path(settings.alerts_log_path)
    try:
        with _alerts_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            is_new = not path.exists() or path.stat().st_size == 0
            with path.open("a", encoding="utf-8", newline="") as f:
                writer = csv.writer(f, lineterminator="\n")
                if is_new:
                    writer.writerow(ALERT_COLUMNS)
                writer.writerow(row)
    except OSError:
        logger.exception("Alerts file write failed: %s", path)
    append_entry(
        row[2],
        row[3],
        ALERT_ACTION,
        f"[{row[1]}] {row[4]}",
        "failure",
        timestamp=timestamp,
    )


def record_failed_login(login: str, ip: str | None, *, now: datetime | None = None) -> bool:
    """Register a failed login; raise one alert when the threshold is reached."""
    now = now or datetime.now(UTC)
    key = login[:_MAX_LOGIN_KEY_LENGTH]
    with _state_lock:
        if len(_failures) >= _MAX_TRACKED_LOGINS and key not in _failures:
            _purge_stale(now)
        events = _failures.setdefault(key, deque())
        while events and now - events[0] >= BRUTEFORCE_WINDOW:
            events.popleft()
        events.append(now)
        if len(events) < BRUTEFORCE_THRESHOLD:
            _alerted.discard(key)
            return False
        if key in _alerted:
            return False
        _alerted.add(key)
        count = len(events)
    raise_alert(
        RULE_BRUTEFORCE,
        None,
        ip,
        f"{count} failed logins within 5 minutes (attempted login: {key})",
        now=now,
    )
    return True


def _purge_stale(now: datetime) -> None:
    for key in [k for k, v in _failures.items() if not v or now - v[-1] >= BRUTEFORCE_WINDOW]:
        del _failures[key]
        _alerted.discard(key)


def weakened_fields(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
    """Describe each security setting that moved in the weaker direction (old -> new)."""
    weakened: list[str] = []
    if new["min_password_length"] < old["min_password_length"]:
        weakened.append("min_password_length")
    if old["date_rule_enabled"] and not new["date_rule_enabled"]:
        weakened.append("date_rule_enabled")
    if new["idle_timeout_minutes"] > old["idle_timeout_minutes"]:
        weakened.append("idle_timeout_minutes")
    old_days, new_days = old["password_validity_days"], new["password_validity_days"]
    if old_days > 0 and (new_days == 0 or new_days > old_days):
        weakened.append("password_validity_days")
    if new["max_failed_logins"] > old["max_failed_logins"]:
        weakened.append("max_failed_logins")
    return [f"{name}: {old[name]} -> {new[name]}" for name in weakened]


def check_settings_weakened(
    old: Mapping[str, Any], new: Mapping[str, Any], admin: str, ip: str | None
) -> bool:
    """One alert per settings update, listing every weakened field."""
    weakened = weakened_fields(old, new)
    if not weakened:
        return False
    raise_alert(
        RULE_SETTINGS_WEAKENED,
        admin,
        ip,
        "Security settings weakened: " + "; ".join(weakened),
    )
    return True
