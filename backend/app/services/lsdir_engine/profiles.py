"""v2.46.1: 分网盘扫盘策略与独立 Profile 注册表（每个网盘独立限流/并发/攒批，支持单账号覆写）。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import ipaddress
import logging
import threading
from typing import Any
from urllib.parse import urlparse

from app.core.net_safety import validate_outbound_url
from app.core.version import APP_VERSION
from app.services.community_rules_bundle import get_drive_risk_hints

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DriveScanProfile:
    drive_type: str
    display_name: str
    default_rps: float
    min_rps: float
    max_rps: float
    default_concurrency: int
    max_concurrency: int
    batch_commit_dirs: int = 8
    batch_commit_items: int = 400
    page_size_hint: int = 1000
    rate_limit_cooldown_sec: float = 30.0
    risk_cooldown_sec: float = 180.0
    supports_mtime_prune: bool = True
    strategy_note: str = ""
    # v2.49.0: 分网盘交互式目录浏览结构、缓存软 TTL 与防风控阈值
    dir_id_mode: str = "id"  # "id" (按 parent_fid 索引直查) | "path" (按路径直寻，如百度网盘)
    root_fid: str = "0"
    browse_risk_level: str = "moderate"  # "strict" | "moderate" | "relaxed"
    browse_hot_ttl_sec: int = 120
    browse_normal_ttl_sec: int = 600
    browse_cold_ttl_sec: int = 1800
    browse_dir_picker_ttl_sec: int = 45
    browse_min_refresh_interval_sec: float = 15.0
    browse_search_cooldown_sec: float = 5.0
    browse_max_items: int = 1000
    browse_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_browse_summary(self) -> dict[str, Any]:
        return {
            "drive_type": self.drive_type,
            "display_name": self.display_name,
            "dir_id_mode": self.dir_id_mode,
            "root_fid": self.root_fid,
            "risk_level": self.browse_risk_level,
            "hot_ttl_sec": self.browse_hot_ttl_sec,
            "normal_ttl_sec": self.browse_normal_ttl_sec,
            "cold_ttl_sec": self.browse_cold_ttl_sec,
            "dir_picker_ttl_sec": self.browse_dir_picker_ttl_sec,
            "min_refresh_interval_sec": self.browse_min_refresh_interval_sec,
            "search_cooldown_sec": self.browse_search_cooldown_sec,
            "max_items": self.browse_max_items,
            "rate_limit_cooldown_sec": self.rate_limit_cooldown_sec,
            "risk_cooldown_sec": self.risk_cooldown_sec,
            "browse_note": self.browse_note or self.strategy_note,
        }


# 每个网盘按 GitHub 社区实测与官方风控阈值单独定制，彻底告别一刀切全局配置
_DRIVE_SCAN_PROFILES: dict[str, DriveScanProfile] = {
    "115": DriveScanProfile(
        drive_type="115",
        display_name="115 网盘",
        default_rps=1.0,
        min_rps=0.15,
        max_rps=2.5,
        default_concurrency=1,
        max_concurrency=2,
        batch_commit_dirs=8,
        batch_commit_items=500,
        page_size_hint=1150,
        rate_limit_cooldown_sec=35.0,
        risk_cooldown_sec=240.0,
        supports_mtime_prune=True,
        strategy_note="单并发均衡带抖动令牌桶（0.8~1.2 req/s + 流式扁平极速建库 + limit=1150 + 115 ** 风控护栏）",
        dir_id_mode="id",
        root_fid="0",
        browse_risk_level="strict",
        browse_hot_ttl_sec=180,
        browse_normal_ttl_sec=900,
        browse_cold_ttl_sec=2700,
        browse_dir_picker_ttl_sec=90,
        browse_min_refresh_interval_sec=20.0,
        browse_search_cooldown_sec=8.0,
        browse_max_items=1150,
        browse_note="ID 索引直查 + 单页 1150 上限 + 生活事件保鲜；严控 20s 刷新冷却与 240s ** 风控熔断",
    ),
    "123pan": DriveScanProfile(
        drive_type="123pan",
        display_name="123 云盘",
        default_rps=2.5,
        min_rps=0.2,
        max_rps=5.0,
        default_concurrency=2,
        max_concurrency=4,
        batch_commit_dirs=10,
        batch_commit_items=500,
        page_size_hint=100,
        rate_limit_cooldown_sec=25.0,
        risk_cooldown_sec=120.0,
        supports_mtime_prune=True,
        strategy_note="高 QPS 独立双并发令牌桶，与 115 彻底解耦",
        dir_id_mode="id",
        root_fid="0",
        browse_risk_level="moderate",
        browse_hot_ttl_sec=90,
        browse_normal_ttl_sec=480,
        browse_cold_ttl_sec=1500,
        browse_dir_picker_ttl_sec=35,
        browse_min_refresh_interval_sec=15.0,
        browse_search_cooldown_sec=6.0,
        browse_max_items=1000,
        browse_note="ID 索引直查 + 官方 100/页 Page/游标双模翻页（首屏上限 1000）；15s 刷新防抖保护",
    ),
    "cloud189": DriveScanProfile(
        drive_type="cloud189",
        display_name="天翼云盘",
        default_rps=3.0,
        min_rps=0.25,
        max_rps=6.0,
        default_concurrency=3,
        max_concurrency=4,
        batch_commit_dirs=12,
        batch_commit_items=600,
        page_size_hint=500,
        rate_limit_cooldown_sec=20.0,
        risk_cooldown_sec=90.0,
        supports_mtime_prune=True,
        strategy_note="大分页自适应（500→200→60 自动回退）+ 三并发高速扫树",
        dir_id_mode="id",
        root_fid="0",
        browse_risk_level="relaxed",
        browse_hot_ttl_sec=90,
        browse_normal_ttl_sec=420,
        browse_cold_ttl_sec=1200,
        browse_dir_picker_ttl_sec=30,
        browse_min_refresh_interval_sec=10.0,
        browse_search_cooldown_sec=4.0,
        browse_max_items=1000,
        browse_note="ID 索引直查 + 高吞吐大分页（500/页，首屏上限 1000）；低风控短 TTL 敏捷刷新",
    ),
    "baidu": DriveScanProfile(
        drive_type="baidu",
        display_name="百度网盘",
        default_rps=1.5,
        min_rps=0.2,
        max_rps=3.5,
        default_concurrency=2,
        max_concurrency=3,
        batch_commit_dirs=10,
        batch_commit_items=500,
        page_size_hint=1000,
        rate_limit_cooldown_sec=30.0,
        risk_cooldown_sec=150.0,
        supports_mtime_prune=True,
        strategy_note="单页 limit=1000（翻页数降至 1/5）+ 双并发",
        dir_id_mode="path",
        root_fid="/",
        browse_risk_level="moderate",
        browse_hot_ttl_sec=120,
        browse_normal_ttl_sec=600,
        browse_cold_ttl_sec=1800,
        browse_dir_picker_ttl_sec=45,
        browse_min_refresh_interval_sec=15.0,
        browse_search_cooldown_sec=6.0,
        browse_max_items=1000,
        browse_note="原生路径直寻（0 次逐级寻 fid）+ 单页 1000；均衡 15s 冷却",
    ),
    "aliyun": DriveScanProfile(
        drive_type="aliyun",
        display_name="阿里云盘",
        default_rps=1.2,
        min_rps=0.15,
        max_rps=2.5,
        default_concurrency=1,
        max_concurrency=2,
        batch_commit_dirs=8,
        batch_commit_items=400,
        page_size_hint=100,
        rate_limit_cooldown_sec=30.0,
        risk_cooldown_sec=150.0,
        supports_mtime_prune=True,
        strategy_note="严控单并发防 ExceedMaxConcurrency + 游标分页",
        dir_id_mode="id",
        root_fid="root",
        browse_risk_level="strict",
        browse_hot_ttl_sec=150,
        browse_normal_ttl_sec=720,
        browse_cold_ttl_sec=2400,
        browse_dir_picker_ttl_sec=60,
        browse_min_refresh_interval_sec=20.0,
        browse_search_cooldown_sec=8.0,
        browse_max_items=600,
        browse_note="ID 索引直查（root 根）+ 交互上限 600 防多页卡顿；20s 冷却防 ExceedMaxConcurrency",
    ),
    "quark": DriveScanProfile(
        drive_type="quark",
        display_name="夸克网盘",
        default_rps=1.0,
        min_rps=0.15,
        max_rps=2.0,
        default_concurrency=1,
        max_concurrency=2,
        batch_commit_dirs=8,
        batch_commit_items=500,
        page_size_hint=1000,
        rate_limit_cooldown_sec=35.0,
        risk_cooldown_sec=180.0,
        supports_mtime_prune=True,
        strategy_note="保守单并发平滑令牌桶，防 429 与 100KB/s 限速",
        dir_id_mode="id",
        root_fid="0",
        browse_risk_level="strict",
        browse_hot_ttl_sec=180,
        browse_normal_ttl_sec=900,
        browse_cold_ttl_sec=3600,
        browse_dir_picker_ttl_sec=90,
        browse_min_refresh_interval_sec=25.0,
        browse_search_cooldown_sec=10.0,
        browse_max_items=1000,
        browse_note="ID 索引直查 + 媒体库冷区 60m 长缓存 + 单页 1000；严格 25s 刷新冷却防 429/100KB 限速",
    ),
    "uc": DriveScanProfile(
        drive_type="uc",
        display_name="UC 网盘",
        default_rps=1.0,
        min_rps=0.15,
        max_rps=2.0,
        default_concurrency=1,
        max_concurrency=2,
        batch_commit_dirs=8,
        batch_commit_items=500,
        page_size_hint=1000,
        rate_limit_cooldown_sec=35.0,
        risk_cooldown_sec=180.0,
        supports_mtime_prune=True,
        strategy_note="保守单并发平滑令牌桶，防 429 风控",
        dir_id_mode="id",
        root_fid="0",
        browse_risk_level="strict",
        browse_hot_ttl_sec=180,
        browse_normal_ttl_sec=900,
        browse_cold_ttl_sec=3600,
        browse_dir_picker_ttl_sec=90,
        browse_min_refresh_interval_sec=25.0,
        browse_search_cooldown_sec=10.0,
        browse_max_items=1000,
        browse_note="ID 索引直查 + 媒体库冷区 60m 长缓存 + 单页 1000；严格 25s 刷新冷却防 429 风控",
    ),
    "cloud139": DriveScanProfile(
        drive_type="cloud139",
        display_name="中国移动云盘",
        default_rps=2.0,
        min_rps=0.2,
        max_rps=4.0,
        default_concurrency=2,
        max_concurrency=3,
        batch_commit_dirs=10,
        batch_commit_items=500,
        page_size_hint=1000,
        rate_limit_cooldown_sec=25.0,
        risk_cooldown_sec=120.0,
        supports_mtime_prune=True,
        strategy_note="1000 条游标分页 + 双并发（遇 403/500 自动降回单并发）",
        dir_id_mode="id",
        root_fid="/",
        browse_risk_level="relaxed",
        browse_hot_ttl_sec=90,
        browse_normal_ttl_sec=480,
        browse_cold_ttl_sec=1500,
        browse_dir_picker_ttl_sec=35,
        browse_min_refresh_interval_sec=12.0,
        browse_search_cooldown_sec=5.0,
        browse_max_items=1000,
        browse_note="ID 索引直查（/ 根）+ 1000 游标单页极速浏览；12s 轻量刷新防抖",
    ),
    "xunlei": DriveScanProfile(
        drive_type="xunlei",
        display_name="迅雷云盘",
        default_rps=1.5,
        min_rps=0.2,
        max_rps=3.0,
        default_concurrency=1,
        max_concurrency=2,
        batch_commit_dirs=8,
        batch_commit_items=500,
        page_size_hint=1000,
        rate_limit_cooldown_sec=25.0,
        risk_cooldown_sec=120.0,
        supports_mtime_prune=True,
        strategy_note="1000 条分页 + 平滑限流",
        dir_id_mode="id",
        root_fid="0",
        browse_risk_level="moderate",
        browse_hot_ttl_sec=120,
        browse_normal_ttl_sec=600,
        browse_cold_ttl_sec=1800,
        browse_dir_picker_ttl_sec=45,
        browse_min_refresh_interval_sec=15.0,
        browse_search_cooldown_sec=6.0,
        browse_max_items=1000,
        browse_note="ID 索引直查 + 1000 游标单页加载；均衡 15s 刷新冷却",
    ),
    "guangya": DriveScanProfile(
        drive_type="guangya",
        display_name="光鸭云盘",
        default_rps=1.5,
        min_rps=0.2,
        max_rps=3.0,
        default_concurrency=2,
        max_concurrency=3,
        batch_commit_dirs=8,
        batch_commit_items=400,
        page_size_hint=100,
        rate_limit_cooldown_sec=20.0,
        risk_cooldown_sec=120.0,
        supports_mtime_prune=True,
        strategy_note="独立双并发平滑限流",
        dir_id_mode="id",
        root_fid="0",
        browse_risk_level="moderate",
        browse_hot_ttl_sec=120,
        browse_normal_ttl_sec=600,
        browse_cold_ttl_sec=1800,
        browse_dir_picker_ttl_sec=45,
        browse_min_refresh_interval_sec=12.0,
        browse_search_cooldown_sec=5.0,
        browse_max_items=500,
        browse_note="ID 索引直查 + 100/页交互上限 500 防翻页卡顿；12s 冷却",
    ),
    # v3.2.0 OL-INV-4：OpenList 边缘网盘独立低并发桶，与原生 10 盘令牌桶完全隔离
    "openlist": DriveScanProfile(
        drive_type="openlist",
        display_name="OpenList 边缘网盘",
        default_rps=1.5,
        min_rps=0.2,
        max_rps=3.0,
        default_concurrency=1,
        max_concurrency=2,
        batch_commit_dirs=6,
        batch_commit_items=200,
        page_size_hint=200,
        rate_limit_cooldown_sec=30.0,
        risk_cooldown_sec=120.0,
        supports_mtime_prune=False,
        strategy_note="保守单并发路径直寻，仅扫描白名单挂载子树，适配异构边缘后端",
        dir_id_mode="path",
        root_fid="/",
        browse_risk_level="moderate",
        browse_hot_ttl_sec=90,
        browse_normal_ttl_sec=480,
        browse_cold_ttl_sec=1800,
        browse_dir_picker_ttl_sec=45,
        browse_min_refresh_interval_sec=15.0,
        browse_search_cooldown_sec=6.0,
        browse_max_items=500,
        browse_note="路径直寻 + 挂载白名单强收敛；保守单并发防上游网盘限流",
    ),
}

_FALLBACK_PROFILE = DriveScanProfile(
    drive_type="default",
    display_name="通用网盘",
    default_rps=1.2,
    min_rps=0.15,
    max_rps=3.0,
    default_concurrency=1,
    max_concurrency=2,
    batch_commit_dirs=8,
    batch_commit_items=400,
    page_size_hint=500,
    strategy_note="通用安全扫盘策略",
    dir_id_mode="id",
    root_fid="0",
    browse_risk_level="moderate",
    browse_hot_ttl_sec=120,
    browse_normal_ttl_sec=600,
    browse_cold_ttl_sec=1800,
    browse_dir_picker_ttl_sec=45,
    browse_min_refresh_interval_sec=15.0,
    browse_search_cooldown_sec=5.0,
    browse_max_items=1000,
    browse_note="通用安全目录浏览策略",
)


def normalize_drive_type_key(drive_type: str | None) -> str:
    dt = str(drive_type or "").strip().lower()
    if dt == "189":
        return "cloud189"
    if dt == "139":
        return "cloud139"
    if dt == "123":
        return "123pan"
    return dt


def _apply_risk_hints(profile: DriveScanProfile) -> DriveScanProfile:
    hints = get_drive_risk_hints().get(profile.drive_type)
    if not hints:
        return profile
    updates = {}
    if "default_rps_x100" in hints:
        rps = hints["default_rps_x100"] / 100.0
        updates["default_rps"] = round(max(profile.min_rps, min(profile.max_rps, rps)), 2)
    if "default_concurrency" in hints:
        updates["default_concurrency"] = max(1, min(profile.max_concurrency, hints["default_concurrency"]))
    for key in ("rate_limit_cooldown_sec", "risk_cooldown_sec"):
        if key in hints:
            updates[key] = float(hints[key])
    return replace(profile, **updates) if updates else profile


def get_drive_scan_profile(drive_type: str | None) -> DriveScanProfile:
    key = normalize_drive_type_key(drive_type)
    return _apply_risk_hints(_DRIVE_SCAN_PROFILES.get(key, _FALLBACK_PROFILE))


def list_drive_scan_profiles() -> dict[str, dict[str, Any]]:
    from app.core.settings import get_settings

    include_openlist = bool(get_settings().enable_openlist_drive_plugin)
    return {k: _apply_risk_hints(v).to_dict() for k, v in _DRIVE_SCAN_PROFILES.items()
            if include_openlist or k != "openlist"}


def _parse_optional_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        out = float(val)
        return out if out > 0 else None
    except (TypeError, ValueError) as exc:
        logger.debug("ignore invalid optional float val=%r: %s", val, exc)
        return None


def _parse_optional_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        out = int(val)
        return out if out > 0 else None
    except (TypeError, ValueError) as exc:
        logger.debug("ignore invalid optional int val=%r: %s", val, exc)
        return None


@dataclass(frozen=True)
class EffectiveScanSettings:
    profile: DriveScanProfile
    rps: float
    min_rps: float
    max_rps: float
    concurrency: int
    batch_commit_dirs: int
    batch_commit_items: int


def resolve_effective_scan_settings(
    drive_type: str | None,
    runtime_config: dict[str, Any] | None = None,
    *,
    request_interval_sec: float | None = None,
    max_concurrency_override: int | None = None,
    is_sqlite: bool = False,
) -> EffectiveScanSettings:
    """结合盘型默认 Profile、账号级覆写（scan_rps / scan_concurrency）与调用方显式参数推导生效配置。"""
    prof = get_drive_scan_profile(drive_type)
    cfg = runtime_config if isinstance(runtime_config, dict) else {}

    eff_rps = prof.default_rps
    acc_rps = _parse_optional_float(cfg.get("scan_rps"))
    if acc_rps is not None:
        eff_rps = max(prof.min_rps, min(prof.max_rps, acc_rps))
    if request_interval_sec is not None:
        iv = _parse_optional_float(request_interval_sec)
        if iv is not None:
            clamped_iv = max(0.15, min(30.0, iv))
            eff_rps = max(prof.min_rps, min(prof.max_rps, round(1.0 / clamped_iv, 4)))

    eff_conc = prof.default_concurrency
    acc_conc = _parse_optional_int(cfg.get("scan_concurrency"))
    if acc_conc is not None:
        eff_conc = max(1, min(prof.max_concurrency, acc_conc))
    if max_concurrency_override is not None:
        ov = _parse_optional_int(max_concurrency_override)
        if ov is not None:
            eff_conc = max(1, min(prof.max_concurrency, ov))

    # SQLite 下单账号并发与批量保持温和，避免长时间写事务阻塞其他路由
    batch_dirs = prof.batch_commit_dirs
    batch_items = prof.batch_commit_items
    if is_sqlite:
        batch_dirs = min(batch_dirs, 12)
        batch_items = min(batch_items, 500)

    return EffectiveScanSettings(
        profile=prof,
        rps=round(eff_rps, 4),
        min_rps=prof.min_rps,
        max_rps=prof.max_rps,
        concurrency=eff_conc,
        batch_commit_dirs=batch_dirs,
        batch_commit_items=batch_items,
    )


# ---------------------------------------------------------------------------
# API-5: 非敏感网盘协议参数热覆写（含硬编码官方域名后缀白名单与强校验）
# ---------------------------------------------------------------------------

DRIVE_PROTOCOL_OVERRIDES_CONFIG_KEY = "drive_protocol_overrides"

OFFICIAL_DRIVE_DOMAIN_SUFFIXES: dict[str, tuple[str, ...]] = {
    "115": ("115.com", "115cdn.com"),
    "123pan": ("123pan.com", "123pan.cn", "123684.com", "123865.com", "123912.com"),
    "aliyun": ("alipan.com", "aliyundrive.com"),
    "quark": ("quark.cn",),
    "uc": ("uc.cn",),
    "cloud189": ("189.cn",),
    "cloud139": ("139.com", "10086.cn"),
    "baidu": ("baidu.com", "baidupcs.com"),
    "xunlei": ("xunlei.com",),
    "guangya": ("guangyapan.com", "guangya.com"),
}

_ALLOWED_OVERRIDE_FIELDS: frozenset[str] = frozenset(
    {
        "user_agent",
        "app_version",
        "page_size",
        "min_interval_ms",
        "base_url",
        "target_version",
        "updated_at",
    }
)

_OVERRIDE_LOCK = threading.Lock()
_RUNTIME_PROTOCOL_OVERRIDES: dict[str, dict[str, Any]] = {}
_RUNTIME_OVERRIDES_LOADED = False


def _is_official_domain_host(drive_key: str, host: str) -> bool:
    suffixes = OFFICIAL_DRIVE_DOMAIN_SUFFIXES.get(drive_key)
    if not suffixes:
        return False
    clean_host = str(host or "").strip().lower().rstrip(".")
    if not clean_host or ".." in clean_host:
        return False
    try:
        ipaddress.ip_address(clean_host)
        return False
    except ValueError as exc:
        logger.debug("host is not an IP literal host=%r: %s", clean_host, exc)
    return any(clean_host == sfx or clean_host.endswith("." + sfx) for sfx in suffixes)


def validate_drive_override_base_url(drive_type: str, raw_url: Any) -> str:
    """严格校验协议覆写 base_url：仅允许 https:// + 官方域名后缀白名单 + validate_outbound_url。"""
    drive_key = normalize_drive_type_key(drive_type)
    if drive_key not in OFFICIAL_DRIVE_DOMAIN_SUFFIXES:
        raise ValueError(f"不支持的网盘类型: {drive_type}")
    if not isinstance(raw_url, str):
        raise ValueError(f"{drive_key}.base_url 必须为字符串")
    text = raw_url.strip()
    if not text:
        raise ValueError(f"{drive_key}.base_url 不能为空")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in text):
        raise ValueError(f"{drive_key}.base_url 包含非法空白或控制字符")
    parsed = urlparse(text)
    if (parsed.scheme or "").lower() != "https":
        raise ValueError(f"{drive_key}.base_url 仅允许 https:// 协议")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{drive_key}.base_url 禁止携带账密 userinfo")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{drive_key}.base_url 禁止携带查询参数或片段")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not _is_official_domain_host(drive_key, host):
        raise ValueError(f"{drive_key}.base_url 域名 {host!r} 不在官方域名后缀白名单内")
    validated = validate_outbound_url(
        text,
        allow_private_networks=False,
        allow_loopback=False,
        resolve_dns=False,
    )
    # M-2: 执行 DNS 解析并通过 _check_ip_allowed 阻断云元数据/回环/私网 IP 重绑定；
    # 仅在 XXM_TESTING=="1" 离线单测遇无网 gaierror 时容忍解析失败，绝不放行非法 IP！
    import ipaddress as _ipaddress
    import os as _os
    import socket as _socket
    from app.core.net_safety import _check_ip_allowed

    try:
        infos = _socket.getaddrinfo(host, parsed.port or 443, type=_socket.SOCK_STREAM)
    except _socket.gaierror as exc:
        if str(_os.getenv("XXM_TESTING") or "").strip() == "1":
            logger.debug("API-5 base_url DNS gaierror tolerated in XXM_TESTING=1 host=%s err=%s", host, exc)
            infos = []
        else:
            raise ValueError(f"{drive_key}.base_url DNS 解析失败: {host}") from exc
    for info in infos:
        sockaddr = info[4]
        ip_text = str(sockaddr[0] or "").strip() if sockaddr else ""
        if ip_text:
            _check_ip_allowed(_ipaddress.ip_address(ip_text), allow_private=False, allow_loopback=False, allow_fake_ip=True)
    return validated.rstrip("/")


