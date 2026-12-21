"""F-043 备份与恢复一体化 + F-050 配置即代码导出/导入 + F-048 安全状态汇总。"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
from app.services.backup_restore_parts.scrub_sqlite import scrub_slot_runtime
import tempfile
import threading
from typing import Any
import zipfile

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.archive_safety import validate_member_path
from app.core.crypto import decrypt_secret, encrypt_secret, is_encrypted
from app.core.net_safety import (
    is_masked_secret_placeholder,
    is_same_origin,
    is_secret_key,
    mask_secrets,
    mask_url_credentials,
    merge_preserved_secrets,
    validate_local_organize_path,
    validate_outbound_url,
    validate_strm_root_path,
)
from app.core.settings import settings
from app.core.version import APP_BRAND, APP_VERSION
from app.models.category_rule import CategoryRule
from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.notification_setting import NotificationSetting
from app.models.refresh_token import RefreshToken
from app.models.system_config import SystemConfig
from app.services import operation_logs, quota_scheduler

logger = logging.getLogger(__name__)

_BACKUP_FILENAME_RE = re.compile(r"^cloudautostrm-backup-[0-9]{8}-[0-9]{6}(?:-[A-Za-z0-9_-]{1,32})?\.zip$")


def _require_strict_bool(value: Any, *, field_name: str, default: bool | None = None) -> bool:
    if value is None and default is not None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} 必须为布尔值（true/false），禁止传入字符串或数字")
    return value

_DECLARATIVE_CONFIG_SECTIONS: tuple[str, ...] = (
    "system_configs",
    "dl302_settings", "openlist_settings", "routing_policy_v2",
    "quota_scheduler",
    "monitor_sources",
    "monitor_organize_tasks",
    "category_rules",
    "media_targets",
    "notification_channels",
)

# v2.50.0 (M-19): 声明式导出/导入允许的 DL302/STRM 配置白名单（含新字段并自动脱敏 dl2_url_token）
_DECLARATIVE_DL302_KEYS: tuple[str, ...] = (
    "proxy_url",
    "proxy_path_offset",
    "intranet_cidrs",
    "auto_balance",
    "copy_download_mode",
    "strm_enabled",
    "strm_mode",
    "strm_layout",
    "strm_root_dir",
    "strm_prefix_url",
    "strm_include_cas_root_dir",
    "strm_embed_fid_anchor",
    "strm_mirror_sidecars",
    "strm_sidecar_categories",
    "strm_sidecar_max_files",
    "strm_sidecar_overwrite_existing",
    "strm_auto_refresh_media",
    "strm_source_priority",
    "cas_root_dir",
    "cas_workers",
    "dl2_strm_drives",
    "dl2_route_strategy",
    "dl2_prefer_cached_account",
    "quark_download_api",
    "quark_intranet_transport",
    "pan123_transport",
    "pan123_ephemeral_play_mode",
    "guangya_transport",
    "quark_play_mode",
    "quark_wan_streaming_enabled",
    "quark_lan_default_quality",
    "quark_wan_default_quality",
    "quark_streaming_fallback", "quark_m3u8_policy",
    "dl2_url_token", "dl2_default_master_policy", "dl2_sticky_scope", "dl2_jit_timeout_sec",
    "proxy_targets",
)

_DECLARATIVE_DL302_BOOL_KEYS: frozenset[str] = frozenset(
    {
        "auto_balance",
        "strm_enabled",
        "strm_include_cas_root_dir",
        "strm_embed_fid_anchor",
        "strm_mirror_sidecars",
        "strm_sidecar_overwrite_existing",
        "strm_auto_refresh_media",
        "dl2_prefer_cached_account",
        "quark_wan_streaming_enabled",
    }
)

# P0-6 / M-06: 声明式配置导入允许的 SystemConfig 白名单（阻断未知键或敏感会话/VAPID 私钥键注入）
_DECLARATIVE_ALLOWED_SYSTEM_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "save_rules",
        "drama_quality_policy",
        "runtime_memory_profile",
        "playback_first_play_config",
        "mediainfo_cache_service_config",
        "playback_risk_alert_config",
        "monitor_organize",
        "monitor_organize.redundant_account_dirs",
        "quota_scheduler_config",
        "backup_schedule",
        "cas_automation_config",
        "diagnostic_mode_config",
        "login_background",
        "magnet_subscriptions",
        "offline_ad_filter",
        "playback_accel_config",
        "plugin_market_sources",
        "static_library_probe_config",
        "subreq_settings",
        "telegram_capture_config",
        "telegram_user_monitor",
        "webdav_server_config",
        "wecom_agent_config",
        "ai_agent_settings",
        "ai_provider",
        "emby_webhook",
        "outbound_proxy",
        "drive_protocol_overrides",
        "openlist.fallback_mappings",
        "drama_source_reputation",
        "builtin_extensions_config",
        "pt_qb_plugin_config",
        "music_strm_plugin_config",
        "learned_title_aliases",
    }
)


_DECLARATIVE_URL_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "url",
        "base_url",
        "api_base",
        "api_url",
        "api_origin",
        "origin",
        "endpoint",
        "proxy",
        "proxy_url",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "server",
        "host_url",
        "rss_url",
        "webhook",
        "webhook_url",
        "image_url",
        "bg_url",
    }
)
_DECLARATIVE_URL_SUFFIXES: tuple[str, ...] = (
    "_url",
    "_origin",
    "_endpoint",
    "_base_url",
    "_api_base",
    "_proxy",
    "_webhook",
)
_DECLARATIVE_LOCAL_PATH_KEYS: frozenset[str] = frozenset(
    {
        "local_root",
        "local_dir",
        "watch_dir",
        "backup_dir",
        "dir_path",
        "target_root",
        "root_dir",
        "allowed_root",
        "allowed_roots",
    }
)
_SYSTEM_CONFIG_DEFAULT_ORIGINS: dict[tuple[str, str], str] = {
    ("wecom_agent_config", "api_origin"): "https://qyapi.weixin.qq.com",
    ("ai_provider", "base_url"): "https://api.openai.com/v1",
    ("ai_agent_settings", "base_url"): "https://api.openai.com/v1",
}


def _is_declarative_url_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    return low in _DECLARATIVE_URL_EXACT_KEYS or low.endswith(_DECLARATIVE_URL_SUFFIXES)


def _validate_declarative_url_value(val: str, *, field_label: str) -> None:
    text = str(val or "").strip()
    if not text:
        return
    low = text.lower()
    if low.startswith(("http://", "https://")):
        validate_outbound_url(text)
    elif low.startswith(("socks5://", "socks5h://", "socks4://")):
        # 代理协议转换为 http://host:port 复用出网 SSRF 校验（拦截元数据/回环/高危端口）
        from urllib.parse import urlparse

        parsed = urlparse(text)
        host = (parsed.hostname or "").strip()
        if not host:
            raise ValueError(f"{field_label} 代理地址缺少主机名")
        port_part = f":{parsed.port}" if parsed.port else ""
        validate_outbound_url(f"http://{host}{port_part}")


def _assert_no_inherited_secrets_recursive(
    old_node: Any,
    in_node: Any,
    *,
    has_in_node: bool,
    context_label: str,
) -> None:
    """P0-R6: 递归确保旧对象中的所有敏感键在跨源变更时均重新提供了非空非脱敏值。"""
    if isinstance(old_node, dict):
        for sk, sv in old_node.items():
            if isinstance(sv, (dict, list)):
                child_has = has_in_node and isinstance(in_node, dict) and (sk in in_node)
                _assert_no_inherited_secrets_recursive(
                    sv,
                    in_node.get(sk) if child_has else None,
                    has_in_node=child_has,
                    context_label=context_label,
                )
                continue
            if not (is_secret_key(str(sk)) and str(sv or "").strip()):
                continue
            iv = in_node.get(sk) if (has_in_node and isinstance(in_node, dict)) else None
            iv_text = "" if iv is None else str(iv).strip()
            if (
                not has_in_node
                or not isinstance(in_node, dict)
                or sk not in in_node
                or not iv_text
                or is_masked_secret_placeholder(iv_text)
                or "****" in iv_text
            ):
                raise ValueError(
                    f"安全限制：更换 {context_label} 地址时必须重新填写认证密钥 {sk}（禁止将已保存密钥发往其他主机）"
                )
    elif isinstance(old_node, list):
        for idx, item in enumerate(old_node):
            if isinstance(item, (dict, list)):
                child_has = has_in_node and isinstance(in_node, list) and idx < len(in_node)
                _assert_no_inherited_secrets_recursive(
                    item,
                    in_node[idx] if child_has else None,
                    has_in_node=child_has,
                    context_label=context_label,
                )


def _url_origin_tuple(url: str) -> tuple[str, str, int | None] | None:
    text = str(url or "").strip()
    if not text:
        return None
    from urllib.parse import urlparse

    p = urlparse(text)
    scheme = (p.scheme or "").lower()
    if scheme not in {"http", "https", "socks5", "socks5h", "socks4", "socks4a"}:
        return None
    host = (p.hostname or "").lower()
    if not host:
        return None
    port = p.port
    if port is None:
        if scheme == "http":
            port = 80
        elif scheme == "https":
            port = 443
    return (scheme, host, port)


def _validate_declarative_system_config_node(
    config_key: str, incoming_node: Any, old_node: Any, *, db: Session | None = None, _is_root: bool = True
) -> bool:
    """P0-R6 / Phase 4-3 (D-03): 递归校验 system_configs 内嵌 URL（含 socks5、子层级上浮、两步清空绕过）与本地路径。"""
    if isinstance(incoming_node, list):
        old_list = old_node if isinstance(old_node, list) else []
        any_changed = False
        for idx, item in enumerate(incoming_node):
            if _validate_declarative_system_config_node(config_key, item, old_list[idx] if idx < len(old_list) else None, _is_root=False):
                any_changed = True
        return any_changed
    if not isinstance(incoming_node, dict):
        return False
    if _is_root and config_key == "emby_webhook":
        from app.services.emby_webhook_deep_delete import resolve_emby_webhook_strm_root, validate_emby_webhook_config_dict
        validate_emby_webhook_config_dict(incoming_node, strm_root=resolve_emby_webhook_strm_root(db))
    old_dict = old_node if isinstance(old_node, dict) else {}
    origin_changed = False

    for k, v in incoming_node.items():
        kl = str(k or "").strip().lower()
        if isinstance(v, dict):
            if _validate_declarative_system_config_node(config_key, v, old_dict.get(k), _is_root=False):
                origin_changed = True
            continue
        if isinstance(v, list):
            if kl in _DECLARATIVE_LOCAL_PATH_KEYS and config_key != "save_rules":
                # P0 备注 1: webdav_server_config.allowed_roots 是相对 STRM 根的虚拟子目录（如 ["/电影"]），
                # 仅校验禁止路径穿越段 ".."，豁免宿主机本地白名单校验
                if config_key == "webdav_server_config" and kl == "allowed_roots":
                    for elem in v:
                        if isinstance(elem, str):
                            seg_list = [s for s in elem.replace("\\", "/").split("/") if s]
                            if ".." in seg_list:
                                raise ValueError(f"webdav_server_config.allowed_roots 包含非法路径穿越段：{elem}")
                else:
                    for elem in v:
                        if isinstance(elem, str) and elem.strip():
                            validate_local_organize_path(elem.strip(), field_name=f"{config_key}.{k}")
            else:
                if _validate_declarative_system_config_node(config_key, v, old_dict.get(k), _is_root=False):
                    origin_changed = True
            continue
        if not isinstance(v, str):
            continue
        text = v.strip()
        if not text:
            # Phase 4-3 (D-03): 清空已有 URL 字段时视为变更，触发旧密钥清零/禁止继承检查
            if _is_declarative_url_key(kl) and str(old_dict.get(k) or "").strip():
                origin_changed = True
            continue

        if kl == "strm_root_dir":
            validate_strm_root_path(text)
            continue
        if kl in _DECLARATIVE_LOCAL_PATH_KEYS and config_key != "save_rules":
            validate_local_organize_path(text, field_name=f"{config_key}.{k}")
            continue

        is_url_field = _is_declarative_url_key(kl) or text.lower().startswith(("http://", "https://", "socks5://", "socks5h://", "socks4://", "socks4a://"))
        if is_url_field:
            _validate_declarative_url_value(text, field_label=f"{config_key}.{k}")
            new_origin = _url_origin_tuple(text)
            if new_origin is not None:
                prev_url_raw = str(old_dict.get(k) or "").strip()
                if not prev_url_raw:
                    prev_url_raw = _SYSTEM_CONFIG_DEFAULT_ORIGINS.get((config_key, kl), "")
                prev_origin = _url_origin_tuple(prev_url_raw) if prev_url_raw else None
                if prev_origin is None or new_origin != prev_origin:
                    origin_changed = True

    if origin_changed and old_dict:
        _assert_no_inherited_secrets_recursive(
            old_dict,
            incoming_node,
            has_in_node=True,
            context_label=f"system_configs.{config_key}",
        )
    return origin_changed


def backup_dir() -> Path:
    root = Path(settings.resolved_app_data_dir) / "backups"
    root.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
    try:
        os.chmod(root, 0o700)
    except OSError as exc:
        logger.debug("设置 backups 目录 700 权限略过: %s", exc)
    return root


def validate_backup_filename(filename: str) -> Path:
    name = str(filename or "").strip()
    if not _BACKUP_FILENAME_RE.match(name) or "/" in name or "\\" in name or ".." in name:
        raise ValueError("非法的备份文件名")
    target = (backup_dir() / name).resolve()
    if target.parent != backup_dir().resolve():
        raise ValueError("非法路径")
    return target


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_sqlite_path() -> Path | None:
    url = str(settings.database_url or "")
    if not url.startswith("sqlite"):
        return None
    if ":memory:" in url:
        return None
    raw = url.split("///", 1)[-1] if "///" in url else ""
    if not raw:
        return None
    p = Path(raw)
    if not p.is_absolute():
        p = (Path(settings.resolved_app_data_dir).parent / p).resolve()
    return p if p.exists() and p.is_file() else None


def _target_dl302_db_path() -> Path:
    override = str(getattr(settings, "dl302_db_path", "") or "").strip()
    if override:
        return Path(override)
    return Path(settings.resolved_app_data_dir) / "dl302.db"


def _resolve_dl302_db_path() -> Path | None:
    p = _target_dl302_db_path()
    return p if p.exists() and p.is_file() and not p.is_symlink() else None


def _target_cas_store_dir() -> Path:
    return Path(settings.resolved_app_data_dir) / "cas_store"


def _validate_zip_member_path(raw_name: str, *, require_cas_store: bool = False) -> str:
    name = validate_member_path(str(raw_name or ""))
    segs = name.split("/")
    if require_cas_store:
        if len(segs) < 2 or segs[0] != "cas_store" or not segs[-1].lower().endswith(".cas"):
            raise ValueError(f"安全限制：cas_store 仅允许合法 .cas 文件条目 {raw_name!r}")
    return "/".join(segs)


# ---------------------------------------------------------------- F-050 配置即代码


_SENSITIVE_FIELD_TOKENS: tuple[str, ...] = (
    "secret",
    "token",
    "password",
    "passwd",
    "cookie",
    "api_key",
    "apikey",
    "private_key",
    "session_string",
    "api_hash",
    "aes_key",
    "encoding_aes_key",
    "corp_secret",
    "bot_token",
    "rss_url",
    "webhook_url",
    "authorization",
    "p256dh",
    "auth",
    "passphrase",
    "access_key",
)

_SENSITIVE_SYS_CONFIG_KEYS: set[str] = {
    "webpush_vapid",
}

_URL_CRED_RE = re.compile(r"(https?|socks5h?|socks4a?)://([^/\s:@]+):([^/\s@]+)@", re.I)


def _is_sensitive_field_name(key: str) -> bool:
    kl = str(key or "").strip().lower()
    if not kl:
        return False
    if kl in ("auth_ms", "is_auth", "auth_mode", "auth_type", "auto_auth", "has_token", "has_secret", "has_api_key", "has_corp_secret", "has_encoding_aes_key"):
        return False
    return any(tok in kl for tok in _SENSITIVE_FIELD_TOKENS)


def _redact_nested_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if _is_sensitive_field_name(str(k)):
                out[k] = "***" if v not in (None, "") else v
            else:
                out[k] = _redact_nested_secrets(v)
        return out
    if isinstance(obj, list):
        return [_redact_nested_secrets(item) for item in obj]
    if isinstance(obj, str):
        s = _URL_CRED_RE.sub(r"\1://***:***@", obj)
        return mask_secrets(s)
    return obj


def _redact_system_config_value(config_key: str, raw_val: str | None) -> str | None:
    if raw_val is None:
        return None
    kl = str(config_key or "").strip().lower()
    if kl in _SENSITIVE_SYS_CONFIG_KEYS or any(w in kl for w in ("secret", "token", "key", "password")):
        return "***"
    text = str(raw_val)
    if not text.strip():
        return text
    try:
        parsed = json.loads(text)
    except Exception:
        return mask_secrets(_URL_CRED_RE.sub(r"\1://***:***@", text))
    return json.dumps(_redact_nested_secrets(parsed), ensure_ascii=False)


def export_declarative_config(db: Session, *, include_secrets: bool = False) -> dict[str, Any]:
    """导出可复现的声明式系统配置（支持 JSON/YAML 序列化与 dry-run 差异导入）。"""
    sources = list(db.scalars(select(MonitorSource).order_by(MonitorSource.id.asc())).all())
    src_name_by_id = {int(s.id): s.name for s in sources}
    tasks = list(db.scalars(select(MonitorOrganizeTask).order_by(MonitorOrganizeTask.id.asc())).all())
    rules = list(
        db.scalars(select(CategoryRule).order_by(CategoryRule.media_type.asc(), CategoryRule.sort_order.asc(), CategoryRule.id.asc())).all()
    )
    targets = list(db.scalars(select(ExternalMediaTarget).order_by(ExternalMediaTarget.id.asc())).all())
    notifs = list(db.scalars(select(NotificationSetting).order_by(NotificationSetting.id.asc())).all())
    sys_cfgs = {
        r.config_key: (r.config_json if include_secrets else _redact_system_config_value(r.config_key, r.config_json))
        for r in db.scalars(select(SystemConfig).order_by(SystemConfig.config_key.asc())).all()
        if r.config_key in _DECLARATIVE_ALLOWED_SYSTEM_CONFIG_KEYS and (include_secrets or not r.config_key.startswith("license_"))
    }

    from app.core.net_safety import mask_url_credentials
    from app.services import system_settings as sys_settings
    from app.services.dl302_settings import get_dl302_setting_readonly, load_dl302_config
    from app.services.openlist_settings import export_openlist_declarative_section

    from app.services.backup_restore_parts.system_config_validators import export_routing_settings
    dl302_raw = load_dl302_config(get_dl302_setting_readonly(db))
    dl302_export: dict[str, Any] = {}
    for dk in _DECLARATIVE_DL302_KEYS:
        if dk not in dl302_raw:
            continue
        val = dl302_raw.get(dk)
        if dk == "dl2_url_token" and not include_secrets:
            dl302_export[dk] = "***" if val else ""
        elif dk == "proxy_url" and not include_secrets and isinstance(val, str) and val.strip():
            dl302_export[dk] = mask_url_credentials(val)
        elif dk == "proxy_targets" and not include_secrets and isinstance(val, list):
            redacted_targets: list[Any] = []
            for item_t in val:
                if isinstance(item_t, dict):
                    copied = dict(item_t)
                    raw_tu = str(copied.get("target_url") or "").strip()
                    if raw_tu:
                        copied["target_url"] = mask_url_credentials(raw_tu)
                    redacted_targets.append(copied)
                else:
                    redacted_targets.append(item_t)
            dl302_export[dk] = redacted_targets
        else:
            dl302_export[dk] = val

    routing = export_routing_settings(db, dl302_export)
    return {
        "schema_version": 1,
        "app": APP_BRAND,
        "version": APP_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "include_secrets": bool(include_secrets),
        "system_configs": sys_cfgs, "openlist_settings": export_openlist_declarative_section(db, include_secrets=include_secrets),
        "dl302_settings": dl302_export,
        **routing,
        "quota_scheduler": quota_scheduler.load_quota_config(db),
        "monitor_sources": [
            {
                "name": s.name,
                "source_type": s.source_type,
                "account_name": s.account_name,
                "dir_path": s.dir_path,
                "monitor_mode": getattr(s, "monitor_mode", "auto") or "auto",
                "enabled": bool(s.enabled),
            }
            for s in sources
        ],
        "monitor_organize_tasks": [
            (
                lambda _t, _ov: {
                    "name": _t.name,
                    "source_name": src_name_by_id.get(int(_t.source_id), ""),
                    "target_root": _t.target_root,
                    "mode": _t.mode,
                    "action_type": _t.action_type,
                    "media_type": _t.media_type,
                    "dir_layout": _t.dir_layout,
                    "conflict_policy": _t.conflict_policy,
                    "use_tmdb": bool(_t.use_tmdb),
                    "ai_enabled": bool(_t.ai_enabled),
                    "period_tag": bool(_t.period_tag),
                    "clean_empty_dirs": bool(_t.clean_empty_dirs),
                    "dedupe_policy": _t.dedupe_policy,
                    "move_sidecars": bool(_t.move_sidecars),
                    "post_actions_json": _t.post_actions_json,
                    "redundant_config": _t.redundant_config,
                    "variety_extra_policy": _ov["variety_extra_policy"],
                    "exclude_keywords": _ov["exclude_keywords"],
                    "tmdb_season_skip_unmatched": bool(_ov["tmdb_season_skip_unmatched"]),
                    "enabled": bool(_t.enabled),
                }
            )(t, sys_settings.get_task_filter_overrides(db, int(t.id)))
            for t in tasks
        ],
        "category_rules": [
            {
                "media_type": r.media_type,
                "name": r.name,
                "target": r.target,
                "sort_order": int(r.sort_order or 0),
                "match_json": r.match_json,
            }
            for r in rules
        ],
        "media_targets": [
            {
                "name": mt.name,
                "kind": mt.kind,
                "url": mt.url if include_secrets else mask_url_credentials(str(mt.url or "")),
                "library_id_or_path": mt.library_id_or_path,
                "path_prefix": mt.path_prefix,
                "extra_config_json": (
                    mt.extra_config_json
                    if include_secrets
                    else _redact_system_config_value("media_target_extra", mt.extra_config_json)
                ),
                "enabled": bool(mt.enabled),
                "token": mt.token if include_secrets else ("***" if mt.token else None),
            }
            for mt in targets
        ],
        "notification_channels": (
            [
                {"channel": str(ch_k), "enabled": bool(ch_v)}
                for ch_k, ch_v in sorted(
                    (
                        (
                            json.loads(notifs[0].config_json).get("__channel_enabled")
                            if notifs and notifs[0].config_json
                            else {}
                        )
                        or {}
                    ).items()
                )
                if str(ch_k).strip() and not str(ch_k).strip().isdigit()
            ]
            if notifs
            else []
        ),
    }


def _validate_declarative_redundant_config(
    raw_rc: Any,
    *,
    source_root: str,
    target_root: str,
    local: bool,
) -> str | None:
    """M-24: 声明式导入监控整理任务时，强制校验 redundant_config.root 与 _wash_rules，防路径穿越/重叠。"""
    if raw_rc is None or raw_rc == "":
        return None
    if isinstance(raw_rc, str):
        text = raw_rc.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except Exception as exc:
            raise ValueError("redundant_config 不是合法 JSON 对象") from exc
    elif isinstance(raw_rc, dict):
        parsed = dict(raw_rc)
    else:
        raise ValueError("redundant_config 必须为 JSON 字符串或对象")
    if not isinstance(parsed, dict):
        raise ValueError("redundant_config 必须为 JSON 对象")
    if not parsed:
        return None

    from app.services.monitor_organize.applier import validate_redundant_root
    from app.services.monitor_organize.wash_rules import normalize_wash_rules

    cleaned: dict[str, Any] = {}
    for k, v in parsed.items():
        if k == "_wash_rules":
            if v is not None:
                if not isinstance(v, dict):
                    raise ValueError("redundant_config._wash_rules 必须为 JSON 对象")
                cleaned["_wash_rules"] = normalize_wash_rules(v)
        elif k == "root":
            root_val = str(v or "").strip()
            if root_val:
                validated = validate_redundant_root(
                    root_val,
                    source_root=source_root,
                    target_root=target_root,
                    local=local,
                )
                if local:
                    validate_local_organize_path(validated, field_name="redundant_config.root")
                cleaned["root"] = validated
        else:
            cleaned[k] = v
    return json.dumps(cleaned, ensure_ascii=False) if cleaned else None


def _normalize_special_system_config(key: str, incoming_obj: dict[str, Any]) -> dict[str, Any]:
    from app.core.playback_contract import normalize_accel_config, normalize_playback_first_play_config
    from app.services.drama_quality_policy import normalize_drama_quality_policy
    from app.services.drama_source_reputation import sanitize_reputation_payload
    from app.services.lsdir_engine.profiles import normalize_drive_protocol_overrides

    if key == "drama_source_reputation":
        return sanitize_reputation_payload(incoming_obj)
    normalizers = {
        "drama_quality_policy": normalize_drama_quality_policy,
        "playback_first_play_config": normalize_playback_first_play_config,
        "playback_accel_config": normalize_accel_config,
        "drive_protocol_overrides": normalize_drive_protocol_overrides,
    }
    fn = normalizers.get(key)
    return fn(incoming_obj, strict=True) if fn is not None else incoming_obj


def import_declarative_config(
    db: Session,
    config: dict[str, Any],
    *,
    dry_run: bool = True,
    ignore_non_whitelisted_system_configs: bool = False,
) -> dict[str, Any]:
    """F-050: 按名称幂等导入声明式配置；默认 dry_run=True 输出变更预览差异。"""
    if not isinstance(config, dict):
        raise ValueError("配置必须是 JSON 对象")

    diff: dict[str, dict[str, int]] = {
        section: {"create": 0, "update": 0, "unchanged": 0}
        for section in _DECLARATIVE_CONFIG_SECTIONS
    }
    skipped_system_config_keys: list[str] = []
    accel_config_changed = False
    builtin_ext_changed = False

    # 0. SystemConfig 键值对（白名单校验 + 递归保留已加密/明文旧密钥，拆至薄模块过棘轮）
    dl = config.get("dl302_settings")
    video_root = None
    if isinstance(dl, dict) and "strm_root_dir" in dl:
        from app.services.music_strm.config_store import CONFIG, check_video_change

        video_root = dl["strm_root_dir"] or "/strm"
        if not isinstance(video_root, str):
            raise ValueError("影视目录须为完整路径。")
        if not isinstance(config.get("system_configs"), dict) or CONFIG not in config["system_configs"]:
            check_video_change(db, video_root)
    if isinstance(config.get("system_configs"), dict):
        from app.services.backup_restore_parts.system_config_validators import import_declarative_system_configs

        accel_config_changed, builtin_ext_changed = import_declarative_system_configs(
            db,
            config["system_configs"],
            allowed_keys=_DECLARATIVE_ALLOWED_SYSTEM_CONFIG_KEYS,
            video_root=video_root,
            dry_run=dry_run,
            ignore_non_whitelisted=ignore_non_whitelisted_system_configs,
            diff_entry=diff["system_configs"],
            skipped_keys=skipped_system_config_keys,
            normalize_special_fn=_normalize_special_system_config,
            validate_node_fn=_validate_declarative_system_config_node,
            validate_url_fn=_validate_declarative_url_value,
        )

    # 0.5 v2.50.0 (M-19) / v2.60.3 / v3.2.0: OpenList + DL302 / STRM / proxy_targets 全局配置
    if isinstance(config.get("openlist_settings"), dict):
        from app.services.openlist_settings import import_openlist_declarative_section
        import_openlist_declarative_section(db, config["openlist_settings"], dry_run=dry_run, diff_entry=diff["openlist_settings"])
    dl302_changed, dl302_proxy_changed = False, False
    if isinstance(config.get("dl302_settings"), dict):
        from app.services.backup_restore_parts.system_config_validators import import_declarative_dl302_settings

        # Match the workbench's lock order before updating the DL302 settings row.
        if not dry_run and "routing_policy_v2" in config:
            from app.services.routing_v2.policy_store import lock_fleet_quota
            lock_fleet_quota(db)
        dl302_changed, dl302_proxy_changed = import_declarative_dl302_settings(
            db, config["dl302_settings"], allowed_keys=_DECLARATIVE_DL302_KEYS,
            bool_keys=_DECLARATIVE_DL302_BOOL_KEYS, dry_run=dry_run, diff_entry=diff["dl302_settings"],
            validate_url_fn=_validate_declarative_url_value, validate_strm_root_fn=validate_strm_root_path,
        )
    from app.services.backup_restore_parts.system_config_validators import import_routing_settings
    warnings = import_routing_settings(db, config, diff, dry_run=dry_run)

    # 1. 配额中心配置
    if isinstance(config.get("quota_scheduler"), dict):
        cur_q = quota_scheduler.load_quota_config(db)
        nxt_q = quota_scheduler._normalize_config(config["quota_scheduler"])
        if cur_q != nxt_q:
            diff["quota_scheduler"]["update"] = 1
            if not dry_run:
                quota_scheduler.save_quota_config(db, nxt_q)
        else:
            diff["quota_scheduler"]["unchanged"] = 1

    # 2. 监控源（按 name 幂等合并；local 类型强校验本地目录白名单；monitor_mode 严格枚举校验）
    from app.services.monitor_organize.strategies import VALID_MONITOR_MODES

    existing_sources = {s.name: s for s in db.scalars(select(MonitorSource)).all()}
    for item in config.get("monitor_sources") or []:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            continue
        name = str(item["name"]).strip()
        raw_mode = str(item.get("monitor_mode") or "").strip().lower()
        if raw_mode and raw_mode not in VALID_MONITOR_MODES:
            raise ValueError(f"监控源 {name} 的 monitor_mode 不合法：{raw_mode}")
        if name in existing_sources:
            row = existing_sources[name]
            eff_type = str(item.get("source_type") or row.source_type or "account").strip().lower()
            next_dir = str(item.get("dir_path") or row.dir_path or "/")
            if eff_type == "local":
                validate_local_organize_path(next_dir, field_name="dir_path")
            next_mode = raw_mode or str(getattr(row, "monitor_mode", "auto") or "auto").strip().lower() or "auto"
            next_account_name = str(item["account_name"]) if "account_name" in item and item["account_name"] is not None else row.account_name
            src_enabled = _require_strict_bool(item.get("enabled", True), field_name=f"monitor_sources.{name}.enabled", default=True)
            changed = (
                row.dir_path != next_dir
                or row.account_name != next_account_name
                or str(getattr(row, "monitor_mode", "auto") or "auto") != next_mode
                or bool(row.enabled) != src_enabled
            )
            if changed:
                diff["monitor_sources"]["update"] += 1
                if not dry_run:
                    row.dir_path = next_dir
                    row.account_name = next_account_name
                    row.monitor_mode = next_mode
                    row.enabled = src_enabled
            else:
                diff["monitor_sources"]["unchanged"] += 1
        else:
            src_enabled = _require_strict_bool(item.get("enabled", True), field_name=f"monitor_sources.{name}.enabled", default=True)
            src_type = str(item.get("source_type") or "account").strip().lower()
            dir_path = str(item.get("dir_path") or "/")
            if src_type == "local":
                validate_local_organize_path(dir_path, field_name="dir_path")
            diff["monitor_sources"]["create"] += 1
            if not dry_run:
                db.add(
                    MonitorSource(
                        name=name,
                        source_type=src_type,
                        account_name=str(item.get("account_name") or ""),
                        dir_path=dir_path,
                        monitor_mode=raw_mode or "auto",
                        enabled=src_enabled,
                    )
                )

    # 3. R2-97: 监控整理任务（按 name 幂等合并，依赖 monitor_sources；local 源强校验 target_root）
    if not dry_run:
        db.flush()
    incoming_src_types: dict[str, str] = {
        str(s.get("name") or "").strip(): str(s.get("source_type") or "account").strip().lower()
        for s in (config.get("monitor_sources") or [])
        if isinstance(s, dict) and str(s.get("name") or "").strip()
    }
    incoming_src_paths: dict[str, str] = {
        str(s.get("name") or "").strip(): str(s.get("dir_path") or "").strip()
        for s in (config.get("monitor_sources") or [])
        if isinstance(s, dict) and str(s.get("name") or "").strip()
    }
    src_rows = list(db.scalars(select(MonitorSource)).all())
    src_by_name = {s.name: s for s in src_rows}
    src_by_id = {int(s.id): s for s in src_rows}
    from app.services import system_settings as _sys_settings_mod
    from app.services.monitor_organize import episode_seq as _ep_seq_mod

    def _parse_task_filter_overrides_from_backup(item_dict: dict[str, Any]) -> dict[str, Any]:
        out_ov: dict[str, Any] = {
            "policy_set": False,
            "policy": None,
            "exclude_set": False,
            "exclude_keywords": [],
            "skip_set": False,
            "tmdb_season_skip_unmatched": False,
        }
        if "variety_extra_policy" in item_dict:
            out_ov["policy_set"] = True
            raw_pol = item_dict.get("variety_extra_policy")
            if raw_pol is None or str(raw_pol).strip() == "":
                out_ov["policy"] = None
            else:
                pol_s = str(raw_pol).strip().lower()
                if pol_s not in _ep_seq_mod.VARIETY_EXTRA_POLICIES:
                    raise ValueError(f"monitor_organize_tasks.variety_extra_policy 非法：{raw_pol}")
                out_ov["policy"] = pol_s
        if "exclude_keywords" in item_dict:
            out_ov["exclude_set"] = True
            raw_ex = item_dict.get("exclude_keywords")
            if raw_ex is not None and not isinstance(raw_ex, (list, str)):
                raise ValueError("monitor_organize_tasks.exclude_keywords 必须为字符串或字符串数组")
            out_ov["exclude_keywords"] = _ep_seq_mod.normalize_exclude_keywords(raw_ex)
        if "tmdb_season_skip_unmatched" in item_dict:
            out_ov["skip_set"] = True
            raw_skip = item_dict.get("tmdb_season_skip_unmatched")
            if raw_skip is None:
                out_ov["tmdb_season_skip_unmatched"] = False
            elif not isinstance(raw_skip, bool):
                raise ValueError("monitor_organize_tasks.tmdb_season_skip_unmatched 必须为布尔值")
            else:
                out_ov["tmdb_season_skip_unmatched"] = raw_skip
        return out_ov

    existing_org_tasks = {t.name: t for t in db.scalars(select(MonitorOrganizeTask)).all()}
    for item in config.get("monitor_organize_tasks") or []:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            continue
        name = str(item["name"]).strip()
        src_name = str(item.get("source_name") or "").strip()
        src_obj = src_by_name.get(src_name)
        parsed_ov = _parse_task_filter_overrides_from_backup(item)
        if name in existing_org_tasks:
            row = existing_org_tasks[name]
            target_root = str(item.get("target_root") or row.target_root or "")
            eff_src_type = (
                str(src_obj.source_type or "").strip().lower()
                if src_obj is not None
                else incoming_src_types.get(
                    src_name,
                    str(getattr(src_by_id.get(int(row.source_id)), "source_type", "") or "").strip().lower(),
                )
            )
            eff_src_path = (
                str(src_obj.dir_path or "")
                if src_obj is not None
                else incoming_src_paths.get(
                    src_name,
                    str(getattr(src_by_id.get(int(row.source_id)), "dir_path", "") or ""),
                )
            )
            if eff_src_type == "local":
                validate_local_organize_path(target_root, field_name="target_root")
            validated_rc = (
                _validate_declarative_redundant_config(
                    item.get("redundant_config"),
                    source_root=eff_src_path,
                    target_root=target_root,
                    local=(eff_src_type == "local"),
                )
                if "redundant_config" in item
                else row.redundant_config
            )
            post_json = item.get("post_actions_json")
            cur_ov = _sys_settings_mod.get_task_filter_overrides(db, int(row.id))
            ov_changed = (
                (parsed_ov["policy_set"] and cur_ov["variety_extra_policy"] != parsed_ov["policy"])
                or (parsed_ov["exclude_set"] and cur_ov["exclude_keywords"] != parsed_ov["exclude_keywords"])
                or (
                    parsed_ov["skip_set"]
                    and bool(cur_ov["tmdb_season_skip_unmatched"]) != bool(parsed_ov["tmdb_season_skip_unmatched"])
                )
            )
            t_use_tmdb = _require_strict_bool(item.get("use_tmdb", True), field_name=f"monitor_organize_tasks.{name}.use_tmdb", default=True)
            t_ai_enabled = _require_strict_bool(item.get("ai_enabled", True), field_name=f"monitor_organize_tasks.{name}.ai_enabled", default=True)
            t_period_tag = _require_strict_bool(item.get("period_tag", True), field_name=f"monitor_organize_tasks.{name}.period_tag", default=True)
            t_clean_empty = _require_strict_bool(item.get("clean_empty_dirs", False), field_name=f"monitor_organize_tasks.{name}.clean_empty_dirs", default=False)
            t_move_sidecars = _require_strict_bool(item.get("move_sidecars", False), field_name=f"monitor_organize_tasks.{name}.move_sidecars", default=False)
            t_enabled = _require_strict_bool(item.get("enabled", True), field_name=f"monitor_organize_tasks.{name}.enabled", default=True)
            changed = (
                row.target_root != target_root
                or row.mode != str(item.get("mode") or row.mode)
                or row.conflict_policy != str(item.get("conflict_policy") or row.conflict_policy or "skip")
                or row.dedupe_policy != str(item.get("dedupe_policy") or row.dedupe_policy or "off")
                or bool(row.enabled) != t_enabled
                or row.post_actions_json != post_json
                or ("redundant_config" in item and row.redundant_config != validated_rc)
                or ov_changed
            )
            if changed:
                diff["monitor_organize_tasks"]["update"] += 1
                if not dry_run:
                    row.target_root = target_root
                    row.mode = str(item.get("mode") or row.mode)
                    row.action_type = str(item.get("action_type") or row.action_type or "move")
                    row.media_type = str(item.get("media_type") or row.media_type or "auto")
                    row.dir_layout = str(item.get("dir_layout") or row.dir_layout or "auto")
                    row.conflict_policy = str(item.get("conflict_policy") or row.conflict_policy or "skip")
                    row.use_tmdb = t_use_tmdb
                    row.ai_enabled = t_ai_enabled
                    row.period_tag = t_period_tag
                    row.clean_empty_dirs = t_clean_empty
                    row.dedupe_policy = str(item.get("dedupe_policy") or row.dedupe_policy or "off")
                    row.move_sidecars = t_move_sidecars
                    row.post_actions_json = post_json
                    if "redundant_config" in item:
                        row.redundant_config = validated_rc
                    row.enabled = t_enabled
                    if src_obj is not None:
                        row.source_id = int(src_obj.id)
                    if ov_changed:
                        _sys_settings_mod.set_task_variety_extra_override(
                            db,
                            int(row.id),
                            policy=parsed_ov["policy"],
                            policy_set=parsed_ov["policy_set"],
                            exclude_keywords=parsed_ov["exclude_keywords"],
                            exclude_keywords_set=parsed_ov["exclude_set"],
                            tmdb_season_skip_unmatched=parsed_ov["tmdb_season_skip_unmatched"],
                            tmdb_season_skip_unmatched_set=parsed_ov["skip_set"],
                        )
            else:
                diff["monitor_organize_tasks"]["unchanged"] += 1
        else:
            new_target_root = str(item.get("target_root") or "/媒体库")
            eff_src_type = (
                str(src_obj.source_type or "").strip().lower()
                if src_obj is not None
                else incoming_src_types.get(src_name, "")
            )
            eff_src_path = (
                str(src_obj.dir_path or "")
                if src_obj is not None
                else incoming_src_paths.get(src_name, "")
            )
            if eff_src_type == "local":
                validate_local_organize_path(new_target_root, field_name="target_root")
            validated_new_rc = _validate_declarative_redundant_config(
                item.get("redundant_config"),
                source_root=eff_src_path,
                target_root=new_target_root,
                local=(eff_src_type == "local"),
            )
            t_use_tmdb = _require_strict_bool(item.get("use_tmdb", True), field_name=f"monitor_organize_tasks.{name}.use_tmdb", default=True)
            t_ai_enabled = _require_strict_bool(item.get("ai_enabled", True), field_name=f"monitor_organize_tasks.{name}.ai_enabled", default=True)
            t_period_tag = _require_strict_bool(item.get("period_tag", True), field_name=f"monitor_organize_tasks.{name}.period_tag", default=True)
            t_clean_empty = _require_strict_bool(item.get("clean_empty_dirs", False), field_name=f"monitor_organize_tasks.{name}.clean_empty_dirs", default=False)
            t_move_sidecars = _require_strict_bool(item.get("move_sidecars", False), field_name=f"monitor_organize_tasks.{name}.move_sidecars", default=False)
            t_enabled = _require_strict_bool(item.get("enabled", True), field_name=f"monitor_organize_tasks.{name}.enabled", default=True)
            if src_obj is None and not dry_run:
                continue
            diff["monitor_organize_tasks"]["create"] += 1
            if not dry_run and src_obj is not None:
                new_task = MonitorOrganizeTask(
                    name=name,
                    source_id=int(src_obj.id),
                    target_root=new_target_root,
                    mode=str(item.get("mode") or "dry_run"),
                    action_type=str(item.get("action_type") or "move"),
                    media_type=str(item.get("media_type") or "auto"),
                    dir_layout=str(item.get("dir_layout") or "auto"),
                    conflict_policy=str(item.get("conflict_policy") or "skip"),
                    use_tmdb=t_use_tmdb,
                    ai_enabled=t_ai_enabled,
                    period_tag=t_period_tag,
                    clean_empty_dirs=t_clean_empty,
                    dedupe_policy=str(item.get("dedupe_policy") or "off"),
                    move_sidecars=t_move_sidecars,
                    post_actions_json=item.get("post_actions_json"),
                    redundant_config=validated_new_rc,
                    enabled=t_enabled,
                )
                db.add(new_task)
                db.flush()
                if parsed_ov["policy_set"] or parsed_ov["exclude_set"] or parsed_ov["skip_set"]:
                    _sys_settings_mod.set_task_variety_extra_override(
                        db,
                        int(new_task.id),
                        policy=parsed_ov["policy"],
                        policy_set=parsed_ov["policy_set"],
                        exclude_keywords=parsed_ov["exclude_keywords"],
                        exclude_keywords_set=parsed_ov["exclude_set"],
                        tmdb_season_skip_unmatched=parsed_ov["tmdb_season_skip_unmatched"],
                        tmdb_season_skip_unmatched_set=parsed_ov["skip_set"],
                    )

    # 5. R2-97: 分类规则（按 (media_type, name) 幂等合并）
    existing_rules = {(r.media_type, r.name): r for r in db.scalars(select(CategoryRule)).all()}
    for item in config.get("category_rules") or []:
        if not isinstance(item, dict):
            continue
        mtype = str(item.get("media_type") or "").strip()
        rname = str(item.get("name") or "").strip()
        if not mtype or not rname:
            continue
        key = (mtype, rname)
        target_dir = str(item.get("target") or "")
        sort_order = int(item.get("sort_order") or 0)
        match_json = str(item.get("match_json") or "{}")
        if key in existing_rules:
            row = existing_rules[key]
            if row.target != target_dir or int(row.sort_order or 0) != sort_order or (row.match_json or "{}") != match_json:
                diff["category_rules"]["update"] += 1
                if not dry_run:
                    row.target = target_dir
                    row.sort_order = sort_order
                    row.match_json = match_json
            else:
                diff["category_rules"]["unchanged"] += 1
        else:
            diff["category_rules"]["create"] += 1
            if not dry_run:
                db.add(
                    CategoryRule(
                        media_type=mtype,
                        name=rname,
                        target=target_dir,
                        sort_order=sort_order,
                        match_json=match_json,
                    )
                )

    # 6. R2-97: 外部媒体库目标（按 name 幂等合并；强校验出网 URL，跨源改 URL 禁止继承旧密钥）
    existing_targets = {mt.name: mt for mt in db.scalars(select(ExternalMediaTarget)).all()}
    for item in config.get("media_targets") or []:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            continue
        tname = str(item["name"]).strip()
        turl = str(item.get("url") or "").strip()
        validate_outbound_url(turl)
        tkind = str(item.get("kind") or "emby").strip()
        tlib = item.get("library_id_or_path")
        tprefix = item.get("path_prefix")
        tenabled = _require_strict_bool(item.get("enabled", True), field_name=f"media_targets.{tname}.enabled", default=True)
        # Phase 4-3 (D-01): Parse ALL 4 secret columns + unify extra_config / extra_config_json
        secret_updates: dict[str, str | None] = {}
        for sf in ("token", "password", "secret", "api_key"):
            raw_sv = item.get(sf)
            secret_updates[sf] = (
                raw_sv.strip()
                if (
                    isinstance(raw_sv, str)
                    and raw_sv.strip()
                    and not is_masked_secret_placeholder(raw_sv)
                    and "****" not in raw_sv
                )
                else None
            )
        has_extra_key = ("extra_config" in item and item["extra_config"] is not None) or (
            "extra_config_json" in item and item["extra_config_json"] is not None
        )
        unified_extra_obj: Any = None
        unified_extra_str: str | None = None
        if "extra_config" in item and item["extra_config"] is not None:
            raw_ec = item["extra_config"]
            if isinstance(raw_ec, (dict, list)):
                unified_extra_obj = raw_ec
                unified_extra_str = json.dumps(raw_ec, ensure_ascii=False)
            elif isinstance(raw_ec, str) and raw_ec.strip() and not is_masked_secret_placeholder(raw_ec):
                unified_extra_str = raw_ec.strip()
                try:
                    unified_extra_obj = json.loads(unified_extra_str)
                except (TypeError, ValueError):
                    unified_extra_obj = None
        elif "extra_config_json" in item and item["extra_config_json"] is not None:
            raw_ex = item["extra_config_json"]
            if isinstance(raw_ex, (dict, list)):
                unified_extra_obj = raw_ex
                unified_extra_str = json.dumps(raw_ex, ensure_ascii=False)
            elif isinstance(raw_ex, str) and raw_ex.strip() and not is_masked_secret_placeholder(raw_ex):
                unified_extra_str = raw_ex.strip()
                try:
                    unified_extra_obj = json.loads(unified_extra_str)
                except (TypeError, ValueError):
                    unified_extra_obj = None
        if tname in existing_targets:
            row = existing_targets[tname]
            is_cross_origin = bool(row.url and not is_same_origin(turl, row.url))
            if is_cross_origin:
                for sf in ("token", "password", "secret", "api_key"):
                    existing_secret = getattr(row, sf, None)
                    if not (isinstance(existing_secret, str) and existing_secret.strip()):
                        continue
                    if secret_updates[sf] is None:
                        raise ValueError(
                            f"更换媒体库目标 {tname} 的地址时必须提供新的 {sf}（安全策略禁止将已保存密钥发往其他主机）"
                        )
                raw_prev_extra = getattr(row, "extra_config_json", None)
                prev_extra_obj: Any = None
                if isinstance(raw_prev_extra, str) and raw_prev_extra.strip():
                    try:
                        prev_extra_obj = json.loads(raw_prev_extra)
                    except (TypeError, ValueError):
                        prev_extra_obj = None
                if isinstance(prev_extra_obj, (dict, list)):
                    _assert_no_inherited_secrets_recursive(
                        prev_extra_obj,
                        unified_extra_obj,
                        has_in_node=isinstance(unified_extra_obj, (dict, list)),
                        context_label=f"media_targets.{tname}.extra_config",
                    )
            next_extra_json = row.extra_config_json
            if has_extra_key and unified_extra_str is not None:
                next_extra_json = unified_extra_str
            elif is_cross_origin:
                next_extra_json = None
            secret_changed = any(
                (secret_updates[sf] is not None and getattr(row, sf, None) != secret_updates[sf])
                for sf in ("token", "password", "secret", "api_key")
            )
            changed = (
                row.kind != tkind
                or row.url != turl
                or row.library_id_or_path != tlib
                or row.path_prefix != tprefix
                or row.extra_config_json != next_extra_json
                or bool(row.enabled) != tenabled
                or secret_changed
            )
            if changed:
                diff["media_targets"]["update"] += 1
                if not dry_run:
                    row.kind = tkind
                    row.url = turl
                    row.library_id_or_path = tlib
                    row.path_prefix = tprefix
                    row.extra_config_json = next_extra_json
                    row.enabled = tenabled
                    for sf in ("token", "password", "secret", "api_key"):
                        if secret_updates[sf] is not None:
                            setattr(row, sf, secret_updates[sf])
                        elif is_cross_origin:
                            setattr(row, sf, None)
            else:
                diff["media_targets"]["unchanged"] += 1
        else:
            diff["media_targets"]["create"] += 1
            if not dry_run:
                db.add(
                    ExternalMediaTarget(
                        name=tname,
                        kind=tkind,
                        url=turl,
                        library_id_or_path=tlib,
                        path_prefix=tprefix,
                        extra_config_json=unified_extra_str,
                        enabled=tenabled,
                        token=secret_updates["token"],
                        password=secret_updates["password"],
                        secret=secret_updates["secret"],
                        api_key=secret_updates["api_key"],
                    )
                )

    # 7. R2-97: 通知渠道开关状态（同步到 NotificationSetting.__channel_enabled）
    notif_items = [x for x in (config.get("notification_channels") or []) if isinstance(x, dict)]
    if notif_items:
        from app.services.notifications.settings import get_or_create_notification_setting, load_notification_config, update_notification_setting

        n_row = get_or_create_notification_setting(db)
        n_cfg = load_notification_config(n_row)
        enabled_map = dict(n_cfg.get("__channel_enabled") or {}) if isinstance(n_cfg.get("__channel_enabled"), dict) else {}
        updated_map = dict(enabled_map)
        for item in notif_items:
            ch_key = str(item.get("channel") or "").strip()
            if not ch_key or ch_key.isdigit():
                continue
            want = _require_strict_bool(item.get("enabled", False), field_name=f"notification_channels.{ch_key}.enabled", default=False)
            if ch_key in enabled_map:
                if bool(enabled_map[ch_key]) != want:
                    diff["notification_channels"]["update"] += 1
                    updated_map[ch_key] = want
                else:
                    diff["notification_channels"]["unchanged"] += 1
            else:
                diff["notification_channels"]["create"] += 1
                updated_map[ch_key] = want
        if not dry_run and updated_map != enabled_map:
            n_cfg["__channel_enabled"] = updated_map
            update_notification_setting(db, config=n_cfg)

    if not dry_run:
        db.flush()
        operation_logs.write_operation_log(
            db,
            module="backup",
            action="config_import",
            status="success",
            summary=f"声明式配置导入完成：{json.dumps(diff, ensure_ascii=False)}",
            detail=diff,
        )
        ms_changed = (diff["monitor_sources"]["create"] + diff["monitor_sources"]["update"]) > 0
        from app.db.session import after_session_commit
        from app.services.builtin_extensions import is_builtin_module_enabled
        library_health = builtin_ext_changed and is_builtin_module_enabled(db, "library_health")
        openlist_drive = builtin_ext_changed and is_builtin_module_enabled(db, "openlist_drive")

        def reload_after_commit():
            if ms_changed:
                try:
                    from app.extensions.runtime.task_scheduler import task_scheduler_manager
                    from app.services.monitor_organize.internal_hook import invalidate_monitor_source_index
                    from app.services.monitor_organize.local_watcher import local_monitor_watch_manager

                    invalidate_monitor_source_index()
                    local_monitor_watch_manager.sync_watches()
                    task_scheduler_manager.reload()
                except Exception as exc:
                    logger.debug("config_import post-hook monitor reload skipped err=%s", exc)
            if accel_config_changed:
                try:
                    from app.services import core_client
                    from app.services.playback_sync import notify_playback_sync

                    # 单进程（inprocess）下 notify_playback_sync(accel_only=True) 故意短路不刷新本地缓存，
                    # 故先走 core_client 失效本地再保留兼容通知；双进程与 CORE_BASE_URL 外部模式仅发 1 次 HTTP 推送。
                    if core_client.get_core_mode() == "inprocess":
                        core_client.notify_core_sync(accel_only=True)
                    notify_playback_sync(accel_only=True)
                except Exception as exc:
                    logger.debug("config_import post-hook playback_accel sync skipped err=%s", exc)
            if dl302_changed:
                try:
                    from app.services.playback_sync import notify_playback_sync

                    notify_playback_sync(reload_reverse_proxy=dl302_proxy_changed, clear_dl2_cache=True)
                except Exception as exc:
                    logger.debug("config_import post-hook playback sync skipped err=%s", exc)
            if builtin_ext_changed:
                try:
                    from app.extensions.runtime.task_scheduler import task_scheduler_manager
                    from app.services.builtin_extensions import apply_builtin_extension_schedules

                    apply_builtin_extension_schedules(task_scheduler_manager, library_health_enabled=library_health)
                    from app.services.openlist_drive_plugin import notify_openlist_plugin_state_changed

                    notify_openlist_plugin_state_changed(enabled=openlist_drive)
                except Exception as exc:
                    logger.debug("config_import post-hook builtin_extensions schedule sync skipped err=%s", exc)
            try:
                from app.services import offline_downloads
                from app.services.dl302_strm_parts.audit import invalidate_strm_prefix_audit_cache

                offline_downloads.mark_pending_offline_tasks_dirty()
                invalidate_strm_prefix_audit_cache()
            except Exception as exc:
                logger.debug("config_import post-hook state invalidation skipped err=%s", exc)
        after_session_commit(db, reload_after_commit)
    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "diff": diff,
        "applied": {} if dry_run else diff,
        "skipped_system_config_keys": skipped_system_config_keys,
        "warnings": warnings,
    }


# ---------------------------------------------------------------- F-043 备份快照创建/列表/恢复


_BACKUP_SECRET_CONFIG_KEYS = {
    "cookie",
    "password",
    "passwd",
    "authorization",
    "ssoncookie",
    "cookiejar",
    "refresh_token",
    "access_token",
    "query_token",
    "token",
    "secret",
    "api_key",
    "client_secret",
    "bot_token",
    "proxy_url",
}


def _scrub_sqlite_snapshot_secrets(conn: sqlite3.Connection) -> None:
    """v2.38.0 / Phase 4-3 (C-03): include_secrets=False 时对临时快照副本全表脱敏，不触碰线上主库。"""
    from app.services.backup_restore_parts.scrub_sqlite import scrub_sqlite_snapshot_secrets_full

    scrub_sqlite_snapshot_secrets_full(
        conn, backup_secret_config_keys=_BACKUP_SECRET_CONFIG_KEYS,
        redact_nested_fn=_redact_nested_secrets, redact_system_config_fn=_redact_system_config_value,
    )


def _sha256_file_stream(path: Path, *, chunk_size: int = 65536) -> str:
    """分块流式计算文件 SHA-256（PM-19：避免大体积 SQLite/ZIP 整包读入内存）。"""
    h = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _stream_file_to_zip_and_sha256(
    zf: zipfile.ZipFile,
    fpath: Path,
    arcname: str,
    *,
    max_member_bytes: int,
    remaining_total_bytes: int,
) -> tuple[str, int]:
    """单遍流式写入 ZIP 并同步计算 SHA-256 与恢复容量契约校验（避免双读 TOCTOU 及超限快照发布）。"""
    h = hashlib.sha256()
    written = 0
    cap = min(max_member_bytes, max(0, remaining_total_bytes))
    with fpath.open("rb") as src, zf.open(arcname, "w") as dst:
        while True:
            chunk = src.read(256 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > cap:
                raise ValueError(f"安全限制：备份成员或总体积超出恢复上限（{arcname}）")
            h.update(chunk)
            dst.write(chunk)
    return h.hexdigest(), written


def create_backup_snapshot(db: Session, *, tag: str | None = None, include_secrets: bool = False) -> dict[str, Any]:
    """创建一致性 ZIP 备份快照（默认 include_secrets=False 不含 secrets.json 与 cookie/token 凭据；PM-19 同盘原子发布 + 单遍流式哈希 + 统一恢复上限校验）。"""
    import secrets
    from app.services.backup_upload import (
        MAX_BACKUP_MANIFEST_BYTES,
        MAX_BACKUP_MEMBER_BYTES,
        MAX_BACKUP_UNCOMPRESSED_BYTES,
        MAX_BACKUP_ZIP_ENTRIES,
    )

    root_dir = backup_dir()
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    clean_tag = re.sub(r"[^A-Za-z0-9_-]+", "", str(tag or "").strip())[:24]
    uniq = secrets.token_hex(3)
    filename = f"cloudautostrm-backup-{ts}-{uniq}{('-' + clean_tag) if clean_tag else ''}.zip"
    target = root_dir / filename

    with Session(db.get_bind(), autoflush=False) as reader:
        config_bytes = json.dumps(export_declarative_config(reader, include_secrets=bool(include_secrets)),
                                  ensure_ascii=False, indent=2).encode("utf-8")
    if len(config_bytes) > MAX_BACKUP_MEMBER_BYTES or len(config_bytes) > MAX_BACKUP_UNCOMPRESSED_BYTES:
        raise ValueError("安全限制：config_export.json 体积超出恢复上限")
    total_written = len(config_bytes)
    checksums: dict[str, str] = {"config_export.json": _sha256_bytes(config_bytes)}
    included_files: list[str] = ["config_export.json"]

    sqlite_path = _resolve_sqlite_path()
    cas_store_dir = _target_cas_store_dir()
    secrets_path = Path(settings.resolved_app_data_dir) / "secrets.json"
    db_dialect = str(getattr(getattr(db.get_bind(), "dialect", None), "name", "sqlite3") or "sqlite3")

    tmp_zip = root_dir / f".tmpcreate-{secrets.token_hex(6)}.zip"
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
                zf.writestr("config_export.json", config_bytes)
                del config_bytes

                if sqlite_path is not None and sqlite_path.exists():
                    snap_db = Path(tmpdir) / "database.sqlite3"
                    src_conn = sqlite3.connect(str(sqlite_path), timeout=30.0)
                    dst_conn = sqlite3.connect(str(snap_db))
                    try:
                        src_conn.backup(dst_conn)
                        if include_secrets:
                            scrub_slot_runtime(dst_conn)
                        else:
                            _scrub_sqlite_snapshot_secrets(dst_conn)
                    finally:
                        dst_conn.close()
                        src_conn.close()
                    digest_db, n_db = _stream_file_to_zip_and_sha256(
                        zf, snap_db, "database.sqlite3",
                        max_member_bytes=MAX_BACKUP_MEMBER_BYTES,
                        remaining_total_bytes=MAX_BACKUP_UNCOMPRESSED_BYTES - total_written,
                    )
                    total_written += n_db
                    checksums["database.sqlite3"] = digest_db
                    included_files.append("database.sqlite3")
                elif sqlite_path is None:
                    from app.services.backup_restore_parts.mysql_logical_snapshot import write_mysql_logical_snapshot

                    mysql_tmp = Path(tmpdir) / "database.mysql.json"
                    with mysql_tmp.open("wb") as target_stream:  # media-fs-perm: allowed-private-data
                        write_mysql_logical_snapshot(
                            db, target_stream, include_secrets=include_secrets,
                            max_bytes=min(MAX_BACKUP_MEMBER_BYTES, MAX_BACKUP_UNCOMPRESSED_BYTES - total_written),
                        )
                    digest_my, n_my = _stream_file_to_zip_and_sha256(
                        zf, mysql_tmp, "database.mysql.json",
                        max_member_bytes=MAX_BACKUP_MEMBER_BYTES,
                        remaining_total_bytes=MAX_BACKUP_UNCOMPRESSED_BYTES - total_written,
                    )
                    total_written += n_my
                    checksums["database.mysql.json"] = digest_my
                    included_files.append("database.mysql.json")

                if cas_store_dir.exists() and cas_store_dir.is_dir() and not cas_store_dir.is_symlink():
                    from app.services.backup_restore_parts.archive import cas_backup_files

                    files = cas_backup_files(cas_store_dir, MAX_BACKUP_ZIP_ENTRIES - len(included_files) - 2)
                    for arcname, fpath in files:
                        digest_cas, n_cas = _stream_file_to_zip_and_sha256(
                            zf,
                            fpath,
                            arcname,
                            max_member_bytes=MAX_BACKUP_MEMBER_BYTES,
                            remaining_total_bytes=MAX_BACKUP_UNCOMPRESSED_BYTES - total_written,
                        )
                        total_written += n_cas
                        checksums[arcname] = digest_cas
                        included_files.append(arcname)

                if include_secrets:
                    from app.services import license_runtime
                    for name, data in license_runtime.backup_files().items():
                        total_written += len(data)
                        if total_written > MAX_BACKUP_UNCOMPRESSED_BYTES or len(included_files) + 3 > MAX_BACKUP_ZIP_ENTRIES:
                            raise ValueError("授权备份超出恢复上限")
                        zf.writestr(name, data)
                        checksums[name] = _sha256_bytes(data)
                        included_files.append(name)
                if include_secrets and secrets_path.exists() and secrets_path.is_file():
                    sec_bytes = secrets_path.read_bytes()
                    if len(sec_bytes) > MAX_BACKUP_MEMBER_BYTES:
                        raise ValueError("安全限制：secrets.json 体积超出单成员恢复上限")
                    total_written += len(sec_bytes)
                    if total_written > MAX_BACKUP_UNCOMPRESSED_BYTES:
                        raise ValueError("安全限制：备份包总解压体积超出恢复上限")
                    zf.writestr("secrets.json", sec_bytes)
                    checksums["secrets.json"] = _sha256_bytes(sec_bytes)
                    included_files.append("secrets.json")

                all_archive_files = [*included_files, "manifest.json"]
                generation_id = f"gen-{ts}-{uniq}"
                manifest = {
                    "app": APP_BRAND,
                    "version": APP_VERSION,
                    "schema_version": 2,
                    "generation_id": generation_id,
                    "db_dialect": db_dialect,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "include_secrets": bool(include_secrets),
                    "files": all_archive_files,
                    "sha256": checksums,
                }
                manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
                if len(manifest_bytes) > MAX_BACKUP_MANIFEST_BYTES or len(manifest_bytes) > MAX_BACKUP_MEMBER_BYTES:
                    raise ValueError("安全限制：manifest.json 体积超出恢复上限")
                if total_written + len(manifest_bytes) > MAX_BACKUP_UNCOMPRESSED_BYTES:
                    raise ValueError("安全限制：备份包总解压体积超出恢复上限")
                zf.writestr("manifest.json", manifest_bytes)

            try:
                os.chmod(tmp_zip, 0o600)
            except OSError as exc:
                logger.debug("设置备份临时文件 600 权限略过: %s", exc)
            os.replace(str(tmp_zip), str(target))
    finally:
        if tmp_zip.exists():
            try:
                tmp_zip.unlink()
            except OSError as exc:
                logger.debug("清理备份临时文件略过: %s", exc)

    size_bytes = target.stat().st_size
    operation_logs.write_operation_log(
        db,
        module="backup",
        action="snapshot_create",
        status="success",
        target_type="backup",
        target_name=filename,
        summary=f"备份快照已生成：{filename}（{round(size_bytes / 1024, 1)} KB，含 {len(all_archive_files)} 项）",
        detail={"filename": filename, "size_bytes": size_bytes, "files": all_archive_files},
    )
    return {
        "ok": True,
        "filename": filename,
        "size_bytes": size_bytes,
        "files": all_archive_files,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def list_backup_snapshots() -> list[dict[str, Any]]:
    root = backup_dir()
    items: list[dict[str, Any]] = []
    for p in sorted(root.glob("cloudautostrm-backup-*.zip"), key=lambda x: x.stat().st_mtime, reverse=True):
        if not _BACKUP_FILENAME_RE.match(p.name):
            continue
        st = p.stat()
        manifest: dict[str, Any] = {}
        archive_names: list[str] = []
        try:
            from app.services.backup_restore_parts.archive import open_backup_zip
            with open_backup_zip(p) as zf:
                archive_names = list(zf.namelist())
                if "manifest.json" in archive_names:
                    from app.services.backup_upload import read_bounded_zip_manifest
                    manifest = read_bounded_zip_manifest(zf)
        except Exception:
            manifest = {}
        listed_files = list(manifest.get("files") or [])
        # R2-96: 确保 manifest.json 一并列在 files 数组中与 zip 内文件数对齐
        if "manifest.json" in archive_names and "manifest.json" not in listed_files:
            listed_files.append("manifest.json")
        items.append(
            {
                "filename": p.name,
                "size_bytes": st.st_size,
                "created_at": manifest.get("created_at") or datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                "version": manifest.get("version") or "unknown",
                "files": listed_files,
            }
        )
    return items


def _inspect_sqlite_snapshot_file(snap_path: Path) -> dict[str, Any]:
    """从磁盘流式临时文件校验 SQLite 快照完整性并统计核心表记录数（零全包内存缓冲）。"""
    summary: dict[str, Any] = {
        "integrity_ok": False,
        "integrity_message": "",
        "size_bytes": int(snap_path.stat().st_size) if snap_path.exists() else 0,
        "tables": {},
    }
    key_tables = (
        "tasks",
        "drive_accounts",
        "monitor_sources",
        "monitor_organize_tasks",
        "operation_logs",
        "playback_records",
    )
    conn = sqlite3.connect(str(snap_path))
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        msg = str(row[0]) if row else "unknown"
        summary["integrity_ok"] = msg.lower() == "ok"
        summary["integrity_message"] = msg
        existing = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        counts: dict[str, int] = {}
        for tbl in key_tables:
            if tbl in existing:
                cnt_row = conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()
                counts[tbl] = int(cnt_row[0] if cnt_row else 0)
        summary["tables"] = counts
    finally:
        conn.close()
    return summary


def _inspect_sqlite_snapshot(db_bytes: bytes) -> dict[str, Any]:
    """校验备份包内 SQLite 快照完整性并统计核心业务表记录数。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        snap_path = Path(tmpdir) / "inspect.sqlite3"
        snap_path.write_bytes(db_bytes)  # media-fs-perm: allowed-private-data
        return _inspect_sqlite_snapshot_file(snap_path)


