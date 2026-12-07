import csv
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.services.audit_log import read_entries, verify_chain
from app.services.detection import (
    check_settings_weakened,
    raise_alert,
    record_failed_login,
)
from tests.conftest import AUDIT_TEST_KEY, WEBHOOK_TEST_SECRET

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
BASE_SETTINGS = {
    "min_password_length": 16,
    "date_rule_enabled": True,
    "password_validity_days": 90,
    "idle_timeout_minutes": 15,
    "max_failed_logins": 5,
}


def _alert_rows() -> list[dict[str, str]]:
    path = Path(get_settings().alerts_log_path)
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _audit_alerts() -> list[dict[str, str]]:
    return [row for row in read_entries() if row["action"] == "alert"]


def test_bruteforce_alerts_once_per_window(audit_log_file: Path) -> None:
    fired = [
        record_failed_login("alice", "10.0.0.1", now=T0 + timedelta(seconds=i)) for i in range(7)
    ]

    assert fired == [False, False, False, False, True, False, False]
    rows = _alert_rows()
    assert len(rows) == 1
    assert rows[0]["rule"] == "bruteforce_account"
    assert rows[0]["ip"] == "10.0.0.1"
    assert rows[0]["time_utc"].endswith("+00:00")
    assert len(_audit_alerts()) == 1
    assert verify_chain(audit_log_file, AUDIT_TEST_KEY.encode()) is None

    # Re-arm: old attempts expire, then a fresh burst alerts again.
    later = T0 + timedelta(minutes=10)
    assert [record_failed_login("alice", None, now=later + timedelta(seconds=i)) for i in range(5)][
        -1
    ]
    assert len(_alert_rows()) == 2


def test_bruteforce_ignores_attempts_older_than_window() -> None:
    for i in range(4):
        record_failed_login("bob", None, now=T0 + timedelta(seconds=i))

    assert not record_failed_login("bob", None, now=T0 + timedelta(minutes=5, seconds=10))
    assert _alert_rows() == []


@pytest.mark.parametrize(
    ("change", "alerts"),
    [
        ({"min_password_length": 15}, 1),
        ({"date_rule_enabled": False}, 1),
        ({"idle_timeout_minutes": 30}, 1),
        ({"password_validity_days": 0}, 1),
        ({"max_failed_logins": 10}, 1),
        ({"min_password_length": 20, "idle_timeout_minutes": 5, "max_failed_logins": 3}, 0),
    ],
)
def test_settings_weakening_alerts(change: dict[str, int | bool], alerts: int) -> None:
    check_settings_weakened(BASE_SETTINGS, BASE_SETTINGS | change, "ADMIN", "127.0.0.1")

    rows = _alert_rows()
    assert len(rows) == alerts
    assert len(_audit_alerts()) == alerts
    if alerts:
        assert rows[0]["rule"] == "settings_weakened"
        assert rows[0]["user"] == "ADMIN"
        assert " -> " in rows[0]["description"]


def test_alert_content_is_sanitized() -> None:
    raise_alert("test_rule", "evil\nuser", "1.2.3.4", '=HYPERLINK("x")\nsecond line', now=T0)

    path = Path(get_settings().alerts_log_path)
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2  # header + one row
    row = _alert_rows()[0]
    assert row["time_utc"] == T0.isoformat()
    assert row["user"] == "evil user"
    assert row["description"].startswith("'=")
    assert "\n" not in row["description"]


@pytest.mark.db
def test_webhook_writes_alert(client: TestClient, audit_log_file: Path) -> None:
    payload = {"memo": "AWS keys file", "channel": "HTTP", "src_ip": "9.9.9.9", "extra": 1}

    by_query = client.post(f"/api/webhooks/canarytokens?secret={WEBHOOK_TEST_SECRET}", json=payload)
    by_header = client.post(
        "/api/webhooks/canarytokens",
        json=payload,
        headers={"X-Webhook-Secret": WEBHOOK_TEST_SECRET},
    )

    assert by_query.status_code == by_header.status_code == 204
    rows = _alert_rows()
    assert len(rows) == 2
    assert rows[0]["rule"] == "canarytoken_triggered"
    assert rows[0]["ip"] == "9.9.9.9"
    assert "AWS keys file" in rows[0]["description"]
    assert len(_audit_alerts()) == 2
    assert verify_chain(audit_log_file, AUDIT_TEST_KEY.encode()) is None


@pytest.mark.db
def test_webhook_rejects_bad_requests(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    url = "/api/webhooks/canarytokens"

    assert client.post(url, json={"memo": "x"}).status_code == 401
    assert client.post(f"{url}?secret=wrong", json={"memo": "x"}).status_code == 401
    ok = f"{url}?secret={WEBHOOK_TEST_SECRET}"
    assert (
        client.post(
            ok, content="not json", headers={"Content-Type": "application/json"}
        ).status_code
        == 422
    )
    assert client.post(ok, json={"memo": "x" * 5000}).status_code == 422
    assert _alert_rows() == []
    assert _audit_alerts() == []

    monkeypatch.setenv("CANARY_WEBHOOK_SECRET", "")
    get_settings.cache_clear()
    assert client.post(f"{url}?secret=", json={"memo": "x"}).status_code == 404
    assert _alert_rows() == []
