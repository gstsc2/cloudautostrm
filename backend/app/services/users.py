from __future__ import annotations

from sqlalchemy import delete as sa_delete, func, select
from sqlalchemy.orm import Session, selectinload

from app.core.errors import bad_request, forbidden, not_found
from app.core.security import hash_password
from app.models.refresh_token import RefreshToken
from app.models.role import Role
from app.models.user import User
from app.services.auth import ensure_password_policy

ADMIN_ROLE_NAME = "admin"


def _is_admin_user(user: User) -> bool:
    return any(str(getattr(r, "name", "") or "").lower() == ADMIN_ROLE_NAME for r in (user.roles or []))


def _count_other_active_admins(db: Session, *, exclude_user_ids: set[int]) -> int:
    stmt = (
        select(func.count(func.distinct(User.id)))
        .join(User.roles)
        .where(User.is_active.is_(True), func.lower(Role.name) == ADMIN_ROLE_NAME)
    )
    if exclude_user_ids:
        stmt = stmt.where(User.id.notin_(list(exclude_user_ids)))
    return int(db.execute(stmt).scalar_one() or 0)


def _ensure_actor_can_assign_roles(
    roles: list[Role],
    *,
    actor_roles: set[str] | None,
    actor_permissions: set[str] | None,
) -> None:
    if actor_roles is None and actor_permissions is None:
        return
    is_actor_admin = ADMIN_ROLE_NAME in {r.lower() for r in (actor_roles or set())}
    if is_actor_admin:
        return
    perms = set(actor_permissions or set())
    for role in roles:
        if str(role.name or "").lower() == ADMIN_ROLE_NAME:
            raise forbidden("PRIVILEGE_ESCALATION_FORBIDDEN", "非管理员禁止分配 admin 角色")
        role_perms = {str(p.code) for p in (role.permissions or [])}
        if not role_perms.issubset(perms):
            raise forbidden("PRIVILEGE_ESCALATION_FORBIDDEN", f"禁止分配超出自身权限范围的角色：{role.name}")


def _ensure_actor_can_manage_target(
    target: User,
    *,
    actor_roles: set[str] | None,
) -> None:
    if actor_roles is None:
        return
    is_actor_admin = ADMIN_ROLE_NAME in {r.lower() for r in actor_roles}
    if _is_admin_user(target) and not is_actor_admin:
        raise forbidden("ADMIN_USER_PROTECTED", "非管理员禁止修改或删除管理员账号")


def list_users(db: Session, *, page: int, page_size: int, q: str | None) -> tuple[list[User], int]:
    stmt = select(User).options(selectinload(User.roles))
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where((User.username.like(like)) | (User.email.like(like)))

    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    items = (
        db.execute(stmt.order_by(User.id.desc()).offset((page - 1) * page_size).limit(page_size))
        .scalars()
        .all()
    )
    return items, int(total)


def create_user(db: Session, *, username: str, email: str, password: str) -> User:
    ensure_password_policy(password)

    exists = db.execute(select(User.id).where((User.username == username) | (User.email == email))).first()
    if exists:
        raise bad_request("USER_EXISTS", "用户名或邮箱已存在")

    user = User(username=username, email=email, hashed_password=hash_password(password), is_active=True)
    db.add(user)
    db.flush()
    return user


def set_user_status(
    db: Session,
    *,
    user_id: int,
    is_active: bool,
    actor_user_id: int | None = None,
    actor_roles: set[str] | None = None,
) -> User:
    user = db.execute(select(User).options(selectinload(User.roles)).where(User.id == user_id)).scalars().first()
    if user is None:
        raise not_found("USER_NOT_FOUND", "用户不存在")
    _ensure_actor_can_manage_target(user, actor_roles=actor_roles)
    if not is_active:
        if actor_user_id is not None and int(actor_user_id) == int(user.id):
            raise bad_request("SELF_DISABLE_FORBIDDEN", "不能停用当前登录账号")
        if _is_admin_user(user) and _count_other_active_admins(db, exclude_user_ids={user.id}) == 0:
            raise bad_request("LAST_ADMIN_PROTECTED", "至少需要保留一个启用的管理员账号")
    user.is_active = is_active
    return user


