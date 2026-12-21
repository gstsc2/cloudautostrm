"""旧媒体服同步插件的本地迁移。调用方管理事务，旧配置密文永不重写。"""

from __future__ import annotations

import json
import logging
import re
from threading import Event
from ipaddress import IPv6Address
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import Text, func, select, type_coerce
from sqlalchemy.orm import Session, contains_eager

from app.core.crypto import is_encrypted
from app.core.net_safety import is_masked_secret_placeholder, url_origin, validate_outbound_url
from app.models.media_post import ExternalMediaTarget
from app.models.sync_plugin_config import SyncPluginConfig
from app.models.sync_plugin_definition import SyncPluginDefinition
from app.services.custom_plugins import CUSTOM_SOURCE_TYPE

logger = logging.getLogger(__name__)
RETIRED_LEGACY_SYNC_PLUGINS = frozenset({"emby", "plex"})
MIGRATED = "migrated_to_media_targets"
NEEDS_MANUAL = "migration_needs_manual"
_deferred_until_restart = Event()


def set_deferred_legacy_sync_migration(deferred: bool = True) -> None:
    if deferred:
        _deferred_until_restart.set()
    else:
        _deferred_until_restart.clear()


def legacy_sync_migration_deferred() -> bool:
    return _deferred_until_restart.is_set()


def is_retired_builtin(item: SyncPluginDefinition) -> bool:
    return item.source_type != CUSTOM_SOURCE_TYPE and item.plugin_key.strip().lower() in RETIRED_LEGACY_SYNC_PLUGINS


def sync_task_addition(raw: str | None) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
    except (ValueError, TypeError, RecursionError):
        logger.warning("同步任务附加配置无法解析，按默认刷新设置执行")
        return {}
    return data if isinstance(data, dict) else {}


def disabled_media_kinds(addition: dict[str, Any]) -> frozenset[str]:
    emby, plex = addition.get("emby"), addition.get("plex")
    disabled = set()
    if isinstance(emby, dict) and emby.get("media_id") == "0":
        disabled.add("emby")
    if isinstance(plex, dict) and plex.get("enable") is False:
        disabled.add("plex")
    return frozenset(disabled)


def _origin(url: str) -> tuple[str, str, int]:
    origin = url_origin(url)
    if not origin:
        raise ValueError("missing origin")
    scheme, host, port = origin
    if ":" in host:
        host = IPv6Address(host).compressed
    else:
        host = host.encode("idna").decode("ascii").lower()
        if not all(re.fullmatch(r"(?!-)[\w-]+(?<!-)", label, re.ASCII) for label in host.split(".")):
            raise ValueError("invalid host")
    return scheme, host, port


def _validated_url(url: str):
    parts = urlsplit(url)
    if (parts.username is not None or parts.port == 0 or parts.netloc.endswith(":")
            or re.search(r"[\s\x00-\x1f\x7f\\?#]", url) or "%" in parts.netloc
            or ("]" in parts.netloc and not re.fullmatch(r"\[[^]]+\](?::\d+)?", parts.netloc))):
        raise ValueError("invalid URL")
    scheme, host, port = _origin(url)
    authority = f"[{host}]" if ":" in host else host
    if port != (443 if scheme == "https" else 80):
        authority += f":{port}"
    normalized = f"{scheme}://{authority}{parts.path.rstrip('/')}"
    validate_outbound_url(normalized, resolve_dns=False, allow_loopback=False)
    normalized.encode("utf-8")
    return (scheme, host, port), normalized


def _valid_token(token: str) -> bool:
    return bool(re.fullmatch(r"[!-~]+", token)) and not is_masked_secret_placeholder(token) and not is_encrypted(token)


def _configured_target_exists(db: Session, kind: str, origin: tuple[str, str, int]) -> bool:
    for url, token in db.execute(
        select(ExternalMediaTarget.url, ExternalMediaTarget.token).where(ExternalMediaTarget.kind == kind)
    ):
        try:
            if _validated_url(url.strip())[0] == origin and _valid_token((token or "").strip()):
                return True
        except ValueError:
            logger.debug("媒体库目标地址无效，不能解除旧插件核对提醒 kind=%s", kind)
            continue
    return False


