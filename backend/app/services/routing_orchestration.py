"""v3.3.0 Stage 2: 一站式多账号分流与防风控编排单一写入服务（RoutingOrchestrationService）。

核心契约（Codex L7 裁决 + /grill-me 5 项决策）：
1. 收口全局分流策略、防风控护栏（严格 302 租约、播种写频控、Go 观察模式入口限流、独立可信代理 CIDR）与账号行内参数至单一原子写入服务；
2. 强制 `expected_revision` 乐观锁（过期版本返回 HTTP 409 `ROUTING_REVISION_CONFLICT`）；
3. 显式支持 4 态主号策略（`inherit` / `master_active` / `master_fallback_only` / `master_storage_only`），严格对齐存量键名 `dl2_weight` / `dl2_max_qps` / `dl2_daily_redirect_limit` / `master_playback_policy`；
4. 仅修改变更字段并完整保留账号 `config_json` 中未触碰的存量凭据与目录配置；
5. 保存后立即刷新本地路由缓存与 Go 运行态快照（`<10ms` 生效）。
"""

from __future__ import annotations

from collections import Counter
import hashlib
import ipaddress
import json
import logging
from typing import Any

from sqlalchemy import select
from app.services.routing_v2 import workbench as v2
from sqlalchemy.orm import Session

from app.core.errors import bad_request, conflict, not_found
from app.core.net_safety import normalize_account_proxy_url
from app.core.playback_contract import (
    CAS_BACKUP_SUPPORTED_DRIVES,
    CROSS_DRIVE_OFFLOAD_MODES,
    DEFAULT_GUANGYA_TRANSPORT,
    DEFAULT_PAN123_TRANSPORT,
    compute_routing_revision_token,
)
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount
from app.services import account_write_coordinator as awc
from app.services import core_client
from app.services.seeding_guardrails import (
    account_share_restrictions, capacity_unknown,
    get_default_cloud115_daily_share_limit,
    DL302_CLOUD115_DAILY_SHARE_LIMIT_KEY,
    MAX_CLOUD115_DAILY_SHARE_LIMIT,
    extract_account_seeding_guard_fields,
    parse_global_115_daily_share_limit,
    snapshot_115_daily_share_usage,
)
from app.services.dl302_settings import (
    DL2_MASTER_PLAYBACK_POLICIES,
    DL2_ROUTE_STRATEGIES,
    DL2_STICKY_SCOPES,
    DL302_CROSS_DRIVE_OFFLOAD_MODE_KEY,
    DL302_DL2_DEFAULT_MASTER_POLICY_KEY,
    DL302_DL2_JIT_TIMEOUT_SEC_KEY,
    DL302_DL2_PREFER_CACHED_ACCOUNT_KEY,
    DL302_DL2_ROUTE_STRATEGY_KEY,
    DL302_DL2_STICKY_SCOPE_KEY,
    DL302_GUANGYA_TRANSPORT_KEY,
    DL302_INTRANET_CIDRS_KEY,
    DL302_PAN123_EPHEMERAL_PLAY_MODE_KEY,
    DL302_PAN123_TRANSPORT_KEY,
    DL302_QUARK_DOWNLOAD_API_KEY,
    DL302_QUARK_INTRANET_TRANSPORT_KEY,
    DL302_QUARK_M3U8_POLICY_KEY,
    DL302_QUARK_PLAY_MODE_KEY,
    get_or_create_dl302_setting,
    normalize_account_posix_paths,
    parse_dl302_config_kv,
    serialize_dl302_config_kv,
)
from app.services.drive_account_roles import (
    _paths_overlap,
    demote_orphaned_masters_if_unbound,
    extract_account_role_fields,
    normalize_master_account_ids,
)

logger = logging.getLogger(__name__)

# v3.3.0 Stage 2: 一站式分流与防风控工作台配置键（单一真相源，同步供 uds_control_service 消费）
DL302_TRUSTED_PROXY_CIDRS_KEY = "TrustedProxyCIDRs"
DL302_ENTRY_RATE_LIMIT_MODE_KEY = "EntryRateLimitMode"
DL302_ENTRY_COLD_RPM_KEY = "EntryColdRPM"
DL302_ENTRY_HOT_RPM_KEY = "EntryHotRPM"
DL302_ENTRY_PROXY_CONCURRENCY_KEY = "EntryProxyConcurrency"
DL302_ENTRY_METADATA_RPM_KEY = "EntryMetadataRPM"
DL302_STRICT_LEASE_MAX_IPS_KEY = "StrictLeaseMaxIps"
DL302_STRICT_LEASE_HOLD_SEC_KEY = "StrictLeaseHoldSec"
DL302_PLAYBACK_WRITE_MAX_PER_MIN_KEY = "PlaybackWriteMaxPerMin"
DL302_PLAYBACK_WRITE_MAX_PER_HOUR_KEY = "PlaybackWriteMaxPerHour"
DL302_REPLICA_DISK_TRIGGER_PCT_KEY = "ReplicaDiskTriggerPct"
DL302_REPLICA_HOT_PLAY_THRESHOLD_KEY = "ReplicaHotPlayThreshold"
DL302_STRICT_LEASE_PROXY_FALLBACK_KEY = "StrictLeaseProxyFallback"
DL302_PEER_SUB_RELAY_ENABLED_KEY = "PeerSubRelayEnabled"
VALID_OFFLOAD_MODES = frozenset({"existing_only", "auto", "post_ingest_mirror", "jit", "mirror_only"})
AUTO_ASSIGN_ELIGIBLE_DRIVES = frozenset({"115", "123pan", "cloud139", "cloud189", "guangya", "quark", "uc", "aliyun"})

VALID_ROUTE_STRATEGIES = frozenset(DL2_ROUTE_STRATEGIES)
VALID_STICKY_SCOPES = frozenset(DL2_STICKY_SCOPES)
VALID_MASTER_POLICIES = frozenset(DL2_MASTER_PLAYBACK_POLICIES)
VALID_ACCOUNT_MASTER_POLICIES = frozenset({"inherit", *DL2_MASTER_PLAYBACK_POLICIES})
VALID_ENTRY_LIMIT_MODES = frozenset({"off", "observe", "enforce"})
VALID_CROSS_DRIVE_OFFLOAD_MODES = frozenset(CROSS_DRIVE_OFFLOAD_MODES)
VALID_ACCOUNT_ROLES = frozenset({"standalone", "master", "sub_player", "cas_backup"})

_CAS_BACKUP_CLEAR_DIR_KEYS = (
    "save_dir",
    "default_save_dir",
    "default_transfer_dir",
    "default_library_root",
    "strm_scan_path",
    "lsdir_cache_path",
    "static_lsdir_cache_path",
    "302_path",
    "organize_dir",
    "monitor_dir",
)


def _clamp_int(val: Any, default: int, *, lo: int, hi: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        iv = int(str(val).strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, iv))


def _parse_cidr_list(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple)):
        items = [str(x or "").strip() for x in raw]
    else:
        text = str(raw or "").replace("\r", "\n").replace(";", "\n").replace(",", "\n")
        items = [line.strip() for line in text.splitlines()]
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def validate_cidr_entries(cidrs: list[str], *, field_name: str = "trusted_proxy_cidrs") -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in cidrs:
        item = str(raw or "").strip()
        if not item:
            continue
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError as exc:
            raise bad_request("ROUTING_PARAM_INVALID", f"{field_name} 包含无效网段或 IP：{item}") from exc
        canon = str(net)
        if canon not in seen:
            seen.add(canon)
            cleaned.append(canon)
    return cleaned


