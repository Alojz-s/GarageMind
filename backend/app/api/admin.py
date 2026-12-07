from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import ApiError, get_security_settings, require_permission
from app.core.database import get_db
from app.core.permissions import SETTINGS_MANAGE, USERS_MANAGE
from app.models import ADMIN_LOGIN, Role, User
from app.schemas.admin import (
    CreatedUserResponse,
    OneTimePasswordResponse,
    RoleItem,
    SecuritySettingsResponse,
    SecuritySettingsUpdate,
    UserCreate,
    UserListItem,
    UserUpdate,
)
from app.services.audit_log import append_entry
from app.services.detection import check_settings_weakened
from app.services.login_lockout import reset_lockout
from app.services.one_time_passwords import (
    issue_one_time_password,
    reset_account_with_one_time_password,
)
from app.services.sessions import delete_all_sessions_for_user

router = APIRouter(prefix="/admin", tags=["admin"])

ADMIN_MODIFY = "The ADMIN account cannot be modified"
ADMIN_BLOCK = "The ADMIN account cannot be blocked"
ADMIN_DELETE = "The ADMIN account cannot be deleted"


def _audit(admin: User, request: Request, action: str, description: str) -> None:
    ip = request.client.host if request.client else None
    append_entry(admin.login, ip, action, description, "success")


def _user_item(user: User) -> UserListItem:
    return UserListItem(
        id=user.id,
        login=user.login,
        role_id=user.role_id,
        role=user.role.name,
        is_blocked=user.is_blocked,
    )


def _get_role(db: Session, role_id: int) -> Role:
    role = db.get(Role, role_id)
    if role is None:
        raise ApiError(status.HTTP_400_BAD_REQUEST, "Unknown role", "invalid_role")
    return role


def _get_managed_user(db: Session, user_id: int, admin_message: str) -> User:
    """Zwraca nieusuniętego użytkownika innego niż ADMIN."""
    user = db.get(User, user_id)
    if user is None or user.deleted_at is not None:
        raise ApiError(status.HTTP_404_NOT_FOUND, "User not found", "user_not_found")
    if user.login == ADMIN_LOGIN:
        raise ApiError(status.HTTP_409_CONFLICT, admin_message, "admin_account_protected")
    return user


@router.get("/roles", dependencies=[require_permission(USERS_MANAGE)])
def list_roles(db: Annotated[Session, Depends(get_db)]) -> list[RoleItem]:
    return [RoleItem(id=r.id, name=r.name) for r in db.scalars(select(Role).order_by(Role.id))]


@router.get("/users", dependencies=[require_permission(USERS_MANAGE)])
def list_users(db: Annotated[Session, Depends(get_db)]) -> list[UserListItem]:
    users = db.scalars(select(User).where(User.deleted_at.is_(None)).order_by(User.login))
    return [_user_item(u) for u in users]


@router.post("/users", status_code=status.HTTP_201_CREATED)
def create_user(
    body: UserCreate,
    request: Request,
    admin: Annotated[User, require_permission(USERS_MANAGE)],
    db: Annotated[Session, Depends(get_db)],
) -> CreatedUserResponse:
    role = _get_role(db, body.role_id)
    # Sprawdzenie obejmuje konta usunięte miękko - ich login pozostaje zajęty.
    if db.scalar(select(User.id).where(User.login == body.login)) is not None:
        raise ApiError(status.HTTP_409_CONFLICT, "Username is already taken", "login_taken")
    user = User(login=body.login, role=role, is_blocked=False, must_change_password=True)
    db.add(user)
    db.flush()
    one_time_password = issue_one_time_password(db, user.id)
    db.commit()
    _audit(admin, request, "user_create", f"Created user {user.login} with role {role.name}")
    return CreatedUserResponse(**_user_item(user).model_dump(), one_time_password=one_time_password)


