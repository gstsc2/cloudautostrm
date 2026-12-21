from __future__ import annotations

import ast
import ipaddress
import json
import logging
import os
import re
import secrets
from pathlib import PurePosixPath
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.playback_contract import DEFAULT_GUANGYA_TRANSPORT, DEFAULT_PAN123_TRANSPORT
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount
from app.services.dl302_strm_parts.sidecar_policy import (
    DL302_STRM_MIRROR_SIDECARS_KEY, DL302_STRM_SIDECAR_MODE_KEY, DL302_STRM_SIDECAR_CATEGORIES,
    parse_strm_sidecar_categories, resolve_sidecar_mode, sidecar_scan_view, update_sidecar_mode,
)
from app.services.drive_accounts import serialize_drive_account

logger = logging.getLogger(__name__)


DL302_PROXY_URL_KEY = "ProxyURL"
DL302_PROXY_PATH_OFFSET_KEY = "ProxyPathOffset"
DL302_INTRANET_CIDRS_KEY = "IntranetCIDRs"
DL302_AUTO_BALANCE_KEY = "AutoBalance"
DL302_COPY_DOWNLOAD_MODE_KEY = "CopyDownloadMode"
DL302_STRM_ENABLED_KEY = "StrmEnabled"


def resolve_effective_strm_enabled() -> bool:
    """STRM 生成后端默认常开（忽略旧库历史落盘的 StrmEnabled=false，消除前端多余总开关）；
    后台自动写盘由「账号已配扫描路径 + 已配置访问前缀 URL」自然门控，
    仅在显式配置环境变量 STRM_ENABLED=0/false/no/off 时应急全局关闭。
    """
    raw = str(os.getenv("STRM_ENABLED", "") or "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    return True
DL302_STRM_MODE_KEY = "StrmMode"
DL302_STRM_LAYOUT_KEY = "StrmLayout"
DL302_STRM_ROOT_DIR_KEY = "StrmRootDir"
DL302_STRM_PREFIX_URL_KEY = "StrmPrefixURL"
DL302_STRM_INCLUDE_CAS_ROOT_KEY = "StrmIncludeCASRootDir"
DL302_STRM_EMBED_FID_ANCHOR_KEY = "StrmEmbedFidAnchor"


def resolve_effective_strm_embed_fid_anchor() -> bool:
    """独立模式内建默认开启防伪文件 ID 极速秒开锚点（新老用户统一生效，忽略旧版自动落库的 false）；
    仅在显式配置环境变量 STRM_EMBED_FID_ANCHOR=0/false/no/off 时应急关闭。
    """
    raw = str(os.getenv("STRM_EMBED_FID_ANCHOR", "") or "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    return True
DL302_STRM_SIDECAR_CATEGORIES_KEY = "StrmSidecarCategories"
DL302_STRM_SIDECAR_MAX_FILES_KEY = "StrmSidecarMaxFiles"
DL302_STRM_SIDECAR_OVERWRITE_KEY = "StrmSidecarOverwriteExisting"
DL302_STRM_AUTO_REFRESH_MEDIA_KEY = "StrmAutoRefreshMedia"
DL302_STRM_SOURCE_PRIORITY_KEY = "StrmSourcePriority"
DL302_CAS_ROOT_DIR_KEY = "CASRootDir"
DL302_CAS_WORKERS_KEY = "CASWorkers"
DL302_DL2_STRM_DRIVES_KEY = "Dl2StrmDrives"
DL302_DL2_ROUTE_STRATEGY_KEY = "Dl2RouteStrategy"
DL302_DL2_PREFER_CACHED_ACCOUNT_KEY = "Dl2PreferCachedAccount"
DL302_QUARK_DOWNLOAD_API_KEY = "QuarkDownloadAPI"
DL302_QUARK_INTRANET_TRANSPORT_KEY = "QuarkIntranetTransport"
DL302_PAN123_TRANSPORT_KEY = "Pan123Transport"
DL302_PAN123_EPHEMERAL_PLAY_MODE_KEY = "Pan123EphemeralPlayMode"
DL302_GUANGYA_TRANSPORT_KEY = "GuangyaTransport"
DL302_QUARK_PLAY_MODE_KEY = "QuarkPlayMode"
DL302_QUARK_WAN_STREAMING_KEY = "QuarkWanStreamingEnabled"
DL302_QUARK_LAN_QUALITY_KEY = "QuarkLanDefaultQuality"
DL302_QUARK_WAN_QUALITY_KEY = "QuarkWanDefaultQuality"
DL302_QUARK_STREAMING_FALLBACK_KEY = "QuarkStreamingFallback"
DL302_QUARK_M3U8_POLICY_KEY = "QuarkM3u8Policy"
DL302_DL2_URL_TOKEN_KEY = "Dl2UrlToken"
DL302_DL2_DEFAULT_MASTER_POLICY_KEY = "Dl2DefaultMasterPolicy"
DL302_DL2_STICKY_SCOPE_KEY = "Dl2StickyScope"
DL302_DL2_JIT_TIMEOUT_SEC_KEY = "Dl2JitTimeoutSec"
DL302_CROSS_DRIVE_OFFLOAD_MODE_KEY = "Dl2CrossDriveOffloadMode"
DL2_ROUTE_STRATEGIES = ("priority", "weighted_rr", "smart", "sticky_ip", "least_used", "auto")
DL2_MASTER_PLAYBACK_POLICIES = ("master_fallback_only", "master_storage_only", "master_active")
DL2_STICKY_SCOPES = ("auto", "client_ip", "client_ip_path", "device_id")
QUARK_DOWNLOAD_APIS = ("auto", "tv", "web")
QUARK_INTRANET_TRANSPORTS = ("auto", "redirect", "proxy")
PAN123_TRANSPORTS = ("redirect", "proxy", "wan_proxy")
PAN123_EPHEMERAL_PLAY_MODES = ("auto_on_50006", "always", "off")
GUANGYA_TRANSPORTS = ("auto", "redirect", "proxy")
QUARK_PLAY_MODES = ("all_streaming", "wan_streaming", "download")
QUARK_STREAMING_FALLBACKS = ("fallback_raw", "strict")
QUARK_M3U8_POLICIES = ("auto", "allow", "fallback_raw")
QUARK_STREAMING_QUALITIES = ("4k", "super", "high", "low")
_DL2_URL_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~-]{4,128}$")
DL2_STRM_DEFAULT_DRIVE_TYPES = ("cloud189", "115", "cloud139", "123pan", "aliyun", "quark", "uc", "guangya")
DL2_STRM_ALLOWED_DRIVE_TYPES = DL2_STRM_DEFAULT_DRIVE_TYPES + ("xunlei", "baidu")
DL302_ACCOUNT_LSDIR_CACHE_PATH_KEY = "lsdir_cache_path"
DL302_ACCOUNT_STATIC_LSDIR_CACHE_PATH_KEY = "static_lsdir_cache_path"
DL302_ACCOUNT_STRM_SCAN_PATH_KEY = "strm_scan_path"
DL302_ACCOUNT_STRM_OUTPUT_SUBDIR_KEY = "strm_output_subdir"
DL302_ACCOUNT_LEGACY_MEDIA_PATH_KEY = "302_path"
DL302_ACCOUNT_DEFAULT_TRANSFER_DIR_KEY = "default_transfer_dir"
DL302_ACCOUNT_DEFAULT_LIBRARY_ROOT_KEY = "default_library_root"
DL302_SUPPORTED_DRIVE_TYPES = ("115", "cloud189", "cloud139", "quark", "uc", "guangya")
DL302_OVERVIEW_DRIVE_TYPES = ("115", "cloud189", "cloud139", "quark", "uc", "guangya", "123pan", "aliyun")
DL302_STRM_MODES = ("auto", "independent")
DL302_STRM_LAYOUTS = ("account", "flat")
DL302_STRM_SOURCE_PRIORITIES = ("video_first", "cas_first")
DL302_DEFAULT_INTRANET_CIDRS = (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "127.0.0.0/8",
    "::1/128",
    "fc00::/7",
    "fe80::/10",
)


def generate_default_dl2_url_token() -> str:
    """生成 24 位 URL 安全随机防盗链 Token（仅在全新初始化创建 dl302_settings 记录时调用）。"""
    return secrets.token_urlsafe(18)[:24]


def get_dl302_setting_readonly(db: Session) -> DL302Setting | None:
    """只读查询 DL302Setting 记录，缺行时不触发隐式 INSERT（避免只读路径持写锁）。"""
    return db.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()


def get_or_create_dl302_setting(db: Session) -> DL302Setting:
    item = db.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
    if item is None:
        item = DL302Setting(
            config_kv=serialize_dl302_config_kv(
                {
                    DL302_INTRANET_CIDRS_KEY: ",".join(DL302_DEFAULT_INTRANET_CIDRS),
                    DL302_DL2_STRM_DRIVES_KEY: ",".join(DL2_STRM_DEFAULT_DRIVE_TYPES),
                    DL302_DL2_URL_TOKEN_KEY: generate_default_dl2_url_token(),
                    DL302_STRM_MODE_KEY: "independent",
                }
            )
        )
        db.add(item)
        db.flush()
    return item


def parse_dl302_config_kv(config_kv: str | None) -> dict[str, str]:
    data: dict[str, str] = {}
    for chunk in str(config_kv or "").split(";"):
        part = chunk.strip()
        if not part or "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip()
        if not key:
            continue
        data[key] = value.strip()
    return data


def serialize_dl302_config_kv(payload: dict[str, object]) -> str:
    parts: list[str] = []
    ordered_keys = (
        DL302_PROXY_URL_KEY,
        DL302_PROXY_PATH_OFFSET_KEY,
        DL302_INTRANET_CIDRS_KEY,
        DL302_AUTO_BALANCE_KEY,
        DL302_COPY_DOWNLOAD_MODE_KEY,
        DL302_STRM_ENABLED_KEY,
        DL302_STRM_MODE_KEY,
        DL302_STRM_LAYOUT_KEY,
        DL302_STRM_ROOT_DIR_KEY,
        DL302_STRM_PREFIX_URL_KEY,
        DL302_STRM_INCLUDE_CAS_ROOT_KEY,
        DL302_STRM_EMBED_FID_ANCHOR_KEY,
        DL302_STRM_SIDECAR_MODE_KEY,
        DL302_STRM_MIRROR_SIDECARS_KEY,
        DL302_STRM_SIDECAR_CATEGORIES_KEY,
        DL302_STRM_SIDECAR_MAX_FILES_KEY,
        DL302_STRM_SIDECAR_OVERWRITE_KEY,
        DL302_STRM_AUTO_REFRESH_MEDIA_KEY,
        DL302_STRM_SOURCE_PRIORITY_KEY,
        DL302_CAS_ROOT_DIR_KEY,
        DL302_CAS_WORKERS_KEY,
        DL302_DL2_STRM_DRIVES_KEY,
        DL302_DL2_ROUTE_STRATEGY_KEY,
        DL302_DL2_PREFER_CACHED_ACCOUNT_KEY,
        DL302_QUARK_DOWNLOAD_API_KEY,
        DL302_QUARK_INTRANET_TRANSPORT_KEY,
        DL302_PAN123_TRANSPORT_KEY,
        DL302_PAN123_EPHEMERAL_PLAY_MODE_KEY,
        DL302_GUANGYA_TRANSPORT_KEY,
        DL302_QUARK_PLAY_MODE_KEY,
        DL302_QUARK_WAN_STREAMING_KEY,
        DL302_QUARK_LAN_QUALITY_KEY,
        DL302_QUARK_WAN_QUALITY_KEY,
        DL302_QUARK_STREAMING_FALLBACK_KEY,
        DL302_QUARK_M3U8_POLICY_KEY,
        DL302_DL2_URL_TOKEN_KEY,
        DL302_DL2_DEFAULT_MASTER_POLICY_KEY,
        DL302_DL2_STICKY_SCOPE_KEY,
        DL302_DL2_JIT_TIMEOUT_SEC_KEY,
        DL302_CROSS_DRIVE_OFFLOAD_MODE_KEY,
    )
    seen: set[str] = set()
    for key in (*ordered_keys, *sorted(k for k in payload if isinstance(k, str) and k not in ordered_keys)):
        if key in seen or ";" in key or "=" in key:
            continue
        seen.add(key)
        value = payload.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text == "":
            continue
        parts.append(f"{key}={text}")
    return ";".join(parts)


def load_dl302_config(item: DL302Setting | None) -> dict[str, object]:
    payload = parse_dl302_config_kv(getattr(item, "config_kv", ""))
    offset_raw = str(payload.get(DL302_PROXY_PATH_OFFSET_KEY, "") or "").strip()
    try:
        proxy_path_offset = int(offset_raw) if offset_raw else -1
    except ValueError:
        proxy_path_offset = -1
    proxy_url = str(payload.get(DL302_PROXY_URL_KEY, "") or "").strip() or None
    intranet_cidrs = parse_intranet_cidrs(payload.get(DL302_INTRANET_CIDRS_KEY))
    auto_balance_raw = str(payload.get(DL302_AUTO_BALANCE_KEY, "") or "").strip().lower()
    auto_balance = auto_balance_raw in {"1", "true", "yes", "on"}
    copy_download_mode_raw = str(payload.get(DL302_COPY_DOWNLOAD_MODE_KEY, "") or "").strip()
    copy_download_mode = "1" if copy_download_mode_raw == "1" else "0"
    # 后端默认常开 STRM（忽略旧库历史 StrmEnabled=false，仅由 STRM_ENABLED=0 环境变量应急关闭）；
    # 后台自动写盘由「存在扫描路径账号 + 已配置访问前缀 URL」自然门控，避免纯追剧用户静默写盘
    strm_enabled = resolve_effective_strm_enabled()
    strm_mode = str(payload.get(DL302_STRM_MODE_KEY, "") or "").strip().lower() or ("independent" if item is None else "auto")
    if strm_mode not in DL302_STRM_MODES:
        strm_mode = "auto"
    strm_layout = str(payload.get(DL302_STRM_LAYOUT_KEY, "") or "").strip().lower() or "account"
    if strm_layout not in DL302_STRM_LAYOUTS:
        strm_layout = "account"
    strm_root_dir = normalize_strm_root_dir(payload.get(DL302_STRM_ROOT_DIR_KEY)) or "/strm"
    strm_prefix_url = normalize_prefix_url(payload.get(DL302_STRM_PREFIX_URL_KEY))
    strm_include_cas_root_raw = str(payload.get(DL302_STRM_INCLUDE_CAS_ROOT_KEY, "") or "").strip().lower()
    strm_include_cas_root = strm_include_cas_root_raw in {"1", "true", "yes", "on"}
    # 独立模式默认内建开启防伪文件 ID 秒开锚点（忽略旧版自动落库的 StrmEmbedFidAnchor=false，仅由环境变量 STRM_EMBED_FID_ANCHOR=0 应急关闭）
    strm_embed_fid_anchor = resolve_effective_strm_embed_fid_anchor()
    sidecar_mode = resolve_sidecar_mode(payload.get(DL302_STRM_SIDECAR_MODE_KEY), payload.get(DL302_STRM_MIRROR_SIDECARS_KEY))
    strm_sidecar_categories = parse_strm_sidecar_categories(payload.get(DL302_STRM_SIDECAR_CATEGORIES_KEY))
    strm_sidecar_max_files_raw = str(payload.get(DL302_STRM_SIDECAR_MAX_FILES_KEY, "") or "").strip()
    try:
        strm_sidecar_max_files = int(strm_sidecar_max_files_raw) if strm_sidecar_max_files_raw else 200
    except ValueError:
        strm_sidecar_max_files = 200
    strm_sidecar_max_files = max(10, min(2000, strm_sidecar_max_files))
    strm_sidecar_overwrite_raw = str(payload.get(DL302_STRM_SIDECAR_OVERWRITE_KEY, "") or "").strip().lower()
    strm_sidecar_overwrite_existing = strm_sidecar_overwrite_raw in {"1", "true", "yes", "on"}
    strm_auto_refresh_media_raw = str(payload.get(DL302_STRM_AUTO_REFRESH_MEDIA_KEY, "") or "").strip().lower()
    strm_auto_refresh_media = False if strm_auto_refresh_media_raw in {"0", "false", "no", "off"} else True
    strm_source_priority = str(payload.get(DL302_STRM_SOURCE_PRIORITY_KEY, "") or "").strip().lower() or "video_first"
    if strm_source_priority not in DL302_STRM_SOURCE_PRIORITIES:
        strm_source_priority = "video_first"
    cas_root_dir = normalize_cas_root_dir(payload.get(DL302_CAS_ROOT_DIR_KEY))
    cas_workers_raw = str(payload.get(DL302_CAS_WORKERS_KEY, "") or "").strip()
    try:
        cas_workers = int(cas_workers_raw) if cas_workers_raw else 4
    except ValueError:
        cas_workers = 4
    if cas_workers <= 0:
        cas_workers = 4
    dl2_strm_drives = parse_dl2_strm_drives(payload.get(DL302_DL2_STRM_DRIVES_KEY))
    dl2_route_strategy = str(payload.get(DL302_DL2_ROUTE_STRATEGY_KEY, "") or "").strip().lower() or "priority"
    def _enum(key: str, allowed: tuple[str, ...], default: str) -> str:
        val = str(payload.get(key, "") or "").strip().lower() or default
        return val if val in allowed else default

    dl2_route_strategy = _enum(DL302_DL2_ROUTE_STRATEGY_KEY, DL2_ROUTE_STRATEGIES, "priority")
    prefer_cached_raw = str(payload.get(DL302_DL2_PREFER_CACHED_ACCOUNT_KEY, "") or "").strip().lower()
    dl2_prefer_cached_account = False if prefer_cached_raw in {"0", "false", "no", "off"} else True
    quark_download_api = _enum(DL302_QUARK_DOWNLOAD_API_KEY, QUARK_DOWNLOAD_APIS, "auto")
    quark_intranet_transport = _enum(DL302_QUARK_INTRANET_TRANSPORT_KEY, QUARK_INTRANET_TRANSPORTS, "auto")
    pan123_transport = _enum(DL302_PAN123_TRANSPORT_KEY, PAN123_TRANSPORTS, DEFAULT_PAN123_TRANSPORT)
    pan123_ephemeral_play_mode = _enum(DL302_PAN123_EPHEMERAL_PLAY_MODE_KEY, PAN123_EPHEMERAL_PLAY_MODES, "off")
    guangya_transport = _enum(DL302_GUANGYA_TRANSPORT_KEY, GUANGYA_TRANSPORTS, DEFAULT_GUANGYA_TRANSPORT)
    quark_wan_raw = str(payload.get(DL302_QUARK_WAN_STREAMING_KEY, "") or "").strip().lower()
    quark_wan_streaming_enabled = quark_wan_raw in {"1", "true", "yes", "on"}
    quark_play_mode = str(payload.get(DL302_QUARK_PLAY_MODE_KEY, "") or "").strip().lower()
    if quark_play_mode not in QUARK_PLAY_MODES:
        quark_play_mode = "wan_streaming" if quark_wan_streaming_enabled else "download"
    if quark_play_mode in {"all_streaming", "wan_streaming"}:
        quark_wan_streaming_enabled = True
    quark_lan_default_quality = _enum(DL302_QUARK_LAN_QUALITY_KEY, QUARK_STREAMING_QUALITIES, "4k")
    quark_wan_default_quality = _enum(DL302_QUARK_WAN_QUALITY_KEY, QUARK_STREAMING_QUALITIES, "super")
    quark_streaming_fallback = _enum(DL302_QUARK_STREAMING_FALLBACK_KEY, QUARK_STREAMING_FALLBACKS, "fallback_raw")
    quark_m3u8_policy = _enum(DL302_QUARK_M3U8_POLICY_KEY, QUARK_M3U8_POLICIES, "auto")
    dl2_url_token = str(payload.get(DL302_DL2_URL_TOKEN_KEY, "") or "").strip()
    dl2_default_master_policy = str(payload.get(DL302_DL2_DEFAULT_MASTER_POLICY_KEY, "") or "").strip().lower() or "master_fallback_only"
    if dl2_default_master_policy not in DL2_MASTER_PLAYBACK_POLICIES:
        dl2_default_master_policy = "master_fallback_only"
    dl2_sticky_scope = str(payload.get(DL302_DL2_STICKY_SCOPE_KEY, "") or "").strip().lower() or "auto"
    if dl2_sticky_scope not in DL2_STICKY_SCOPES:
        dl2_sticky_scope = "auto"
    raw_jit_t = str(payload.get(DL302_DL2_JIT_TIMEOUT_SEC_KEY, "") or "").strip()
    try:
        dl2_jit_timeout_sec = max(3, min(30, int(raw_jit_t))) if raw_jit_t else 10
    except ValueError:
        dl2_jit_timeout_sec = 10
    return {
        "proxy_url": proxy_url,
        "proxy_path_offset": proxy_path_offset,
        "intranet_cidrs": intranet_cidrs,
        "auto_balance": auto_balance,
        "copy_download_mode": copy_download_mode,
        "strm_enabled": strm_enabled,
        "strm_mode": strm_mode,
        "strm_layout": strm_layout,
        "strm_root_dir": strm_root_dir,
        "strm_prefix_url": strm_prefix_url,
        "strm_include_cas_root_dir": strm_include_cas_root,
        "strm_embed_fid_anchor": strm_embed_fid_anchor,
        "strm_sidecar_mode": sidecar_mode,
        "strm_mirror_sidecars": sidecar_mode != "off",
        "strm_sidecar_categories": strm_sidecar_categories,
        "strm_sidecar_max_files": strm_sidecar_max_files,
        "strm_sidecar_overwrite_existing": strm_sidecar_overwrite_existing,
        "strm_auto_refresh_media": strm_auto_refresh_media,
        "strm_source_priority": strm_source_priority,
        "cas_root_dir": cas_root_dir,
        "cas_workers": cas_workers,
        "dl2_strm_drives": dl2_strm_drives,
        "dl2_route_strategy": dl2_route_strategy,
        "dl2_prefer_cached_account": dl2_prefer_cached_account,
        "quark_download_api": quark_download_api,
        "quark_intranet_transport": quark_intranet_transport,
        "pan123_transport": pan123_transport,
        "pan123_ephemeral_play_mode": pan123_ephemeral_play_mode,
        "guangya_transport": guangya_transport,
        "quark_play_mode": quark_play_mode,
        "quark_wan_streaming_enabled": quark_wan_streaming_enabled,
        "quark_lan_default_quality": quark_lan_default_quality,
        "quark_wan_default_quality": quark_wan_default_quality,
        "quark_streaming_fallback": quark_streaming_fallback,
        "quark_m3u8_policy": quark_m3u8_policy,
        "dl2_url_token": dl2_url_token,
        "dl2_default_master_policy": dl2_default_master_policy,
        "dl2_sticky_scope": dl2_sticky_scope,
        "dl2_jit_timeout_sec": dl2_jit_timeout_sec,
        "proxy_targets": parse_proxy_targets_json(getattr(item, "proxy_targets_json", None)),
    }


def parse_dl2_strm_drives(raw: object) -> list[str]:
    """解析启用 /dl2/ 生成 STRM 的网盘类型，未配置时保留原有 8 盘。"""
    if raw is None:
        return list(DL2_STRM_DEFAULT_DRIVE_TYPES)
    if isinstance(raw, str):
        text = raw.strip()
        if text == "":
            return list(DL2_STRM_DEFAULT_DRIVE_TYPES)
        if text.lower() in {"none", "off", "false", "-"}:
            return []
        items = [part.strip() for part in text.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(part or "").strip() for part in raw]
    else:
        return list(DL2_STRM_DEFAULT_DRIVE_TYPES)
    alias_map = {"189": "cloud189", "139": "cloud139", "123": "123pan", "ali": "aliyun"}
    out: list[str] = []
    for item in items:
        if not item:
            continue
        norm = alias_map.get(item.lower(), item.lower())
        if norm in DL2_STRM_ALLOWED_DRIVE_TYPES and norm not in out:
            out.append(norm)
    return out


def validate_proxy_url(value: str | None) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise bad_request("DL302_PROXY_URL_INVALID", "ProxyURL 必须是合法的 http/https 地址")
    return text


DL302_PROXY_TARGET_TYPES = ("fnos", "emby", "jellyfin", "generic")


def _parse_proxy_bool_lenient(raw: object, *, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in {"1", "true", "yes", "on"}:
            return True
        if low in {"0", "false", "no", "off", ""}:
            return False
    return default


def _parse_proxy_bool_strict(raw: object, *, field_name: str, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    raise bad_request("VALIDATION_ERROR", f"反代目标字段 {field_name} 必须为布尔值")


def parse_proxy_targets_json(raw: str | None) -> list[dict]:
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        items = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        logger.debug("dl302_settings: 解析 JSON 列表失败: %s", exc)
        return []
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        target_id = str(item.get("id") or "").strip()
        if not target_id:
            continue
        target_type = str(item.get("type") or "generic").strip()
        rewrite_playback_info = _parse_proxy_bool_lenient(item.get("rewrite_playback_info"), default=True)
        raw_bypass_intranet = item.get("bypass_intranet")
        bypass_intranet = _parse_proxy_bool_lenient(raw_bypass_intranet, default=False)
        block_download_endpoints = _parse_proxy_bool_lenient(item.get("block_download_endpoints"), default=False)
        raw_bypass_cidrs = item.get("bypass_cidrs")
        bypass_cidrs: list[str] = []
        if isinstance(raw_bypass_cidrs, (list, tuple)):
            bypass_cidrs = [str(c or "").strip() for c in raw_bypass_cidrs if str(c or "").strip()]
        elif isinstance(raw_bypass_cidrs, str) and raw_bypass_cidrs.strip():
            bypass_cidrs = [
                c.strip()
                for c in raw_bypass_cidrs.replace("\r\n", "\n").replace("\n", ",").split(",")
                if c.strip()
            ]
        out.append({
            "id": target_id,
            "ws_insecure_skip_verify": item.get("ws_insecure_skip_verify") is True,
            "media_account_id": int(item.get("media_account_id") or 0), "media_drive_type": str(item.get("media_drive_type") or ""),
            "name": str(item.get("name") or "").strip(),
            "type": target_type,
            "target_url": str(item.get("target_url") or item.get("url") or "").strip(),
            "listen_addr": _normalize_proxy_listen_addr(item.get("listen_addr"), item.get("listen_port")),
            "path_offset": int(item.get("path_offset") or 0),
            "strm_path_map": str(item.get("strm_path_map") or "").strip(),
            "rewrite_playback_info": rewrite_playback_info,
            "bypass_intranet": bypass_intranet,
            "bypass_cidrs": bypass_cidrs,
            "block_download_endpoints": block_download_endpoints,
            "enabled": bool(item.get("enabled", True)),
        })
    return out


def validate_proxy_targets(targets: list[dict] | None) -> str | None:
    """Validate and serialize proxy targets to JSON string."""
    if targets is None:
        return None
    if not targets:
        return "[]"
    import uuid as uuid_mod
    seen_addrs: set[str] = set()
    out: list[dict] = []
    for item in targets:
        if not isinstance(item, dict):
            raise bad_request("VALIDATION_ERROR", "反代目标配置项必须是 JSON 对象")
        target_id = str(item.get("id") or "").strip()
        if not target_id:
            target_id = str(uuid_mod.uuid4())
        name = str(item.get("name") or "").strip()
        if not name:
            raise bad_request("DL302_PROXY_TARGET_NAME_EMPTY", "反代目标名称不能为空")
        target_type = str(item.get("type") or "generic").strip().lower()
        if target_type not in DL302_PROXY_TARGET_TYPES:
            raise bad_request("DL302_PROXY_TARGET_TYPE_INVALID", f"反代目标类型不合法: {target_type}")
        enabled = _parse_proxy_bool_strict(item.get("enabled"), field_name="enabled", default=True)
        target_url = str(item.get("target_url") or item.get("url") or "").strip()
        if enabled and not target_url:
            raise bad_request("DL302_PROXY_TARGET_URL_INVALID", "启用反代目标时目标地址不能为空")
        if target_url:
            from app.core.net_safety import validate_outbound_url

            parsed = urlparse(target_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise bad_request("DL302_PROXY_TARGET_URL_INVALID", f"反代目标地址不合法: {target_url}")
            try:
                validate_outbound_url(target_url, allow_private_networks=True, allow_loopback=False)
            except ValueError as exc:
                raise bad_request("DL302_PROXY_TARGET_URL_INVALID", f"反代目标地址不合法: {exc}") from exc
            t_host = (parsed.hostname or "").strip().lower().rstrip(".")
            if t_host in {"127.0.0.1", "localhost", "::1", "0.0.0.0", "host.docker.internal"}:
                raise bad_request("DL302_PROXY_TARGET_URL_INVALID", f"安全限制：反代目标禁止指向本机内部后端服务 ({target_url})")
        listen_addr = _normalize_proxy_listen_addr(item.get("listen_addr"), item.get("listen_port"))
        if not listen_addr:
            raise bad_request("DL302_PROXY_TARGET_LISTEN_ADDR_EMPTY", "反代目标监听地址不能为空")
        if listen_addr.isdigit():
            listen_addr = ":" + listen_addr
        elif not listen_addr.startswith(":") and ":" not in listen_addr:
            listen_addr = ":" + listen_addr
        _validate_proxy_target_listen_addr(listen_addr)
        if listen_addr in seen_addrs:
            raise bad_request("DL302_PROXY_TARGET_LISTEN_ADDR_DUPLICATE", f"反代目标监听地址重复: {listen_addr}")
        seen_addrs.add(listen_addr)
        path_offset = int(item.get("path_offset") or 0)
        strm_path_map = str(item.get("strm_path_map") or "").strip()
        if len(strm_path_map) > 2000:
            raise bad_request("VALIDATION_ERROR", "STRM 路径映射长度不能超过 2000 字符")
        rewrite_playback_info = _parse_proxy_bool_strict(item.get("rewrite_playback_info"), field_name="rewrite_playback_info", default=True)
        raw_bypass_intranet = item.get("bypass_intranet")
        bypass_intranet = _parse_proxy_bool_strict(raw_bypass_intranet, field_name="bypass_intranet", default=False)
        block_download_endpoints = _parse_proxy_bool_strict(
            item.get("block_download_endpoints"), field_name="block_download_endpoints", default=False
        )
        raw_bypass_cidrs = item.get("bypass_cidrs")
        bypass_cidrs_raw: list[str] = []
        if isinstance(raw_bypass_cidrs, (list, tuple)):
            bypass_cidrs_raw = [str(c or "").strip() for c in raw_bypass_cidrs if str(c or "").strip()]
        elif isinstance(raw_bypass_cidrs, str) and raw_bypass_cidrs.strip():
            bypass_cidrs_raw = [
                c.strip()
                for c in raw_bypass_cidrs.replace("\r\n", "\n").replace("\n", ",").split(",")
                if c.strip()
            ]
        bypass_cidrs: list[str] = []
        seen_cidrs: set[str] = set()
        for cidr_item in bypass_cidrs_raw:
            try:
                norm_net = str(ipaddress.ip_network(cidr_item, strict=False))
            except ValueError as exc:
                raise bad_request("VALIDATION_ERROR", f"反代旁路 CIDR 不合法: {cidr_item}") from exc
            if norm_net not in seen_cidrs:
                seen_cidrs.add(norm_net)
                bypass_cidrs.append(norm_net)
        out.append({
            "id": target_id,
            "ws_insecure_skip_verify": item.get("ws_insecure_skip_verify") is True,
            "media_account_id": int(item.get("media_account_id") or 0), "media_drive_type": str(item.get("media_drive_type") or ""),
            "name": name,
            "type": target_type,
            "target_url": target_url,
            "listen_addr": listen_addr,
            "path_offset": path_offset,
            "strm_path_map": strm_path_map,
            "rewrite_playback_info": rewrite_playback_info,
            "bypass_intranet": bypass_intranet,
            "bypass_cidrs": bypass_cidrs,
            "block_download_endpoints": block_download_endpoints,
            "enabled": enabled,
        })
    return json.dumps(out, ensure_ascii=False)


def validate_strm_sidecar_categories(value: object) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        parts = [str(v or "").strip().lower() for v in value]
    else:
        parts = [chunk.strip().lower() for chunk in str(value or "").replace(";", ",").split(",")]
    picked = {p for p in parts if p in DL302_STRM_SIDECAR_CATEGORIES}
    invalid = [p for p in parts if p and p not in DL302_STRM_SIDECAR_CATEGORIES]
    if invalid:
        raise bad_request("VALIDATION_ERROR", f"伴随文件类型不合法: {', '.join(invalid)}")
    if not picked:
        raise bad_request("VALIDATION_ERROR", "请至少选择一种伴随文件类型（外挂字幕 / NFO / 海报封面）")
    return [c for c in DL302_STRM_SIDECAR_CATEGORIES if c in picked]


def validate_strm_sidecar_max_files(value: object) -> int:
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise bad_request("VALIDATION_ERROR", "单批最多镜像文件数必须为 10–2000 之间的整数") from exc
    if parsed < 10 or parsed > 2000:
        raise bad_request("VALIDATION_ERROR", "单批最多镜像文件数必须在 10–2000 之间")
    return parsed


def _intranet_network(raw):
    network = ipaddress.ip_network(raw, strict=False)
    for block in (*DL302_DEFAULT_INTRANET_CIDRS, "169.254.0.0/16"):
        allowed = ipaddress.ip_network(block)
        if allowed.version == network.version and network.subnet_of(allowed):
            return network
    raise ValueError("网段不属于私有、回环或链路本地地址")


def parse_intranet_cidrs(value: object) -> list[str]:
    parts = value if isinstance(value, (list, tuple, set)) else str(value or "").replace("\n", ",").split(",")
    out = []
    for part in parts:
        if not str(part).strip():
            continue
        try:
            cidr = str(_intranet_network(str(part).strip()))
        except ValueError as exc:
            logger.debug("dl302_settings: 忽略非法 CIDR %r: %s", part, exc)
            continue
        if cidr not in out:
            out.append(cidr)
    return out or list(DL302_DEFAULT_INTRANET_CIDRS)


def validate_intranet_cidrs(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [chunk.strip() for chunk in value.replace("\r\n", "\n").replace("\n", ",").split(",")]
    else:
        try:
            items = [str(v).strip() for v in list(value)]  # type: ignore[arg-type]
        except TypeError:
            raise bad_request("DL302_INTRANET_CIDRS_INVALID", "内网网段必须是 CIDR 列表")
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not item:
            continue
        try:
            net = _intranet_network(item)
        except ValueError as exc:
            raise bad_request("DL302_INTRANET_CIDRS_INVALID", f"CIDR 无效：{item}") from exc
        cidr = str(net)
        if cidr in seen:
            continue
        seen.add(cidr)
        out.append(cidr)
    return out


def normalize_prefix_url(value: object) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return text.rstrip("/")


def validate_strm_mode(value: object) -> str:
    text = str(value or "").strip().lower() or "auto"
    if text not in DL302_STRM_MODES:
        raise bad_request("DL302_STRM_MODE_INVALID", "STRM 模式仅支持 auto 或 independent")
    return text


def validate_strm_layout(value: object) -> str:
    text = str(value or "").strip().lower() or "account"
    if text not in DL302_STRM_LAYOUTS:
        raise bad_request("DL302_STRM_LAYOUT_INVALID", "STRM 目录结构仅支持 account 或 flat")
    return text


def validate_strm_source_priority(value: object) -> str:
    text = str(value or "").strip().lower() or "video_first"
    if text not in DL302_STRM_SOURCE_PRIORITIES:
        raise bad_request("DL302_STRM_SOURCE_PRIORITY_INVALID", "STRM 源优先级仅支持 video_first 或 cas_first")
    return text


def normalize_strm_root_dir(value: object) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return text.rstrip("/") or "/"


def normalize_cas_root_dir(value: object) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if not text.startswith("/"):
        text = "/" + text.lstrip("/")
    try:
        path = str(PurePosixPath(text))
    except Exception as exc:
        logger.debug("dl302_settings: 路径规范化失败 %r: %s", text, exc)
        return None
    return path.rstrip("/") or "/"


def validate_cas_root_dir(value: object) -> str:
    text = normalize_cas_root_dir(value)
    if not text or not text.startswith("/"):
        raise bad_request("DL302_CAS_ROOT_DIR_INVALID", "CASRootDir 必须是绝对路径")
    return text.rstrip("/") or "/"


def validate_cas_workers(value: object) -> int:
    try:
        workers = int(value)
    except (TypeError, ValueError) as exc:
        raise bad_request("DL302_CAS_WORKERS_INVALID", "CAS workers 必须是正整数") from exc
    if workers <= 0:
        raise bad_request("DL302_CAS_WORKERS_INVALID", "CAS workers 必须是正整数")
    return workers


def _normalize_account_posix_path(value: object) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        path = str(PurePosixPath(text))
    except Exception as exc:
        logger.debug("dl302_settings: 路径规范化失败 %r: %s", text, exc)
        return None
    if not path.startswith("/"):
        path = "/" + path.lstrip("/")
    return path.rstrip("/") or "/"


def _coerce_list_literal(value: object) -> object:
    """R2-158：F-110 早期把多根目录写成了 Python 列表的字面量字符串（如 "['/媒体库', '/转存目录']"），
    被下游按逗号切分后变成 /['/媒体库' 这类垃圾路径。这里先尝试按 JSON / Python 字面量还原成 list。"""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text or text[0] not in "[(":
        return value
    parsed: object
    try:
        parsed = json.loads(text)
    except Exception:
        try:
            parsed = ast.literal_eval(text)
        except Exception:
            return value
    if isinstance(parsed, (list, tuple, set)):
        return list(parsed)
    return value


def normalize_account_posix_paths(value: object) -> list[str]:
    value = _coerce_list_literal(value)
    if isinstance(value, (list, tuple, set)):
        raw_values: list[str] = []
        for item in value:
            raw_values.extend(re.split(r"[\r\n,;，；]+", str(item or "")))
    else:
        raw_values = re.split(r"[\r\n,;，；]+", str(value or ""))
    paths: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        path = _normalize_account_posix_path(raw)
        if not path or path in seen:
            continue
        seen.add(path)
        paths.append(path)
    return paths


_normalize_account_posix_paths = normalize_account_posix_paths


def validate_non_overlapping_sync_roots(paths: list[str]) -> list[str]:
    """F-110 死线①：多同步根目录不得互相包含（如 /媒体库 与 /媒体库/电影 同时配 → 拒绝）。"""
    normalized = normalize_account_posix_paths(paths)
    for i, a in enumerate(normalized):
        for b in normalized[i + 1 :]:
            a_is_parent = a == "/" or b.startswith(f"{a.rstrip('/')}/")
            b_is_parent = b == "/" or a.startswith(f"{b.rstrip('/')}/")
            if a_is_parent or b_is_parent:
                raise ValueError(f"同步根目录不得互相包含：{a} 与 {b}")
    return normalized


def _load_drive_account_config(account: DriveAccount) -> dict[str, object]:
    payload = str(getattr(account, "config_json", "") or "").strip()
    if not payload:
        return {}
    try:
        data = json.loads(payload)
    except Exception as exc:
        logger.debug("dl302_settings: 解析配置 JSON 失败: %s", exc)
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def _extract_explicit_dl302_cache_base_paths(data: dict[str, object]) -> list[str]:
    raw = data.get(DL302_ACCOUNT_LSDIR_CACHE_PATH_KEY)
    if raw is None or (isinstance(raw, str) and not raw.strip()) or (isinstance(raw, list) and not raw):
        raw = data.get(DL302_ACCOUNT_LEGACY_MEDIA_PATH_KEY)
    return _normalize_account_posix_paths(raw)


def extract_dl302_cache_base_paths(account: DriveAccount) -> list[str]:
    """F-110 / v2.45.5 / M-10: 提取账号动态同步根目录（优先复用预解密 AccountPlayMeta.cache_base_paths）；显式留空时自动回退至 default_transfer_dir。"""
    pre_paths = getattr(account, "cache_base_paths", None)
    if isinstance(pre_paths, (list, tuple)):
        return [str(p) for p in pre_paths if str(p or "").strip()]
    data = _load_drive_account_config(account)
    explicit = _extract_explicit_dl302_cache_base_paths(data)
    if explicit:
        return explicit
    transfer_dir = _normalize_account_posix_path(data.get(DL302_ACCOUNT_DEFAULT_TRANSFER_DIR_KEY))
    if transfer_dir:
        return [transfer_dir]
    return []


def extract_dl302_cache_base_path(account: DriveAccount) -> str | None:
    paths = extract_dl302_cache_base_paths(account)
    return paths[0] if paths else None


def extract_dl302_static_cache_base_path(account: DriveAccount) -> str | None:
    """提取账号静态缓存大库根目录；显式留空时自动回退至 default_library_root（不覆写已显式纳入动态缓存的路径）。"""
    data = _load_drive_account_config(account)
    explicit_static = _normalize_account_posix_path(data.get(DL302_ACCOUNT_STATIC_LSDIR_CACHE_PATH_KEY))
    if explicit_static:
        return explicit_static
    library_root = _normalize_account_posix_path(data.get(DL302_ACCOUNT_DEFAULT_LIBRARY_ROOT_KEY))
    if not library_root:
        return None
    explicit_dynamic = _extract_explicit_dl302_cache_base_paths(data)
    if explicit_dynamic and any(
        library_root == base or base == "/" or library_root.startswith(f"{base.rstrip('/')}/")
        for base in explicit_dynamic
    ):
        return None
    return library_root


def extract_dl302_lsdir_scan_scope(account: DriveAccount) -> dict[str, object]:
    cache_base_paths = extract_dl302_cache_base_paths(account)
    cache_base_path = cache_base_paths[0] if cache_base_paths else None
    static_cache_base_path = extract_dl302_static_cache_base_path(account)
    static_within_cache = False
    if cache_base_paths and static_cache_base_path:
        static_within_cache = any(
            static_cache_base_path == base
            or base == "/"
            or static_cache_base_path.startswith(f"{base.rstrip('/')}/")
            for base in cache_base_paths
        )
    return {
        "cache_base_path": cache_base_path,
        "cache_base_paths": cache_base_paths,
        "static_cache_base_path": static_cache_base_path,
        "static_within_cache": static_within_cache,
    }


def build_dl302_static_lsdir_signature(account: DriveAccount) -> str | None:
    static_path = extract_dl302_static_cache_base_path(account)
    if not static_path:
        return None
    account_id = int(getattr(account, "id", 0) or 0)
    drive_type = str(getattr(account, "drive_type", "") or "").strip().lower()
    return f"{account_id}:{drive_type}:{static_path}"


def extract_dl302_strm_scan_base_paths(account: DriveAccount) -> list[str]:
    """提取 STRM/CAS 扫描根目录：优先复用 AccountPlayMeta 预解析结果，再回退显式 strm_scan_path → default_library_root → static → 动态缓存 → 旧 302_path。"""
    if view := sidecar_scan_view(account):
        return [view[1]]
    prebuilt = getattr(account, "strm_scan_base_paths", None)
    if isinstance(prebuilt, (list, tuple)):
        return [str(p) for p in prebuilt if str(p or "").strip()]
    data = _load_drive_account_config(account)
    paths = _normalize_account_posix_paths(data.get(DL302_ACCOUNT_STRM_SCAN_PATH_KEY))
    if paths:
        return paths
    library_root = _normalize_account_posix_path(data.get(DL302_ACCOUNT_DEFAULT_LIBRARY_ROOT_KEY))
    if library_root:
        return [library_root]
    static_path = _normalize_account_posix_path(data.get(DL302_ACCOUNT_STATIC_LSDIR_CACHE_PATH_KEY))
    if static_path:
        return [static_path]
    cache_base_paths = extract_dl302_cache_base_paths(account)
    if cache_base_paths:
        return cache_base_paths
    legacy_paths = _normalize_account_posix_paths(data.get(DL302_ACCOUNT_LEGACY_MEDIA_PATH_KEY))
    if legacy_paths:
        return legacy_paths
    return []


def extract_dl302_strm_scan_base_path(account: DriveAccount) -> str | None:
    paths = extract_dl302_strm_scan_base_paths(account)
    if not paths:
        return None
    return paths[0]


_STRM_OUTPUT_SUBDIR_INVALID_CHARS_RE = re.compile(r'[\x00-\x1f<>:"|?*]')
_STRM_OUTPUT_SUBDIR_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def validate_strm_output_subdir(raw: object) -> str:
    """校验并规范化账号级本地 STRM 输出相对子目录（如 `video` 或 `123/video`，留空返回空串）。

    安全边界：
    - 仅允许相对子路径（自动去除首尾 `/` 与 `\\`）；
    - 严禁 `..` / `.` 路径穿越段、Windows 盘符与非法文件名字符。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    norm = text.replace("\\", "/")
    if _STRM_OUTPUT_SUBDIR_WIN_DRIVE_RE.match(norm):
        raise ValueError("STRM 输出子目录仅支持相对子目录（如 video 或 123/video），禁止填写盘符路径")
    if _STRM_OUTPUT_SUBDIR_INVALID_CHARS_RE.search(norm):
        raise ValueError("STRM 输出子目录包含非法字符（不允许 <>:\"|?* 或控制字符）")
    raw_parts = [p for p in norm.strip("/").split("/") if p != ""]
    if not raw_parts:
        return ""
    cleaned: list[str] = []
    for seg in raw_parts:
        s = seg.strip()
        if not s or s in {".", ".."}:
            raise ValueError("STRM 输出子目录不允许包含 . 或 .. 路径段")
        cleaned.append(s)
    result = "/".join(cleaned)
    if len(result) > 160:
        raise ValueError("STRM 输出子目录长度不能超过 160 个字符")
    return result


def extract_strm_preserve_scan_root(account: DriveAccount) -> bool:
    return _load_drive_account_config(account).get("strm_preserve_scan_root") is True


def extract_dl302_strm_output_subdir(account: DriveAccount) -> str:
    """从网盘账号 config_json 安全提取本地 STRM 输出相对子目录（留空或无效时返回空串）。"""
    if view := sidecar_scan_view(account):
        return view[2]
    data = _load_drive_account_config(account)
    raw = data.get(DL302_ACCOUNT_STRM_OUTPUT_SUBDIR_KEY)
    if not raw:
        return ""
    try:
        return validate_strm_output_subdir(raw)
    except ValueError as exc:
        logger.debug(
            "ignore invalid strm_output_subdir account_id=%s raw=%r err=%s",
            getattr(account, "id", None),
            raw,
            exc,
        )
        return ""


def extract_dl302_sync_base_path(account: DriveAccount) -> str | None:
    return extract_dl302_cache_base_path(account)


def extract_dl302_cas_base_path(account: DriveAccount) -> str | None:
    return extract_dl302_strm_scan_base_path(account)


def extract_dl302_cas_base_paths(account: DriveAccount) -> list[str]:
    return extract_dl302_strm_scan_base_paths(account)


def extract_dl302_media_base_path(account: DriveAccount) -> str | None:
    return extract_dl302_cache_base_path(account)


def validate_strm_root_dir(value: object) -> str:
    from app.core.net_safety import validate_strm_root_path

    text = normalize_strm_root_dir(value)
    if not text or not text.startswith("/"):
        raise bad_request("DL302_STRM_ROOT_DIR_INVALID", "STRM 生成目录必须是绝对路径")
    if any(seg == ".." for seg in text.replace("\\", "/").split("/")):
        raise bad_request("DL302_STRM_ROOT_DIR_INVALID", "STRM 生成目录不允许包含 '..' 路径遍历段")
    try:
        path = str(PurePosixPath(text))
    except Exception as exc:  # pragma: no cover - PurePosixPath is deterministic
        raise bad_request("DL302_STRM_ROOT_DIR_INVALID", "STRM 生成目录格式无效") from exc
    normalized = path.rstrip("/") or "/"
    try:
        validate_strm_root_path(normalized)
    except ValueError as exc:
        raise bad_request("DL302_STRM_ROOT_DIR_INVALID", str(exc)) from exc
    return normalized


def validate_strm_prefix_url(value: object) -> str | None:
    text = normalize_prefix_url(value)
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise bad_request("DL302_STRM_PREFIX_URL_INVALID", "STRM 前缀 URL 必须是合法的 http/https 地址")
    return text


def _apply_dl2_multi_account_kv(current: dict[str, str], payload: dict[str, object]) -> None:
    """校验并写入 v3.1.0 主/子号全局分流参数至 DL302Setting.config_kv。"""
    if "dl2_default_master_policy" in payload:
        val = payload.get("dl2_default_master_policy")
        if val is None:
            current.pop(DL302_DL2_DEFAULT_MASTER_POLICY_KEY, None)
        else:
            norm = str(val).strip().lower()
            if norm not in DL2_MASTER_PLAYBACK_POLICIES:
                raise bad_request("VALIDATION_ERROR", f"不支持的默认主号策略：{val}")
            current[DL302_DL2_DEFAULT_MASTER_POLICY_KEY] = norm
    if "dl2_sticky_scope" in payload:
        val = payload.get("dl2_sticky_scope")
        if val is None:
            current.pop(DL302_DL2_STICKY_SCOPE_KEY, None)
        else:
            norm = str(val).strip().lower()
            if norm not in DL2_STICKY_SCOPES:
                raise bad_request("VALIDATION_ERROR", f"不支持的粘性作用域：{val}")
            current[DL302_DL2_STICKY_SCOPE_KEY] = norm
    if "dl2_jit_timeout_sec" in payload:
        val = payload.get("dl2_jit_timeout_sec")
        if val is None:
            current.pop(DL302_DL2_JIT_TIMEOUT_SEC_KEY, None)
        elif isinstance(val, bool):
            raise bad_request("VALIDATION_ERROR", "JIT 物化超时时间（dl2_jit_timeout_sec）必须为 3–30 的整数")
        else:
            try:
                num = int(val)
            except (TypeError, ValueError) as exc:
                raise bad_request("VALIDATION_ERROR", "JIT 物化超时时间（dl2_jit_timeout_sec）必须为 3–30 的整数") from exc
            if num < 3 or num > 30:
                raise bad_request("VALIDATION_ERROR", "JIT 物化超时时间（dl2_jit_timeout_sec）范围必须为 3–30 秒")
            current[DL302_DL2_JIT_TIMEOUT_SEC_KEY] = str(num)


_DL302_ENUM_UPDATE_SPECS: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    ("quark_download_api", DL302_QUARK_DOWNLOAD_API_KEY, QUARK_DOWNLOAD_APIS, "夸克播放取链模式"),
    ("quark_intranet_transport", DL302_QUARK_INTRANET_TRANSPORT_KEY, QUARK_INTRANET_TRANSPORTS, "夸克传输策略"),
    ("pan123_transport", DL302_PAN123_TRANSPORT_KEY, PAN123_TRANSPORTS, "123 云盘播放传输策略"),
    ("pan123_ephemeral_play_mode", DL302_PAN123_EPHEMERAL_PLAY_MODE_KEY, PAN123_EPHEMERAL_PLAY_MODES, "123 防 50006 临时秒传副本策略"),
    ("guangya_transport", DL302_GUANGYA_TRANSPORT_KEY, GUANGYA_TRANSPORTS, "光鸭云盘播放传输策略"),
    ("quark_lan_default_quality", DL302_QUARK_LAN_QUALITY_KEY, QUARK_STREAMING_QUALITIES, "夸克内网默认画质"),
    ("quark_wan_default_quality", DL302_QUARK_WAN_QUALITY_KEY, QUARK_STREAMING_QUALITIES, "夸克外网默认画质"),
    ("quark_streaming_fallback", DL302_QUARK_STREAMING_FALLBACK_KEY, QUARK_STREAMING_FALLBACKS, "夸克无转码兜底策略"),
    ("quark_m3u8_policy", DL302_QUARK_M3U8_POLICY_KEY, QUARK_M3U8_POLICIES, "夸克/UC m3u8 策略"),
)


def update_dl302_setting(db: Session, *, payload: dict[str, object]) -> DL302Setting:
    item = get_or_create_dl302_setting(db)
    current = parse_dl302_config_kv(item.config_kv)
    _apply_dl2_multi_account_kv(current, payload)
    if "proxy_url" in payload:
        proxy_url = validate_proxy_url(payload.get("proxy_url"))
        if proxy_url is None:
            current.pop(DL302_PROXY_URL_KEY, None)
        else:
            current[DL302_PROXY_URL_KEY] = proxy_url
    if "proxy_path_offset" in payload:
        value = payload.get("proxy_path_offset")
        if value is None:
            current.pop(DL302_PROXY_PATH_OFFSET_KEY, None)
        else:
            current[DL302_PROXY_PATH_OFFSET_KEY] = str(int(value))

    if "intranet_cidrs" in payload:
        value = payload.get("intranet_cidrs")
        if value is None:
            current.pop(DL302_INTRANET_CIDRS_KEY, None)
        else:
            cidrs = validate_intranet_cidrs(value)
            if not cidrs:
                current.pop(DL302_INTRANET_CIDRS_KEY, None)
            else:
                current[DL302_INTRANET_CIDRS_KEY] = ",".join(cidrs)

    if "auto_balance" in payload:
        value = payload.get("auto_balance")
        if value is None:
            current.pop(DL302_AUTO_BALANCE_KEY, None)
        else:
            current[DL302_AUTO_BALANCE_KEY] = "true" if bool(value) else "false"

    if "copy_download_mode" in payload:
        value = str(payload.get("copy_download_mode") or "").strip()
        if value not in {"0", "1"}:
            raise bad_request("DL302_COPY_DOWNLOAD_MODE_INVALID", "复制方式仅支持 0(流式) 或 1(下载)")
        current[DL302_COPY_DOWNLOAD_MODE_KEY] = value

    if "strm_enabled" in payload:
        value = payload.get("strm_enabled")
        if value is None:
            current.pop(DL302_STRM_ENABLED_KEY, None)
        else:
            current[DL302_STRM_ENABLED_KEY] = "true" if bool(value) else "false"

    if "strm_mode" in payload:
        value = payload.get("strm_mode")
        if value is None:
            current.pop(DL302_STRM_MODE_KEY, None)
        else:
            current[DL302_STRM_MODE_KEY] = validate_strm_mode(value)

    if "strm_layout" in payload:
        value = payload.get("strm_layout")
        if value is None:
            current.pop(DL302_STRM_LAYOUT_KEY, None)
        else:
            current[DL302_STRM_LAYOUT_KEY] = validate_strm_layout(value)

    if "strm_root_dir" in payload:
        value = payload.get("strm_root_dir")
        if value is None:
            current.pop(DL302_STRM_ROOT_DIR_KEY, None)
        else:
            current[DL302_STRM_ROOT_DIR_KEY] = validate_strm_root_dir(value)
        from app.services.music_strm.config_store import check_video_change

        try:
            check_video_change(db, current.get(DL302_STRM_ROOT_DIR_KEY))
        except ValueError as exc:
            raise bad_request("DL302_STRM_ROOT_DIR_INVALID", str(exc)) from exc

    if "strm_prefix_url" in payload:
        value = validate_strm_prefix_url(payload.get("strm_prefix_url"))
        if value is None:
            current.pop(DL302_STRM_PREFIX_URL_KEY, None)
        else:
            current[DL302_STRM_PREFIX_URL_KEY] = value

    if "strm_include_cas_root_dir" in payload:
        value = payload.get("strm_include_cas_root_dir")
        if value is None:
            current.pop(DL302_STRM_INCLUDE_CAS_ROOT_KEY, None)
        else:
            current[DL302_STRM_INCLUDE_CAS_ROOT_KEY] = "true" if bool(value) else "false"

    if "strm_embed_fid_anchor" in payload:
        value = payload.get("strm_embed_fid_anchor")
        if value is None:
            current.pop(DL302_STRM_EMBED_FID_ANCHOR_KEY, None)
        else:
            current[DL302_STRM_EMBED_FID_ANCHOR_KEY] = "true" if bool(value) else "false"

    update_sidecar_mode(current, payload)

    if "strm_sidecar_categories" in payload:
        value = payload.get("strm_sidecar_categories")
        if value is None:
            current.pop(DL302_STRM_SIDECAR_CATEGORIES_KEY, None)
        else:
            current[DL302_STRM_SIDECAR_CATEGORIES_KEY] = ",".join(validate_strm_sidecar_categories(value))

    if "strm_sidecar_max_files" in payload:
        value = payload.get("strm_sidecar_max_files")
        if value is None:
            current.pop(DL302_STRM_SIDECAR_MAX_FILES_KEY, None)
        else:
            current[DL302_STRM_SIDECAR_MAX_FILES_KEY] = str(validate_strm_sidecar_max_files(value))

    if "strm_sidecar_overwrite_existing" in payload:
        value = payload.get("strm_sidecar_overwrite_existing")
        if value is None:
            current.pop(DL302_STRM_SIDECAR_OVERWRITE_KEY, None)
        else:
            current[DL302_STRM_SIDECAR_OVERWRITE_KEY] = "true" if bool(value) else "false"

    if "strm_auto_refresh_media" in payload:
        value = payload.get("strm_auto_refresh_media")
        if value is None:
            current.pop(DL302_STRM_AUTO_REFRESH_MEDIA_KEY, None)
        else:
            current[DL302_STRM_AUTO_REFRESH_MEDIA_KEY] = "true" if bool(value) else "false"

    if "strm_source_priority" in payload:
        value = payload.get("strm_source_priority")
        if value is None:
            current.pop(DL302_STRM_SOURCE_PRIORITY_KEY, None)
        else:
            current[DL302_STRM_SOURCE_PRIORITY_KEY] = validate_strm_source_priority(value)

    if "cas_root_dir" in payload:
        value = payload.get("cas_root_dir")
        if value is None:
            current.pop(DL302_CAS_ROOT_DIR_KEY, None)
        else:
            current[DL302_CAS_ROOT_DIR_KEY] = validate_cas_root_dir(value)

    if "cas_workers" in payload:
        value = payload.get("cas_workers")
        if value is None:
            current.pop(DL302_CAS_WORKERS_KEY, None)
        else:
            current[DL302_CAS_WORKERS_KEY] = str(validate_cas_workers(value))

    if "dl2_strm_drives" in payload:
        value = payload.get("dl2_strm_drives")
        if value is None:
            current.pop(DL302_DL2_STRM_DRIVES_KEY, None)
        else:
            cleaned = parse_dl2_strm_drives(value)
            current[DL302_DL2_STRM_DRIVES_KEY] = ",".join(cleaned) if cleaned else "none"

    if "dl2_route_strategy" in payload:
        value = payload.get("dl2_route_strategy")
        if value is None:
            current.pop(DL302_DL2_ROUTE_STRATEGY_KEY, None)
        else:
            norm = str(value).strip().lower()
            if norm not in DL2_ROUTE_STRATEGIES:
                raise bad_request("VALIDATION_ERROR", f"不支持的 302 播放选路策略：{value}")
            current[DL302_DL2_ROUTE_STRATEGY_KEY] = norm

    if "dl2_prefer_cached_account" in payload:
        value = payload.get("dl2_prefer_cached_account")
        if value is None:
            current.pop(DL302_DL2_PREFER_CACHED_ACCOUNT_KEY, None)
        else:
            current[DL302_DL2_PREFER_CACHED_ACCOUNT_KEY] = "true" if bool(value) else "false"

    for _field, _kv_key, _allowed, _label in _DL302_ENUM_UPDATE_SPECS:
        if _field in payload:
            _val = payload.get(_field)
            if _val is None:
                current.pop(_kv_key, None)
            else:
                _norm = str(_val).strip().lower()
                if _norm not in _allowed:
                    raise bad_request("VALIDATION_ERROR", f"不支持的{_label}：{_val}（仅支持 {'/'.join(_allowed)}）")
                current[_kv_key] = _norm

    if "quark_wan_streaming_enabled" in payload:
        value = payload.get("quark_wan_streaming_enabled")
        if value is None:
            current.pop(DL302_QUARK_WAN_STREAMING_KEY, None)
        else:
            current[DL302_QUARK_WAN_STREAMING_KEY] = "true" if bool(value) else "false"
            if "quark_play_mode" not in payload:
                current[DL302_QUARK_PLAY_MODE_KEY] = "wan_streaming" if bool(value) else "download"

    if "quark_play_mode" in payload:
        value = payload.get("quark_play_mode")
        if value is None:
            current.pop(DL302_QUARK_PLAY_MODE_KEY, None)
        else:
            norm = str(value).strip().lower()
            if norm not in QUARK_PLAY_MODES:
                raise bad_request(
                    "VALIDATION_ERROR",
                    f"不支持的夸克播放策略：{value}（仅支持 all_streaming/wan_streaming/download）",
                )
            current[DL302_QUARK_PLAY_MODE_KEY] = norm
            current[DL302_QUARK_WAN_STREAMING_KEY] = "true" if norm in {"all_streaming", "wan_streaming"} else "false"

    from app.services.routing_v2.lifecycle import publish_after_commit
    publish_after_commit(db)
    if "dl2_url_token" in payload:
        value = payload.get("dl2_url_token")
        tok = str(value or "").strip() if value is not None else ""
        if not tok:
            current.pop(DL302_DL2_URL_TOKEN_KEY, None)
        else:
            if not _DL2_URL_TOKEN_RE.match(tok):
                raise bad_request("VALIDATION_ERROR", "播放鉴权 Token 仅支持 4–128 位字母、数字及 ._~- 字符")
            current[DL302_DL2_URL_TOKEN_KEY] = tok

    if "proxy_targets" in payload:
        targets_raw = payload.get("proxy_targets")
        if targets_raw is None:
            item.proxy_targets_json = None
        else:
            targets_list = [
                (t.model_dump() if hasattr(t, "model_dump") else dict(t))
                for t in targets_raw
            ] if not isinstance(targets_raw, list) else [
                (t.model_dump() if hasattr(t, "model_dump") else dict(t)) if not isinstance(t, dict) else t
                for t in targets_raw
            ]
            validated_json = validate_proxy_targets(targets_list)
            item.proxy_targets_json = validated_json

    item.config_kv = serialize_dl302_config_kv(current)
    db.flush()
    try:
        from app.services import core_client

        core_client.invalidate_local_routing_policy_cache()
    except Exception as exc:
        logger.debug("invalidate dl2 routing policy cache skipped: %s", exc)
    try:
        from app.services.dl302_strm_parts.audit import invalidate_strm_prefix_audit_cache

        invalidate_strm_prefix_audit_cache()
    except Exception as exc:
        logger.debug("invalidate strm prefix audit cache skipped: %s", exc)
    return item


_CAS_RAPID_TARGET_DRIVES = frozenset({"cloud189", "115", "cloud139", "123pan", "quark", "uc", "aliyun"})


def _inspect_openlist_capability(cfg: dict[str, object]) -> dict[str, object]:
    """v3.2.0 OL-INV-4：OpenList 边缘盘仅支持 302/流代播放源，永不参与 CAS（源/目标）；插件关闭时静默休眠。"""
    from app.services.openlist_drive_plugin import is_openlist_drive_plugin_active

    base = {"supports_cas": False, "supports_cas_source": False, "supports_cas_target": False}
    if not is_openlist_drive_plugin_active():
        return {**base, "credential_mode": "dormant", "supports_302": False, "unsupported_reason": "plugin_dormant", "capability_note": "OpenList 边缘网盘驱动未启用，账号处于静默休眠态。"}
    has_url = bool(str(cfg.get("base_url") or "").strip())
    has_token = bool(str(cfg.get("token") or "").strip())
    has_pw = bool(str(cfg.get("username") or "").strip() and str(cfg.get("password") or "").strip())
    if has_url and (has_token or has_pw or bool(cfg.get("mount_whitelist"))):
        return {**base, "credential_mode": "token" if has_token else ("password" if has_pw else "guest"), "supports_302": True, "unsupported_reason": None}
    return {**base, "credential_mode": "missing", "supports_302": False, "unsupported_reason": "openlist_config_incomplete" if has_url else "base_url_missing", "capability_note": "请完整配置 OpenList 服务地址、凭据与挂载子目录后再启用 STRM/302 播放。"}


def inspect_dl302_account_capability(account: DriveAccount) -> dict[str, object]:
    """BUG-036 / P2-2 (M-22): 统一识别 302 / CAS 源盘（supports_cas_source）与 CAS 秒传备源（supports_cas_target）能力。"""
    from app.services.drive_account_roles import extract_account_role_fields

    drive_type = str(getattr(account, "drive_type", "") or "").strip().lower()
    cfg = AdapterRegistry.parse_config_json(
        drive_type,
        getattr(account, "config_json", None),
        getattr(account, "cookie", None),
    )
    acc_role = extract_account_role_fields(cfg)["account_role"]
    is_cas_backup_only = acc_role == "cas_backup"
    cookie = str(cfg.get("cookie") or "").strip()
    has_tv = any(str(cfg.get(k) or "").strip() for k in ("refresh_token", "device_id", "query_token"))
    if drive_type == "openlist":
        return _inspect_openlist_capability(cfg)
    if drive_type in {"quark", "uc"}:
        if cookie:
            return {
                "credential_mode": "cookie",
                "supports_302": True,
                "supports_cas": True,
                "supports_cas_source": not is_cas_backup_only,
                "supports_cas_target": True,
                "unsupported_reason": None,
            }
        return {
            "credential_mode": "tv_only" if has_tv else "missing",
            "supports_302": False,
            "supports_cas": False,
            "supports_cas_source": False,
            "supports_cas_target": False,
            "unsupported_reason": "tv_only_no_cookie" if has_tv else "cookie_missing",
            "capability_note": (
                "扫盘/STRM 生成需网页 Cookie，TV 令牌用于加速真 302 与外网转码播放；请补充网页 Cookie 或扫码绑定。"
                if has_tv
                else "缺少网页 Cookie，无法执行扫盘与 STRM/302 播放。"
            ),
        }
    if drive_type in {"123pan", "aliyun"}:
        # P2-2 (M-22): 纯 Python native_cas 全面支持 123pan/aliyun 作为 CAS 源盘与秒传目标备源
        return {
            "credential_mode": "token",
            "supports_302": True,
            "supports_cas": True,
            "supports_cas_source": not is_cas_backup_only,
            "supports_cas_target": True,
            "unsupported_reason": None,
        }
    supported = drive_type in DL302_SUPPORTED_DRIVE_TYPES
    return {
        "credential_mode": "cookie",
        "supports_302": supported,
        "supports_cas": supported,
        "supports_cas_source": bool(supported and not is_cas_backup_only),
        "supports_cas_target": bool(supported and drive_type in _CAS_RAPID_TARGET_DRIVES),
        "unsupported_reason": None if supported else "unsupported_drive",
    }


def list_supported_dl302_drivers(db: Session) -> list[dict[str, object]]:
    from app.services.dl302_cas import get_dl302_cas_task_summaries_batch

    accounts = db.execute(select(DriveAccount)).scalars().all()
    summary: dict[str, dict[str, object]] = {
        code: {
            "account_count": 0,
            "enabled_count": 0,
            "default_account_name": None,
            "accounts": [],
        }
        for code in DL302_OVERVIEW_DRIVE_TYPES
    }
    account_ids = [
        int(getattr(item, "id", 0) or 0)
        for item in accounts
        if str(getattr(item, "drive_type", "") or "") in summary and int(getattr(item, "id", 0) or 0) > 0
    ]
    cas_summaries = get_dl302_cas_task_summaries_batch(account_ids, db)
    for item in accounts:
        drive_type = str(getattr(item, "drive_type", "") or "")
        if drive_type not in summary:
            continue
        state = summary[drive_type]
        state["account_count"] = int(state["account_count"]) + 1
        if bool(getattr(item, "enabled", False)):
            state["enabled_count"] = int(state["enabled_count"]) + 1
        if bool(getattr(item, "is_default", False)):
            state["default_account_name"] = str(getattr(item, "name", "") or "").strip() or None
        account_data = serialize_drive_account(item)
        profile = dict(account_data.get("profile") or {})
        cache_base_path = extract_dl302_cache_base_path(item)
        static_cache_base_path = extract_dl302_static_cache_base_path(item)
        strm_scan_base_paths = extract_dl302_strm_scan_base_paths(item)
        strm_scan_base_path = ",".join(strm_scan_base_paths) if strm_scan_base_paths else None
        capability = inspect_dl302_account_capability(item)
        cfg_obj = AdapterRegistry.parse_config_json(
            drive_type,
            getattr(item, "config_json", None),
            getattr(item, "cookie", None),
        )
        raw_w = cfg_obj.get("dl2_weight") if isinstance(cfg_obj, dict) else None
        try:
            dl2_weight = max(0, min(100, int(raw_w))) if raw_w not in (None, "") else 100
        except (TypeError, ValueError):
            dl2_weight = 100
        acc_id = int(account_data.get("id") or 0)
        state["accounts"].append(
            {
                "account_id": acc_id,
                "account_name": str(account_data.get("name") or ""),
                "drive_type": drive_type,
                "drive_name": str(profile.get("drive_name") or AdapterRegistry.get_drive_type_meta(drive_type).get("drive_name") or drive_type),
                "enabled": bool(account_data.get("enabled")),
                "is_default": bool(account_data.get("is_default")),
                "account_role": str(account_data.get("account_role") or "standalone"),
                "dl2_weight": dl2_weight,
                "runtime_status": account_data.get("runtime_status"),
                "nickname": str(profile.get("nickname") or "").strip() or None,
                "username": str(profile.get("username") or "").strip() or None,
                "has_302_path": bool(cache_base_path or static_cache_base_path or strm_scan_base_paths),
                "media_base_path": strm_scan_base_path,
                "cache_base_path": cache_base_path or static_cache_base_path,
                "strm_scan_base_path": strm_scan_base_path,
                "credential_mode": str(capability.get("credential_mode") or "cookie"),
                "supports_302": bool(capability.get("supports_302", True)),
                "supports_cas": bool(capability.get("supports_cas", True)),
                "supports_cas_source": bool(capability.get("supports_cas_source", capability.get("supports_cas", True))),
                "supports_cas_target": bool(capability.get("supports_cas_target", False)),
                "unsupported_reason": capability.get("unsupported_reason"),
                "cas_task": cas_summaries.get(acc_id),
            }
        )

    return [
        {
            "code": code,
            "drive_name": str(AdapterRegistry.get_drive_type_meta(code).get("drive_name") or code),
            **summary[code],
        }
        for code in DL302_OVERVIEW_DRIVE_TYPES
    ]


def supported_dl302_drive_types() -> tuple[str, ...]:
    return tuple(DL302_SUPPORTED_DRIVE_TYPES)


def _normalize_proxy_listen_addr(raw_addr: object, raw_port: object = None) -> str:
    addr = str(raw_addr or "").strip()
    if not addr and raw_port is not None and str(raw_port).strip():
        port_text = str(raw_port).strip()
        addr = f":{port_text}" if port_text.isdigit() else port_text
    elif addr.isdigit():
        addr = f":{addr}"
    return addr


def _validate_proxy_target_listen_addr(listen_addr: str) -> None:
    """保存阶段即拦截非法端口（非 1024-65535）与保留端口（5115/8000），避免推迟到 reload 才跳过。"""
    from app.core.playback_contract import RESERVED_PORTS, parse_proxy_target_listen_addr

    _host, port = parse_proxy_target_listen_addr({"listen_addr": listen_addr, "enabled": True})
    if port < 1024 or port > 65535:
        raise bad_request(
            "DL302_PROXY_TARGET_LISTEN_ADDR_INVALID",
            f"反代目标监听端口不合法（需为 1024-65535）: {listen_addr}",
        )
    if port in RESERVED_PORTS:
        raise bad_request(
            "DL302_PROXY_TARGET_LISTEN_ADDR_INVALID",
            f"反代目标监听端口与内置服务保留端口冲突（5115/8000）: {listen_addr}",
        )
