import csv
import io
from datetime import UTC, datetime, time
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.api.deps import ApiError, require_permission
from app.core.permissions import AUDIT_READ, SETTINGS_MANAGE
from app.models import User
from app.schemas.audit import AuditEvent, AuditEventList, AuditVerifyResponse
from app.services.audit_log import (
    COLUMNS,
    append_entry,
    filter_entries,
    read_entries,
    verify_configured_log,
)

router = APIRouter(prefix="/admin/audit", tags=["audit"])

MAX_PAGE_SIZE = 200

AuditReader = Annotated[User, require_permission(AUDIT_READ)]


def _parse_date(value: str | None, *, end: bool) -> datetime | None:
    """ISO date or datetime (UTC). A date-only upper bound covers the whole day."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ApiError(
            status.HTTP_400_BAD_REQUEST, "Invalid date filter", "invalid_filter"
        ) from None
    if len(value) <= 10:
        parsed = datetime.combine(parsed.date(), time.max if end else time.min)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


class AuditFilters:
    def __init__(
        self,
        actor: str | None = None,
        action: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> None:
        self.actor = actor
        self.action = action
        self.date_from = date_from
        self.date_to = date_to

    def apply(self) -> list[dict[str, str]]:
        return filter_entries(
            read_entries(),
            actor=self.actor,
            action=self.action,
            date_from=_parse_date(self.date_from, end=False),
            date_to=_parse_date(self.date_to, end=True),
        )

    def summary(self) -> str:
        parts = [
            f"{name}={value}"
            for name, value in (
                ("actor", self.actor),
                ("action", self.action),
                ("date_from", self.date_from),
                ("date_to", self.date_to),
            )
            if value
        ]
        return ", ".join(parts) or "no filters"


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@router.get("/events")
def list_events(
    _user: AuditReader,
    filters: Annotated[AuditFilters, Depends()],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
) -> AuditEventList:
    rows = filters.apply()[::-1]  # newest first
    start = (page - 1) * page_size
    items = [
        AuditEvent(**{k: v for k, v in row.items() if k != "hmac"})
        for row in rows[start : start + page_size]
    ]
    return AuditEventList(items=items, total=len(rows), page=page, page_size=page_size)


@router.get("/export")
def export_events(
    user: AuditReader, request: Request, filters: Annotated[AuditFilters, Depends()]
) -> Response:
    try:
        rows = filters.apply()
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(COLUMNS)
        writer.writerows([row[c] for c in COLUMNS] for row in rows)
    except Exception:
        append_entry(
            user.login,
            _ip(request),
            "audit_export",
            f"Export failed ({filters.summary()})",
            "failure",
        )
        raise
    append_entry(
        user.login,
        _ip(request),
        "audit_export",
        f"Exported {len(rows)} rows ({filters.summary()})",
        "success",
    )
    return Response(
        buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="audit_log_export.csv"'},
    )


@router.post("/verify")
def verify_integrity(
    user: Annotated[User, require_permission(SETTINGS_MANAGE)], request: Request
) -> AuditVerifyResponse:
    first_invalid = verify_configured_log()
    if first_invalid is None:
        append_entry(user.login, _ip(request), "audit_verify", "Integrity check: intact", "success")
        return AuditVerifyResponse(intact=True, message="Audit log intact")
    append_entry(
        user.login,
        _ip(request),
        "audit_verify",
        f"Integrity check: tampering detected at entry {first_invalid}",
        "failure",
    )
    return AuditVerifyResponse(
        intact=False,
        first_invalid_seq=first_invalid,
        message=f"Tampering detected at entry #{first_invalid}",
    )