def _parse_optional_clamped_int(raw: Any, *, lo: int, hi: int) -> int | None:
    text = str(raw if raw is not None else "").strip()
    if not text or not (text.isdigit() or (len(text) > 1 and text[0] in "+-" and text[1:].isdigit())):
        return None
    return max(lo, min(hi, int(text)))


def parse_stage2_guardrail_kv(kv_map: dict[str, str]) -> dict[str, Any]:
    """从 `dl302_settings.config_kv` 解析 Stage 2 全部防风控护栏与代理信任配置（Python/Go 单一真相源）。"""
    mode_raw = str(kv_map.get(DL302_ENTRY_RATE_LIMIT_MODE_KEY) or "observe").strip().lower()
    entry_mode = mode_raw if mode_raw in VALID_ENTRY_LIMIT_MODES else "observe"
    offload_raw = str(kv_map.get(DL302_CROSS_DRIVE_OFFLOAD_MODE_KEY) or "off").strip().lower()
    cross_drive_offload = offload_raw if offload_raw in VALID_CROSS_DRIVE_OFFLOAD_MODES else "off"
    trusted_cidrs = _parse_cidr_list(kv_map.get(DL302_TRUSTED_PROXY_CIDRS_KEY) or "")
    dft_per_min, dft_per_hour = awc.get_env_playback_write_budget_defaults()
    return {
        "trusted_proxy_cidrs": trusted_cidrs,
        "entry_rate_limit_mode": entry_mode,
        "cross_drive_offload_mode": cross_drive_offload,
        "entry_cold_rpm": _clamp_int(kv_map.get(DL302_ENTRY_COLD_RPM_KEY), 120, lo=10, hi=10000),
        "entry_hot_rpm": _clamp_int(kv_map.get(DL302_ENTRY_HOT_RPM_KEY), 600, lo=20, hi=50000),
        "entry_proxy_concurrency": _clamp_int(kv_map.get(DL302_ENTRY_PROXY_CONCURRENCY_KEY), 32, lo=1, hi=2000),
        "entry_metadata_rpm": _clamp_int(kv_map.get(DL302_ENTRY_METADATA_RPM_KEY), 300, lo=10, hi=20000),
        "strict_lease_max_ips": _clamp_int(kv_map.get(DL302_STRICT_LEASE_MAX_IPS_KEY), 0, lo=0, hi=100),
        "strict_lease_hold_sec": _clamp_int(kv_map.get(DL302_STRICT_LEASE_HOLD_SEC_KEY), 1800, lo=120, hi=21600),
        "playback_write_max_per_min": _clamp_int(kv_map.get(DL302_PLAYBACK_WRITE_MAX_PER_MIN_KEY), dft_per_min, lo=1, hi=5000),
        "playback_write_max_per_hour": _clamp_int(kv_map.get(DL302_PLAYBACK_WRITE_MAX_PER_HOUR_KEY), dft_per_hour, lo=5, hi=50000),
        "dl2_jit_timeout_sec": _clamp_int(kv_map.get(DL302_DL2_JIT_TIMEOUT_SEC_KEY), 10, lo=3, hi=30),
        "replica_disk_trigger_pct": _clamp_int(kv_map.get(DL302_REPLICA_DISK_TRIGGER_PCT_KEY), 80, lo=50, hi=95),
        "replica_hot_play_threshold": _clamp_int(kv_map.get(DL302_REPLICA_HOT_PLAY_THRESHOLD_KEY), 5, lo=1, hi=50),
        "strict_lease_proxy_fallback": str(kv_map.get(DL302_STRICT_LEASE_PROXY_FALLBACK_KEY) or "false").strip().lower() in {"1", "true", "yes", "on"},
        "peer_sub_relay_enabled": str(kv_map.get(DL302_PEER_SUB_RELAY_ENABLED_KEY) or "true").strip().lower() not in {"0", "false", "no", "off"},
        "cloud115_daily_share_limit": parse_global_115_daily_share_limit(kv_map),
    }


def _parse_intranet_cidrs(kv_map: dict[str, str]) -> list[str]:
    raw = str(kv_map.get(DL302_INTRANET_CIDRS_KEY) or "").strip()
    return [c.strip() for c in raw.split(",") if c.strip()] or [
        "127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7", "fe80::/10"
    ]


def _extract_routing_policy_from_kv(kv_map: dict[str, str]) -> dict[str, Any]:
    strat = str(kv_map.get(DL302_DL2_ROUTE_STRATEGY_KEY) or "priority").strip().lower()
    if strat not in VALID_ROUTE_STRATEGIES:
        strat = "priority"
    pref_raw = str(kv_map.get(DL302_DL2_PREFER_CACHED_ACCOUNT_KEY) or "true").strip().lower()
    prefer_cached = pref_raw not in {"0", "false", "no", "off"}
    sticky = str(kv_map.get(DL302_DL2_STICKY_SCOPE_KEY) or "auto").strip().lower()
    if sticky not in VALID_STICKY_SCOPES:
        sticky = "auto"
    dmp = str(kv_map.get(DL302_DL2_DEFAULT_MASTER_POLICY_KEY) or "master_fallback_only").strip().lower()
    if dmp not in VALID_MASTER_POLICIES:
        dmp = "master_fallback_only"
    guardrails = parse_stage2_guardrail_kv(kv_map)
    return {
        "route_strategy": strat,
        "prefer_cached_account": prefer_cached,
        "sticky_scope": sticky,
        "default_master_policy": dmp,
        **guardrails,
    }