def _inspect_dl302_sqlite_snapshot_file(snap_path: Path) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "integrity_ok": False,
        "integrity_message": "",
        "size_bytes": int(snap_path.stat().st_size) if snap_path.exists() else 0,
    }
    conn = sqlite3.connect(str(snap_path))
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        msg = str(row[0]) if row else "unknown"
        summary["integrity_ok"] = msg.lower() == "ok"
        summary["integrity_message"] = msg
    finally:
        conn.close()
    return summary


def _inspect_dl302_sqlite_snapshot(db_bytes: bytes) -> dict[str, Any]:
    """校验备份包内 dl302.sqlite3 快照完整性。"""
    with tempfile.TemporaryDirectory() as tmpdir:
        snap_path = Path(tmpdir) / "inspect_dl302.sqlite3"
        snap_path.write_bytes(db_bytes)  # media-fs-perm: allowed-private-data
        return _inspect_dl302_sqlite_snapshot_file(snap_path)


def _restored_sync_key_changed(secrets_bytes: bytes | None) -> bool:
    if not secrets_bytes or (os.environ.get("CREDENTIAL_ENCRYPTION_KEY") or "").strip():
        return False
    try:
        payload = json.loads(secrets_bytes)
    except (ValueError, RecursionError):
        return True
    restored_key = payload.get("credential_encryption_key") if isinstance(payload, dict) else None
    return not isinstance(restored_key, str) or restored_key.strip() != (settings.credential_encryption_key or "").strip()


