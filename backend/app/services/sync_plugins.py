from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.core.errors import bad_request, not_found
from app.core.net_safety import (
    is_masked_secret_placeholder,
    is_same_origin,
    is_secret_key,
    merge_preserved_secrets,
    validate_local_organize_path,
    validate_outbound_url,
)
from app.extensions.runtime.sync_plugin_loader import SyncPluginLoader, sync_sync_plugin_definitions
from app.models.sync_plugin_definition import SyncPluginDefinition
from app.services.sync_plugin_legacy_migration import is_retired_builtin, legacy_sync_migration_deferred
from app.services.custom_plugins import (
    CUSTOM_SOURCE_TYPE,
    get_custom_plugins_dir,
    reset_custom_plugin_guard,
    save_and_verify_custom_plugin,
    unload_custom_plugin_module,
)


def list_sync_plugins(db: Session) -> list[SyncPluginDefinition]:
    return sync_sync_plugin_definitions(db)


def _require_loaded_sync_key() -> None:
    if legacy_sync_migration_deferred():
        raise bad_request("PLUGIN_LOAD_FAILED", "整库恢复已更换凭据密钥，请重启服务后再管理同步插件")


def get_sync_plugin(db: Session, plugin_key: str) -> SyncPluginDefinition:
    sync_sync_plugin_definitions(db)
    _require_loaded_sync_key()
    plugin = (
        db.execute(
            select(SyncPluginDefinition)
            .options(selectinload(SyncPluginDefinition.config))
            .where(SyncPluginDefinition.plugin_key == plugin_key)
        )
        .scalars()
        .first()
    )
    if plugin is None:
        raise not_found("SYNC_PLUGIN_NOT_FOUND", "同步插件不存在")
    return plugin


def refresh_sync_plugins(db: Session) -> list[SyncPluginDefinition]:
    return list_sync_plugins(db)


