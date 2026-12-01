from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.core.errors import bad_request, not_found
from app.core.net_safety import merge_preserved_secrets, validate_local_organize_path, validate_outbound_url
from app.extensions.runtime.plugin_loader import PluginLoader, sync_plugin_definitions
from app.models.plugin_definition import PluginDefinition
from app.services.custom_plugins import (
    CUSTOM_SOURCE_TYPE,
    get_custom_plugins_dir,
    reset_custom_plugin_guard,
    save_and_verify_custom_plugin,
    unload_custom_plugin_module,
)


def list_plugins(db: Session) -> list[PluginDefinition]:
    sync_plugin_definitions(db)
    return (
        db.execute(
            select(PluginDefinition)
            .options(selectinload(PluginDefinition.config))
            .order_by(PluginDefinition.plugin_key.asc())
        )
        .scalars()
        .all()
    )


def get_plugin(db: Session, plugin_key: str) -> PluginDefinition:
    sync_plugin_definitions(db)
    plugin = (
        db.execute(
            select(PluginDefinition)
            .options(selectinload(PluginDefinition.config))
            .where(PluginDefinition.plugin_key == plugin_key)
        )
        .scalars()
        .first()
    )
    if plugin is None:
        raise not_found('PLUGIN_NOT_FOUND', '插件不存在')
    return plugin


def refresh_plugins(db: Session) -> list[PluginDefinition]:
    sync_plugin_definitions(db)
    return list_plugins(db)


def update_plugin(
    db: Session,
    plugin_key: str,
    *,
    enabled: bool | None = None,
    priority: int | None = None,
    config: dict[str, Any] | None = None,
) -> PluginDefinition:
    plugin = get_plugin(db, plugin_key)
    if plugin.config is None:
        raise not_found('PLUGIN_CONFIG_NOT_FOUND', '插件配置不存在')
    if enabled is not None:
        plugin.config.enabled = enabled
        if enabled and plugin.source_type == CUSTOM_SOURCE_TYPE:
            reset_custom_plugin_guard(plugin_key)
            if plugin.config.runtime_status == 'circuit_open':
                plugin.config.runtime_status = 'discovered'
                plugin.config.last_error = None
    if priority is not None:
        plugin.config.priority = priority
    if config is not None:
        try:
            existing = json.loads(plugin.config.config_json) if plugin.config.config_json else {}
        except Exception:
            existing = {}
        merged = merge_preserved_secrets(config, existing if isinstance(existing, dict) else {})
        for key, val in merged.items():
            kl = str(key).lower()
            sval = str(val or "").strip()
            if not sval:
                continue
            if kl in ("url", "endpoint", "base_url", "host", "webhook_url", "callback_url", "api_url", "server_url") and (sval.startswith("http://") or sval.startswith("https://")):
                try:
                    validate_outbound_url(sval)
                except ValueError as exc:
                    raise bad_request("PLUGIN_CONFIG_URL_INVALID", f"插件参数 {key} 不合法：{exc}") from exc
            if kl in ("strm_save_dir", "save_dir", "output_dir") and sval.startswith("/"):
                try:
                    validate_local_organize_path(sval, field_name=key)
                except ValueError as exc:
                    raise bad_request("PLUGIN_CONFIG_PATH_INVALID", str(exc)) from exc
        plugin.config.config_json = json.dumps(merged, ensure_ascii=False)
    db.flush()
    return plugin


def upload_custom_plugin(
    db: Session,
    *,
    filename: str,
    raw_bytes: bytes,
    overwrite: bool = False,
) -> PluginDefinition:
    loader = PluginLoader()
    builtin_modules, builtin_keys = loader.builtin_inventory()
    meta, _ = save_and_verify_custom_plugin(
        "cas",
        filename,
        raw_bytes,
        builtin_modules=builtin_modules,
        builtin_keys=builtin_keys,
        overwrite=overwrite,
    )
    sync_plugin_definitions(db)
    return get_plugin(db, meta.plugin_key)


def delete_custom_plugin(db: Session, plugin_key: str) -> str:
    plugin = get_plugin(db, plugin_key)
    if plugin.source_type != CUSTOM_SOURCE_TYPE:
        raise bad_request("PLUGIN_BUILTIN_READONLY", f"内置插件 {plugin_key} 为只读，不允许删除")
    module_name = str(plugin.module_name or "").strip()
    plugin_path = get_custom_plugins_dir("cas", create=False) / f"{module_name}.py"
    if plugin_path.exists():
        plugin_path.unlink()
    unload_custom_plugin_module("cas", module_name)
    if plugin.config is not None:
        db.delete(plugin.config)
        db.flush()
    db.delete(plugin)
    db.flush()
    return plugin_key