def _migrate_restored_sync_plugins(engine, secrets_bytes: bytes | None) -> None:
    """整库快照才包含同步插件。跨实例恢复须等重启加载新密钥，避免误判密文损坏。"""
    from app.services.sync_plugin_legacy_migration import (
        migrate_retired_legacy_media_sync_plugins, set_deferred_legacy_sync_migration,
    )

    try:
        if _restored_sync_key_changed(secrets_bytes):
            set_deferred_legacy_sync_migration()
            logger.info("恢复包凭据密钥已变更，重启后迁移旧同步插件")
            return
        with Session(engine) as restored:
            migrate_retired_legacy_media_sync_plugins(restored)
            restored.commit()
    except Exception as exc:
        # 更早的快照可能尚无目标表，重启完成既有数据库升级后再执行。
        logger.warning("整库恢复后旧同步插件待重启迁移 (%s)", type(exc).__name__)


def _run_full_database_restore_post_hooks() -> None:
    """整库恢复完成后统一失效播放面、离线、STRM 审计、学习别名缓存并热同步官方扩展调度。"""
    try:
        from app.services.playback_sync import notify_playback_sync

        notify_playback_sync(clear_dl2_cache=True, invalidate_accounts=True, return_detail=True)
    except Exception as sync_exc:
        logger.debug("full_database restore post-hook playback sync skipped err=%s", sync_exc)
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager
        from app.services.builtin_extensions import apply_builtin_extension_schedules
        from app.services.dl302_strm_parts.audit import invalidate_strm_prefix_audit_cache
        from app.services.monitor_organize.learned_aliases import invalidate_learned_aliases_cache

        # Phase 4-3 (P0-2): Do NOT call offline_downloads.mark_pending_offline_tasks_dirty()
        # after full_database restore — in-flight offline tasks were intentionally aborted on restore!
        invalidate_strm_prefix_audit_cache()
        invalidate_learned_aliases_cache()
        apply_builtin_extension_schedules(task_scheduler_manager)
    except Exception as state_exc:
        logger.debug("full_database restore post-hook state invalidation skipped err=%s", state_exc)