def compute_routing_revision_for_db(db: Session, *, kv_map: dict[str, str] | None = None) -> str:
    """按统一规范计算当前库的 16-hex `routing_revision`（与 `uds_control_service.build_runtime_snapshot` 保持 1:1 一致）。"""
    if kv_map is None:
        setting_row = db.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
        kv_map = parse_dl302_config_kv(setting_row.config_kv if setting_row else "")
    pol = _extract_routing_policy_from_kv(kv_map)
    intranet_cidrs = _parse_intranet_cidrs(kv_map)

    accounts_sig: list[dict[str, Any]] = []
    for acc in db.execute(select(DriveAccount).order_by(DriveAccount.id.asc())).scalars().all():
        cfg = AdapterRegistry.parse_config_json(acc.drive_type, acc.config_json, acc.cookie)
        role_fields = extract_account_role_fields(cfg if isinstance(cfg, dict) else {})
        pu = normalize_account_proxy_url(cfg.get("proxy_url")) if isinstance(cfg, dict) else ""
        accounts_sig.append({
            "id": int(acc.id),
            "en": bool(acc.enabled),
            "dt": str(acc.drive_type or "").strip(),
            "pri": int(getattr(acc, "priority", 0) or 0),
            "role": role_fields["account_role"],
            "master": role_fields["master_account_id"],
            "masters": role_fields["master_account_ids"],
            "mp": role_fields.get("master_playback_policy_explicit") or "inherit",
            "w": (cfg or {}).get("dl2_weight") if isinstance(cfg, dict) else None,
            "qps": (cfg or {}).get("dl2_max_qps") if isinstance(cfg, dict) else None,
            "dl": (cfg or {}).get("dl2_daily_redirect_limit") if isinstance(cfg, dict) else None,
            "slm": (cfg or {}).get("strict_lease_max_ips") if isinstance(cfg, dict) else None,
            "icd": (cfg or {}).get("ip_switch_cooldown_sec") if isinstance(cfg, dict) else None,
            "grp": str((cfg or {}).get("account_group") or "").strip() if isinstance(cfg, dict) else "",
            "om": role_fields["offload_mode"],
            "rcd": role_fields["replica_cache_dir"],
            "rq": role_fields["replica_quota_gb"],
            "cap": int(getattr(acc, "capacity_warning_threshold", 85) or 85),
            "srps": (cfg or {}).get("scan_rps") if isinstance(cfg, dict) else None,
            "sconc": (cfg or {}).get("scan_concurrency") if isinstance(cfg, dict) else None,
            "smfs": (cfg or {}).get("seed_max_file_size_gb") if isinstance(cfg, dict) else None,
            "smfg": (cfg or {}).get("seed_min_free_gb") if isinstance(cfg, dict) else None,
            "dsl": (cfg or {}).get("daily_share_limit") if isinstance(cfg, dict) else None,
            "apx": bool((cfg or {}).get("always_proxy") is True) if isinstance(cfg, dict) else False,
            "pxh": hashlib.sha256(pu.encode("utf-8")).hexdigest()[:12] if pu else "",
        })

    from app.services.routing_v2.policy_store import latest
    row = latest(db)
    return compute_routing_revision_token({
        "drive_packs": json.loads(row.policy_json).get("drive_packs", {}) if row else {},
        "strategy": pol["route_strategy"],
        "prefer_cached": bool(pol["prefer_cached_account"]),
        "sticky_scope": pol["sticky_scope"],
        "default_master_policy": pol["default_master_policy"],
        "cross_drive_offload_mode": pol["cross_drive_offload_mode"],
        "pan123_transport": str(kv_map.get(DL302_PAN123_TRANSPORT_KEY) or DEFAULT_PAN123_TRANSPORT).strip().lower(),
        "pan123_ephemeral": str(kv_map.get(DL302_PAN123_EPHEMERAL_PLAY_MODE_KEY) or "off").strip().lower(),
        "guangya_transport": str(kv_map.get(DL302_GUANGYA_TRANSPORT_KEY) or DEFAULT_GUANGYA_TRANSPORT).strip().lower(),
        "quark_play_mode": str(kv_map.get(DL302_QUARK_PLAY_MODE_KEY) or "wan_streaming").strip().lower(),
        "quark_download_api": str(kv_map.get(DL302_QUARK_DOWNLOAD_API_KEY) or "auto").strip().lower(),
        "quark_intranet_transport": str(kv_map.get(DL302_QUARK_INTRANET_TRANSPORT_KEY) or "auto").strip().lower(),
        "quark_m3u8_policy": str(kv_map.get(DL302_QUARK_M3U8_POLICY_KEY) or "auto").strip().lower(),
        "intranet_cidrs": intranet_cidrs,
        "trusted_proxy_cidrs": pol["trusted_proxy_cidrs"],
        "strict_lease_max_ips": pol["strict_lease_max_ips"],
        "strict_lease_hold_sec": pol["strict_lease_hold_sec"],
        "playback_write_max_per_min": pol["playback_write_max_per_min"],
        "playback_write_max_per_hour": pol["playback_write_max_per_hour"],
        "dl2_jit_timeout_sec": pol["dl2_jit_timeout_sec"],
        "replica_disk_trigger_pct": pol["replica_disk_trigger_pct"],
        "replica_hot_play_threshold": pol["replica_hot_play_threshold"],
        "strict_lease_proxy_fallback": bool(pol["strict_lease_proxy_fallback"]),
        "peer_sub_relay_enabled": bool(pol["peer_sub_relay_enabled"]),
        "cloud115_daily_share_limit": pol["cloud115_daily_share_limit"],
        "entry_rate_limit_mode": pol["entry_rate_limit_mode"],
        "entry_cold_rpm": pol["entry_cold_rpm"],
        "entry_hot_rpm": pol["entry_hot_rpm"],
        "entry_proxy_concurrency": pol["entry_proxy_concurrency"],
        "entry_metadata_rpm": pol["entry_metadata_rpm"],
        "accounts": accounts_sig,
    })


def _load_raw_account_config_dict(acc: DriveAccount) -> dict[str, Any]:
    """安全加载账号原始配置字典；严禁把解密失败或格式损坏的存量密文当成 `{}` 覆写。"""
    stored_raw = str(getattr(acc, "_config_json_stored", "") or "").strip()
    decrypted = str(acc.config_json or "").strip()
    if not stored_raw and not decrypted:
        return {}
    if stored_raw and not decrypted:
        raise bad_request(
            "ACCOUNT_CONFIG_UNREADABLE",
            f"账号 #{acc.id}（{acc.name}）的加密配置无法解密，为避免丢失原凭据已拒绝本次修改",
        )
    try:
        loaded = json.loads(decrypted)
    except (TypeError, ValueError) as exc:
        raise bad_request(
            "ACCOUNT_CONFIG_UNREADABLE",
            f"账号 #{acc.id}（{acc.name}）的存量配置格式损坏，为避免覆盖原数据已拒绝本次修改",
        ) from exc
    if not isinstance(loaded, dict):
        raise bad_request(
            "ACCOUNT_CONFIG_UNREADABLE",
            f"账号 #{acc.id}（{acc.name}）的存量配置结构异常（非对象），已拒绝本次修改",
        )
    return dict(loaded)


def _extract_workbench_account_extra(acc: DriveAccount, cfg_d: dict[str, Any]) -> dict[str, Any]:
    """提取账号级高阶调优与 115 跨区防风控字段（统一收口至设置工作台）。"""
    from app.core.playback_contract import mask_proxy_url

    raw_slm = cfg_d.get("strict_lease_max_ips")
    sl_max = _parse_optional_clamped_int(raw_slm, lo=0, hi=100)
    ip_cd = _clamp_int(cfg_d.get("ip_switch_cooldown_sec"), 0, lo=0, hi=86400)
    raw_srps = cfg_d.get("scan_rps")
    scan_rps: float | None = None
    if raw_srps not in (None, ""):
        try:
            v_rps = float(raw_srps)
            if v_rps > 0:
                scan_rps = round(min(20.0, v_rps), 2)
        except (TypeError, ValueError) as exc:
            logger.debug("routing workbench ignore invalid scan_rps=%r err=%s", raw_srps, exc)
    scan_conc = _parse_optional_clamped_int(cfg_d.get("scan_concurrency"), lo=1, hi=16)
    pu = normalize_account_proxy_url(cfg_d.get("proxy_url"))
    role_f = extract_account_role_fields(cfg_d)
    return {
        "capacity_warning_threshold": _clamp_int(getattr(acc, "capacity_warning_threshold", 85), 85, lo=1, hi=100),
        "strict_lease_max_ips": sl_max,
        "ip_switch_cooldown_sec": ip_cd,
        "account_group": str(cfg_d.get("account_group") or "").strip()[:48],
        "proxy_url_masked": mask_proxy_url(pu) if pu else "",
        "scan_rps": scan_rps,
        "scan_concurrency": scan_conc,
        "offload_mode": str(role_f.get("offload_mode") or "auto"),
        "replica_cache_dir": str(role_f.get("replica_cache_dir") or "/_cloudautostrm_play_cache"),
        "replica_quota_gb": int(role_f.get("replica_quota_gb") or 0),
        "always_proxy": cfg_d.get("always_proxy") is True,
        **extract_account_seeding_guard_fields(cfg_d),
    }