@router.patch("/users/{user_id}")
def update_user(
    user_id: int,
    body: UserUpdate,
    request: Request,
    admin: Annotated[User, require_permission(USERS_MANAGE)],
    db: Annotated[Session, Depends(get_db)],
) -> UserListItem:
    user = _get_managed_user(db, user_id, ADMIN_MODIFY)
    old_role = user.role.name
    user.role = _get_role(db, body.role_id)
    db.commit()
    _audit(
        admin,
        request,
        "user_role_change",
        f"Role of user {user.login} changed from {old_role} to {user.role.name}",
    )
    return _user_item(user)


@router.post("/users/{user_id}/block")
def block_user(
    user_id: int,
    request: Request,
    admin: Annotated[User, require_permission(USERS_MANAGE)],
    db: Annotated[Session, Depends(get_db)],
) -> UserListItem:
    user = _get_managed_user(db, user_id, ADMIN_BLOCK)
    user.is_blocked = True
    delete_all_sessions_for_user(db, user.id)
    db.commit()
    _audit(admin, request, "user_block", f"Blocked user {user.login}")
    return _user_item(user)


@router.post("/users/{user_id}/unblock")
def unblock_user(
    user_id: int,
    request: Request,
    admin: Annotated[User, require_permission(USERS_MANAGE)],
    db: Annotated[Session, Depends(get_db)],
) -> UserListItem:
    user = _get_managed_user(db, user_id, ADMIN_MODIFY)
    user.is_blocked = False
    reset_lockout(user)
    db.commit()
    _audit(admin, request, "user_unblock", f"Unblocked user {user.login}")
    return _user_item(user)


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user(
    user_id: int,
    request: Request,
    admin: Annotated[User, require_permission(USERS_MANAGE)],
    db: Annotated[Session, Depends(get_db)],
) -> None:
    user = _get_managed_user(db, user_id, ADMIN_DELETE)
    user.deleted_at = datetime.now(UTC)
    delete_all_sessions_for_user(db, user.id)
    db.commit()
    _audit(admin, request, "user_delete", f"Deleted user {user.login}")


@router.post("/users/{user_id}/reset-password")
def reset_password(
    user_id: int,
    request: Request,
    admin: Annotated[User, require_permission(USERS_MANAGE)],
    db: Annotated[Session, Depends(get_db)],
) -> OneTimePasswordResponse:
    user = _get_managed_user(db, user_id, ADMIN_MODIFY)
    one_time_password = reset_account_with_one_time_password(db, user)
    db.commit()
    _audit(admin, request, "password_reset", f"One-time password issued for user {user.login}")
    return OneTimePasswordResponse(one_time_password=one_time_password)


@router.get("/settings", dependencies=[require_permission(SETTINGS_MANAGE)])
def read_security_settings(db: Annotated[Session, Depends(get_db)]) -> SecuritySettingsResponse:
    return SecuritySettingsResponse.model_validate(get_security_settings(db))


@router.put("/settings")
def update_security_settings(
    body: SecuritySettingsUpdate,
    request: Request,
    admin: Annotated[User, require_permission(SETTINGS_MANAGE)],
    db: Annotated[Session, Depends(get_db)],
) -> SecuritySettingsResponse:
    # Zmiana działa od razu, także na otwarte sesje: każde żądanie czyta ustawienia z bazy.
    settings = get_security_settings(db)
    changes: list[str] = []
    new_values = body.model_dump()
    old_values = {field: getattr(settings, field) for field in new_values}
    for field, value in new_values.items():
        old = getattr(settings, field)
        if old != value:
            changes.append(f"{field}: {old} -> {value}")
        setattr(settings, field, value)
    db.commit()
    if changes:
        _audit(
            admin, request, "settings_change", "Security settings changed: " + "; ".join(changes)
        )
        check_settings_weakened(
            old_values,
            new_values,
            admin.login,
            request.client.host if request.client else None,
        )
    return SecuritySettingsResponse.model_validate(settings)