def restore_backup_snapshot(
    db: Session,
    filename: str,
    *,
    dry_run: bool = False,
    mode: str = "config_only",
    confirm: bool = False,
) -> dict[str, Any]:
    """R2-92 / v2.62.0 / Phase 4-3: 流式校验备份清单 SHA256 与路径安全，脱敏包硬禁全库恢复，支持 SQLite/MySQL 8.0 整代恢复。"""
    norm_mode = str(mode or "config_only").strip().lower()
    if norm_mode not in {"config_only", "full_database"}:
        raise ValueError(f"不支持的恢复模式：{mode}（可选 config_only / full_database）")

    target = validate_backup_filename(filename)
    if not target.exists():
        raise FileNotFoundError(f"备份文件不存在：{filename}")

    from app.services.backup_restore_parts.archive import stream_verify_backup

    with tempfile.TemporaryDirectory() as stream_dir_str:
        stream_dir = Path(stream_dir_str)
        verified = stream_verify_backup(target, dry_run=dry_run, extract_dir=stream_dir)
        manifest = verified["manifest"]
        config_data = verified["config_data"]
        verified_payloads = verified["verified_payloads"]
        verified_files = verified["verified_files"]
        sqlite_stream_path: Path | None = verified["sqlite_path"]
        dl302_stream_path: Path | None = verified["dl302_path"]
        mysql_json_path: Path | None = verified["mysql_json_path"]
        secrets_bytes = verified_payloads.get("secrets.json")
        has_db_snapshot = bool(verified["has_db_snapshot"] and sqlite_stream_path is not None and sqlite_stream_path.exists())
        has_mysql_snapshot = bool(verified["has_mysql_snapshot"] and mysql_json_path is not None and mysql_json_path.exists())
        has_dl302_snapshot = bool(verified["has_dl302_snapshot"] and dl302_stream_path is not None and dl302_stream_path.exists())
        cas_store_count = int(verified["cas_store_count"] or 0)
        has_cas_store_snapshot = cas_store_count > 0
        has_secrets = bool(secrets_bytes and len(secrets_bytes) > 0)
        include_secrets_manifest = manifest.get("include_secrets") is True

        db_summary = _inspect_sqlite_snapshot_file(sqlite_stream_path) if has_db_snapshot and sqlite_stream_path is not None else None
        dl302_summary = _inspect_dl302_sqlite_snapshot_file(dl302_stream_path) if has_dl302_snapshot and dl302_stream_path is not None else None
        if has_mysql_snapshot and mysql_json_path is not None and db_summary is None:
            try:
                from .backup_restore_parts.mysql_logical_snapshot import inspect_mysql_snapshot
                db_summary = inspect_mysql_snapshot(mysql_json_path)
            except Exception as exc:
                db_summary = {"integrity_ok": False, "integrity_message": str(exc), "size_bytes": 0, "tables": {}}

        sqlite_target = _resolve_sqlite_path()
        can_restore_main_sqlite = bool(include_secrets_manifest and has_db_snapshot and sqlite_target is not None and (db_summary or {}).get("integrity_ok"))
        can_restore_mysql = bool(include_secrets_manifest and has_mysql_snapshot and sqlite_target is None and (db_summary or {}).get("integrity_ok"))
        can_restore_dl302 = bool(has_dl302_snapshot and (dl302_summary or {}).get("integrity_ok"))
        can_restore_cas_assets = bool(can_restore_dl302 or has_cas_store_snapshot)
        can_full_restore = bool(include_secrets_manifest and (can_restore_main_sqlite or can_restore_mysql or (sqlite_target is None and can_restore_cas_assets)))
        if has_mysql_snapshot and not (db_summary or {}).get("within_budget", False):
            can_full_restore = False

        sections_text = " / ".join(_DECLARATIVE_CONFIG_SECTIONS)
        sections_count = len(_DECLARATIVE_CONFIG_SECTIONS)
        mode_descriptions = [
            {
                "mode": "config_only",
                "label": "仅恢复配置（安全合并）",
                "available": config_data is not None,
                "scope": f"仅恢复 {sections_text} 共 {sections_count} 类声明式配置；不会覆盖追剧任务、网盘账号、订阅、运行日志与播放记录。",
            },
            {
                "mode": "full_database",
                "label": "整库快照恢复（完整灾备还原）",
                "available": can_full_restore,
                "scope": (
                    "完整恢复整代数据库、secrets.json 与 CAS 资产；恢复前自动留存回退锚点并执行旁路解密校验。"
                    if include_secrets_manifest
                    else "脱敏备份快照（include_secrets=false）严禁执行整库恢复，请改用「仅恢复配置」按白名单导入。"
                ),
            },
        ]

        if dry_run:
            preview = (
                import_declarative_config(
                    db,
                    config_data or {},
                    dry_run=True,
                    ignore_non_whitelisted_system_configs=True,
                )
                if config_data
                else {"diff": {}, "skipped_system_config_keys": []}
            )
            return {
                "ok": True,
                "dry_run": True,
                "filename": filename,
                "mode": norm_mode,
                "restore_mode": norm_mode,
                "include_secrets": include_secrets_manifest,
                "has_database_snapshot": has_db_snapshot or has_mysql_snapshot,
                "has_mysql_snapshot": has_mysql_snapshot,
                "has_dl302_snapshot": has_dl302_snapshot,
                "has_cas_store_snapshot": has_cas_store_snapshot,
                "has_secrets": has_secrets,
                "can_full_database_restore": can_full_restore,
                "available_modes": mode_descriptions,
                "database_summary": db_summary,
                "dl302_summary": dl302_summary,
                "cas_store_files_count": cas_store_count,
                "files": verified_files,
                "verified_files": verified_files,
                "config_diff": preview.get("diff"),
                "warnings": preview.get("warnings", []),
                "skipped_system_config_keys": preview.get("skipped_system_config_keys") or [],
                "warning": (
                    "脱敏备份快照（include_secrets=false）禁止整库恢复，请改用 mode=config_only 预览后白名单导入"
                    if norm_mode == "full_database" and not include_secrets_manifest
                    else (
                        "整库快照恢复将切换整代数据库、secrets.json 与 CAS 资产，必须传入 confirm=true 执行"
                        if norm_mode == "full_database"
                        else f"当前为「仅恢复配置」模式（仅同步 {sections_count} 类声明式配置，不还原数据库任务/账号/CAS 资产/日志）；如需整库还原请选择 mode=full_database"
                    )
                ),
            }

        if norm_mode == "full_database":
            return _restore_full_database(
                db, filename, confirm, sqlite_target, has_db_snapshot, sqlite_stream_path, can_restore_cas_assets,
                db_summary, has_dl302_snapshot, dl302_summary, dl302_stream_path, secrets_bytes, has_cas_store_snapshot,
                stream_dir / "cas_store", cas_store_count, verified_payloads, manifest,
                has_mysql_snapshot=has_mysql_snapshot, mysql_json_path=mysql_json_path,
            )

        pre_backup = create_backup_snapshot(db, tag="pre-restore", include_secrets=True)
        import_res = (
            import_declarative_config(
                db, config_data or {}, dry_run=False, ignore_non_whitelisted_system_configs=True,
            )
            if config_data
            else {"diff": {}, "skipped_system_config_keys": []}
        )
        operation_logs.write_operation_log(
            db,
            module="backup",
            action="snapshot_restore",
            status="success",
            target_type="backup",
            target_name=filename,
            summary=f"已校验并恢复 {sections_count} 类声明式配置 {filename}（已自动留存恢复前快照 {pre_backup['filename']}）",
            detail={
                "filename": filename,
                "mode": "config_only",
                "pre_backup": pre_backup["filename"],
                "diff": import_res.get("diff"),
                "skipped_system_config_keys": import_res.get("skipped_system_config_keys") or [],
            },
        )
        return {
            "ok": True,
            "dry_run": False,
            "mode": "config_only",
            "restore_mode": "config_only",
            "filename": filename,
            "has_database_snapshot": has_db_snapshot or has_mysql_snapshot,
            "safety_backup": pre_backup["filename"],
            "pre_restore_backup": pre_backup["filename"],
            "restored": ["config_export.json"],
            "config_diff": import_res.get("diff"),
            "warnings": import_res.get("warnings", []),
            "skipped_system_config_keys": import_res.get("skipped_system_config_keys") or [],
            "message": f"已恢复 {sections_count} 类声明式配置（{filename}）；未覆盖数据库任务/账号/日志，如需整库还原请使用 mode=full_database",
        }


