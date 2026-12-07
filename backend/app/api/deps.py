from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import Cookie, Depends, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import SECURITY_SETTINGS_ID, SecuritySettings, User
from app.services.audit_log import append_entry
from app.services.sessions import find_session, is_idle_expired

SESSION_COOKIE = "garagemind_session"


class ApiError(Exception):
    """Błąd API z polem `code` w odpowiedzi: {"detail": ..., "code": ...}."""

    def __init__(self, status_code: int, detail: str, code: str, **extra: Any) -> None:
        self.status_code = status_code
        self.detail = detail
        self.code = code
        self.extra = extra


def api_error_handler(_request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "code": exc.code, **exc.extra},
    )


def validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """Błędy walidacji wejścia w formacie 422 z kontraktu: {"detail": ..., "violations": [...]}."""
    violations = [{"code": error["type"], "message": error["msg"]} for error in exc.errors()]
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"detail": "Invalid request data", "violations": violations},
    )


def get_security_settings(db: Session) -> SecuritySettings:
    settings = db.get(SecuritySettings, SECURITY_SETTINGS_ID)
    if settings is None:
        raise RuntimeError("Brak ustawień bezpieczeństwa w bazie (uruchom: python scripts/seed.py)")
    return settings


def _request_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def get_current_user(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
) -> User:
    not_authenticated = ApiError(
        status.HTTP_401_UNAUTHORIZED, "Not authenticated", "not_authenticated"
    )
    session = find_session(db, token) if token else None
    if session is None:
        raise not_authenticated

    now = datetime.now(UTC)
    if is_idle_expired(session, get_security_settings(db).idle_timeout_minutes, now):
        idle_user = db.get(User, session.user_id)
        db.delete(session)
        db.commit()
        append_entry(
            idle_user.login if idle_user else None,
            _request_ip(request),
            "logout_idle",
            "Session invalidated after inactivity timeout",
            "success",
        )
        raise ApiError(
            status.HTTP_401_UNAUTHORIZED,
            "Session expired due to inactivity",
            "session_expired",
        )

    user = db.get(User, session.user_id)
    if user is None or user.is_blocked or user.deleted_at is not None:
        raise not_authenticated

    session.last_activity_at = now
    db.commit()
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def password_change_required(user: User, settings: SecuritySettings) -> bool:
    if user.must_change_password:
        return True
    if settings.password_validity_days == 0:
        return False
    # Brak daty zmiany przy włączonej ważności traktujemy jak hasło wygasłe.
    if user.password_changed_at is None:
        return True
    validity = timedelta(days=settings.password_validity_days)
    return user.password_changed_at + validity < datetime.now(UTC)


def require_full_access(user: CurrentUser, db: Annotated[Session, Depends(get_db)]) -> User:
    if password_change_required(user, get_security_settings(db)):
        raise ApiError(
            status.HTTP_403_FORBIDDEN, "Password change required", "password_change_required"
        )
    return user


def require_permission(name: str) -> Any:
    def dependency(request: Request, user: Annotated[User, Depends(require_full_access)]) -> User:
        if all(p.name != name for p in user.role.permissions):
            append_entry(
                user.login,
                _request_ip(request),
                "access_denied",
                f"Missing permission {name} for {request.method} {request.url.path}",
                "failure",
            )
            raise ApiError(
                status.HTTP_403_FORBIDDEN,
                "You do not have permission for this action",
                "forbidden",
            )
        return user

    return Depends(dependency)


def reject_restricted_session(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    token: Annotated[str | None, Cookie(alias=SESSION_COOKIE)] = None,
) -> None:
    """Dla endpointów publicznych: bez sesji dostępne, ale nie dla sesji z wymaganą zmianą hasła."""
    try:
        user = get_current_user(request, db, token)
    except ApiError:
        return
    require_full_access(user, db)