def _apply_workbench_account_extra_patch(acc: DriveAccount, item: dict[str, Any], cfg: dict[str, Any]) -> bool:
    """将工作台提交的单账号 115 防风控、独立代理、扫盘速率与分组标签增量写入 config_json（零破坏存量凭据）。"""
    from app.core.net_safety import validate_account_proxy_url

    changed = False
    if "strict_lease_max_ips" in item:
        sv = item["strict_lease_max_ips"]
        if sv is None or str(sv).strip() == "" or int(sv) < 0:
            cfg.pop("strict_lease_max_ips", None)
        else:
            cfg["strict_lease_max_ips"] = _clamp_int(sv, 0, lo=0, hi=100)
        changed = True
    if "ip_switch_cooldown_sec" in item:
        cv = item["ip_switch_cooldown_sec"]
        if cv is None or str(cv).strip() == "" or int(cv) <= 0:
            cfg.pop("ip_switch_cooldown_sec", None)
        else:
            cfg["ip_switch_cooldown_sec"] = _clamp_int(cv, 0, lo=0, hi=86400)
        changed = True
    if "account_group" in item:
        grp = str(item.get("account_group") or "").strip()[:48]
        if grp:
            cfg["account_group"] = grp
        else:
            cfg.pop("account_group", None)
        changed = True
    if item.get("clear_proxy"):
        cfg.pop("proxy_url", None)
        changed = True
    elif "proxy_url" in item and str(item.get("proxy_url") or "").strip():
        raw_p = str(item.get("proxy_url") or "").strip()
        try:
            validated_p = validate_account_proxy_url(raw_p, resolve_dns=False)
        except ValueError as exc:
            raise bad_request("ROUTING_PARAM_INVALID", f"账号 #{acc.id} 独立代理无效：{exc}") from exc
        cfg["proxy_url"] = validated_p
        changed = True
    if "scan_rps" in item:
        rv = item["scan_rps"]
        if rv is None or str(rv).strip() == "" or float(rv) <= 0:
            cfg.pop("scan_rps", None)
        else:
            cfg["scan_rps"] = min(20.0, round(float(rv), 2))
        changed = True
    if "scan_concurrency" in item:
        cv2 = item["scan_concurrency"]
        if cv2 is None or str(cv2).strip() == "" or int(cv2) <= 0:
            cfg.pop("scan_concurrency", None)
        else:
            cfg["scan_concurrency"] = _clamp_int(cv2, 1, lo=1, hi=16)
        changed = True
    if "offload_mode" in item and item["offload_mode"] is not None:
        om = str(item["offload_mode"]).strip().lower()
        if om not in VALID_OFFLOAD_MODES:
            raise bad_request("ROUTING_PARAM_INVALID", f"无效的副本物化策略：{om}")
        cfg["offload_mode"] = "existing_only" if om == "mirror_only" else om
        changed = True
    if "replica_cache_dir" in item and item["replica_cache_dir"] is not None:
        raw_dir = str(item["replica_cache_dir"]).strip().replace("\\", "/")
        parts = [seg for seg in raw_dir.split("/") if seg]
        if not parts or any(seg in (".", "..") for seg in parts):
            raise bad_request("ROUTING_PARAM_INVALID", "缓存隔离目录不可为根目录 / 且不可包含 ..")
        norm_cdir = "/" + "/".join(parts)
        cur_role = extract_account_role_fields(cfg)["account_role"]
        protected_roots: list[str] = []
        for pkey in ("lsdir_cache_path", "static_lsdir_cache_path", "strm_scan_path"):
            protected_roots.extend(normalize_account_posix_paths(cfg.get(pkey)))
        lib_root = str(cfg.get("default_library_root") or "").strip()
        if lib_root:
            protected_roots.append(lib_root)
        for proot in protected_roots:
            proot_norm = "/" + str(proot or "").strip().strip("/")
            if proot_norm == "/" and cur_role == "sub_player":
                continue
            if _paths_overlap(norm_cdir, proot_norm):
                raise bad_request("ROUTING_PARAM_INVALID", f"播放副本缓存目录 {norm_cdir} 不得与媒体库/扫描根目录 {proot_norm} 重叠")
        cfg["replica_cache_dir"] = norm_cdir
        changed = True
    if "replica_quota_gb" in item and item["replica_quota_gb"] is not None:
        cfg["replica_quota_gb"] = _clamp_int(item["replica_quota_gb"], 200, lo=0, hi=1_000_000)
        changed = True
    if "always_proxy" in item and item["always_proxy"] is not None:
        raw_ap = item["always_proxy"]
        if not isinstance(raw_ap, bool):
            raise bad_request("ROUTING_PARAM_INVALID", "always_proxy 必须为布尔值")
        if raw_ap:
            cfg["always_proxy"] = True
        else:
            cfg.pop("always_proxy", None)
        changed = True
    guard_fields = extract_account_seeding_guard_fields(item)
    for key, value in guard_fields.items():
        if key in item:
            if value is None:
                cfg.pop(key, None)
            else:
                cfg[key] = value
            changed = True
    return changed


def _can_master_storage_only(
    acc_id: int,
    acc_drive: str,
    parsed_enabled: list[tuple[int, str, dict[str, Any]]],
    replica_links: list[tuple[int, str, int, str]],
    *,
    default_master_policy: str,
) -> bool:
    """兼容旧调用方。replica_links 只接受已经验证的跨盘落点。"""
    mid = int(acc_id)
    mdt = str(acc_drive or "").strip().lower()
    playable_other_ids: set[int] = set()
    for oid, odt, of in parsed_enabled:
        if oid == mid:
            continue
        orole = of["account_role"]
        if odt == mdt and orole == "sub_player" and mid in of["master_account_ids"]:
            return True
        if odt != mdt:
            if orole != "master":
                playable_other_ids.add(oid)
            else:
                eff_omp = str(of.get("master_playback_policy_explicit") or default_master_policy or "master_fallback_only").strip().lower()
                if eff_omp != "master_storage_only":
                    playable_other_ids.add(oid)
    for oa, odt, ra, rdt in replica_links:
        if rdt and rdt != mdt and ra in playable_other_ids:
            if oa == mid and odt == mdt:
                return True
    return False


