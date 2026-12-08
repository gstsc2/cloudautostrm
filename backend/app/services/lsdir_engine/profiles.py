"""v2.46.1: 分网盘扫盘策略与独立 Profile 注册表（每个网盘独立限流/并发/攒批，支持单账号覆写）。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import logging
from typing import Any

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
        browse_risk_level="relaxed",
        browse_hot_ttl_sec=90,
        browse_normal_ttl_sec=480,
        browse_cold_ttl_sec=1500,
        browse_dir_picker_ttl_sec=35,
        browse_min_refresh_interval_sec=10.0,
        browse_search_cooldown_sec=4.0,
        browse_max_items=1000,
        browse_note="ID 索引直查 + 官方 100/页 Page/游标双模翻页（首屏上限 1000）；10s 轻量刷新防抖",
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


def get_drive_scan_profile(drive_type: str | None) -> DriveScanProfile:
    key = normalize_drive_type_key(drive_type)
    return _DRIVE_SCAN_PROFILES.get(key, _FALLBACK_PROFILE)


def list_drive_scan_profiles() -> dict[str, dict[str, Any]]:
    return {k: v.to_dict() for k, v in _DRIVE_SCAN_PROFILES.items()}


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