def _read_config(db: Session, kind: str, cfg: SyncPluginConfig, was_enabled: bool):
    raw = cfg.config_json
    if not raw:
        # ORM 也会将解密失败映射为空串。仅原始列确实为空时才按默认模板退役。
        stored = select(type_coerce(SyncPluginConfig.config_json, Text)).where(SyncPluginConfig.id == cfg.id)
        if cfg.id and db.scalar(stored):
            raise ValueError("unreadable config")
        return None
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid config")

    def field(key: str) -> str:
        value = data.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError("invalid field")
        return (value or "").strip()

    url = field("url")
    token = field("token") or field("api_key")
    prefix = field("openlist_root_path") if kind == "plex" else ""
    if not (url or token or prefix):
        return None
    try:
        origin, normalized = _validated_url(url)
    except ValueError:
        if not was_enabled and not token and not prefix and cfg.runtime_status != NEEDS_MANUAL:
            return None
        # 旧地址带查询参数等情况不能直接迁移，但仍能核对用户另行配置的安全同源目标。
        if cfg.runtime_status == NEEDS_MANUAL and _configured_target_exists(db, kind, _origin(url)):
            return None
        raise
    if not _valid_token(token):
        if _configured_target_exists(db, kind, origin):
            return None
        raise ValueError("invalid credentials")
    prefix.encode("utf-8")
    return origin, normalized, token, prefix or None


def migrate_retired_legacy_media_sync_plugins(db: Session, *, recheck_kind: str | None = None) -> dict[str, Any]:
    """仅处理内置插件，已停用的目标也算同源，避免重新开启用户关闭的服务。"""
    result: dict[str, Any] = {"created": 0, "reused": 0, "migrated": 0, "manual": 0, "target_ids": {}}
    if legacy_sync_migration_deferred():
        return result
    db.flush()
    kind_key = func.lower(func.trim(SyncPluginDefinition.plugin_key))
    query = (
        select(SyncPluginDefinition)
        .where(kind_key.in_(RETIRED_LEGACY_SYNC_PLUGINS),
               SyncPluginDefinition.source_type != CUSTOM_SOURCE_TYPE)
        .outerjoin(SyncPluginDefinition.config)
        .options(contains_eager(SyncPluginDefinition.config))
        .with_for_update()
    )
    if recheck_kind is not None:
        # 保存媒体库目标时只复核该类型已经退役的告警，不能借此创建或启用其他目标。
        query = query.where(
            kind_key == recheck_kind,
            SyncPluginConfig.enabled.is_(False),
            SyncPluginConfig.runtime_status == NEEDS_MANUAL,
        )
    rows = db.scalars(query.execution_options(populate_existing=True)).all()
    if legacy_sync_migration_deferred():
        return result
    for definition in rows:
        kind, cfg = definition.plugin_key.strip().lower(), definition.config
        definition.installed = False
        if cfg is None:
            cfg = definition.config = SyncPluginConfig(enabled=False)
        if not cfg.enabled and cfg.runtime_status == MIGRATED:
            continue
        was_enabled, cfg.enabled = cfg.enabled, False
        try:
            config = _read_config(db, kind, cfg, was_enabled)
        except (ValueError, TypeError, RecursionError):
            cfg.runtime_status = NEEDS_MANUAL
            result["manual"] += 1
            continue
        if was_enabled and config is not None:
            origin, url, token, prefix = config
            # SQLite 在查重前获取写锁，MySQL 使用当前读。仅投影地址，不加载其他目标的凭据与日志。
            db.flush()
            targets = db.execute(
                select(ExternalMediaTarget.id, ExternalMediaTarget.url)
                .where(ExternalMediaTarget.kind == kind).order_by(ExternalMediaTarget.id).with_for_update()
            )
            for target_id, existing_url in targets:
                try:
                    if _origin(existing_url) == origin:
                        result["reused"] += 1
                        break
                except ValueError:
                    logger.warning("媒体库目标地址无效，无法参与旧插件同源匹配 target_id=%s", target_id)
                    continue
            else:
                target = ExternalMediaTarget(
                    name=f"{kind.title()}（同步插件迁移）", kind=kind, url=url, token=token,
                    path_prefix=prefix, enabled=True,
                )
                db.add(target)
                db.flush()
                target_id = target.id
                result["created"] += 1
            result["target_ids"][kind] = target_id
        cfg.runtime_status = MIGRATED
        result["migrated"] += 1
    db.flush()
    return result