def get_routing_workbench_state(db: Session, *, request=None, reconcile_sync=False) -> dict[str, Any]:
    """加载「多账号分流与防风控」一站式工作台完整视图与当前 `routing_revision`。"""
    setting_row = db.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
    kv_map = parse_dl302_config_kv(setting_row.config_kv if setting_row else "")
    global_policy = _extract_routing_policy_from_kv(kv_map)
    revision = compute_routing_revision_for_db(db, kv_map=kv_map)

    all_accounts = (
        db.execute(select(DriveAccount).order_by(DriveAccount.priority.asc(), DriveAccount.id.asc())).scalars().all()
    )
    enabled_drive_counts = Counter(
        str(a.drive_type or "").strip().lower() for a in all_accounts if bool(a.enabled)
    )
    has_multi_account_drive = any(cnt >= 2 for cnt in enabled_drive_counts.values())

    parsed_rows: list[tuple[DriveAccount, dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    for acc in all_accounts:
        cfg = AdapterRegistry.parse_config_json(acc.drive_type, acc.config_json, acc.cookie)
        cfg_d = cfg if isinstance(cfg, dict) else {}
        role_fields = extract_account_role_fields(cfg_d)
        extra_fields = _extract_workbench_account_extra(acc, cfg_d)
        parsed_rows.append((acc, cfg_d, role_fields, extra_fields))

    from app.services.playback_sync import playback_account_fields
    from app.services.routing_v2.authority import read_runtime
    lease_details, runtime = read_runtime(db, all_accounts, global_policy, reconcile_sync)
    account_ids = [acc.id for acc in all_accounts]
    restrictions = account_share_restrictions(db, account_ids)
    playback = playback_account_fields(db, account_ids)
    readiness = v2.storage_readiness(db)
    daily_share_usage = snapshot_115_daily_share_usage(
        db, [(acc, cfg_d) for acc, cfg_d, _, _ in parsed_rows], global_limit=global_policy["cloud115_daily_share_limit"]
    )
    dmp = str(global_policy["default_master_policy"] or "master_fallback_only").strip().lower()

    account_rows: list[dict[str, Any]] = []
    has_custom_account_routing = False
    for acc, cfg_d, role_fields, extra_fields in parsed_rows:
        raw_mp = str(cfg_d.get("master_playback_policy") or "").strip().lower()
        explicit_mp = raw_mp if raw_mp in VALID_MASTER_POLICIES else "inherit"
        weight = _clamp_int(cfg_d.get("dl2_weight"), 100, lo=0, hi=100)
        qps_raw = cfg_d.get("dl2_max_qps")
        try:
            max_qps = round(float(qps_raw), 2) if qps_raw not in (None, "") and float(qps_raw) > 0 else None
        except (TypeError, ValueError):
            max_qps = None
        daily_limit = _clamp_int(cfg_d.get("dl2_daily_redirect_limit"), 0, lo=0, hi=1_000_000) or None

        if (
            weight != 100
            or max_qps is not None
            or daily_limit is not None
            or explicit_mp != "inherit"
            or role_fields["account_role"] != "standalone"
            or extra_fields["strict_lease_max_ips"] is not None
            or extra_fields["ip_switch_cooldown_sec"] > 0
            or bool(extra_fields["proxy_url_masked"])
            or extra_fields["scan_rps"] is not None
            or extra_fields["scan_concurrency"] is not None
            or extra_fields["seed_max_file_size_gb"] is not None
            or extra_fields["seed_min_free_gb"] is not None
            or extra_fields["daily_share_limit"] is not None
            or bool(extra_fields["always_proxy"])
        ):
            has_custom_account_routing = True

        dt_low = str(acc.drive_type or "").strip().lower()
        aid = int(acc.id)
        share_usage = daily_share_usage.get(aid)
        account_rows.append({
            "id": aid,
            "name": str(acc.name or f"#{aid}"),
            "drive_type": dt_low,
            "enabled": bool(acc.enabled),
            "priority": int(getattr(acc, "priority", 0) or 0),
            "account_role": role_fields["account_role"],
            "master_account_id": role_fields["master_account_id"],
            "master_account_ids": role_fields["master_account_ids"],
            "master_playback_policy": explicit_mp,
            "effective_master_policy": dmp if explicit_mp == "inherit" else explicit_mp,
            "dl2_weight": weight,
            "dl2_max_qps": max_qps,
            "dl2_daily_redirect_limit": daily_limit,
            "recent_viewer_ips": [],
            "recent_viewer_ip_count": 0,
            **lease_details.get(aid, {}),
            **restrictions[aid],
            **playback[aid],
            "capacity_unknown": capacity_unknown(acc.profile_json),
            "can_master_storage_only": readiness.get(aid, False),
            "supports_cas_backup": dt_low in CAS_BACKUP_SUPPORTED_DRIVES,
            "supports_multi_role": dt_low != "openlist",
            "has_same_drive_peers": enabled_drive_counts.get(dt_low, 0) >= 2,
            "daily_share_used": share_usage["daily_share_used"] if share_usage else None,
            "effective_daily_share_limit": share_usage["effective_daily_share_limit"] if share_usage else None,
            **extra_fields,
        })

    state = v2.state_fields(db, request)
    has_custom_global = (
        global_policy["route_strategy"] != "priority"
        or any(pack.get("route_strategy") or pack.get("auto_proxy_on_direct_failure")
               for pack in state["policy_v2"]["drive_packs"].values())
        or not global_policy["prefer_cached_account"]
        or global_policy["sticky_scope"] != "auto"
        or global_policy["default_master_policy"] != "master_fallback_only"
        or global_policy["strict_lease_max_ips"] > 0
        or global_policy["entry_rate_limit_mode"] != "observe"
        or global_policy["cross_drive_offload_mode"] != "off"
        or bool(global_policy["trusted_proxy_cidrs"])
        or global_policy["playback_write_max_per_min"] != 30
        or global_policy["playback_write_max_per_hour"] != 240
        or global_policy["replica_disk_trigger_pct"] != 80
        or global_policy["replica_hot_play_threshold"] != 5
        or bool(global_policy["strict_lease_proxy_fallback"])
        or not bool(global_policy["peer_sub_relay_enabled"])
        or global_policy["cloud115_daily_share_limit"] != get_default_cloud115_daily_share_limit()
    )

    return {
        **state,
        "routing_revision": revision,
        "global_policy": global_policy,
        "accounts": account_rows,
        "has_multi_account_drive": has_multi_account_drive,
        "has_custom_routing": bool(has_custom_global or has_custom_account_routing),
        **runtime,
    }


def _assert_expected_revision(db: Session, expected_revision: str | None, *, require_revision: bool = False) -> None:
    exp = str(expected_revision or "").strip()
    if not exp:
        if require_revision:
            raise bad_request("ROUTING_PARAM_INVALID", "缺少必填的乐观锁版本号 expected_revision，请先刷新工作台状态")
        return
    current = compute_routing_revision_for_db(db)
    if exp != current:
        raise conflict(
            "ROUTING_REVISION_CONFLICT",
            f"expected_revision 配置版本已变更（期望 {exp}，当前 {current}），请刷新后再保存",
        )


def read_playback_write_budget_from_db(db: Session) -> tuple[int | None, int | None]:
    setting_row = db.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
    kv_map = parse_dl302_config_kv(setting_row.config_kv if setting_row else "")
    per_min = _parse_optional_clamped_int(kv_map.get(DL302_PLAYBACK_WRITE_MAX_PER_MIN_KEY), lo=1, hi=5000)
    per_hour = _parse_optional_clamped_int(kv_map.get(DL302_PLAYBACK_WRITE_MAX_PER_HOUR_KEY), lo=5, hi=50000)
    return per_min, per_hour


def hydrate_playback_write_budget_from_db(db: Session) -> tuple[int | None, int | None]:
    """仅当数据库持久化了合法整数写频控键时才覆盖运行态，缺省或非法值一律传入 None 清除旧覆盖并回落环境变量默认值。"""
    per_min, per_hour = read_playback_write_budget_from_db(db)
    awc.configure_playback_write_budget(max_per_minute=per_min, max_per_hour=per_hour)
    return per_min, per_hour


def _sync_after_routing_change(db: Session) -> None:
    hydrate_playback_write_budget_from_db(db)
    core_client.invalidate_local_routing_policy_cache()
    core_client.push_runtime_snapshot_best_effort(db=db)
    core_client.schedule_edge_invalidation(event="policy_changed", clear_all=False)


def apply_routing_workbench_update(
    db: Session,
    *,
    expected_revision: str | None = None,
    require_revision: bool = False,
    global_policy: dict[str, Any] | None = None,
    account_updates: list[dict[str, Any]] | None = None,
    expected_policy_revision: int | None = None,
    policy_v2=None, audit_fields=None, request=None,
) -> dict[str, Any]:
    """原子保存工作台全局策略与已改动账号行（严格 optimistic lock + 零破坏存量 config_json）。"""
    from app.services.routing_v2 import policy_store
    locked = v2.lock_topology(db, expected_revision, expected_policy_revision, required=require_revision)
    saved = policy_store.policy_for_row(db, locked)
    before = {node.account_id: node for node in v2.legacy_nodes(db)}

    row = get_or_create_dl302_setting(db)
    kv_map = parse_dl302_config_kv(row.config_kv)

    if isinstance(global_policy, dict) and global_policy:
        if "route_strategy" in global_policy and global_policy["route_strategy"] is not None:
            st = str(global_policy["route_strategy"]).strip().lower()
            if st not in VALID_ROUTE_STRATEGIES:
                raise bad_request("ROUTING_PARAM_INVALID", f"无效的路由策略：{st}")
            kv_map[DL302_DL2_ROUTE_STRATEGY_KEY] = st
        if "prefer_cached_account" in global_policy and global_policy["prefer_cached_account"] is not None:
            kv_map[DL302_DL2_PREFER_CACHED_ACCOUNT_KEY] = "true" if bool(global_policy["prefer_cached_account"]) else "false"
        if "sticky_scope" in global_policy and global_policy["sticky_scope"] is not None:
            sc = str(global_policy["sticky_scope"]).strip().lower()
            if sc not in VALID_STICKY_SCOPES:
                raise bad_request("ROUTING_PARAM_INVALID", f"无效的会话粘性范围：{sc}")
            kv_map[DL302_DL2_STICKY_SCOPE_KEY] = sc
        if "default_master_policy" in global_policy and global_policy["default_master_policy"] is not None:
            mp = str(global_policy["default_master_policy"]).strip().lower()
            if mp not in VALID_MASTER_POLICIES:
                raise bad_request("ROUTING_PARAM_INVALID", f"无效的主号默认策略：{mp}")
            kv_map[DL302_DL2_DEFAULT_MASTER_POLICY_KEY] = mp
        if "trusted_proxy_cidrs" in global_policy and global_policy["trusted_proxy_cidrs"] is not None:
            cidrs = validate_cidr_entries(_parse_cidr_list(global_policy["trusted_proxy_cidrs"]))
            kv_map[DL302_TRUSTED_PROXY_CIDRS_KEY] = ",".join(cidrs)
        if "entry_rate_limit_mode" in global_policy and global_policy["entry_rate_limit_mode"] is not None:
            em = str(global_policy["entry_rate_limit_mode"]).strip().lower()
            if em not in VALID_ENTRY_LIMIT_MODES:
                raise bad_request("ROUTING_PARAM_INVALID", f"无效的入口限流模式：{em}")
            kv_map[DL302_ENTRY_RATE_LIMIT_MODE_KEY] = em
        if "cross_drive_offload_mode" in global_policy and global_policy["cross_drive_offload_mode"] is not None:
            cm = str(global_policy["cross_drive_offload_mode"]).strip().lower()
            if cm not in VALID_CROSS_DRIVE_OFFLOAD_MODES:
                raise bad_request("ROUTING_PARAM_INVALID", f"无效的跨盘低风控卸载模式：{cm}")
            kv_map[DL302_CROSS_DRIVE_OFFLOAD_MODE_KEY] = cm
        if "strict_lease_proxy_fallback" in global_policy and global_policy["strict_lease_proxy_fallback"] is not None:
            kv_map[DL302_STRICT_LEASE_PROXY_FALLBACK_KEY] = "true" if bool(global_policy["strict_lease_proxy_fallback"]) else "false"
        if "peer_sub_relay_enabled" in global_policy and global_policy["peer_sub_relay_enabled"] is not None:
            kv_map[DL302_PEER_SUB_RELAY_ENABLED_KEY] = "true" if bool(global_policy["peer_sub_relay_enabled"]) else "false"
        int_specs = (
            ("entry_cold_rpm", DL302_ENTRY_COLD_RPM_KEY, 120, 10, 10000),
            ("entry_hot_rpm", DL302_ENTRY_HOT_RPM_KEY, 600, 20, 50000),
            ("entry_proxy_concurrency", DL302_ENTRY_PROXY_CONCURRENCY_KEY, 32, 1, 2000),
            ("entry_metadata_rpm", DL302_ENTRY_METADATA_RPM_KEY, 300, 10, 20000),
            ("strict_lease_max_ips", DL302_STRICT_LEASE_MAX_IPS_KEY, 0, 0, 100),
            ("strict_lease_hold_sec", DL302_STRICT_LEASE_HOLD_SEC_KEY, 1800, 120, 21600),
            ("playback_write_max_per_min", DL302_PLAYBACK_WRITE_MAX_PER_MIN_KEY, 30, 1, 5000),
            ("playback_write_max_per_hour", DL302_PLAYBACK_WRITE_MAX_PER_HOUR_KEY, 240, 5, 50000),
            ("dl2_jit_timeout_sec", DL302_DL2_JIT_TIMEOUT_SEC_KEY, 10, 3, 30),
            ("replica_disk_trigger_pct", DL302_REPLICA_DISK_TRIGGER_PCT_KEY, 80, 50, 95),
            ("replica_hot_play_threshold", DL302_REPLICA_HOT_PLAY_THRESHOLD_KEY, 5, 1, 50),
            ("cloud115_daily_share_limit", DL302_CLOUD115_DAILY_SHARE_LIMIT_KEY,
             get_default_cloud115_daily_share_limit(), 0, MAX_CLOUD115_DAILY_SHARE_LIMIT),
        )
        for field_key, kv_key, dft, lo, hi in int_specs:
            if field_key in global_policy and global_policy[field_key] is not None:
                val = _clamp_int(global_policy[field_key], dft, lo=lo, hi=hi)
                kv_map[kv_key] = str(val)
        row.config_kv = serialize_dl302_config_kv(kv_map)

    updated_account_ids: list[int] = []
    for item in account_updates or []:
        aid = int(item.get("account_id") or item.get("id") or 0)
        if aid <= 0:
            continue
        acc = db.get(DriveAccount, aid)
        if acc is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", f"网盘账号 #{aid} 不存在")
        pri_changed = False
        if "priority" in item and item["priority"] is not None:
            new_pri = _clamp_int(item["priority"], int(acc.priority or 0), lo=0, hi=9999)
            if int(acc.priority or 0) != new_pri:
                acc.priority = new_pri
                pri_changed = True
        if "capacity_warning_threshold" in item and item["capacity_warning_threshold"] is not None:
            new_cap = _clamp_int(item["capacity_warning_threshold"], int(getattr(acc, "capacity_warning_threshold", 85) or 85), lo=1, hi=100)
            if int(getattr(acc, "capacity_warning_threshold", 85) or 85) != new_cap:
                acc.capacity_warning_threshold = new_cap
                pri_changed = True
        has_cfg_fields = any(
            k in item for k in (
                "dl2_weight", "dl2_max_qps", "dl2_daily_redirect_limit", "master_playback_policy",
                "strict_lease_max_ips", "ip_switch_cooldown_sec", "account_group", "proxy_url",
                "clear_proxy", "scan_rps", "scan_concurrency",
                "offload_mode", "replica_cache_dir", "replica_quota_gb",
                "seed_max_file_size_gb", "seed_min_free_gb", "daily_share_limit",
                "always_proxy",
            )
        )
        cfg_changed = False
        if has_cfg_fields:
            cfg = _load_raw_account_config_dict(acc)
            if "dl2_weight" in item and item["dl2_weight"] is not None:
                cfg["dl2_weight"] = _clamp_int(item["dl2_weight"], 100, lo=0, hi=100)
                cfg_changed = True
            if "dl2_max_qps" in item:
                qv = item["dl2_max_qps"]
                if qv is None or str(qv).strip() == "" or float(qv) <= 0:
                    cfg.pop("dl2_max_qps", None)
                else:
                    cfg["dl2_max_qps"] = min(50.0, round(float(qv), 2))
                cfg_changed = True
            if "dl2_daily_redirect_limit" in item:
                dv = item["dl2_daily_redirect_limit"]
                if dv is None or str(dv).strip() == "" or int(dv) <= 0:
                    cfg.pop("dl2_daily_redirect_limit", None)
                else:
                    cfg["dl2_daily_redirect_limit"] = min(1_000_000, int(dv))
                cfg_changed = True
            if "master_playback_policy" in item and item["master_playback_policy"] is not None:
                mp = str(item["master_playback_policy"]).strip().lower()
                if mp not in VALID_ACCOUNT_MASTER_POLICIES:
                    raise bad_request("ROUTING_PARAM_INVALID", f"无效的账号主号策略：{mp}")
                if mp == "inherit":
                    cfg.pop("master_playback_policy", None)
                else:
                    cfg["master_playback_policy"] = mp
                cfg_changed = True
            if _apply_workbench_account_extra_patch(acc, item, cfg):
                cfg_changed = True
            if cfg_changed:
                acc.config_json = json.dumps(cfg, ensure_ascii=False)
        if pri_changed or cfg_changed:
            updated_account_ids.append(aid)

    db.flush()
    if policy_v2 is None:
        gp_cidrs = global_policy.get("trusted_proxy_cidrs") if isinstance(global_policy, dict) and "trusted_proxy_cidrs" in global_policy else None
        v2.sync_legacy(db, before=before, guard=True, trusted_proxy_cidrs=gp_cidrs, saved=saved)
    else:
        try:
            policy_v2 = v2.merge_account_updates(db, policy_v2, account_updates or [], before)
            v2.validate_final(db, policy_v2, previous=saved)
            policy_store.save_policy_v2(db, policy_v2, expected_revision=expected_policy_revision)
        except ValueError as exc:
            raise bad_request("VALIDATION_ERROR", str(exc)) from exc
    if audit_fields:
        from app.services import audit
        audit.write_audit_log(db, **audit_fields, action="dl302.routing_workbench.update",
            target_type="dl302_routing", target_id=compute_routing_revision_for_db(db), success=True,
            detail=f"updated_accounts={len(updated_account_ids)}")
    db.commit()
    _sync_after_routing_change(db)
    state = get_routing_workbench_state(db, request=request)
    state["updated_account_ids"] = updated_account_ids
    return state


def update_account_role_lightweight(
    db: Session,
    *,
    account_id: int,
    account_role: str,
    master_account_id: int | None = None,
    master_account_ids: list[int] | None = None,
    master_playback_policy: str | None = None,
    expected_revision: str | None = None,
    require_revision: bool = False,
    expected_policy_revision: int | None = None, audit_fields=None,
) -> dict[str, Any]:
    """工作台行尾「改角色」轻量独立保存（支持 1 子号多选共享同盘多主号、绑独立号自动升主号、切子号/灾备统一清目录、防误锁断播护栏）。"""
    v2.lock_topology(db, expected_revision, expected_policy_revision, required=require_revision)
    before = {node.account_id: node for node in v2.legacy_nodes(db)}

    aid = int(account_id or 0)
    acc = db.get(DriveAccount, aid)
    if acc is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", f"网盘账号 #{aid} 不存在")

    role = str(account_role or "standalone").strip().lower()
    if role not in VALID_ACCOUNT_ROLES:
        raise bad_request("ROUTING_ACCOUNT_ROLE_INVALID", f"不支持的账号角色：{role}")
    acc_dt_norm = str(acc.drive_type or "").strip().lower()
    if acc_dt_norm == "openlist" and role != "standalone":
        raise bad_request("OPENLIST_ROLE_FORBIDDEN", "OpenList 边缘网盘仅支持独立账号角色（禁止设为主号/子号/灾备盘）")
    if role == "cas_backup" and acc_dt_norm not in CAS_BACKUP_SUPPORTED_DRIVES:
        raise bad_request("ROUTING_ACCOUNT_ROLE_INVALID", f"当前网盘类型（{acc_dt_norm}）暂不支持作为纯秒传灾备盘角色")

    cfg = _load_raw_account_config_dict(acc)
    cur_fields = extract_account_role_fields(cfg)
    cur_role = cur_fields["account_role"]
    old_master_ids = set(cur_fields["master_account_ids"]) if cur_role == "sub_player" else set()
    if cur_role == "master" and role != "master":
        for other in db.execute(select(DriveAccount).where(DriveAccount.id != aid)).scalars().all():
            other_cfg = AdapterRegistry.parse_config_json(other.drive_type, other.config_json, other.cookie)
            other_fields = extract_account_role_fields(other_cfg if isinstance(other_cfg, dict) else {})
            if other_fields["account_role"] == "sub_player" and aid in other_fields["master_account_ids"]:
                raise bad_request(
                    "ROUTING_ACCOUNT_ROLE_INVALID",
                    f"仍有播放子号（{other.name}）绑定到该主号，请先解绑或迁移子号后再降级该主号",
                )
    promoted_masters: list[tuple[int, str]] = []
    if role == "sub_player":
        mids = normalize_master_account_ids(master_account_ids, master_account_id)
        if not mids or aid in mids:
            raise bad_request("ROUTING_ACCOUNT_ROLE_INVALID", "播放子号必须至少绑定一个有效的其他同盘主号（不能绑定自己）")
        acc_dt = str(acc.drive_type or "").strip().lower()
        for mid in mids:
            master_acc = db.get(DriveAccount, mid)
            if master_acc is None:
                raise bad_request("ROUTING_ACCOUNT_ROLE_INVALID", f"绑定的主号 #{mid} 不存在")
            if str(master_acc.drive_type or "").strip().lower() != acc_dt:
                raise bad_request("ROUTING_ACCOUNT_ROLE_INVALID", "播放子号只能绑定同一网盘类型的主号")
            if not bool(master_acc.enabled):
                raise bad_request("ROUTING_ACCOUNT_ROLE_INVALID", f"绑定的主号「{master_acc.name}」当前未启用，请先启用后再绑定")
            m_cfg = _load_raw_account_config_dict(master_acc)
            m_role = extract_account_role_fields(m_cfg)["account_role"]
            if m_role == "standalone":
                m_cfg["account_role"] = "master"
                master_acc.config_json = json.dumps(m_cfg, ensure_ascii=False)
                promoted_masters.append((int(master_acc.id), str(master_acc.name or f"#{master_acc.id}")))
            elif m_role != "master":
                raise bad_request("ROUTING_ACCOUNT_ROLE_INVALID", f"账号「{master_acc.name}」为子号或灾备盘，播放子号只能绑定同盘「主存储号」或「独立号」")
        cfg["account_role"] = "sub_player"
        cfg["master_account_ids"] = mids
        cfg["master_account_id"] = mids[0]
        for dk in _CAS_BACKUP_CLEAR_DIR_KEYS:
            cfg.pop(dk, None)
    else:
        cfg["account_role"] = role
        cfg.pop("master_account_id", None)
        cfg.pop("master_account_ids", None)
        if role == "cas_backup":
            for dk in _CAS_BACKUP_CLEAR_DIR_KEYS:
                cfg.pop(dk, None)

    if master_playback_policy is not None:
        mp = str(master_playback_policy).strip().lower()
        if mp not in VALID_ACCOUNT_MASTER_POLICIES:
            raise bad_request("ROUTING_PARAM_INVALID", f"无效的主号策略：{mp}")
        if mp == "inherit":
            cfg.pop("master_playback_policy", None)
        else:
            cfg["master_playback_policy"] = mp

    acc.config_json = json.dumps(cfg, ensure_ascii=False)
    db.flush()
    new_master_ids = set(extract_account_role_fields(cfg)["master_account_ids"]) if role == "sub_player" else set()
    demoted_masters = demote_orphaned_masters_if_unbound(db, old_master_ids - new_master_ids)
    explicit_storage = role == "master" and str(master_playback_policy or "").strip().lower() == "master_storage_only"
    v2.sync_legacy(db, before=before, guard=True, role_edit_ids={aid} if explicit_storage else None,
                   promoted_ids={mid for mid, _ in promoted_masters})
    if audit_fields:
        from app.services import audit
        audit.write_audit_log(db, **audit_fields, action="dl302.routing_workbench.role", target_type="drive_account",
                              target_id=str(aid), success=True, detail=f"role={role}")
    db.commit()
    _sync_after_routing_change(db)
    state = get_routing_workbench_state(db)
    state["updated_account_id"] = aid
    if promoted_masters:
        state["auto_promoted_master_id"] = promoted_masters[0][0]
        state["auto_promoted_master_name"] = "、".join(name for _, name in promoted_masters)
        state["auto_promoted_master_ids"] = [pid for pid, _ in promoted_masters]
        state["auto_promoted_master_names"] = [name for _, name in promoted_masters]
    if demoted_masters:
        state["auto_demoted_master_ids"] = [did for did, _ in demoted_masters]
        state["auto_demoted_master_names"] = [name for _, name in demoted_masters]
    return state


def auto_assign_multi_account_roles(
    db: Session,
    *,
    expected_revision: str | None = None,
    require_revision: bool = False,
    dry_run: bool = False,
    expected_policy_revision: int | None = None, audit_fields=None,
) -> dict[str, Any]:
    """一键按网盘自动分配「1 主存号 + N 播放子号」：仅处理尚未绑定子号的多账号支持盘，零覆写已配置拓扑。"""
    v2.lock_topology(db, expected_revision, expected_policy_revision, required=require_revision)
    before = {node.account_id: node for node in v2.legacy_nodes(db)}
    evidence = v2.distribution(db)
    diffs = []

    enabled_accs = (
        db.execute(select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.priority.asc(), DriveAccount.id.asc()))
        .scalars()
        .all()
    )
    by_drive: dict[str, list[tuple[DriveAccount, dict[str, Any], dict[str, Any]]]] = {}
    for acc in enabled_accs:
        dt = str(acc.drive_type or "").strip().lower()
        if dt not in AUTO_ASSIGN_ELIGIBLE_DRIVES:
            continue
        cfg = _load_raw_account_config_dict(acc)
        rf = extract_account_role_fields(cfg)
        by_drive.setdefault(dt, []).append((acc, cfg, rf))

    assigned_groups: list[dict[str, Any]] = []
    assigned_sub_count = 0
    for dt, items in by_drive.items():
        if len(items) < 2:
            continue
        if any(rf["account_role"] == "sub_player" for _, _, rf in items):
            continue
        primaries = [(acc, cfg, rf) for acc, cfg, rf in items if rf["account_role"] in {"master", "standalone"}]
        if len(primaries) < 2:
            continue
        primaries.sort(
            key=lambda x: (
                -int(evidence.get(x[0].id, {}).get("sources", 0)),
                -max(0, evidence.get(x[0].id, {}).get("files", 0) - evidence.get(x[0].id, {}).get("replicas", 0)),
                -int(any(x[1].get(k) for k in _CAS_BACKUP_CLEAR_DIR_KEYS)),
                0 if x[2]["account_role"] == "master" else 1,
                0 if bool(getattr(x[0], "is_default", False)) else 1,
                int(getattr(x[0], "priority", 0) or 0),
                int(x[0].id),
            )
        )
        m_acc, m_cfg, m_rf = primaries[0]
        prior_master = m_cfg.copy()
        if not any(item[2]["account_role"] == "standalone" for item in primaries[1:]):
            continue
        if m_rf["account_role"] != "master":
            m_cfg["account_role"] = "master"
            m_cfg.pop("master_account_id", None)
            m_cfg.pop("master_account_ids", None)
        m_cfg["master_playback_policy"] = "master_fallback_only"
        diffs.append(v2.config_diff(m_acc, prior_master, m_cfg))
        if not dry_run:
            m_acc.config_json = json.dumps(m_cfg, ensure_ascii=False)
        sub_ids: list[int] = []
        sub_names: list[str] = []
        for s_acc, s_cfg, s_rf in primaries[1:]:
            if s_rf["account_role"] != "standalone":
                continue
            prior_sub = s_cfg.copy()
            s_cfg["account_role"] = "sub_player"
            s_cfg["master_account_id"] = int(m_acc.id)
            s_cfg["master_account_ids"] = [int(m_acc.id)]
            s_cfg.pop("master_playback_policy", None)
            for dk in _CAS_BACKUP_CLEAR_DIR_KEYS:
                s_cfg.pop(dk, None)
            diffs.append(v2.config_diff(s_acc, prior_sub, s_cfg))
            if not dry_run:
                s_acc.config_json = json.dumps(s_cfg, ensure_ascii=False)
            sub_ids.append(int(s_acc.id))
            sub_names.append(str(s_acc.name or f"#{s_acc.id}"))
        if sub_ids:
            assigned_sub_count += len(sub_ids)
            assigned_groups.append({
                "drive_type": dt,
                "master_id": int(m_acc.id),
                "master_name": str(m_acc.name or f"#{m_acc.id}"),
                "sub_ids": sub_ids,
                "sub_names": sub_names,
            })

    if assigned_groups and not dry_run:
        db.flush()
        v2.sync_legacy(db, before=before, guard=True)
        if audit_fields:
            from app.services import audit
            audit.write_audit_log(db, **audit_fields, action="dl302.routing_workbench.auto_assign",
                target_type="dl302_routing", target_id=compute_routing_revision_for_db(db),
                success=True, detail=f"groups={len(assigned_groups)}")
        db.commit()
        _sync_after_routing_change(db)

    state = {} if dry_run else get_routing_workbench_state(db)
    state.update(dry_run=dry_run, diff=diffs, distribution=evidence)
    state["assigned_groups"] = assigned_groups
    state["assigned_sub_count"] = assigned_sub_count
    return state
