from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.core.errors import bad_request, forbidden, not_found
from app.models.permission import Permission
from app.models.role import Role

ADMIN_ROLE_NAME = "admin"


def list_roles(db: Session) -> list[Role]:
    return db.execute(select(Role).options(selectinload(Role.permissions)).order_by(Role.id.asc())).scalars().all()


def create_role(db: Session, *, name: str, description: str | None) -> Role:
    if str(name or "").strip().lower() == ADMIN_ROLE_NAME:
        raise bad_request("ADMIN_ROLE_PROTECTED", "内置 admin 角色不可重复创建")
    exists = db.execute(select(Role.id).where(Role.name == name)).first()
    if exists:
        raise bad_request("ROLE_EXISTS", "角色名已存在")
    role = Role(name=name, description=description)
    db.add(role)
    db.flush()
    return role


def update_role(db: Session, *, role_id: int, description: str | None) -> Role:
    role = db.get(Role, role_id)
    if role is None:
        raise not_found("ROLE_NOT_FOUND", "角色不存在")
    if str(role.name or "").lower() == ADMIN_ROLE_NAME:
        raise forbidden("ADMIN_ROLE_PROTECTED", "内置 admin 角色不可修改")
    role.description = description
    return role


def delete_role(db: Session, *, role_id: int) -> str:
    role = db.get(Role, role_id)
    if role is None:
        raise not_found("ROLE_NOT_FOUND", "角色不存在")
    if str(role.name or "").lower() == ADMIN_ROLE_NAME:
        raise forbidden("ADMIN_ROLE_PROTECTED", "内置 admin 角色不可删除")
    db.delete(role)
    return role.name


def set_role_permissions(
    db: Session,
    *,
    role_id: int,
    permission_ids: list[int],
    actor_roles: set[str] | None = None,
    actor_permissions: set[str] | None = None,
) -> Role:
    role = db.get(Role, role_id)
    if role is None:
        raise not_found("ROLE_NOT_FOUND", "角色不存在")
    if str(role.name or "").lower() == ADMIN_ROLE_NAME:
        raise forbidden("ADMIN_ROLE_PROTECTED", "内置 admin 角色权限不可修改")

    permissions: list[Permission] = []
    if permission_ids:
        permissions = db.execute(select(Permission).where(Permission.id.in_(permission_ids))).scalars().all()
        if len(permissions) != len(set(permission_ids)):
            raise bad_request("PERMISSION_NOT_FOUND", "存在无效权限")

    if actor_roles is not None or actor_permissions is not None:
        is_actor_admin = ADMIN_ROLE_NAME in {r.lower() for r in (actor_roles or set())}
        if not is_actor_admin:
            owned = set(actor_permissions or set())
            requested = {str(p.code) for p in permissions}
            missing = requested - owned
            if missing:
                raise forbidden(
                    "PRIVILEGE_ESCALATION_FORBIDDEN",
                    f"禁止为角色授予自身未拥有的权限：{', '.join(sorted(missing))}",
                )

    role.permissions = permissions
    return role