def _normalize_single_drive_override(
    drive_key: str,
    raw_entry: Any,
    *,
    strict: bool,
) -> dict[str, Any]:
    if not isinstance(raw_entry, dict):
        if strict:
            raise ValueError(f"drive_protocol_overrides.{drive_key} 必须为 JSON 对象")
        return {}
    cleaned: dict[str, Any] = {}
    for k, v in raw_entry.items():
        key = str(k or "").strip()
        if key not in _ALLOWED_OVERRIDE_FIELDS:
            if strict:
                raise ValueError(f"drive_protocol_overrides.{drive_key} 不允许未知字段: {key}")
            continue
        if v is None or v == "":
            continue
        if key == "user_agent":
            if not isinstance(v, str) or len(v.strip()) > 512 or any(c in v for c in ("\r", "\n")):
                if strict:
                    raise ValueError(f"{drive_key}.user_agent 非法")
                continue
            cleaned["user_agent"] = v.strip()
        elif key == "app_version":
            if not isinstance(v, str) or len(v.strip()) > 64 or any(c in v for c in ("\r", "\n")):
                if strict:
                    raise ValueError(f"{drive_key}.app_version 非法")
                continue
            cleaned["app_version"] = v.strip()
        elif key == "page_size":
            if isinstance(v, bool) or not isinstance(v, int) or not (1 <= v <= 5000):
                if strict:
                    raise ValueError(f"{drive_key}.page_size 必须为 1..5000 的整数")
                continue
            cleaned["page_size"] = int(v)
        elif key == "min_interval_ms":
            if isinstance(v, bool) or not isinstance(v, int) or not (50 <= v <= 60000):
                if strict:
                    raise ValueError(f"{drive_key}.min_interval_ms 必须为 50..60000 的整数")
                continue
            cleaned["min_interval_ms"] = int(v)
        elif key == "base_url":
            try:
                cleaned["base_url"] = validate_drive_override_base_url(drive_key, v)
            except ValueError:
                if strict:
                    raise
                logger.warning("忽略非法协议覆写 %s.base_url", drive_key)
                continue
        elif key == "target_version":
            if not isinstance(v, str) or len(v.strip()) > 64:
                if strict:
                    raise ValueError(f"{drive_key}.target_version 非法")
                continue
            cleaned["target_version"] = v.strip()
        elif key == "updated_at":
            if not isinstance(v, str) or len(v.strip()) > 64:
                if strict:
                    raise ValueError(f"{drive_key}.updated_at 非法")
                continue
            cleaned["updated_at"] = v.strip()

    has_active_param = any(
        k in cleaned for k in ("user_agent", "app_version", "page_size", "min_interval_ms", "base_url")
    )
    if not has_active_param:
        return {}
    cleaned.setdefault("target_version", str(APP_VERSION or ""))
    cleaned.setdefault(
        "updated_at",
        datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    )
    return cleaned