# ---------------------------------------------------------------- F-048 安全状态汇总


def _advance_restored_credentials(source: sqlite3.Connection, live: sqlite3.Connection) -> None:
    """Fence restored logins before the staged SQLite copy replaces the live database."""
    scrub_slot_runtime(source)
    columns = {row[1] for row in source.execute("PRAGMA table_info(drive_accounts)")}
    if not columns:
        return
    if "credential_epoch" not in columns:
        source.execute("ALTER TABLE drive_accounts ADD COLUMN credential_epoch INTEGER NOT NULL DEFAULT 0")
    current = {}
    if any(row[1] == "credential_epoch" for row in live.execute("PRAGMA table_info(drive_accounts)")):
        current = dict(live.execute("SELECT id, credential_epoch FROM drive_accounts"))
    with source:
        source.executemany(
            "UPDATE drive_accounts SET credential_epoch = max(credential_epoch, ?) + 1 WHERE id = ?",
            [(current.get(aid, 0), aid) for (aid,) in source.execute("SELECT id FROM drive_accounts")],
        )


def _restore_full_database(
    db, filename, confirm, sqlite_target, has_db_snapshot, sqlite_stream_path, can_restore_cas_assets,
    db_summary, has_dl302_snapshot, dl302_summary, dl302_stream_path, secrets_bytes, has_cas_store_snapshot,
    cas_stage_dir, cas_store_count, verified_payloads, manifest,
    *, has_mysql_snapshot=False, mysql_json_path=None,
):
    from app.services.backup_restore_parts.full_restore_runner import execute_full_database_restore
    if has_mysql_snapshot and mysql_json_path is not None:
        from .backup_restore_parts.mysql_logical_snapshot import require_restore_budget
        require_restore_budget(mysql_json_path)
    return execute_full_database_restore(
        db, filename, confirm, sqlite_target, has_db_snapshot, sqlite_stream_path, can_restore_cas_assets,
        db_summary, has_dl302_snapshot, dl302_summary, dl302_stream_path, secrets_bytes, has_cas_store_snapshot,
        cas_stage_dir, cas_store_count, verified_payloads, manifest,
        has_mysql_snapshot=has_mysql_snapshot, mysql_json_path=mysql_json_path,
    )
