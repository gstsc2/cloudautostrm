"""F-043 备份与恢复一体化 + F-050 配置即代码导出/导入 + F-048 安全状态汇总。"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any
import zipfile

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_secret, encrypt_secret, is_encrypted
from app.core.net_safety import (
    is_masked_secret_placeholder,
    is_same_origin,
    is_secret_key,
    mask_secrets,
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

_BACKUP_FILENAME_RE = re.compile(r"^cloudautostrm-backup-[0-9]{8}-[0-9]{6}(?:-[A-Za-z0-9_-]{1,24})?\.zip$")

_DECLARATIVE_CONFIG_SECTIONS: tuple[str, ...] = (
    "system_configs",
    "dl302_settings",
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
    "quark_play_mode",
    "quark_wan_streaming_enabled",
    "quark_lan_default_quality",
    "quark_wan_default_quality",
    "quark_streaming_fallback",
    "dl2_url_token",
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
        "playback_first_play_config",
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


def _validate_declarative_system_config_node(
    config_key: str,
    incoming_node: Any,
    old_node: Any,
) -> None:
    """P0-R6: 递归校验 system_configs 中的内嵌 URL（SSRF + 跨源禁继承旧密钥）与本地路径。"""
    if isinstance(incoming_node, list):
        old_list = old_node if isinstance(old_node, list) else []
        for idx, item in enumerate(incoming_node):
            prev_item = old_list[idx] if idx < len(old_list) else None
            _validate_declarative_system_config_node(config_key, item, prev_item)
        return
    if not isinstance(incoming_node, dict):
        return

    old_dict = old_node if isinstance(old_node, dict) else {}
    origin_changed = False

    for k, v in incoming_node.items():
        kl = str(k or "").strip().lower()
        if isinstance(v, dict):
            _validate_declarative_system_config_node(config_key, v, old_dict.get(k))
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
                _validate_declarative_system_config_node(config_key, v, old_dict.get(k))
            continue
        if not isinstance(v, str):
            continue
        text = v.strip()
        if not text:
            continue

        if kl == "strm_root_dir":
            validate_strm_root_path(text)
            continue
        if kl in _DECLARATIVE_LOCAL_PATH_KEYS and config_key != "save_rules":
            validate_local_organize_path(text, field_name=f"{config_key}.{k}")
            continue

        is_url_field = _is_declarative_url_key(kl) or text.lower().startswith(("http://", "https://", "socks5://", "socks5h://"))
        if is_url_field:
            _validate_declarative_url_value(text, field_label=f"{config_key}.{k}")
            if text.lower().startswith(("http://", "https://")):
                prev_url_raw = str(old_dict.get(k) or "").strip()
                if not prev_url_raw:
                    prev_url_raw = _SYSTEM_CONFIG_DEFAULT_ORIGINS.get((config_key, kl), "")
                if prev_url_raw and prev_url_raw.lower().startswith(("http://", "https://")) and not is_same_origin(text, prev_url_raw):
                    origin_changed = True

    if origin_changed and old_dict:
        _assert_no_inherited_secrets_recursive(
            old_dict,
            incoming_node,
            has_in_node=True,
            context_label=f"system_configs.{config_key}",
        )


def backup_dir() -> Path:
    root = Path(settings.resolved_app_data_dir) / "backups"
    root.mkdir(parents=True, exist_ok=True)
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
        if r.config_key in _DECLARATIVE_ALLOWED_SYSTEM_CONFIG_KEYS
    }

    from app.core.net_safety import mask_url_credentials
    from app.services import system_settings as sys_settings
    from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

    dl302_raw = load_dl302_config(get_or_create_dl302_setting(db))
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

    return {
        "schema_version": 1,
        "app": APP_BRAND,
        "version": APP_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "include_secrets": bool(include_secrets),
        "system_configs": sys_cfgs,
        "dl302_settings": dl302_export,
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
                "url": mt.url,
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
        "notification_channels": [
            {
                "channel": getattr(n, "channel", None) or getattr(n, "provider", None) or str(n.id),
                "enabled": bool(getattr(n, "enabled", False)),
            }
            for n in notifs
        ],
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

    # 0. SystemConfig 键值对（白名单校验 + 递归保留已加密/明文旧密钥，禁止 "***"/"****" 覆写原密钥）
    if isinstance(config.get("system_configs"), dict):
        existing_sc = {r.config_key: r for r in db.scalars(select(SystemConfig)).all()}
        for k, v in config["system_configs"].items():
            key = str(k or "").strip()[:64]
            if not key:
                continue
            if key not in _DECLARATIVE_ALLOWED_SYSTEM_CONFIG_KEYS:
                if ignore_non_whitelisted_system_configs:
                    skipped_system_config_keys.append(key)
                    continue
                raise ValueError(f"安全限制：不允许通过声明式配置导入修改未知或受保护系统配置键：{key}")
            if v is None or is_masked_secret_placeholder(v):
                continue
            val_str = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
            if is_masked_secret_placeholder(val_str):
                continue
            try:
                incoming_obj = json.loads(val_str)
            except (TypeError, ValueError):
                incoming_obj = None
            if key == "drama_quality_policy":
                from app.services.drama_quality_policy import normalize_drama_quality_policy

                if not isinstance(incoming_obj, dict):
                    raise ValueError("system_configs.drama_quality_policy 必须为 JSON 对象")
                incoming_obj = normalize_drama_quality_policy(incoming_obj, strict=True)
                val_str = json.dumps(incoming_obj, ensure_ascii=False)
            elif key == "playback_first_play_config":
                from app.core.playback_contract import normalize_playback_first_play_config

                if not isinstance(incoming_obj, dict):
                    raise ValueError("system_configs.playback_first_play_config 必须为 JSON 对象")
                incoming_obj = normalize_playback_first_play_config(incoming_obj, strict=True)
                val_str = json.dumps(incoming_obj, ensure_ascii=False)
            elif key == "playback_accel_config":
                from app.core.playback_contract import normalize_accel_config

                if not isinstance(incoming_obj, dict):
                    raise ValueError("system_configs.playback_accel_config 必须为 JSON 对象")
                incoming_obj = normalize_accel_config(incoming_obj, strict=True)
                val_str = json.dumps(incoming_obj, ensure_ascii=False)
            elif key == "monitor_organize.redundant_account_dirs":
                from app.services.monitor_organize.redundant import validate_account_redundant_settings

                if not isinstance(incoming_obj, dict):
                    raise ValueError("system_configs.monitor_organize.redundant_account_dirs 必须为 JSON 对象")
                raw_custom_enabled = incoming_obj.get("custom_enabled", False)
                if not isinstance(raw_custom_enabled, bool):
                    raise ValueError("system_configs.monitor_organize.redundant_account_dirs.custom_enabled 必须为布尔值")
                incoming_obj = validate_account_redundant_settings(
                    db,
                    custom_enabled=raw_custom_enabled,
                    accounts=incoming_obj.get("accounts") if "accounts" in incoming_obj else {},
                    check_conflicts=True,
                )
                val_str = json.dumps(incoming_obj, ensure_ascii=False)
            if key in existing_sc:
                old_raw = existing_sc[key].config_json or ""
                final_val = val_str
                if isinstance(incoming_obj, (dict, list)):
                    was_encrypted = is_encrypted(old_raw)
                    old_plain = decrypt_secret(old_raw) if was_encrypted else old_raw
                    try:
                        old_obj = json.loads(old_plain) if old_plain else ({} if isinstance(incoming_obj, dict) else [])
                    except (TypeError, ValueError):
                        old_obj = {} if isinstance(incoming_obj, dict) else []
                    _validate_declarative_system_config_node(key, incoming_obj, old_obj)
                    if isinstance(incoming_obj, dict) and isinstance(old_obj, dict):
                        merged_obj = merge_preserved_secrets(incoming_obj, old_obj)
                        merged_json = json.dumps(merged_obj, ensure_ascii=False)
                        if merged_obj == old_obj:
                            diff["system_configs"]["unchanged"] += 1
                            continue
                        final_val = encrypt_secret(merged_json) if was_encrypted else merged_json
                else:
                    if val_str.strip().lower().startswith(("http://", "https://", "socks5://", "socks5h://")):
                        _validate_declarative_url_value(val_str, field_label=f"system_configs.{key}")
                if existing_sc[key].config_json != final_val:
                    diff["system_configs"]["update"] += 1
                    if key == "playback_accel_config":
                        accel_config_changed = True
                    if not dry_run:
                        existing_sc[key].config_json = final_val
                else:
                    diff["system_configs"]["unchanged"] += 1
            else:
                if isinstance(incoming_obj, (dict, list)):
                    _validate_declarative_system_config_node(key, incoming_obj, None)
                elif val_str.strip().lower().startswith(("http://", "https://", "socks5://", "socks5h://")):
                    _validate_declarative_url_value(val_str, field_label=f"system_configs.{key}")
                diff["system_configs"]["create"] += 1
                if key == "playback_accel_config":
                    accel_config_changed = True
                if not dry_run:
                    db.add(SystemConfig(config_key=key, config_json=val_str))

    # 0.5 v2.50.0 (M-19) / v2.60.3 (C-M3): DL302 / STRM / proxy_targets 全局配置（白名单导入 + 严格布尔/目标校验 + 保留脱敏密钥）
    dl302_changed = False
    dl302_proxy_changed = False
    if isinstance(config.get("dl302_settings"), dict):
        from app.services.dl302_settings import (
            get_or_create_dl302_setting,
            load_dl302_config,
            update_dl302_setting,
            validate_proxy_targets,
        )

        cur_dl = load_dl302_config(get_or_create_dl302_setting(db))
        incoming_dl: dict[str, object] = {}
        for dk in _DECLARATIVE_DL302_KEYS:
            if dk not in config["dl302_settings"]:
                continue
            val = config["dl302_settings"][dk]
            if dk in _DECLARATIVE_DL302_BOOL_KEYS:
                if not isinstance(val, bool):
                    raise ValueError(f"dl302_settings.{dk} 必须是布尔值 (true/false)")
            if dk == "copy_download_mode":
                if not isinstance(val, str) or val.strip() not in {"0", "1"}:
                    raise ValueError("dl302_settings.copy_download_mode 仅支持 '0' 或 '1'")
                val = val.strip()
            if dk == "dl2_url_token":
                if val is None or is_masked_secret_placeholder(val):
                    continue
            if dk == "proxy_url" and isinstance(val, str) and is_masked_secret_placeholder(val):
                continue
            if dk == "proxy_targets":
                if not isinstance(val, list):
                    raise ValueError("dl302_settings.proxy_targets 必须是数组")
                from app.core.errors import ApiError

                existing_targets = cur_dl.get("proxy_targets") if isinstance(cur_dl.get("proxy_targets"), list) else []
                existing_by_id = {
                    str(t.get("id") or "").strip(): t for t in existing_targets if isinstance(t, dict) and str(t.get("id") or "").strip()
                }
                existing_by_name = {
                    str(t.get("name") or "").strip(): t for t in existing_targets if isinstance(t, dict) and str(t.get("name") or "").strip()
                }
                prepared_targets: list[dict[str, Any]] = []
                for item_t in val:
                    if not isinstance(item_t, dict):
                        raise ValueError("dl302_settings.proxy_targets 每项必须是 JSON 对象")
                    t_copy = dict(item_t)
                    raw_turl = str(t_copy.get("target_url") or t_copy.get("url") or "").strip()
                    if raw_turl and ("***" in raw_turl):
                        tid = str(t_copy.get("id") or "").strip()
                        tname = str(t_copy.get("name") or "").strip()
                        prev = existing_by_id.get(tid) or existing_by_name.get(tname)
                        if isinstance(prev, dict) and str(prev.get("target_url") or "").strip():
                            t_copy["target_url"] = str(prev["target_url"]).strip()
                    prepared_targets.append(t_copy)
                try:
                    serialized_targets = validate_proxy_targets(prepared_targets)
                except ApiError as exc:
                    raise ValueError(exc.message) from exc
                val = json.loads(serialized_targets or "[]")
            if dk in {"strm_prefix_url", "proxy_url"} and isinstance(val, str) and val.strip():
                _validate_declarative_url_value(val, field_label=f"dl302_settings.{dk}")
            if dk == "strm_root_dir" and isinstance(val, str) and val.strip():
                validate_strm_root_path(val)
            if cur_dl.get(dk) != val:
                incoming_dl[dk] = val
        if incoming_dl:
            diff["dl302_settings"]["update"] = len(incoming_dl)
            dl302_changed = True
            dl302_proxy_changed = any(k in incoming_dl for k in ("proxy_targets", "intranet_cidrs", "strm_root_dir"))
            if not dry_run:
                update_dl302_setting(db, payload=incoming_dl)
        else:
            diff["dl302_settings"]["unchanged"] = 1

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
            changed = (
                row.dir_path != next_dir
                or row.account_name != next_account_name
                or str(getattr(row, "monitor_mode", "auto") or "auto") != next_mode
                or bool(row.enabled) != bool(item.get("enabled", True))
            )
            if changed:
                diff["monitor_sources"]["update"] += 1
                if not dry_run:
                    row.dir_path = next_dir
                    row.account_name = next_account_name
                    row.monitor_mode = next_mode
                    row.enabled = bool(item.get("enabled", True))
            else:
                diff["monitor_sources"]["unchanged"] += 1
        else:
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
                        enabled=bool(item.get("enabled", True)),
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
            changed = (
                row.target_root != target_root
                or row.mode != str(item.get("mode") or row.mode)
                or row.conflict_policy != str(item.get("conflict_policy") or row.conflict_policy or "skip")
                or row.dedupe_policy != str(item.get("dedupe_policy") or row.dedupe_policy or "off")
                or bool(row.enabled) != bool(item.get("enabled", True))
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
                    row.use_tmdb = bool(item.get("use_tmdb", True))
                    row.ai_enabled = bool(item.get("ai_enabled", True))
                    row.period_tag = bool(item.get("period_tag", True))
                    row.clean_empty_dirs = bool(item.get("clean_empty_dirs", False))
                    row.dedupe_policy = str(item.get("dedupe_policy") or row.dedupe_policy or "off")
                    row.move_sidecars = bool(item.get("move_sidecars", False))
                    row.post_actions_json = post_json
                    if "redundant_config" in item:
                        row.redundant_config = validated_rc
                    row.enabled = bool(item.get("enabled", True))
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
                    use_tmdb=bool(item.get("use_tmdb", True)),
                    ai_enabled=bool(item.get("ai_enabled", True)),
                    period_tag=bool(item.get("period_tag", True)),
                    clean_empty_dirs=bool(item.get("clean_empty_dirs", False)),
                    dedupe_policy=str(item.get("dedupe_policy") or "off"),
                    move_sidecars=bool(item.get("move_sidecars", False)),
                    post_actions_json=item.get("post_actions_json"),
                    redundant_config=validated_new_rc,
                    enabled=bool(item.get("enabled", True)),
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
        tenabled = bool(item.get("enabled", True))
        raw_tok = item.get("token")
        tok_valid = raw_tok if (isinstance(raw_tok, str) and raw_tok.strip() and not is_masked_secret_placeholder(raw_tok)) else None
        if tname in existing_targets:
            row = existing_targets[tname]
            if row.url and not is_same_origin(turl, row.url):
                for sf in ("token", "password", "secret", "api_key"):
                    existing_secret = getattr(row, sf, None)
                    if not (isinstance(existing_secret, str) and existing_secret.strip()):
                        continue
                    raw_sv = item.get(sf)
                    sv_valid = (
                        raw_sv.strip()
                        if (
                            isinstance(raw_sv, str)
                            and raw_sv.strip()
                            and not is_masked_secret_placeholder(raw_sv)
                            and "****" not in raw_sv
                        )
                        else None
                    )
                    if sv_valid is None:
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
                    in_extra_obj: Any = None
                    has_in_extra = False
                    if isinstance(item.get("extra_config"), (dict, list)):
                        in_extra_obj = item["extra_config"]
                        has_in_extra = True
                    elif isinstance(item.get("extra_config_json"), str) and item["extra_config_json"].strip():
                        try:
                            in_extra_obj = json.loads(item["extra_config_json"])
                            has_in_extra = isinstance(in_extra_obj, (dict, list))
                        except (TypeError, ValueError):
                            in_extra_obj = None
                    _assert_no_inherited_secrets_recursive(
                        prev_extra_obj,
                        in_extra_obj,
                        has_in_node=has_in_extra,
                        context_label=f"media_targets.{tname}.extra_config",
                    )
            next_extra_json = row.extra_config_json
            if "extra_config_json" in item and item["extra_config_json"] is not None:
                raw_ex = item["extra_config_json"]
                if isinstance(raw_ex, dict):
                    next_extra_json = json.dumps(raw_ex, ensure_ascii=False)
                elif isinstance(raw_ex, str) and not is_masked_secret_placeholder(raw_ex):
                    next_extra_json = raw_ex
            changed = (
                row.kind != tkind
                or row.url != turl
                or row.library_id_or_path != tlib
                or row.path_prefix != tprefix
                or row.extra_config_json != next_extra_json
                or bool(row.enabled) != tenabled
                or (tok_valid is not None and row.token != tok_valid)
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
                    if tok_valid is not None:
                        row.token = tok_valid
            else:
                diff["media_targets"]["unchanged"] += 1
        else:
            raw_ex_new = item.get("extra_config_json")
            new_extra_json = (
                json.dumps(raw_ex_new, ensure_ascii=False)
                if isinstance(raw_ex_new, dict)
                else (raw_ex_new if isinstance(raw_ex_new, str) and not is_masked_secret_placeholder(raw_ex_new) else None)
            )
            diff["media_targets"]["create"] += 1
            if not dry_run:
                db.add(
                    ExternalMediaTarget(
                        name=tname,
                        kind=tkind,
                        url=turl,
                        library_id_or_path=tlib,
                        path_prefix=tprefix,
                        extra_config_json=new_extra_json,
                        enabled=tenabled,
                        token=tok_valid,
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
            want = bool(item.get("enabled", False))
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
        # v2.50.0 (M-19): 导入生效后自动热同步监控源索引、本地实时监听、调度器与播放面缓存
        ms_changed = (diff["monitor_sources"]["create"] + diff["monitor_sources"]["update"]) > 0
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
    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "diff": diff,
        "applied": {} if dry_run else diff,
        "skipped_system_config_keys": skipped_system_config_keys,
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
    """v2.38.0 凭据硬化：include_secrets=False 时对临时快照副本全表脱敏，不触碰线上主库。"""
    cur = conn.cursor()
    tables = {row[0] for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

    def _table_cols(tbl: str) -> set[str]:
        return {str(r[1]) for r in cur.execute(f'PRAGMA table_info("{tbl}")').fetchall()}

    if "drive_accounts" in tables:
        rows = cur.execute("SELECT id, config_json FROM drive_accounts").fetchall()
        for acc_id, raw_cfg in rows:
            cleaned_cfg: dict[str, Any] = {}
            if raw_cfg:
                try:
                    parsed = json.loads(raw_cfg)
                    if isinstance(parsed, dict):
                        for k, v in parsed.items():
                            kl = str(k).lower()
                            if kl in _BACKUP_SECRET_CONFIG_KEYS or any(
                                w in kl for w in ("cookie", "password", "token", "secret", "authorization")
                            ):
                                continue
                            cleaned_cfg[k] = v
                except Exception as exc:
                    logger.debug("脱敏备份副本 drive_accounts.config_json 失败 id=%s err=%s", acc_id, exc)
            cur.execute(
                "UPDATE drive_accounts SET cookie = '', config_json = ? WHERE id = ?",
                (json.dumps(cleaned_cfg, ensure_ascii=False), acc_id),
            )
    if "drive_account_token_locks" in tables:
        cur.execute("DELETE FROM drive_account_token_locks")
    for mt_tbl in ("external_media_targets", "media_targets"):
        if mt_tbl in tables:
            cols = _table_cols(mt_tbl)
            sets = [f"{c} = ''" for c in ("token", "password", "secret", "api_key") if c in cols]
            if sets:
                cur.execute(f"UPDATE {mt_tbl} SET " + ", ".join(sets))
            if "extra_config_json" in cols:
                extra_rows = cur.execute(
                    f"SELECT id, extra_config_json FROM {mt_tbl} WHERE extra_config_json IS NOT NULL AND extra_config_json != ''"
                ).fetchall()
                for mt_id, raw_extra in extra_rows:
                    try:
                        parsed_extra = json.loads(raw_extra)
                        cleaned_extra = _redact_nested_secrets(parsed_extra)
                        cur.execute(
                            f"UPDATE {mt_tbl} SET extra_config_json = ? WHERE id = ?",
                            (json.dumps(cleaned_extra, ensure_ascii=False), mt_id),
                        )
                    except Exception as exc:
                        logger.debug("脱敏备份副本 %s.extra_config_json 失败 id=%s err=%s", mt_tbl, mt_id, exc)
                        cur.execute(f"UPDATE {mt_tbl} SET extra_config_json = '{{}}' WHERE id = ?", (mt_id,))
    if "notification_settings" in tables:
        cur.execute("UPDATE notification_settings SET config_json = '{}' WHERE config_json IS NOT NULL")
    if "system_configs" in tables:
        sc_rows = cur.execute("SELECT id, config_key, config_json FROM system_configs").fetchall()
        for sc_id, sc_key, sc_raw in sc_rows:
            if sc_raw is None:
                continue
            if is_encrypted(sc_raw):
                cur.execute("UPDATE system_configs SET config_json = '{}' WHERE id = ?", (sc_id,))
            else:
                redacted = _redact_system_config_value(str(sc_key or ""), str(sc_raw))
                cur.execute("UPDATE system_configs SET config_json = ? WHERE id = ?", (redacted, sc_id))
    if "users" in tables:
        cur.execute("UPDATE users SET hashed_password = ''")
    if "refresh_tokens" in tables:
        cur.execute("DELETE FROM refresh_tokens")
    if "workflows" in tables:
        cols = _table_cols("workflows")
        if "webhook_token" in cols:
            cur.execute("UPDATE workflows SET webhook_token = NULL WHERE webhook_token IS NOT NULL")
    if "push_subscriptions" in tables:
        cur.execute("DELETE FROM push_subscriptions")
    if "tmdb_settings" in tables:
        cur.execute("UPDATE tmdb_settings SET config_json = '{}' WHERE config_json IS NOT NULL")
    if "openlist_settings" in tables:
        cols = _table_cols("openlist_settings")
        if "token" in cols:
            cur.execute("UPDATE openlist_settings SET token = NULL WHERE token IS NOT NULL")
    if "resource_search_sources" in tables:
        rs_rows = cur.execute("SELECT id, config_json FROM resource_search_sources").fetchall()
        for rs_id, rs_raw in rs_rows:
            if not rs_raw:
                continue
            try:
                parsed = json.loads(rs_raw)
                cleaned = _redact_nested_secrets(parsed)
                cur.execute(
                    "UPDATE resource_search_sources SET config_json = ? WHERE id = ?",
                    (json.dumps(cleaned, ensure_ascii=False), rs_id),
                )
            except Exception as exc:
                logger.debug("脱敏备份副本 resource_search_sources 失败 id=%s err=%s", rs_id, exc)
                cur.execute("UPDATE resource_search_sources SET config_json = '{}' WHERE id = ?", (rs_id,))
    if "hdhive_accounts" in tables:
        cols = _table_cols("hdhive_accounts")
        sets = [f"{c} = NULL" for c in ("app_secret", "access_token", "refresh_token") if c in cols]
        if sets:
            cur.execute("UPDATE hdhive_accounts SET " + ", ".join(sets))
    for cfg_tbl in ("plugin_configs", "sync_plugin_configs", "subreq_channel_states"):
        if cfg_tbl in tables:
            cur.execute(f"UPDATE {cfg_tbl} SET config_json = '{{}}' WHERE config_json IS NOT NULL")
    if "subreq_requests" in tables:
        cols = _table_cols("subreq_requests")
        if "reply_token" in cols:
            cur.execute("UPDATE subreq_requests SET reply_token = NULL WHERE reply_token IS NOT NULL")
    if "dl302_settings" in tables:
        cols = _table_cols("dl302_settings")
        if "config_kv" in cols:
            from app.core.net_safety import mask_url_credentials
            from app.services.dl302_settings import (
                DL302_DL2_URL_TOKEN_KEY,
                DL302_PROXY_URL_KEY,
                parse_dl302_config_kv,
                serialize_dl302_config_kv,
            )

            dl_rows = cur.execute("SELECT id, config_kv FROM dl302_settings").fetchall()
            for dl_id, dl_kv in dl_rows:
                if not dl_kv:
                    continue
                kv_map = parse_dl302_config_kv(str(dl_kv))
                dirty_kv = False
                if DL302_DL2_URL_TOKEN_KEY in kv_map:
                    kv_map.pop(DL302_DL2_URL_TOKEN_KEY, None)
                    dirty_kv = True
                if DL302_PROXY_URL_KEY in kv_map:
                    raw_p = str(kv_map.get(DL302_PROXY_URL_KEY) or "")
                    if "@" in raw_p:
                        kv_map[DL302_PROXY_URL_KEY] = mask_url_credentials(raw_p)
                        dirty_kv = True
                if dirty_kv:
                    cur.execute(
                        "UPDATE dl302_settings SET config_kv = ? WHERE id = ?",
                        (serialize_dl302_config_kv(kv_map), dl_id),
                    )
    if "edge_gateway_nodes" in tables:
        cols = _table_cols("edge_gateway_nodes")
        edge_sets: list[str] = []
        if "secret_encrypted" in cols:
            edge_sets.append("secret_encrypted = ''")
        if "prev_secret_encrypted" in cols:
            edge_sets.append("prev_secret_encrypted = NULL")
        if "prev_secret_expires_at" in cols:
            edge_sets.append("prev_secret_expires_at = NULL")
        if edge_sets:
            cur.execute("UPDATE edge_gateway_nodes SET " + ", ".join(edge_sets))
    conn.commit()
    try:
        conn.execute("VACUUM")
    except Exception as exc:
        logger.debug("脱敏备份副本 VACUUM 略过: %s", exc)


def create_backup_snapshot(db: Session, *, tag: str | None = None, include_secrets: bool = False) -> dict[str, Any]:
    """创建一致性 ZIP 备份快照（默认 include_secrets=False 不含 secrets.json 与 cookie/token 凭据）。"""
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    clean_tag = re.sub(r"[^A-Za-z0-9_-]+", "", str(tag or "").strip())[:24]
    filename = f"cloudautostrm-backup-{ts}{('-' + clean_tag) if clean_tag else ''}.zip"
    target = backup_dir() / filename

    config_bytes = json.dumps(export_declarative_config(db, include_secrets=False), ensure_ascii=False, indent=2).encode("utf-8")
    checksums: dict[str, str] = {"config_export.json": _sha256_bytes(config_bytes)}
    included_files: list[str] = ["config_export.json"]

    sqlite_path = _resolve_sqlite_path()
    secrets_path = Path(settings.resolved_app_data_dir) / "secrets.json"

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_zip = Path(tmpdir) / filename
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("config_export.json", config_bytes)

            if sqlite_path is not None and sqlite_path.exists():
                snap_db = Path(tmpdir) / "database.sqlite3"
                src_conn = sqlite3.connect(str(sqlite_path))
                dst_conn = sqlite3.connect(str(snap_db))
                try:
                    src_conn.backup(dst_conn)
                    if not include_secrets:
                        _scrub_sqlite_snapshot_secrets(dst_conn)
                finally:
                    dst_conn.close()
                    src_conn.close()
                db_bytes = snap_db.read_bytes()
                zf.writestr("database.sqlite3", db_bytes)
                checksums["database.sqlite3"] = _sha256_bytes(db_bytes)
                included_files.append("database.sqlite3")

            if include_secrets and secrets_path.exists() and secrets_path.is_file():
                sec_bytes = secrets_path.read_bytes()
                zf.writestr("secrets.json", sec_bytes)
                checksums["secrets.json"] = _sha256_bytes(sec_bytes)
                included_files.append("secrets.json")

            all_archive_files = [*included_files, "manifest.json"]
            manifest = {
                "app": APP_BRAND,
                "version": APP_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "include_secrets": bool(include_secrets),
                "files": all_archive_files,
                "sha256": checksums,
            }
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))

        target.write_bytes(tmp_zip.read_bytes())
        try:
            os.chmod(target, 0o600)
        except OSError as exc:
            logger.debug("设置备份文件 600 权限略过: %s", exc)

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
            with zipfile.ZipFile(p, "r") as zf:
                archive_names = list(zf.namelist())
                if "manifest.json" in archive_names:
                    manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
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


def _inspect_sqlite_snapshot(db_bytes: bytes) -> dict[str, Any]:
    """校验备份包内 SQLite 快照完整性并统计核心业务表记录数。"""
    summary: dict[str, Any] = {
        "integrity_ok": False,
        "integrity_message": "",
        "size_bytes": len(db_bytes),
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
    with tempfile.TemporaryDirectory() as tmpdir:
        snap_path = Path(tmpdir) / "inspect.sqlite3"
        snap_path.write_bytes(db_bytes)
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


def restore_backup_snapshot(
    db: Session,
    filename: str,
    *,
    dry_run: bool = False,
    mode: str = "config_only",
    confirm: bool = False,
) -> dict[str, Any]:
    """R2-92: 校验备份清单 SHA256，显式支持 `config_only`（仅恢复 4 类配置）与 `full_database`（整库快照恢复）两种语义。"""
    norm_mode = str(mode or "config_only").strip().lower()
    if norm_mode not in {"config_only", "full_database"}:
        raise ValueError(f"不支持的恢复模式：{mode}（可选 config_only / full_database）")

    target = validate_backup_filename(filename)
    if not target.exists():
        raise FileNotFoundError(f"备份文件不存在：{filename}")

    db_bytes: bytes | None = None
    secrets_bytes: bytes | None = None
    with zipfile.ZipFile(target, "r") as zf:
        names = set(zf.namelist())
        if "manifest.json" not in names:
            raise ValueError("备份包缺少 manifest.json，拒绝恢复")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        expected_hashes = manifest.get("sha256") or {}
        for rel, exp in expected_hashes.items():
            if rel not in names:
                raise ValueError(f"备份包缺失文件：{rel}")
            actual = _sha256_bytes(zf.read(rel))
            if actual != exp:
                raise ValueError(f"备份文件校验失败（SHA256 不匹配）：{rel}")
        config_data = json.loads(zf.read("config_export.json").decode("utf-8")) if "config_export.json" in names else None
        if "database.sqlite3" in names:
            db_bytes = zf.read("database.sqlite3")
        if "secrets.json" in names:
            secrets_bytes = zf.read("secrets.json")

    has_db_snapshot = db_bytes is not None and len(db_bytes) > 0
    has_secrets = secrets_bytes is not None and len(secrets_bytes) > 0
    db_summary = _inspect_sqlite_snapshot(db_bytes) if has_db_snapshot and db_bytes is not None else None
    sqlite_target = _resolve_sqlite_path()
    can_full_restore = bool(has_db_snapshot and sqlite_target is not None and (db_summary or {}).get("integrity_ok"))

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
            "scope": "完整恢复包内 database.sqlite3（以及 secrets.json，若存在），覆盖全部任务、账号、订阅、日志与播放记录；恢复前会自动备份当前数据库，完成后建议重启容器。",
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
        vfiles = list(expected_hashes.keys())
        return {
            "ok": True,
            "dry_run": True,
            "filename": filename,
            "mode": norm_mode,
            "restore_mode": norm_mode,
            "has_database_snapshot": has_db_snapshot,
            "has_secrets": has_secrets,
            "can_full_database_restore": can_full_restore,
            "available_modes": mode_descriptions,
            "database_summary": db_summary,
            "files": vfiles,
            "verified_files": vfiles,
            "config_diff": preview.get("diff"),
            "skipped_system_config_keys": preview.get("skipped_system_config_keys") or [],
            "warning": (
                "整库快照恢复将覆盖当前 SQLite 数据库内全部业务数据，必须传入 confirm=true 执行"
                if norm_mode == "full_database"
                else f"当前为「仅恢复配置」模式（仅同步 {sections_count} 类声明式配置，不还原数据库任务/账号/日志）；如需整库还原请选择 mode=full_database"
            ),
        }

    if norm_mode == "full_database":
        if not confirm:
            raise ValueError("整库快照恢复属于高危覆盖操作，必须显式传入 confirm=true")
        if not has_db_snapshot or db_bytes is None:
            raise ValueError("该备份包不含 database.sqlite3 整库快照，无法执行整库恢复")
        if not (db_summary or {}).get("integrity_ok"):
            raise ValueError(f"备份包内 SQLite 快照完整性校验未通过：{(db_summary or {}).get('integrity_message')}")
        if sqlite_target is None:
            raise ValueError("当前部署未使用本地 SQLite 文件数据库，无法执行 SQLite 整库快照恢复")

        pre_backup = create_backup_snapshot(db, tag="pre-restore", include_secrets=True)
        try:
            db.commit()
        except Exception:
            db.rollback()
        # 释放当前 SQLAlchemy 连接池，再用 SQLite 在线 backup API 原子写回数据库文件
        bind_engine = db.get_bind()
        db.close()
        if hasattr(bind_engine, "dispose"):
            bind_engine.dispose()

        with tempfile.TemporaryDirectory() as tmpdir:
            src_path = Path(tmpdir) / "restore_source.sqlite3"
            src_path.write_bytes(db_bytes)
            src_conn = sqlite3.connect(str(src_path))
            dst_conn = sqlite3.connect(str(sqlite_target))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()

        restored_items = ["database.sqlite3"]
        if secrets_bytes is not None:
            secrets_path = Path(settings.resolved_app_data_dir) / "secrets.json"
            secrets_path.write_bytes(secrets_bytes)
            restored_items.append("secrets.json")

        operation_logs.write_operation_log(
            None,
            module="backup",
            action="snapshot_restore_full",
            status="success",
            target_type="backup",
            target_name=filename,
            summary=f"已完成整库快照恢复 {filename}（恢复前已自动留存 {pre_backup['filename']}，建议重启服务）",
            detail={
                "filename": filename,
                "mode": "full_database",
                "pre_backup": pre_backup["filename"],
                "restored": restored_items,
                "database_summary": db_summary,
            },
        )
        return {
            "ok": True,
            "dry_run": False,
            "mode": "full_database",
            "restore_mode": "full_database",
            "filename": filename,
            "safety_backup": pre_backup["filename"],
            "pre_restore_backup": pre_backup["filename"],
            "restored": restored_items,
            "database_summary": db_summary,
            "restart_recommended": True,
            "message": f"已完成整库快照恢复（{filename}），恢复前安全快照：{pre_backup['filename']}，建议重启容器以确保内存缓存同步",
        }

    pre_backup = create_backup_snapshot(db, tag="pre-restore", include_secrets=True)
    import_res = (
        import_declarative_config(
            db,
            config_data or {},
            dry_run=False,
            ignore_non_whitelisted_system_configs=True,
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
        "has_database_snapshot": has_db_snapshot,
        "safety_backup": pre_backup["filename"],
        "pre_restore_backup": pre_backup["filename"],
        "restored": ["config_export.json"],
        "config_diff": import_res.get("diff"),
        "skipped_system_config_keys": import_res.get("skipped_system_config_keys") or [],
        "message": f"已恢复 {sections_count} 类声明式配置（{filename}）；未覆盖数据库任务/账号/日志，如需整库还原请使用 mode=full_database",
    }


# ---------------------------------------------------------------- F-048 安全状态汇总


def get_security_status(db: Session) -> dict[str, Any]:
    accounts = list(db.scalars(select(DriveAccount)).all())
    encrypted_accounts = sum(1 for a in accounts if is_encrypted(a.cookie) or is_encrypted(a.config_json))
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
