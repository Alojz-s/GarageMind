import csv
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.services.audit_log import AuditLogError, append_entry, sanitize_field, verify_chain
from tests.conftest import AUDIT_TEST_KEY, PASSWORD

KEY = AUDIT_TEST_KEY.encode()


def _rows(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.reader(f))[1:]


def test_chain_verifies_and_detects_tampering(audit_log_file: Path) -> None:
    append_entry("alice", "10.0.0.1", "login_success", "Login successful", "success")
    append_entry("bob", None, "login_failure", "Failed login", "failure")
    append_entry(None, None, "logout", "Manual logout", "success")
    assert verify_chain(audit_log_file, KEY) is None
    assert [r[0] for r in _rows(audit_log_file)] == ["1", "2", "3"]

    text = audit_log_file.read_text(encoding="utf-8")
    audit_log_file.write_text(text.replace("Failed login", "Nothing here"), encoding="utf-8")
    assert verify_chain(audit_log_file, KEY) == 2


def test_sanitization_keeps_csv_valid(audit_log_file: Path) -> None:
    nasty = '=HYPERLINK("x")\r\nfake,row,"quoted"'
    append_entry("eve", "1.2.3.4", "login_failure", nasty, "failure")
    append_entry("eve", "1.2.3.4", "login_failure", "a" * 5000, "failure")

    rows = _rows(audit_log_file)
    assert len(rows) == 2
    assert all(len(r) == 8 for r in rows)
    assert "\n" not in rows[0][5] and "\r" not in rows[0][5]
    assert rows[0][5].startswith("'=")
    assert len(rows[1][5]) <= 1000
    assert sanitize_field("-1+1").startswith("'")
    assert verify_chain(audit_log_file, KEY) is None


def test_write_failure_is_not_swallowed(audit_log_file: Path) -> None:
    audit_log_file.mkdir()  # a directory in place of the file -> OSError
    with pytest.raises(AuditLogError):
        append_entry("alice", None, "login_success", "x", "success")


@pytest.mark.db
def test_passwords_never_reach_log_and_actions_are_recorded(
    client: TestClient, audit_log_file: Path
) -> None:
    secret_wrong = "super-secret-wrong-password-123"
    client.post("/api/auth/login", json={"login": "redaktor", "password": secret_wrong})
    ok = client.post("/api/auth/login", json={"login": "redaktor", "password": PASSWORD})
    assert ok.is_success
    new_secret = "brand-new-secret-passphrase-456"
    client.post(
        "/api/auth/change-password",
        json={
            "old_password": secret_wrong,
            "new_password": new_secret,
            "new_password_confirm": new_secret,
        },
    )
    assert client.get("/api/admin/users").status_code == 403

    content = audit_log_file.read_text(encoding="utf-8")
    for secret in (secret_wrong, PASSWORD, new_secret, AUDIT_TEST_KEY):
        assert secret not in content
    actions = [(r[4], r[6]) for r in _rows(audit_log_file)]
    assert actions == [
        ("login_failure", "failure"),
        ("login_success", "success"),
        ("password_change", "failure"),
        ("access_denied", "failure"),
    ]
    assert verify_chain(audit_log_file, KEY) is None