def update_sync_plugin(
    db: Session,
    plugin_key: str,
    *,
    enabled: bool | None = None,
    priority: int | None = None,
    config: dict[str, Any] | None = None,
) -> SyncPluginDefinition:
    plugin = get_sync_plugin(db, plugin_key)
    if is_retired_builtin(plugin):
        raise bad_request("PLUGIN_BUILTIN_READONLY", "旧同步插件已停用，请前往「媒体库与刮削补全 → 媒体库目标」核对服务器配置")
    if plugin.config is None:
        raise not_found("SYNC_PLUGIN_CONFIG_NOT_FOUND", "同步插件配置不存在")
    if enabled is not None:
        plugin.config.enabled = enabled
        if enabled and plugin.source_type == CUSTOM_SOURCE_TYPE:
            reset_custom_plugin_guard(plugin_key)
            if plugin.config.runtime_status == "circuit_open":
                plugin.config.runtime_status = "discovered"
                plugin.config.last_error = None
    if priority is not None:
        plugin.config.priority = priority
    if config is not None:
        try:
            existing = json.loads(plugin.config.config_json) if plugin.config.config_json else {}
        except Exception:
            existing = {}
        existing_dict = existing if isinstance(existing, dict) else {}
        _url_exact_keys = ("url", "endpoint", "host", "host_port", "webhook")
        _url_suffixes = ("_url", "_urls", "_webhook", "_webhooks", "_endpoint", "_endpoints")

        def _is_url_key(kl_name: str) -> bool:
            return kl_name in _url_exact_keys or kl_name.endswith(_url_suffixes)

        def _extract_urls(kl_name: str, raw_val: Any) -> list[str]:
            if raw_val is None:
                return []
            if isinstance(raw_val, (list, tuple)):
                raw_items = [str(x or "").strip() for x in raw_val]
            else:
                text = str(raw_val).strip()
                if not text:
                    return []
                if kl_name.endswith(("_urls", "_webhooks", "_endpoints")):
                    raw_items = [seg.strip() for seg in text.replace("\r", "\n").replace("\n", ",").split(",")]
                else:
                    raw_items = [text]
            urls_out: list[str] = []
            for item in raw_items:
                if not item:
                    continue
                if kl_name == "host_port" and not item.lower().startswith(("http://", "https://")):
                    urls_out.append(f"http://{item}")
                else:
                    urls_out.append(item)
            return urls_out

        def _detect_url_changes_recursive(new_obj: Any, old_obj: Any) -> tuple[bool, bool]:
            changed = False
            cleared = False
            if isinstance(new_obj, dict):
                old_d = old_obj if isinstance(old_obj, dict) else {}
                for k, v in new_obj.items():
                    kl = str(k).lower()
                    if isinstance(v, (dict, list)):
                        c2, cl2 = _detect_url_changes_recursive(v, old_d.get(k))
                        changed = changed or c2
                        cleared = cleared or cl2
                        continue
                    if not _is_url_key(kl):
                        continue
                    new_urls = _extract_urls(kl, v)
                    old_urls = _extract_urls(kl, old_d.get(k))
                    if new_urls:
                        if not old_urls or any(not any(is_same_origin(nu, ou) for ou in old_urls) for nu in new_urls):
                            changed = True
                    elif old_urls:
                        cleared = True
            elif isinstance(new_obj, list):
                old_l = old_obj if isinstance(old_obj, list) else []
                for idx, elem in enumerate(new_obj):
                    c2, cl2 = _detect_url_changes_recursive(elem, old_l[idx] if idx < len(old_l) else None)
                    changed = changed or c2
                    cleared = cleared or cl2
            return changed, cleared

        def _assert_fresh_secrets_recursive(old_obj: Any, new_obj: Any) -> None:
            if isinstance(old_obj, dict):
                new_d = new_obj if isinstance(new_obj, dict) else {}
                for sk, sv in old_obj.items():
                    if isinstance(sv, (dict, list)):
                        _assert_fresh_secrets_recursive(sv, new_d.get(sk))
                        continue
                    if not is_secret_key(str(sk)) or not str(sv or "").strip():
                        continue
                    in_val = new_d.get(sk)
                    in_str = "" if in_val is None else str(in_val).strip()
                    if sk not in new_d or not in_str or is_masked_secret_placeholder(in_str) or "****" in in_str:
                        raise bad_request(
                            "SYNC_PLUGIN_CONFIG_URL_INVALID",
                            "更换同步插件目标地址时必须重新填写认证凭据（安全策略禁止将已保存密钥发往其他主机）",
                        )
            elif isinstance(old_obj, list):
                new_l = new_obj if isinstance(new_obj, list) else []
                for idx, elem in enumerate(old_obj):
                    _assert_fresh_secrets_recursive(elem, new_l[idx] if idx < len(new_l) else None)

        def _clear_preserved_secrets_recursive(obj: Any) -> Any:
            if isinstance(obj, dict):
                return {
                    k: ("" if (is_secret_key(str(k)) and (not str(v or "").strip() or is_masked_secret_placeholder(v) or "****" in str(v))) else _clear_preserved_secrets_recursive(v))
                    for k, v in obj.items()
                }
            if isinstance(obj, list):
                return [_clear_preserved_secrets_recursive(x) for x in obj]
            return obj

        origin_changed, url_cleared = _detect_url_changes_recursive(config, existing_dict)
        if origin_changed:
            _assert_fresh_secrets_recursive(existing_dict, config)
        if url_cleared and not origin_changed:
            config = _clear_preserved_secrets_recursive(config)

        merged = merge_preserved_secrets(config, existing_dict)
        for key, val in merged.items():
            kl = str(key).lower()
            if _is_url_key(kl):
                for norm_u in _extract_urls(kl, val):
                    try:
                        validate_outbound_url(norm_u)
                    except ValueError as exc:
                        raise bad_request("SYNC_PLUGIN_CONFIG_URL_INVALID", f"同步插件参数 {key} 不合法：{exc}") from exc
                continue
            sval = str(val or "").strip()
            if not sval:
                continue
            if kl in ("strm_save_dir", "save_dir", "output_dir") and sval.startswith("/"):
                try:
                    validate_local_organize_path(sval, field_name=key)
                except ValueError as exc:
                    raise bad_request("SYNC_PLUGIN_CONFIG_PATH_INVALID", str(exc)) from exc
        plugin.config.config_json = json.dumps(merged, ensure_ascii=False)
    db.flush()
    return plugin


def upload_custom_sync_plugin(
    db: Session,
    *,
    filename: str,
    raw_bytes: bytes,
    overwrite: bool = False,
) -> SyncPluginDefinition:
    _require_loaded_sync_key()
    loader = SyncPluginLoader()
    builtin_modules, builtin_keys = loader.builtin_inventory()
    meta, _ = save_and_verify_custom_plugin(
        "sync",
        filename,
        raw_bytes,
        builtin_modules=builtin_modules,
        builtin_keys=builtin_keys,
        overwrite=overwrite,
    )
    sync_sync_plugin_definitions(db)
    return get_sync_plugin(db, meta.plugin_key)


def delete_custom_sync_plugin(db: Session, plugin_key: str) -> str:
    plugin = get_sync_plugin(db, plugin_key)
    if plugin.source_type != CUSTOM_SOURCE_TYPE:
        raise bad_request("PLUGIN_BUILTIN_READONLY", f"内置同步插件 {plugin_key} 为只读，不允许删除")
    module_name = str(plugin.module_name or "").strip()
    plugin_path = get_custom_plugins_dir("sync", create=False) / f"{module_name}.py"
    if plugin_path.exists():
        plugin_path.unlink()
    unload_custom_plugin_module("sync", module_name)
    if plugin.config is not None:
        db.delete(plugin.config)
        db.flush()
    db.delete(plugin)
    db.flush()
    return plugin_key

