from __future__ import annotations

import os

from sqlalchemy import select
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app.core.permission_seed import PERMISSIONS_SEED
from app.core.security import hash_password
from app.models.dl302_setting import DL302Setting
from app.models.permission import Permission
from app.models.role import Role
from app.models.user import User
from app.services.auth import ensure_password_policy
from app.services.dl302_settings import (
    DL2_STRM_DEFAULT_DRIVE_TYPES,
    DL302_DEFAULT_INTRANET_CIDRS,
    DL302_DL2_STRM_DRIVES_KEY,
    DL302_DL2_URL_TOKEN_KEY,
    DL302_INTRANET_CIDRS_KEY,
    DL302_STRM_LAYOUT_KEY,
    DL302_STRM_MODE_KEY,
    generate_default_dl2_url_token,
    parse_dl302_config_kv,
    serialize_dl302_config_kv,
)
import logging
logger = logging.getLogger(__name__)


def is_initialized(db: Session) -> bool:
    try:
        return db.execute(select(User.id).limit(1)).first() is not None
    except (OperationalError, ProgrammingError) as _exc:
        logger.debug("handled exception at services/setup.py:18: %s", _exc)
        return False


def seed_permissions(db: Session) -> dict[str, Permission]:
    perms_by_code: dict[str, Permission] = {}
    for code, name in PERMISSIONS_SEED:
        permission = db.execute(select(Permission).where(Permission.code == code)).scalars().first()
        if permission is None:
            permission = Permission(code=code, name=name)
            db.add(permission)
        perms_by_code[code] = permission
    return perms_by_code


def ensure_permissions_and_roles(db: Session) -> Role:
    perms_by_code = seed_permissions(db)

    admin_role = db.execute(select(Role).where(Role.name == "admin")).scalars().first()
    if admin_role is None:
        admin_role = Role(name="admin", description="系统管理员")
        db.add(admin_role)
    admin_role.permissions = list(perms_by_code.values())
    db.flush()
    return admin_role


def _init_fresh_dl302_defaults(db: Session) -> None:
    """全新实例创建首个管理员时，将 DL302Setting 缺失项初始化为独立按账号目录模式（兼容 Alembic 预置的空/仅含 IntranetCIDRs 占位行，绝不触碰已有用户的存量老库）。"""
    defaults = {
        DL302_INTRANET_CIDRS_KEY: ",".join(DL302_DEFAULT_INTRANET_CIDRS),
        DL302_DL2_STRM_DRIVES_KEY: ",".join(DL2_STRM_DEFAULT_DRIVE_TYPES),
        DL302_DL2_URL_TOKEN_KEY: generate_default_dl2_url_token(),
        DL302_STRM_MODE_KEY: "independent",
        DL302_STRM_LAYOUT_KEY: "account",
    }
    existing = db.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
    if existing is None:
        item = DL302Setting(config_kv=serialize_dl302_config_kv(defaults))
        db.add(item)
        db.flush()
        return

    kv = parse_dl302_config_kv(existing.config_kv)
    changed = False
    for key, val in defaults.items():
        if not str(kv.get(key) or "").strip():
            kv[key] = val
            changed = True
    if changed:
        existing.config_kv = serialize_dl302_config_kv(kv)
        db.flush()


def _init_fresh_routing_policy_defaults(db: Session) -> None:
    """全新实例初始化管理员时，默认落地个人 NAS 开箱即用播放策略（家里 NAS + 常用网盘自动分片加速 + 115 家宽合并）。
    若显式设置环境变量 CLOUDAUTOSTRM_DEFAULT_DEPLOYMENT=cloud_vps，则保留小带宽纯 302 零流量模式。
    仅对全新空库（0 个网盘账号且策略未人工改动）生效，绝不覆盖存量升级库或已有配置。
    """
    env_override = str(os.getenv("CLOUDAUTOSTRM_DEFAULT_DEPLOYMENT", "") or "").strip().lower()
    if env_override == "cloud_vps":
        return
    from app.core.routing_v2_contracts import Deployment, Proxy
    from app.models.drive_account import DriveAccount
    from app.services.routing_v2 import policy_store
    from app.services.routing_v2.workbench import _PERSONAL_NAS_DEFAULT_PROXY_DRIVES

    if db.execute(select(DriveAccount.id).limit(1)).first() is not None:
        return
    row = policy_store.ensure_policy_v2_initialized(db)
    if int(row.revision or 0) != 1:
        return
    saved = policy_store.policy_for_row(db, row)
    if (
        saved.deployment.environment != "cloud_vps"
        or saved.deployment.proxy.enabled_drives
        or saved.account_topology
    ):
        return
    home_dep = Deployment(
        environment="home_nas",
        expected_viewers=saved.deployment.expected_viewers,
        trusted_proxy_cidrs=list(saved.deployment.trusted_proxy_cidrs),
        verified_home_egress=True,
        proxy=Proxy(
            enabled_drives=list(_PERSONAL_NAS_DEFAULT_PROXY_DRIVES),
            max_streams=8,
            max_mbps=300,
        ),
    )
    updated = saved.model_copy(update={"deployment": home_dep})
    policy_store.save_policy_v2(db, updated, expected_revision=row.revision)


def _init_fresh_search_defaults(db: Session) -> None:
    from app.models.drive_account import DriveAccount
    from app.models.resource_search_source import ResourceSearchSource
    from app.services.resource_search import ensure_default_sources

    if is_initialized(db) or db.scalar(select(DriveAccount.id).limit(1)) is not None:
        return
    existing = set(db.scalars(select(ResourceSearchSource.key)))
    rows = ensure_default_sources(db)
    if "mikan" not in existing:
        rows["mikan"].enabled = True
    if "tg_web" not in existing:
        rows["tg_web"].enabled = any(os.getenv(k, "").strip() for name in
                                     ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY") for k in (name, name.lower()))


def create_initial_admin(db: Session, *, username: str, email: str, password: str) -> User:
    ensure_password_policy(password)

    admin_role = ensure_permissions_and_roles(db)
    _init_fresh_search_defaults(db)

    user = User(
        username=username,
        email=email,
        hashed_password=hash_password(password),
        is_active=True,
    )
    db.add(user)
    user.roles = [admin_role]
    _init_fresh_dl302_defaults(db)
    _init_fresh_routing_policy_defaults(db)
    return user
