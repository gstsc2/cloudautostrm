from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass

from fastapi import Depends, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import forbidden, unauthorized
from app.core.permissions import DRIVE_ACCOUNT_READ, DRIVE_ACCOUNT_WRITE, TASK_READ, TASK_RUN, TASK_WRITE
from app.core.security import decode_access_token
from app.db.session import SessionLocal, get_db
from app.models.permission import Permission
from app.models.role import Role
from app.models.user import User

logger = logging.getLogger(__name__)


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")
oauth2_scheme_optional = OAuth2PasswordBearer(tokenUrl="/api/auth/login", auto_error=False)


@dataclass(frozen=True, slots=True)
class SessionUser:
    id: int
    username: str
    email: str | None = None


@dataclass(frozen=True, slots=True)
class CurrentUser:
    user: SessionUser
    roles: tuple[str, ...]
    permissions: frozenset[str]


# These endpoints return account/task details or schedule work, even for a dry run.
_ENDPOINT_PERMISSIONS = {
    ("app.api.routes.drive_accounts", "get_auth_session_status"): DRIVE_ACCOUNT_WRITE,
    ("app.api.routes.dashboard", "get_capacity_overview"): DRIVE_ACCOUNT_READ,
    ("app.api.routes.dashboard", "get_drama_overview"): TASK_READ,
    ("app.api.routes.dl302_settings", "post_dl302_strm_prefix_audit_job"): TASK_RUN,
    ("app.api.routes.dl302_settings", "post_dl302_strm_migrate_preview_job"): TASK_RUN,
    ("app.api.routes.dl302_settings", "post_dl302_strm_prefix_audit_job_cancel"): TASK_WRITE,
    ("app.api.routes.dl302_settings", "post_dl302_strm_migrate_preview_cancel"): TASK_WRITE,
}


def _load_permissions(db: Session, user_id: int) -> tuple[list[str], set[str]]:
    role_stmt = (
        select(Role.name)
        .join_from(User, User.roles)
        .where(User.id == user_id)
        .distinct()
    )
    roles = [r[0] for r in db.execute(role_stmt).all()]

    perm_stmt = (
        select(Permission.code)
        .join_from(User, User.roles)
        .join(Role.permissions)
        .where(User.id == user_id)
        .distinct()
    )
    permissions = {p[0] for p in db.execute(perm_stmt).all()}
    return roles, permissions


def load_user_roles_permissions(db: Session, user_id: int) -> tuple[list[str], list[str]]:
    roles, permissions = _load_permissions(db, user_id)
    return roles, sorted(permissions)


def _authenticate(request: Request, token: str | None, db: Session) -> CurrentUser:
    if not isinstance(token, str) or not token:
        raise unauthorized("AUTH_INVALID_TOKEN", "登录已失效")
    try:
        payload = decode_access_token(token)
    except (ValueError, TypeError, OverflowError):
        raise unauthorized("AUTH_INVALID_TOKEN", "登录已失效") from None
    sub = payload.get("sub")
    if (not isinstance(sub, str) or not sub.isascii() or not sub.isdecimal()
            or len(sub) > 19 or not 0 < int(sub) < 2**63 or type(payload.get("exp")) is not int):
        raise unauthorized("AUTH_INVALID_TOKEN", "登录已失效")

    # FastAPI caches dependencies per request. Never trust a pre-filled state object
    # or materialize the password hash and the eager ORM role graph.
    endpoint = request.scope.get("endpoint")
    route = (getattr(endpoint, "__module__", ""), getattr(endpoint, "__name__", ""))
    fields = (User.id, User.username, User.email) if route == ("app.api.routes.auth", "me") else (User.id, User.username)
    row = db.execute(select(*fields).where(
        User.id == int(sub), User.is_active.is_(True),
    )).one_or_none()
    if row is None:
        raise unauthorized("AUTH_INVALID_USER", "账号不可用")
    roles, permissions = _load_permissions(db, row.id)
    required = _ENDPOINT_PERMISSIONS.get(route)
    if required and required not in permissions:
        raise forbidden("AUTH_FORBIDDEN", "权限不足", detail=required)
    current = CurrentUser(SessionUser(*row), tuple(roles), frozenset(permissions))
    request.state.current_user = current
    return current


def get_current_user(
    request: Request,
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> CurrentUser:
    return _authenticate(request, token, db)


def get_current_user_scoped(
    request: Request,
    token: str | None = Depends(oauth2_scheme_optional),
) -> CurrentUser:
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    override_fn = overrides.get(get_current_user)
    if callable(override_fn):
        try:
            sig = inspect.signature(override_fn)
            params = [
                p
                for p in sig.parameters.values()
                if p.default is inspect.Parameter.empty
                and p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            if not params:
                current = override_fn()
                request.state.current_user = current
                return current
        except (TypeError, ValueError) as exc:
            logger.debug("get_current_user_scoped inspect override skipped: %s", exc)

    with SessionLocal() as db:
        return _authenticate(request, token, db)


def require_permissions(*codes: str):
    def _dep(current: CurrentUser = Depends(get_current_user)) -> None:
        missing = [c for c in codes if c not in current.permissions]
        if not codes or missing:
            raise forbidden("AUTH_FORBIDDEN", "权限不足", detail=",".join(missing))

    return _dep


def require_permissions_scoped(*codes: str):
    def _dep(current: CurrentUser = Depends(get_current_user_scoped)) -> None:
        missing = [c for c in codes if c not in current.permissions]
        if not codes or missing:
            raise forbidden("AUTH_FORBIDDEN", "权限不足", detail=",".join(missing))

    return _dep


def require_any_permission(*codes: str):
    def _dep(current: CurrentUser = Depends(get_current_user)) -> None:
        if not codes or not any(c in current.permissions for c in codes):
            raise forbidden("AUTH_FORBIDDEN", "权限不足", detail="|".join(codes))

    return _dep


def require_any_permission_scoped(*codes: str):
    def _dep(current: CurrentUser = Depends(get_current_user_scoped)) -> None:
        if not codes or not any(c in current.permissions for c in codes):
            raise forbidden("AUTH_FORBIDDEN", "权限不足", detail="|".join(codes))

    return _dep