def set_user_roles(
    db: Session,
    *,
    user_id: int,
    role_ids: list[int],
    actor_roles: set[str] | None = None,
    actor_permissions: set[str] | None = None,
) -> User:
    user = db.execute(select(User).options(selectinload(User.roles)).where(User.id == user_id)).scalars().first()
    if user is None:
        raise not_found("USER_NOT_FOUND", "用户不存在")
    _ensure_actor_can_manage_target(user, actor_roles=actor_roles)

    roles: list[Role] = []
    if role_ids:
        roles = (
            db.execute(select(Role).options(selectinload(Role.permissions)).where(Role.id.in_(role_ids)))
            .scalars()
            .all()
        )
        if len(roles) != len(set(role_ids)):
            raise bad_request("ROLE_NOT_FOUND", "存在无效角色")

    _ensure_actor_can_assign_roles(roles, actor_roles=actor_roles, actor_permissions=actor_permissions)

    will_be_admin = any(str(r.name or "").lower() == ADMIN_ROLE_NAME for r in roles)
    if _is_admin_user(user) and not will_be_admin:
        if _count_other_active_admins(db, exclude_user_ids={user.id}) == 0:
            raise bad_request("LAST_ADMIN_PROTECTED", "至少需要保留一个启用的管理员账号")

    user.roles = roles
    return user


def delete_user(
    db: Session,
    *,
    user_id: int,
    actor_user_id: int | None = None,
    actor_roles: set[str] | None = None,
) -> User:
    user = db.execute(select(User).options(selectinload(User.roles)).where(User.id == user_id)).scalars().first()
    if user is None:
        raise not_found("USER_NOT_FOUND", "用户不存在")
    if actor_user_id is not None and int(actor_user_id) == int(user.id):
        raise bad_request("SELF_DELETE_FORBIDDEN", "不能删除当前登录账号")
    _ensure_actor_can_manage_target(user, actor_roles=actor_roles)
    if _is_admin_user(user) and _count_other_active_admins(db, exclude_user_ids={user.id}) == 0:
        raise bad_request("LAST_ADMIN_PROTECTED", "至少需要保留一个启用的管理员账号")

    db.execute(sa_delete(RefreshToken).where(RefreshToken.user_id == user.id))
    user.roles = []
    db.flush()
    db.delete(user)
    db.flush()
    return user


def batch_set_status(
    db: Session,
    *,
    user_ids: list[int],
    is_active: bool,
    actor_user_id: int | None = None,
    actor_roles: set[str] | None = None,
) -> int:
    users = (
        db.execute(select(User).options(selectinload(User.roles)).where(User.id.in_(user_ids)))
        .scalars()
        .all()
    )
    for u in users:
        _ensure_actor_can_manage_target(u, actor_roles=actor_roles)
        if not is_active and actor_user_id is not None and int(actor_user_id) == int(u.id):
            raise bad_request("SELF_DISABLE_FORBIDDEN", "不能停用当前登录账号")
    if not is_active:
        admin_ids = {u.id for u in users if _is_admin_user(u)}
        if admin_ids and _count_other_active_admins(db, exclude_user_ids=admin_ids) == 0:
            raise bad_request("LAST_ADMIN_PROTECTED", "至少需要保留一个启用的管理员账号")
    for u in users:
        u.is_active = is_active
    return len(users)


def batch_set_roles(
    db: Session,
    *,
    user_ids: list[int],
    role_ids: list[int],
    actor_roles: set[str] | None = None,
    actor_permissions: set[str] | None = None,
) -> int:
    roles: list[Role] = []
    if role_ids:
        roles = (
            db.execute(select(Role).options(selectinload(Role.permissions)).where(Role.id.in_(role_ids)))
            .scalars()
            .all()
        )
        if len(roles) != len(set(role_ids)):
            raise bad_request("ROLE_NOT_FOUND", "存在无效角色")

    _ensure_actor_can_assign_roles(roles, actor_roles=actor_roles, actor_permissions=actor_permissions)

    users = db.execute(select(User).where(User.id.in_(user_ids)).options(selectinload(User.roles))).scalars().all()
    for u in users:
        _ensure_actor_can_manage_target(u, actor_roles=actor_roles)

    will_be_admin = any(str(r.name or "").lower() == ADMIN_ROLE_NAME for r in roles)
    if not will_be_admin:
        admin_ids = {u.id for u in users if _is_admin_user(u)}
        if admin_ids and _count_other_active_admins(db, exclude_user_ids=admin_ids) == 0:
            raise bad_request("LAST_ADMIN_PROTECTED", "至少需要保留一个启用的管理员账号")

    for u in users:
        u.roles = roles
    return len(users)