def get_security_status(db: Session) -> dict[str, Any]:
    accounts = list(db.scalars(select(DriveAccount)).all())
    # Phase 4-3 (B-03): 检查底层存储密文列 _cookie_stored/_config_json_stored，而非已透明解密的 hybrid_property
    encrypted_accounts = sum(
        1
        for a in accounts
        if is_encrypted(getattr(a, "_cookie_stored", None))
        or is_encrypted(getattr(a, "_config_json_stored", None))
    )
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    active_rows = list(db.scalars(select(RefreshToken).where(RefreshToken.revoked_at.is_(None))).all())
    active_sessions = sum(
        1
        for r in active_rows
        if r.expires_at is None
        or (r.expires_at.replace(tzinfo=None) if r.expires_at.tzinfo else r.expires_at) >= now_naive
    )
    encrypt_all = str(os.getenv("DRIVE_CREDENTIALS_ENCRYPT_ALL", "1") or "1").strip().lower() not in {"0", "false", "no", "off"}
    secrets_path = Path(settings.resolved_app_data_dir) / "secrets.json"
    return {
        "fernet_enabled": True,
        "secrets_file_exists": secrets_path.exists(),
        "encrypted_credentials_count": encrypted_accounts,
        "active_sessions_count": active_sessions,
        "app_version": APP_VERSION,
        "encrypt_all_drive_credentials": encrypt_all,
        "total_drive_accounts": len(accounts),
        "encrypted_drive_accounts": encrypted_accounts,
        "dl302_plaintext_note": "v2.33.0 起已全面采用纯 Python 302 引擎，所有网盘凭据默认全量 Fernet 加密存储（DRIVE_CREDENTIALS_ENCRYPT_ALL=1）。",
        "active_sessions": active_sessions,
        "expose_api_docs": bool(getattr(settings, "expose_api_docs", False)),
        "outbound_allow_loopback": bool(getattr(settings, "outbound_allow_loopback", False)),
        "backup_count": len(list_backup_snapshots()),
    }