def normalize_drive_protocol_overrides(
    raw: Any,
    *,
    strict: bool = False,
) -> dict[str, dict[str, Any]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("drive_protocol_overrides 必须为 JSON 对象")
        return {}
    result: dict[str, dict[str, Any]] = {}
    for raw_drive, raw_entry in raw.items():
        drive_key = normalize_drive_type_key(str(raw_drive or ""))
        if drive_key not in OFFICIAL_DRIVE_DOMAIN_SUFFIXES:
            if strict:
                raise ValueError(f"drive_protocol_overrides 包含不支持的网盘类型: {raw_drive}")
            continue
        entry = _normalize_single_drive_override(drive_key, raw_entry, strict=strict)
        if entry:
            result[drive_key] = entry
    return result


def set_runtime_drive_protocol_overrides(raw: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    global _RUNTIME_OVERRIDES_LOADED
    normalized = normalize_drive_protocol_overrides(raw, strict=False)
    changed = False
    with _OVERRIDE_LOCK:
        prev = {k: dict(v) for k, v in _RUNTIME_PROTOCOL_OVERRIDES.items()}
        changed = prev != normalized
        _RUNTIME_PROTOCOL_OVERRIDES.clear()
        _RUNTIME_PROTOCOL_OVERRIDES.update({k: dict(v) for k, v in normalized.items()})
        _RUNTIME_OVERRIDES_LOADED = True
    if changed:
        try:
            from app.extensions.adapters.adapter_factory import AdapterFactory

            AdapterFactory.clear_cache()
        except Exception as exc:
            logger.debug("clear AdapterFactory cache after protocol override update skipped: %s", exc)
    return {k: dict(v) for k, v in normalized.items()}


def reset_runtime_drive_protocol_overrides() -> None:
    global _RUNTIME_OVERRIDES_LOADED
    with _OVERRIDE_LOCK:
        _RUNTIME_PROTOCOL_OVERRIDES.clear()
        _RUNTIME_OVERRIDES_LOADED = False


def load_drive_protocol_overrides(
    db: Any = None,
    *,
    refresh: bool = False,
) -> dict[str, dict[str, Any]]:
    global _RUNTIME_OVERRIDES_LOADED
    with _OVERRIDE_LOCK:
        if _RUNTIME_OVERRIDES_LOADED and not refresh:
            return {k: dict(v) for k, v in _RUNTIME_PROTOCOL_OVERRIDES.items()}
    if db is None:
        with _OVERRIDE_LOCK:
            return {k: dict(v) for k, v in _RUNTIME_PROTOCOL_OVERRIDES.items()}
    from app.db.config_store import read_config_raw

    raw = read_config_raw(db, DRIVE_PROTOCOL_OVERRIDES_CONFIG_KEY, strict=False)
    return set_runtime_drive_protocol_overrides(raw if isinstance(raw, dict) else {})


def save_drive_protocol_overrides(
    db: Any,
    payload: dict[str, Any],
    *,
    commit: bool = False,
) -> dict[str, dict[str, Any]]:
    from app.db.config_store import write_config_raw

    normalized = normalize_drive_protocol_overrides(payload, strict=True)
    write_config_raw(db, DRIVE_PROTOCOL_OVERRIDES_CONFIG_KEY, normalized, commit=commit)
    return set_runtime_drive_protocol_overrides(normalized)


def get_drive_protocol_override(drive_type: str | None) -> dict[str, Any]:
    key = normalize_drive_type_key(drive_type)
    with _OVERRIDE_LOCK:
        loaded = _RUNTIME_OVERRIDES_LOADED
        if loaded:
            entry = _RUNTIME_PROTOCOL_OVERRIDES.get(key)
            return dict(entry) if entry else {}
    # M-2: 冷启首次未加载时，经短只读 session_scope Fail-Safe 懒加载一次（不长期占库连接）
    try:
        from app.db.session import session_scope

        with session_scope(auto_commit=False) as sdb:
            load_drive_protocol_overrides(sdb, refresh=True)
    except Exception as exc:
        logger.debug("lazy load drive_protocol_overrides skipped: %s", exc)
    with _OVERRIDE_LOCK:
        entry = _RUNTIME_PROTOCOL_OVERRIDES.get(key)
        return dict(entry) if entry else {}


def snapshot_active_protocol_overrides(db: Any = None) -> dict[str, dict[str, Any]]:
    if db is not None:
        return load_drive_protocol_overrides(db, refresh=True)
    with _OVERRIDE_LOCK:
        return {k: dict(v) for k, v in _RUNTIME_PROTOCOL_OVERRIDES.items()}
