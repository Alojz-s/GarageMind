import csv
import io
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.services.audit_log import append_entry
from tests.test_admin_users import _sign_in_as

pytestmark = pytest.mark.db

BASE = "/api/admin/audit"


def _seed_rows() -> None:
    for day, actor, action in [
        (1, "alice", "login_success"),
        (2, "bob", "login_failure"),
        (3, "alice", "login_failure"),
        (4, "alice", "login_failure"),
    ]:
        ts = datetime(2026, 12, day, 10, 0, tzinfo=UTC)
        result = "success" if action == "login_success" else "failure"
        append_entry(actor, "10.0.0.1", action, f"{action} d{day}", result, timestamp=ts)


@pytest.mark.parametrize(
    ("role", "status_code"),
    [("Administrator", 200), ("Audytor", 200), ("Redaktor", 403), ("Czytelnik", 403)],
)
def test_audit_read_permission_by_role(
    client: TestClient, db_session: Session, role: str, status_code: int
) -> None:
    _sign_in_as(client, db_session, role)
    for path in ("/events", "/export"):
        response = client.get(BASE + path)
        assert response.status_code == status_code
        if status_code == 403:
            assert response.json()["code"] == "forbidden"


def test_verify_requires_settings_manage(client: TestClient, db_session: Session) -> None:
    _sign_in_as(client, db_session, "Audytor")
    assert client.post(f"{BASE}/verify").status_code == 403
    client.cookies.clear()
    _sign_in_as(client, db_session, "Administrator")
    assert client.post(f"{BASE}/verify").json()["intact"] is True


def test_filters_alone_and_combined(client: TestClient, db_session: Session) -> None:
    _seed_rows()
    _sign_in_as(client, db_session, "Audytor")

    def seqs(**params: str) -> list[int]:
        body = client.get(f"{BASE}/events", params=params).json()
        return [item["seq"] for item in body["items"]]

    assert seqs(actor="alice") == [4, 3, 1]  # newest first, exact case-sensitive match
    assert seqs(actor="Alice") == []
    assert seqs(action="login_failure") == [4, 3, 2]
    assert seqs(date_from="2026-12-02", date_to="2026-12-03") == [3, 2]
    assert seqs(actor="alice", action="login_failure", date_from="2026-12-03") == [4, 3]
    page = client.get(f"{BASE}/events", params={"page": 2, "page_size": 3}).json()
    assert page["total"] == 4 and [i["seq"] for i in page["items"]] == [1]


def test_export_is_filtered_csv_with_hmac_and_is_audited(
    client: TestClient, db_session: Session, audit_log_file: Path
) -> None:
    _seed_rows()
    _sign_in_as(client, db_session, "Audytor")
    response = client.get(f"{BASE}/export", params={"actor": "alice"})

    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0][-1] == "hmac" and len(rows) == 1 + 3
    assert all(len(r[-1]) == 64 for r in rows[1:])
    with audit_log_file.open(encoding="utf-8", newline="") as f:
        last = list(csv.reader(f))[-1]
    assert last[4] == "audit_export" and "Exported 3 rows" in last[5]


def test_verify_detects_tampering_and_is_audited(
    client: TestClient, db_session: Session, audit_log_file: Path
) -> None:
    _seed_rows()
    _sign_in_as(client, db_session, "Administrator")
    assert client.post(f"{BASE}/verify").json() == {
        "intact": True,
        "first_invalid_seq": None,
        "message": "Audit log intact",
    }

    audit_log_file.write_text(
        audit_log_file.read_text(encoding="utf-8").replace("login_failure d3", "edited"),
        encoding="utf-8",
    )
    body = client.post(f"{BASE}/verify").json()
    assert body["intact"] is False and body["first_invalid_seq"] == 3
    assert "Tampering detected" in body["message"]
    last = audit_log_file.read_text(encoding="utf-8").splitlines()[-1].split(",")
    assert last[4] == "audit_verify" and last[6] == "failure"
