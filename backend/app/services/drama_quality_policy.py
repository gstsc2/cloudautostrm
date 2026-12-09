"""v2.59.0 Stage 1: 追剧/电影「等待高画质 + 画质过滤 + 作用域继承」核心引擎（零表迁移）。

设计原则：
1. 单一真相源：统一解析分辨率（4K/1080p/720p/SD/unknown）、HDR/DV（区分 HDR10+DV 双层与纯 DoVi）与枪版/TS 广告词，供 `drama_share_autoupdate`、`task_transfer_plan` 与 `drama_executor` 共用；
2. 三层作用域继承：全局 `SystemConfig("drama_quality_policy")` 总开关与 `scope`（`all`/`tv_only`/`movie_only`/`custom`）→ 内容分档（`tv`/`movie`/`anime`/`variety`）→ 单任务 `Task.extra_json["quality_policy"]`（`inherit`/`custom`/`disabled`）；
3. 黄金观影截止时刻等待窗口：`min(first_seen + wait_max_hours, 当天本地 wait_cutoff_time)`，若首见时间本身已晚于当天本地截止时刻则立即放行（不跨天傻等）；
4. Stage 1 严格零网盘删旧文件，自动 TTL 裁剪 `quality_state` 防 `extra_json` 膨胀。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
import logging
import math
import os
import posixpath
import re
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

DRAMA_QUALITY_POLICY_CONFIG_KEY = "drama_quality_policy"

VALID_SCOPES = frozenset({"all", "tv_only", "movie_only", "custom"})
VALID_MODES = frozenset({"fast", "wait_quality", "upgrade", "wait_then_upgrade"})
VALID_QUALITIES = frozenset({"720p", "1080p", "4k"})
VALID_HDR_PREFERENCES = frozenset({"any", "prefer_hdr_dv", "exclude_dv_only"})
VALID_OLD_FILE_ACTIONS = frozenset({"recycle", "keep"})
VALID_TASK_OVERRIDES = frozenset({"inherit", "custom", "disabled"})
VALID_PROFILES = ("tv", "movie", "anime", "variety")

QUALITY_LABEL_TO_RANK: dict[str, int] = {
    "sd": 0,
    "unknown": 1,
    "720p": 2,
    "1080p": 3,
    "4k": 4,
}

_CUTOFF_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

_RESOLUTION_4K_RE = re.compile(r"(?<![A-Za-z0-9])(2160p|4k|uhd)(?![A-Za-z0-9])", re.I)
_RESOLUTION_1080_RE = re.compile(r"(?<![A-Za-z0-9])(1080p|1080i|fhd)(?![A-Za-z0-9])", re.I)
_RESOLUTION_720_RE = re.compile(r"(?<![A-Za-z0-9])(720p|hd)(?![A-Za-z0-9])", re.I)
_RESOLUTION_SD_RE = re.compile(r"(?<![A-Za-z0-9])(480p|576p|360p|sd)(?![A-Za-z0-9])", re.I)

_DV_RE = re.compile(r"(?<![A-Za-z0-9])(dovi|dolby[.\s_-]?vision|dv)(?![A-Za-z0-9])", re.I)
_HDR_RE = re.compile(r"(?<![A-Za-z0-9])(hdr10\+|hdr10|hdr|hlg)(?![A-Za-z0-9])", re.I)

_CAM_TS_UNAMBIGUOUS_EN_RE = re.compile(
    r"(?<![A-Za-z0-9])(hdcam|camrip|hdts|hdtc|telesync|telecine|dvdscr|workprint)(?![A-Za-z0-9])",
    re.I,
)
_CAM_TS_AMBIGUOUS_EN_RE = re.compile(
    r"(?<![A-Za-z0-9])(cam|ts|tc|scr|r5|wp)(?![A-Za-z0-9])",
    re.I,
)
_LEGIT_SOURCE_RE = re.compile(
    r"(?<![A-Za-z0-9])(web[-.\s_]?dl|webrip|blu[-.\s_]?ray|bdrip|remux|hdtv|mpeg[-.\s_]?ts)(?![A-Za-z0-9])",
    re.I,
)
_TC_SUBTITLE_NEIGHBOR_RE = re.compile(
    r"(?<![A-Za-z0-9])(chs|cht|sc|gb|big5|jpsc|jptc|sub|subs|baha)(?![A-Za-z0-9])",
    re.I,
)
_CAM_TS_CN_WORDS: tuple[str, ...] = (
    "枪版",
    "盗摄",
    "偷拍",
    "影院偷拍",
    "高清枪版",
    "抢先枪版",
    "tc清晰版",
    "ts清晰版",
    "ts抢先版",
    "tc抢先版",
    "澳门新葡京",
    "威尼斯人",
)

_ALLOWED_TOP_KEYS = frozenset({"enabled", "scope", "defaults", "profiles"})
_ALLOWED_DEFAULT_KEYS = frozenset(
    {
        "mode",
        "target_quality",
        "wait_max_hours",
        "wait_cutoff_time",
        "cutoff_quality",
        "hdr_preference",
        "block_cam_ts",
        "upgrade_recent_days",
        "upgrade_min_size_ratio",
        "upgrade_min_bytes_mb",
        "max_file_size_gb",
        "upgrade_cooldown_hours",
        "old_file_action",
    }
)
_ALLOWED_MIN_BYTES_KEYS = frozenset({"4k_tv", "4k_movie", "1080p_tv", "1080p_movie"})
_ALLOWED_MAX_SIZE_KEYS = frozenset({"tv", "movie"})
_ALLOWED_PROFILE_KEYS = frozenset(
    {"enabled", "mode", "target_quality", "wait_max_hours", "wait_cutoff_time", "cutoff_quality"}
)

_VARIETY_GENRE_IDS = frozenset({10764, 10767})
_ANIME_GENRE_IDS = frozenset({16})

_PENDING_TTL_HOURS = 72
_PENDING_MAX_ENTRIES = 200
_UPGRADED_TTL_DAYS = 14
_UPGRADED_MAX_ENTRIES = 100


@dataclass(frozen=True, slots=True)
class MediaQualityInfo:
    rank: int
    label: str
    has_hdr: bool
    has_dv: bool
    is_dv_only: bool
    hdr_tag: str
    is_cam_ts: bool
    cam_matched: str
    file_size: int | None = None


@dataclass(frozen=True, slots=True)
class EffectiveQualityPolicy:
    enabled: bool
    profile: str
    source: str
    mode: str
    target_quality: str
    wait_max_hours: int
    wait_cutoff_time: str
    cutoff_quality: str
    hdr_preference: str
    block_cam_ts: bool
    upgrade_recent_days: int
    upgrade_min_size_ratio: float
    upgrade_min_bytes_mb: int
    max_file_size_gb: float
    upgrade_cooldown_hours: int
    old_file_action: str
    upgrade_min_bytes_4k_mb: int | None = None
    upgrade_min_bytes_1080p_mb: int | None = None


@dataclass(frozen=True, slots=True)
class ReplaceTarget:
    """v2.59.0 Stage 2: 洗版拟替换的库内旧文件元数据快照。"""

    ep_key: str
    fid: str
    full_path: str
    file_name: str
    account_id: int | None
    account_name: str
    drive_type: str
    size: int | None
    resolution_rank: int
    quality_label: str
    hdr_tag: str
    ingested_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class QualityDecision:
    action: str
    reason: str
    ep_key: str
    quality: MediaQualityInfo
    wait_deadline: str | None = None
    replace_target: ReplaceTarget | None = None


def detect_resolution_rank(text: str | None) -> tuple[int, str]:
    """统一分辨率等级（4K/2160p=4, 1080p=3, 720p=2, unknown=1, SD=0）。"""
    raw = str(text or "")
    if _RESOLUTION_4K_RE.search(raw):
        return 4, "4K"
    if _RESOLUTION_1080_RE.search(raw):
        return 3, "1080p"
    if _RESOLUTION_720_RE.search(raw):
        return 2, "720p"
    if _RESOLUTION_SD_RE.search(raw):
        return 0, "SD"
    return 1, "unknown"


def _match_cam_ts_marker(stem: str) -> str:
    """两层枪版检测：无歧义词恒拦截；短歧义词避开正规数字片源、繁体字幕 [TC]/CHS&TC 与开头片名。"""
    m_unamb = _CAM_TS_UNAMBIGUOUS_EN_RE.search(stem)
    if m_unamb:
        return str(m_unamb.group(1) or "")

    low_stem = stem.lower()
    for word in _CAM_TS_CN_WORDS:
        if word in low_stem:
            return word

    if _LEGIT_SOURCE_RE.search(stem):
        return ""

    stem_len = len(stem)
    for m_amb in _CAM_TS_AMBIGUOUS_EN_RE.finditer(stem):
        if m_amb.start() == 0:
            continue
        tok = str(m_amb.group(1) or "").lower()
        if tok == "tc":
            left_ch = stem[m_amb.start() - 1] if m_amb.start() > 0 else ""
            right_ch = stem[m_amb.end()] if m_amb.end() < stem_len else ""
            if (left_ch, right_ch) in {("[", "]"), ("【", "】")}:
                continue
            win = stem[max(0, m_amb.start() - 32) : min(stem_len, m_amb.end() + 32)]
            if _TC_SUBTITLE_NEIGHBOR_RE.search(win):
                continue
        return str(m_amb.group(1) or "")
    return ""


def quality_candidate_sort_key(
    quality: MediaQualityInfo,
    *,
    hdr_preference: str = "any",
) -> tuple[int, int, int]:
    """同集多分辨率候选择优排序键：(rank, prefer_hdr_bonus, file_size)。"""
    prefer_bonus = 0
    if hdr_preference == "prefer_hdr_dv":
        if quality.has_hdr and quality.has_dv:
            prefer_bonus = 2
        elif quality.has_hdr or quality.has_dv:
            prefer_bonus = 1
    return (int(quality.rank), int(prefer_bonus), int(quality.file_size or 0))


def parse_media_quality(name: str | None, *, file_size: int | None = None) -> MediaQualityInfo:
    """统一解析媒体文件名画质、HDR/DV 形态与枪版/TS 标记（剥离扩展名防 `.ts` 误伤）。"""
    raw_full = str(name or "").strip()
    base = posixpath.basename(raw_full)
    stem = os.path.splitext(base)[0] if "." in base else base
    rank, label = detect_resolution_rank(stem)

    has_dv = bool(_DV_RE.search(stem))
    has_hdr = bool(_HDR_RE.search(stem))
    is_dv_only = bool(has_dv and not has_hdr)
    if has_hdr and has_dv:
        hdr_tag = "hdr_dv"
    elif has_dv:
        hdr_tag = "dv"
    elif has_hdr:
        hdr_tag = "hdr"
    else:
        hdr_tag = "sdr"

    cam_matched = _match_cam_ts_marker(stem)

    size_val: int | None = None
    if file_size is not None and not isinstance(file_size, bool):
        try:
            iv = int(file_size)
            if iv >= 0:
                size_val = iv
        except (TypeError, ValueError) as exc:
            logger.debug("parse_media_quality invalid file_size=%r: %s", file_size, exc)

    return MediaQualityInfo(
        rank=rank,
        label=label,
        has_hdr=has_hdr,
        has_dv=has_dv,
        is_dv_only=is_dv_only,
        hdr_tag=hdr_tag,
        is_cam_ts=bool(cam_matched),
        cam_matched=cam_matched,
        file_size=size_val,
    )


def default_drama_quality_policy() -> dict[str, Any]:
    """返回符合设计契约的默认追剧/电影画质策略（默认关闭，对存量任务零影响）。"""
    return {
        "enabled": False,
        "scope": "all",
        "defaults": {
            "mode": "wait_then_upgrade",
            "target_quality": "4k",
            "wait_max_hours": 10,
            "wait_cutoff_time": "19:30",
            "cutoff_quality": "4k",
            "hdr_preference": "any",
            "block_cam_ts": True,
            "upgrade_recent_days": 7,
            "upgrade_min_size_ratio": 1.25,
            "upgrade_min_bytes_mb": {
                "4k_tv": 800,
                "4k_movie": 4096,
                "1080p_tv": 250,
                "1080p_movie": 1200,
            },
            "max_file_size_gb": {"tv": 0.0, "movie": 0.0},
            "upgrade_cooldown_hours": 24,
            "old_file_action": "recycle",
        },
        "profiles": {
            "tv": {
                "enabled": True,
                "mode": "wait_then_upgrade",
                "target_quality": "4k",
                "wait_max_hours": 10,
                "wait_cutoff_time": "19:30",
                "cutoff_quality": "4k",
            },
            "movie": {
                "enabled": True,
                "mode": "upgrade",
                "target_quality": "4k",
                "wait_max_hours": 0,
                "wait_cutoff_time": "",
                "cutoff_quality": "4k",
            },
            "anime": {
                "enabled": False,
                "mode": "fast",
                "target_quality": "1080p",
                "wait_max_hours": 0,
                "wait_cutoff_time": "",
                "cutoff_quality": "1080p",
            },
            "variety": {
                "enabled": False,
                "mode": "fast",
                "target_quality": "1080p",
                "wait_max_hours": 6,
                "wait_cutoff_time": "19:30",
                "cutoff_quality": "1080p",
            },
        },
    }


def _check_unknown_keys(
    mapping: Mapping[str, Any],
    allowed: frozenset[str],
    *,
    prefix: str,
    strict: bool,
) -> None:
    if not strict:
        return
    unknown = sorted(str(k) for k in mapping.keys() if k not in allowed)
    if unknown:
        raise ValueError(f"{prefix}包含未知字段：{', '.join(unknown)}")


def _coerce_bool(val: Any, default: bool, *, field: str, strict: bool) -> bool:
    if val is None:
        if strict:
            raise ValueError(f"{field} 不能为 null")
        return default
    if isinstance(val, bool):
        return val
    if strict:
        raise ValueError(f"{field} 必须为布尔值")
    return bool(val)


def _coerce_enum(val: Any, valid: frozenset[str], default: str, *, field: str, strict: bool) -> str:
    if val is None:
        if strict:
            raise ValueError(f"{field} 不能为 null")
        return default
    if strict and not isinstance(val, str):
        raise ValueError(f"{field} 必须为字符串：{val!r}")
    text = str(val).strip().lower()
    if text in valid:
        return text
    if strict:
        raise ValueError(f"{field} 非法值：{val!r}（允许：{', '.join(sorted(valid))}）")
    return default


def _coerce_int(val: Any, default: int, *, min_v: int, max_v: int, field: str, strict: bool) -> int:
    if val is None:
        if strict:
            raise ValueError(f"{field} 不能为 null")
        return default
    if isinstance(val, bool):
        if strict:
            raise ValueError(f"{field} 不能为布尔值")
        return default
    if isinstance(val, float):
        if strict:
            raise ValueError(f"{field} 必须为整数，不能为浮点数：{val!r}")
        if not math.isfinite(val):
            return default
        num = int(val)
    else:
        try:
            num = int(val)
        except (TypeError, ValueError) as exc:
            if strict:
                raise ValueError(f"{field} 必须为整数：{val!r}") from exc
            return default
    if num < min_v or num > max_v:
        if strict:
            raise ValueError(f"{field} 超出范围 [{min_v}, {max_v}]：{num}")
        return max(min_v, min(max_v, num))
    return num


def _coerce_float(val: Any, default: float, *, min_v: float, max_v: float, field: str, strict: bool) -> float:
    if val is None:
        if strict:
            raise ValueError(f"{field} 不能为 null")
        return default
    if isinstance(val, bool):
        if strict:
            raise ValueError(f"{field} 不能为布尔值")
        return default
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        if strict:
            raise ValueError(f"{field} 必须为数字：{val!r}") from exc
        return default
    if not math.isfinite(num) or num < min_v or num > max_v:
        if strict:
            raise ValueError(f"{field} 超出范围 [{min_v}, {max_v}]：{val!r}")
        return default if not math.isfinite(num) else max(min_v, min(max_v, num))
    return round(num, 3)


def _coerce_cutoff_time(val: Any, default: str, *, field: str, strict: bool) -> str:
    if val is None:
        if strict:
            raise ValueError(f"{field} 不能为 null")
        return default
    if not isinstance(val, str):
        if strict:
            raise ValueError(f"{field} 必须为 HH:MM 字符串或空串")
        return default
    text = val.strip()
    if text == "":
        return ""
    if not _CUTOFF_TIME_RE.match(text):
        if strict:
            raise ValueError(f"{field} 格式非法：{val!r}（需为 00:00–23:59 或空串）")
        return default
    return text


def _normalize_defaults(raw_defaults: Any, base_defaults: dict[str, Any], *, strict: bool) -> dict[str, Any]:
    if raw_defaults is None:
        if strict:
            raise ValueError("defaults 不能为 null")
        return deepcopy(base_defaults)
    if not isinstance(raw_defaults, Mapping):
        if strict:
            raise ValueError("defaults 必须为 JSON 对象")
        return deepcopy(base_defaults)
    _check_unknown_keys(raw_defaults, _ALLOWED_DEFAULT_KEYS, prefix="defaults ", strict=strict)

    out = deepcopy(base_defaults)
    if "mode" in raw_defaults:
        out["mode"] = _coerce_enum(raw_defaults["mode"], VALID_MODES, out["mode"], field="defaults.mode", strict=strict)
    if "target_quality" in raw_defaults:
        out["target_quality"] = _coerce_enum(
            raw_defaults["target_quality"], VALID_QUALITIES, out["target_quality"], field="defaults.target_quality", strict=strict
        )
    if "wait_max_hours" in raw_defaults:
        out["wait_max_hours"] = _coerce_int(
            raw_defaults["wait_max_hours"], out["wait_max_hours"], min_v=0, max_v=72, field="defaults.wait_max_hours", strict=strict
        )
    if "wait_cutoff_time" in raw_defaults:
        out["wait_cutoff_time"] = _coerce_cutoff_time(
            raw_defaults["wait_cutoff_time"], out["wait_cutoff_time"], field="defaults.wait_cutoff_time", strict=strict
        )
    if "cutoff_quality" in raw_defaults:
        out["cutoff_quality"] = _coerce_enum(
            raw_defaults["cutoff_quality"], VALID_QUALITIES, out["cutoff_quality"], field="defaults.cutoff_quality", strict=strict
        )
    if "hdr_preference" in raw_defaults:
        out["hdr_preference"] = _coerce_enum(
            raw_defaults["hdr_preference"], VALID_HDR_PREFERENCES, out["hdr_preference"], field="defaults.hdr_preference", strict=strict
        )
    if "block_cam_ts" in raw_defaults:
        out["block_cam_ts"] = _coerce_bool(
            raw_defaults["block_cam_ts"], out["block_cam_ts"], field="defaults.block_cam_ts", strict=strict
        )
    if "upgrade_recent_days" in raw_defaults:
        out["upgrade_recent_days"] = _coerce_int(
            raw_defaults["upgrade_recent_days"],
            out["upgrade_recent_days"],
            min_v=0,
            max_v=365,
            field="defaults.upgrade_recent_days",
            strict=strict,
        )
    if "upgrade_min_size_ratio" in raw_defaults:
        out["upgrade_min_size_ratio"] = _coerce_float(
            raw_defaults["upgrade_min_size_ratio"],
            out["upgrade_min_size_ratio"],
            min_v=1.0,
            max_v=5.0,
            field="defaults.upgrade_min_size_ratio",
            strict=strict,
        )
    if "upgrade_cooldown_hours" in raw_defaults:
        out["upgrade_cooldown_hours"] = _coerce_int(
            raw_defaults["upgrade_cooldown_hours"],
            out["upgrade_cooldown_hours"],
            min_v=0,
            max_v=168,
            field="defaults.upgrade_cooldown_hours",
            strict=strict,
        )
    if "old_file_action" in raw_defaults:
        out["old_file_action"] = _coerce_enum(
            raw_defaults["old_file_action"], VALID_OLD_FILE_ACTIONS, out["old_file_action"], field="defaults.old_file_action", strict=strict
        )

    if "upgrade_min_bytes_mb" in raw_defaults:
        raw_mb = raw_defaults["upgrade_min_bytes_mb"]
        if raw_mb is None:
            if strict:
                raise ValueError("defaults.upgrade_min_bytes_mb 不能为 null")
        elif not isinstance(raw_mb, Mapping):
            if strict:
                raise ValueError("defaults.upgrade_min_bytes_mb 必须为 JSON 对象")
        else:
            _check_unknown_keys(raw_mb, _ALLOWED_MIN_BYTES_KEYS, prefix="defaults.upgrade_min_bytes_mb ", strict=strict)
            for mk in ("4k_tv", "4k_movie", "1080p_tv", "1080p_movie"):
                if mk in raw_mb:
                    out["upgrade_min_bytes_mb"][mk] = _coerce_int(
                        raw_mb[mk],
                        out["upgrade_min_bytes_mb"][mk],
                        min_v=0,
                        max_v=200000,
                        field=f"defaults.upgrade_min_bytes_mb.{mk}",
                        strict=strict,
                    )

    if "max_file_size_gb" in raw_defaults:
        raw_max_gb = raw_defaults["max_file_size_gb"]
        if raw_max_gb is None:
            if strict:
                raise ValueError("defaults.max_file_size_gb 不能为 null")
        elif not isinstance(raw_max_gb, Mapping):
            if strict:
                raise ValueError("defaults.max_file_size_gb 必须为 JSON 对象")
        else:
            _check_unknown_keys(raw_max_gb, _ALLOWED_MAX_SIZE_KEYS, prefix="defaults.max_file_size_gb ", strict=strict)
            for gk in ("tv", "movie"):
                if gk in raw_max_gb:
                    out["max_file_size_gb"][gk] = _coerce_float(
                        raw_max_gb[gk],
                        out["max_file_size_gb"][gk],
                        min_v=0.0,
                        max_v=500.0,
                        field=f"defaults.max_file_size_gb.{gk}",
                        strict=strict,
                    )
    return out


def normalize_drama_quality_policy(raw: Any, *, strict: bool = False) -> dict[str, Any]:
    """校验并归一全局画质策略配置；strict=True 时对显式 null、非整型 float、未知键或越界值抛 ValueError。"""
    base = default_drama_quality_policy()
    if raw is None:
        if strict:
            raise ValueError("drama_quality_policy 不能为 null")
        return base
    if not isinstance(raw, Mapping):
        if strict:
            raise ValueError("drama_quality_policy 必须为 JSON 对象")
        return base
    _check_unknown_keys(raw, _ALLOWED_TOP_KEYS, prefix="drama_quality_policy ", strict=strict)

    out = deepcopy(base)
    if "enabled" in raw:
        out["enabled"] = _coerce_bool(raw["enabled"], base["enabled"], field="enabled", strict=strict)
    if "scope" in raw:
        out["scope"] = _coerce_enum(raw["scope"], VALID_SCOPES, base["scope"], field="scope", strict=strict)
    if "defaults" in raw:
        out["defaults"] = _normalize_defaults(raw["defaults"], base["defaults"], strict=strict)

    if "profiles" in raw:
        raw_profiles = raw["profiles"]
        if raw_profiles is None:
            if strict:
                raise ValueError("profiles 不能为 null")
        elif not isinstance(raw_profiles, Mapping):
            if strict:
                raise ValueError("profiles 必须为 JSON 对象")
        else:
            _check_unknown_keys(raw_profiles, frozenset(VALID_PROFILES), prefix="profiles ", strict=strict)
            for pkey in VALID_PROFILES:
                if pkey not in raw_profiles:
                    continue
                p_in = raw_profiles[pkey]
                if p_in is None:
                    if strict:
                        raise ValueError(f"profiles.{pkey} 不能为 null")
                    continue
                if not isinstance(p_in, Mapping):
                    if strict:
                        raise ValueError(f"profiles.{pkey} 必须为 JSON 对象")
                    continue
                _check_unknown_keys(p_in, _ALLOWED_PROFILE_KEYS, prefix=f"profiles.{pkey} ", strict=strict)
                p_out = out["profiles"][pkey]
                if "enabled" in p_in:
                    p_out["enabled"] = _coerce_bool(
                        p_in["enabled"], p_out["enabled"], field=f"profiles.{pkey}.enabled", strict=strict
                    )
                if "mode" in p_in:
                    p_out["mode"] = _coerce_enum(
                        p_in["mode"], VALID_MODES, p_out["mode"], field=f"profiles.{pkey}.mode", strict=strict
                    )
                if "target_quality" in p_in:
                    p_out["target_quality"] = _coerce_enum(
                        p_in["target_quality"],
                        VALID_QUALITIES,
                        p_out["target_quality"],
                        field=f"profiles.{pkey}.target_quality",
                        strict=strict,
                    )
                if "wait_max_hours" in p_in:
                    p_out["wait_max_hours"] = _coerce_int(
                        p_in["wait_max_hours"],
                        p_out["wait_max_hours"],
                        min_v=0,
                        max_v=72,
                        field=f"profiles.{pkey}.wait_max_hours",
                        strict=strict,
                    )
                if "wait_cutoff_time" in p_in:
                    p_out["wait_cutoff_time"] = _coerce_cutoff_time(
                        p_in["wait_cutoff_time"],
                        p_out["wait_cutoff_time"],
                        field=f"profiles.{pkey}.wait_cutoff_time",
                        strict=strict,
                    )
                if "cutoff_quality" in p_in:
                    p_out["cutoff_quality"] = _coerce_enum(
                        p_in["cutoff_quality"],
                        VALID_QUALITIES,
                        p_out["cutoff_quality"],
                        field=f"profiles.{pkey}.cutoff_quality",
                        strict=strict,
                    )
    return out


def _extract_genre_ids(tmdb_genres: Any) -> set[int]:
    ids: set[int] = set()
    if not isinstance(tmdb_genres, (list, tuple, set)):
        return ids
    for item in tmdb_genres:
        raw_id = item.get("id") if isinstance(item, Mapping) else item
        if isinstance(raw_id, bool):
            continue
        try:
            if raw_id is not None:
                ids.add(int(raw_id))
        except (TypeError, ValueError) as exc:
            logger.debug("extract genre id skipped raw=%r: %s", raw_id, exc)
    return ids


def resolve_task_content_profile(
    task_or_data: Any,
    *,
    tmdb_genres: Any = None,
) -> str:
    """按零猜测规则确定任务内容分档：movie / variety / anime / tv。"""
    if isinstance(task_or_data, Mapping):
        mt = str(task_or_data.get("tmdb_media_type") or "").strip().lower()
        extra = task_or_data.get("extra") if isinstance(task_or_data.get("extra"), Mapping) else {}
    else:
        mt = str(getattr(task_or_data, "tmdb_media_type", "") or "").strip().lower()
        extra = {}
        raw_extra = getattr(task_or_data, "extra_json", None)
        if isinstance(raw_extra, str) and raw_extra.strip():
            try:
                import json

                parsed = json.loads(raw_extra)
                if isinstance(parsed, dict):
                    extra = parsed
            except (TypeError, ValueError) as exc:
                logger.debug("resolve_task_content_profile parse extra_json skipped: %s", exc)

    if mt == "movie":
        return "movie"
    genre_ids = _extract_genre_ids(tmdb_genres)
    if bool(extra.get("is_variety")) or bool(extra.get("variety_mode")) or (genre_ids & _VARIETY_GENRE_IDS):
        return "variety"
    if genre_ids & _ANIME_GENRE_IDS:
        return "anime"
    return "tv"


def resolve_effective_quality_policy(
    global_policy: Mapping[str, Any] | None,
    *,
    task_or_data: Any,
    tmdb_genres: Any = None,
) -> EffectiveQualityPolicy:
    """三层继承解析单任务最终生效画质策略：全局/作用域 -> 分档 -> 单任务覆盖。"""
    norm = normalize_drama_quality_policy(global_policy, strict=False)
    defaults = norm["defaults"]
    profile = resolve_task_content_profile(task_or_data, tmdb_genres=tmdb_genres)
    prof_cfg = norm["profiles"].get(profile) or norm["profiles"]["tv"]

    if isinstance(task_or_data, Mapping):
        extra = task_or_data.get("extra") if isinstance(task_or_data.get("extra"), Mapping) else {}
    else:
        extra = {}
        raw_extra = getattr(task_or_data, "extra_json", None)
        if isinstance(raw_extra, str) and raw_extra.strip():
            try:
                import json

                parsed = json.loads(raw_extra)
                if isinstance(parsed, dict):
                    extra = parsed
            except (TypeError, ValueError) as exc:
                logger.debug("resolve_effective_quality_policy parse extra_json skipped: %s", exc)

    task_qp = extra.get("quality_policy") if isinstance(extra.get("quality_policy"), Mapping) else {}
    override = _coerce_enum(task_qp.get("override"), VALID_TASK_OVERRIDES, "inherit", field="quality_policy.override", strict=False)

    is_movie = profile == "movie"
    default_max_gb = float((defaults.get("max_file_size_gb") or {}).get("movie" if is_movie else "tv") or 0.0)

    def _pick_min_mb(target_q: str) -> int:
        mb_map = defaults.get("upgrade_min_bytes_mb") or {}
        if target_q == "4k":
            return int(mb_map.get("4k_movie" if is_movie else "4k_tv") or 0)
        if target_q == "1080p":
            return int(mb_map.get("1080p_movie" if is_movie else "1080p_tv") or 0)
        return 0

    def _disabled_policy(source_label: str) -> EffectiveQualityPolicy:
        return EffectiveQualityPolicy(
            enabled=False,
            profile=profile,
            source=source_label,
            mode="fast",
            target_quality=str(prof_cfg.get("target_quality") or defaults["target_quality"]),
            wait_max_hours=0,
            wait_cutoff_time="",
            cutoff_quality=str(prof_cfg.get("cutoff_quality") or defaults["cutoff_quality"]),
            hdr_preference="any",
            block_cam_ts=False,
            upgrade_recent_days=int(defaults["upgrade_recent_days"]),
            upgrade_min_size_ratio=float(defaults["upgrade_min_size_ratio"]),
            upgrade_min_bytes_mb=0,
            max_file_size_gb=0.0,
            upgrade_cooldown_hours=int(defaults["upgrade_cooldown_hours"]),
            old_file_action=str(defaults["old_file_action"]),
        )

    if override == "disabled":
        return _disabled_policy("task_disabled")

    if override == "custom":
        mode = _coerce_enum(task_qp.get("mode"), VALID_MODES, prof_cfg["mode"], field="mode", strict=False)
        target_q = _coerce_enum(task_qp.get("target_quality"), VALID_QUALITIES, prof_cfg["target_quality"], field="target_quality", strict=False)
        cutoff_q = _coerce_enum(task_qp.get("cutoff_quality"), VALID_QUALITIES, prof_cfg["cutoff_quality"], field="cutoff_quality", strict=False)
        wait_h = _coerce_int(task_qp.get("wait_max_hours"), prof_cfg["wait_max_hours"], min_v=0, max_v=72, field="wait_max_hours", strict=False)
        cutoff_t = _coerce_cutoff_time(task_qp.get("wait_cutoff_time"), prof_cfg["wait_cutoff_time"], field="wait_cutoff_time", strict=False)
        hdr_pref = _coerce_enum(task_qp.get("hdr_preference"), VALID_HDR_PREFERENCES, defaults["hdr_preference"], field="hdr_preference", strict=False)
        block_cam = _coerce_bool(task_qp.get("block_cam_ts"), defaults["block_cam_ts"], field="block_cam_ts", strict=False)
        max_gb = _coerce_float(task_qp.get("max_file_size_gb"), default_max_gb, min_v=0.0, max_v=500.0, field="max_file_size_gb", strict=False)
        return EffectiveQualityPolicy(
            enabled=True,
            profile=profile,
            source="task_custom",
            mode=mode,
            target_quality=target_q,
            wait_max_hours=wait_h,
            wait_cutoff_time=cutoff_t,
            cutoff_quality=cutoff_q,
            hdr_preference=hdr_pref,
            block_cam_ts=block_cam,
            upgrade_recent_days=int(defaults["upgrade_recent_days"]),
            upgrade_min_size_ratio=float(defaults["upgrade_min_size_ratio"]),
            upgrade_min_bytes_mb=_pick_min_mb(target_q),
            max_file_size_gb=max_gb,
            upgrade_cooldown_hours=int(defaults["upgrade_cooldown_hours"]),
            old_file_action=str(defaults["old_file_action"]),
            upgrade_min_bytes_4k_mb=_pick_min_mb("4k"),
            upgrade_min_bytes_1080p_mb=_pick_min_mb("1080p"),
        )

    # inherit 全局策略
    if not bool(norm.get("enabled")):
        return _disabled_policy("global_disabled")

    scope = str(norm.get("scope") or "all")
    if scope == "tv_only":
        if profile == "movie":
            return _disabled_policy("scope_excluded")
        if profile != "tv" and not bool(prof_cfg.get("enabled")):
            return _disabled_policy(f"profile_{profile}_disabled")
    elif scope == "movie_only":
        if profile != "movie":
            return _disabled_policy("scope_excluded")
    elif scope == "all":
        if profile not in ("tv", "movie") and not bool(prof_cfg.get("enabled")):
            return _disabled_policy(f"profile_{profile}_disabled")
    else:
        if not bool(prof_cfg.get("enabled")):
            return _disabled_policy(f"profile_{profile}_disabled")

    mode = str(prof_cfg.get("mode") or defaults["mode"])
    target_q = str(prof_cfg.get("target_quality") or defaults["target_quality"])
    cutoff_q = str(prof_cfg.get("cutoff_quality") or defaults["cutoff_quality"])
    wait_h = int(prof_cfg.get("wait_max_hours") if prof_cfg.get("wait_max_hours") is not None else defaults["wait_max_hours"])
    cutoff_t = str(prof_cfg.get("wait_cutoff_time") if prof_cfg.get("wait_cutoff_time") is not None else defaults["wait_cutoff_time"])
    return EffectiveQualityPolicy(
        enabled=True,
        profile=profile,
        source=f"global:{scope}:{profile}",
        mode=mode,
        target_quality=target_q,
        wait_max_hours=wait_h,
        wait_cutoff_time=cutoff_t,
        cutoff_quality=cutoff_q,
        hdr_preference=str(defaults["hdr_preference"]),
        block_cam_ts=bool(defaults["block_cam_ts"]),
        upgrade_recent_days=int(defaults["upgrade_recent_days"]),
        upgrade_min_size_ratio=float(defaults["upgrade_min_size_ratio"]),
        upgrade_min_bytes_mb=_pick_min_mb(target_q),
        max_file_size_gb=default_max_gb,
        upgrade_cooldown_hours=int(defaults["upgrade_cooldown_hours"]),
        old_file_action=str(defaults["old_file_action"]),
        upgrade_min_bytes_4k_mb=_pick_min_mb("4k"),
        upgrade_min_bytes_1080p_mb=_pick_min_mb("1080p"),
    )


def resolve_local_timezone(tz_name: str | None = None) -> tzinfo:
    """解析容器/系统本地时区（优先 TZ 环境变量，默认 Asia/Shanghai，缺 tzdata 时回退 UTC+8）。"""
    candidate = str(tz_name or os.environ.get("TZ") or "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        logger.debug("ZoneInfo(%r) unavailable, falling back: %s", candidate, exc)
        if candidate.lower() in {"asia/shanghai", "asia/chongqing", "prc", "cst-8", "utc+8"}:
            return timezone(timedelta(hours=8))
        return datetime.now().astimezone().tzinfo or timezone(timedelta(hours=8))


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_utc_iso(dt: datetime) -> str:
    return _ensure_utc(dt).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_utc_iso(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        logger.debug("parse utc iso skipped raw=%r: %s", raw, exc)
        return None
    return _ensure_utc(parsed)


def compute_wait_deadline(
    first_seen_utc: datetime,
    *,
    wait_max_hours: int,
    wait_cutoff_time: str,
    tz: tzinfo | None = None,
) -> datetime:
    """计算等待高画质截止时刻（UTC）：min(first_seen + wait_max_hours, 当天本地 cutoff)。

    若首见本地时刻已 >= 当天 cutoff（例如 21:00 首见、cutoff=19:30），直接返回 first_seen_utc 立即放行，绝不跨天傻等。
    """
    first_utc = _ensure_utc(first_seen_utc)
    local_tz = tz or resolve_local_timezone()
    first_local = first_utc.astimezone(local_tz)

    max_deadline: datetime | None = (
        first_utc + timedelta(hours=int(wait_max_hours)) if int(wait_max_hours or 0) > 0 else None
    )

    cutoff_text = str(wait_cutoff_time or "").strip()
    cutoff_utc: datetime | None = None
    if cutoff_text and _CUTOFF_TIME_RE.match(cutoff_text):
        hh, mm = (int(x) for x in cutoff_text.split(":", 1))
        cutoff_local = first_local.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if first_local >= cutoff_local:
            return first_utc
        cutoff_utc = cutoff_local.astimezone(timezone.utc)

    if max_deadline is not None and cutoff_utc is not None:
        return min(max_deadline, cutoff_utc)
    if cutoff_utc is not None:
        return cutoff_utc
    if max_deadline is not None:
        return max_deadline
    return first_utc


def derive_episode_key(
    filename: str,
    *,
    media_type: str | None = None,
    taskname: str = "",
) -> str:
    """复用 library_episode_dedup.extract_episode_signature 生成稳定集/片键（如 S01E10 / P20261208 / MOVIE）。"""
    mt = str(media_type or "").strip().lower()
    if mt == "movie":
        return "MOVIE"

    from app.services.library_episode_dedup import extract_episode_signature

    sig = extract_episode_signature(filename)
    part = str(sig.get("part") or "").strip()
    version = str(sig.get("version") or "").strip()
    suffix = ""
    if part:
        suffix += f":{part}"
    if version:
        suffix += f":{version}"

    ep = sig.get("episode")
    if ep is not None:
        sn = sig.get("season")
        s_val = 1 if sn is None else int(sn)
        return f"S{s_val:02d}E{int(ep):02d}{suffix}"

    period = str(sig.get("period") or "").strip()
    if period:
        return f"P{period}{suffix}"

    base = posixpath.basename(str(filename or "").strip())
    stem = os.path.splitext(base)[0] if "." in base else base
    clean = re.sub(r"[\s._\-]+", "_", stem).strip("_")[:80]
    return f"FILE:{clean or taskname[:40] or 'unknown'}"


def normalize_quality_state(raw: Any) -> dict[str, Any]:
    """安全初始化 Task.extra_json['quality_state'] 结构。"""
    if not isinstance(raw, Mapping):
        return {
            "pending_episodes": {},
            "upgraded_episodes": {},
            "miss_high_streak": 0,
            "high_quality_unavailable_hint": False,
        }
    pending = raw.get("pending_episodes")
    upgraded = raw.get("upgraded_episodes")
    streak = raw.get("miss_high_streak")
    try:
        streak_int = max(0, int(streak or 0)) if not isinstance(streak, bool) else 0
    except (TypeError, ValueError):
        streak_int = 0
    return {
        "pending_episodes": {str(k): dict(v) for k, v in pending.items() if isinstance(v, Mapping)} if isinstance(pending, Mapping) else {},
        "upgraded_episodes": {str(k): dict(v) for k, v in upgraded.items() if isinstance(v, Mapping)} if isinstance(upgraded, Mapping) else {},
        "miss_high_streak": streak_int,
        "high_quality_unavailable_hint": bool(raw.get("high_quality_unavailable_hint") or False),
    }


def prune_quality_state(
    state: Mapping[str, Any] | None,
    *,
    saved_ep_keys: Iterable[str] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """自动 TTL 裁剪 quality_state：移除已入库/超 72h 的 pending，保留近 14 天最多 100 条 upgraded。"""
    now = _ensure_utc(now_utc)
    cleaned = normalize_quality_state(state)
    saved_set = {str(k) for k in (saved_ep_keys or ()) if str(k)}

    pending_cutoff = now - timedelta(hours=_PENDING_TTL_HOURS)
    kept_pending: list[tuple[datetime, str, dict[str, Any]]] = []
    for k, entry in cleaned["pending_episodes"].items():
        if k in saved_set:
            continue
        first_dt = _parse_utc_iso(entry.get("first_seen_at"))
        if first_dt is not None and first_dt < pending_cutoff:
            continue
        kept_pending.append((first_dt or now, k, entry))
    kept_pending.sort(key=lambda item: item[0], reverse=True)
    cleaned["pending_episodes"] = {k: entry for _dt, k, entry in kept_pending[:_PENDING_MAX_ENTRIES]}

    upgraded_cutoff = now - timedelta(days=_UPGRADED_TTL_DAYS)
    kept_upgraded: list[tuple[datetime, str, dict[str, Any]]] = []
    for k, entry in cleaned["upgraded_episodes"].items():
        at_dt = _parse_utc_iso(entry.get("at"))
        if at_dt is not None and at_dt < upgraded_cutoff:
            continue
        kept_upgraded.append((at_dt or now, k, entry))
    kept_upgraded.sort(key=lambda item: item[0], reverse=True)
    cleaned["upgraded_episodes"] = {k: entry for _dt, k, entry in kept_upgraded[:_UPGRADED_MAX_ENTRIES]}

    return cleaned


_RANK_TO_LABEL: dict[int, str] = {
    4: "4K",
    3: "1080p",
    2: "720p",
    1: "unknown",
    0: "SD",
}


def _hdr_tier_value(hdr_tag: str | None) -> int:
    tag = str(hdr_tag or "").strip().lower()
    if tag == "hdr_dv":
        return 2
    if tag in ("hdr", "dv"):
        return 1
    return 0


def _coerce_replace_target(raw: Any, default_ep_key: str) -> ReplaceTarget | None:
    if raw is None:
        return None
    if isinstance(raw, ReplaceTarget):
        return raw
    if isinstance(raw, Mapping):
        getter = raw.get
    else:
        getter = lambda k, d=None: getattr(raw, k, d)
    file_name = str(getter("file_name", "") or "").strip()
    full_path = str(getter("full_path", "") or "").strip()
    fid = str(getter("fid", "") or "").strip()
    if not file_name and full_path:
        file_name = posixpath.basename(full_path)
    raw_rank = getter("resolution_rank", None)
    if raw_rank is None or isinstance(raw_rank, bool):
        parsed_q = parse_media_quality(file_name)
        rank = parsed_q.rank
        q_label = parsed_q.label
        hdr_tag = str(getter("hdr_tag", "") or parsed_q.hdr_tag).strip().lower()
    else:
        try:
            rank = int(raw_rank)
        except (TypeError, ValueError):
            rank = 1
        q_label = str(getter("quality_label", "") or "").strip() or _RANK_TO_LABEL.get(rank, "unknown")
        hdr_tag = str(getter("hdr_tag", "") or "sdr").strip().lower()
    raw_size = getter("size", None)
    size_val: int | None = None
    if raw_size is not None and not isinstance(raw_size, bool):
        try:
            iv = int(raw_size)
            if iv >= 0:
                size_val = iv
        except (TypeError, ValueError) as exc:
            logger.debug("coerce replace target size failed raw=%r: %s", raw_size, exc)
    raw_acc_id = getter("account_id", None)
    acc_id: int | None = None
    if raw_acc_id is not None and not isinstance(raw_acc_id, bool):
        try:
            acc_id = int(raw_acc_id)
        except (TypeError, ValueError):
            acc_id = None
    raw_ingested = getter("ingested_at", None)
    if isinstance(raw_ingested, datetime):
        ingested_dt: datetime | None = _ensure_utc(raw_ingested)
    elif raw_ingested is not None:
        ingested_dt = _parse_utc_iso(raw_ingested)
    else:
        ingested_dt = None
    return ReplaceTarget(
        ep_key=str(getter("ep_key", "") or default_ep_key),
        fid=fid,
        full_path=full_path,
        file_name=file_name,
        account_id=acc_id,
        account_name=str(getter("account_name", "") or "").strip(),
        drive_type=str(getter("drive_type", "") or "").strip().lower(),
        size=size_val,
        resolution_rank=rank,
        quality_label=q_label,
        hdr_tag=hdr_tag or "sdr",
        ingested_at=ingested_dt,
    )


def record_upgraded_episode(
    quality_state: dict[str, Any],
    ep_key: str,
    *,
    from_quality: str,
    to_quality: str,
    old_name: str = "",
    new_name: str = "",
    old_deleted: bool = False,
    now_utc: datetime | None = None,
) -> None:
    """在洗版新文件确认落地后记录单集升级冷却状态。"""
    key = str(ep_key or "").strip()
    if not key or not isinstance(quality_state, dict):
        return
    upgraded = quality_state.setdefault("upgraded_episodes", {})
    if not isinstance(upgraded, dict):
        upgraded = {}
        quality_state["upgraded_episodes"] = upgraded
    upgraded[key] = {
        "at": _to_utc_iso(_ensure_utc(now_utc)),
        "from": str(from_quality or "unknown"),
        "to": str(to_quality or "unknown"),
        "old_name": str(old_name or "")[:200],
        "new_name": str(new_name or "")[:200],
        "old_deleted": bool(old_deleted),
    }


def _evaluate_upgrade_decision(
    *,
    ep_key: str,
    quality: MediaQualityInfo,
    policy: EffectiveQualityPolicy,
    state: Mapping[str, Any],
    now: datetime,
    existing_metas: Sequence[Any],
    manual_full_upgrade: bool,
) -> QualityDecision:
    """v2.59.0 Stage 2: 四道自动洗版安全护栏（Cutoff 封顶 / 单集冷却 / 近期入库窗口 / 防假 4K）。"""
    targets: list[ReplaceTarget] = []
    for raw in existing_metas:
        rt = _coerce_replace_target(raw, ep_key)
        if rt is not None:
            targets.append(rt)
    if not targets:
        return QualityDecision(
            action="skip_existing",
            reason="目标媒体库已存在同集",
            ep_key=ep_key,
            quality=quality,
        )

    best_old = max(
        targets,
        key=lambda item: (
            int(item.resolution_rank),
            _hdr_tier_value(item.hdr_tag) if policy.hdr_preference == "prefer_hdr_dv" else 0,
            int(item.size or 0),
        ),
    )

    # 护栏 1：Cutoff 封顶（cutoff_rank 先于 is_4k_hdr_upgrade 计算，cutoff < 4K 时严禁越顶再洗 4K HDR）
    cutoff_rank = QUALITY_LABEL_TO_RANK.get(policy.cutoff_quality, 4)
    is_4k_hdr_upgrade = bool(
        cutoff_rank >= 4
        and policy.hdr_preference == "prefer_hdr_dv"
        and best_old.resolution_rank == 4
        and quality.rank == 4
        and best_old.hdr_tag == "sdr"
        and quality.hdr_tag in ("hdr", "dv", "hdr_dv")
    )
    if best_old.resolution_rank >= cutoff_rank and not is_4k_hdr_upgrade:
        return QualityDecision(
            action="skip_existing_quality_ok",
            reason=f"库内画质已达封顶目标 {policy.cutoff_quality.upper()}（{best_old.quality_label}），无需洗版",
            ep_key=ep_key,
            quality=quality,
        )

    # 护栏 2：单集冷却防互洗
    upgraded_map = state.get("upgraded_episodes") if isinstance(state.get("upgraded_episodes"), Mapping) else {}
    prev_up = upgraded_map.get(ep_key) if isinstance(upgraded_map.get(ep_key), Mapping) else None
    if prev_up is not None and int(policy.upgrade_cooldown_hours or 0) > 0:
        prev_at = _parse_utc_iso(prev_up.get("at"))
        if prev_at is not None:
            elapsed_hours = (now - prev_at).total_seconds() / 3600.0
            if elapsed_hours < float(policy.upgrade_cooldown_hours):
                return QualityDecision(
                    action="skip_existing_quality_ok",
                    reason=f"同集 {ep_key} 处于 {policy.upgrade_cooldown_hours}h 洗版冷却期内，跳过防互洗",
                    ep_key=ep_key,
                    quality=quality,
                )

    # 护栏 3：近期入库窗口防洗全季老剧（ingested_at 未知时保守跳过）
    if not manual_full_upgrade:
        if best_old.ingested_at is None:
            return QualityDecision(
                action="skip_existing_quality_ok",
                reason="库内旧文件入库时间未知，保守跳过自动洗版",
                ep_key=ep_key,
                quality=quality,
            )
        age_days = (now - best_old.ingested_at).total_seconds() / 86400.0
        if age_days > float(policy.upgrade_recent_days):
            return QualityDecision(
                action="skip_existing_quality_ok",
                reason=f"库内旧文件入库已超 {policy.upgrade_recent_days} 天（{age_days:.1f} 天），跳过自动洗版",
                ep_key=ep_key,
                quality=quality,
            )

    # 护栏 4：防假 4K 与保护 TMDB 无分辨率标签旧文件（best_old.resolution_rank == 1）
    old_size = int(best_old.size) if (best_old.size is not None and int(best_old.size) > 0) else 0
    if best_old.resolution_rank == 1:
        if quality.rank <= 2:
            return QualityDecision(
                action="skip_existing_quality_ok",
                reason=f"库内旧文件无分辨率标签（unknown），禁止用 {quality.label} 洗版以防降质",
                ep_key=ep_key,
                quality=quality,
            )
        if old_size <= 0:
            return QualityDecision(
                action="skip_existing_quality_ok",
                reason="库内旧文件画质与体积均未知，保守跳过自动洗版以防反洗高码率原片",
                ep_key=ep_key,
                quality=quality,
            )
        if policy.upgrade_min_bytes_4k_mb is not None and int(policy.upgrade_min_bytes_4k_mb) > 0:
            unknown_4k_guard_mb = int(policy.upgrade_min_bytes_4k_mb)
        else:
            unknown_4k_guard_mb = 5000 if policy.profile == "movie" else 1500
        if old_size >= unknown_4k_guard_mb * 1024 * 1024 and quality.rank < 4:
            old_mb = old_size / (1024 * 1024)
            return QualityDecision(
                action="skip_existing_quality_ok",
                reason=(
                    f"库内无分辨率标签旧文件体积已达 {old_mb:.0f} MiB（>= 4K 保护下限 {unknown_4k_guard_mb} MiB），"
                    f"禁止被 {quality.label} 反洗"
                ),
                ep_key=ep_key,
                quality=quality,
            )

    is_rank_upgrade = quality.rank >= 2 and quality.rank > best_old.resolution_rank
    if not (is_rank_upgrade or is_4k_hdr_upgrade):
        return QualityDecision(
            action="skip_existing_quality_ok",
            reason=f"候选画质（{quality.label}）未严格高于库内版本（{best_old.quality_label}），无需洗版",
            ep_key=ep_key,
            quality=quality,
        )

    if quality.file_size is None or quality.file_size <= 0:
        return QualityDecision(
            action="skip_existing_quality_ok",
            reason="候选文件体积未知，无法通过防假 4K 体积护栏，保守跳过自动洗版",
            ep_key=ep_key,
            quality=quality,
        )

    if quality.rank >= 4:
        min_mb = (
            int(policy.upgrade_min_bytes_4k_mb)
            if policy.upgrade_min_bytes_4k_mb is not None
            else int(policy.upgrade_min_bytes_mb or 0)
        )
    elif quality.rank == 3:
        min_mb = (
            int(policy.upgrade_min_bytes_1080p_mb)
            if policy.upgrade_min_bytes_1080p_mb is not None
            else int(policy.upgrade_min_bytes_mb or 0)
        )
    else:
        min_mb = 0

    if min_mb > 0 and quality.file_size < min_mb * 1024 * 1024:
        cand_mb = quality.file_size / (1024 * 1024)
        return QualityDecision(
            action="skip_existing_quality_ok",
            reason=f"拦截疑似假 {quality.label}：候选体积 {cand_mb:.0f} MiB 低于下限 {min_mb} MiB",
            ep_key=ep_key,
            quality=quality,
        )

    if is_4k_hdr_upgrade:
        if old_size > 0 and quality.file_size < old_size:
            return QualityDecision(
                action="skip_existing_quality_ok",
                reason=f"同 4K 档 HDR/DV 升级体积缩水（新 {quality.file_size} < 旧 {old_size}），拦截洗版",
                ep_key=ep_key,
                quality=quality,
            )
    elif old_size > 0:
        min_required = int(old_size * float(policy.upgrade_min_size_ratio))
        if quality.file_size < min_required:
            cand_mb = quality.file_size / (1024 * 1024)
            old_mb = old_size / (1024 * 1024)
            return QualityDecision(
                action="skip_existing_quality_ok",
                reason=(
                    f"拦截疑似假 {quality.label}：新体积 {cand_mb:.0f} MiB "
                    f"小于旧版 {old_mb:.0f} MiB × {policy.upgrade_min_size_ratio}"
                ),
                ep_key=ep_key,
                quality=quality,
            )

    upgrade_desc = (
        f"4K SDR → 4K {quality.hdr_tag.upper()}"
        if is_4k_hdr_upgrade
        else f"{best_old.quality_label} → {quality.label}"
    )
    return QualityDecision(
        action="upgrade_replace",
        reason=f"满足自动洗版条件（{upgrade_desc}）",
        ep_key=ep_key,
        quality=quality,
        replace_target=best_old,
    )


def evaluate_episode_quality_decision(
    filename: str,
    *,
    file_size: int | None = None,
    policy: EffectiveQualityPolicy,
    quality_state: dict[str, Any] | None = None,
    now_utc: datetime | None = None,
    existing_in_library: bool = False,
    existing_metas: Sequence[Any] | None = None,
    manual_full_upgrade: bool = False,
    force_bypass_quality_wait: bool = False,
    ep_key: str | None = None,
    media_type: str | None = None,
    taskname: str = "",
    mutate_state: bool = True,
    tz: tzinfo | None = None,
) -> QualityDecision:
    """统一画质策略判定引擎（供预演与执行期共享，涵盖硬过滤、等待窗口与四道护栏洗版判定）。"""
    now = _ensure_utc(now_utc)
    local_tz = tz or resolve_local_timezone()
    q = parse_media_quality(filename, file_size=file_size)
    key = ep_key or derive_episode_key(filename, media_type=media_type or ("movie" if policy.profile == "movie" else "tv"), taskname=taskname)
    state = quality_state if isinstance(quality_state, dict) else normalize_quality_state(None)
    pending_map = state.setdefault("pending_episodes", {})

    if policy.enabled:
        if policy.block_cam_ts and q.is_cam_ts:
            return QualityDecision(
                action="skip_cam_blocked",
                reason=f"命中枪版/TS 拦截规则（{q.cam_matched}）",
                ep_key=key,
                quality=q,
            )
        if policy.max_file_size_gb > 0 and q.file_size is not None and q.file_size > int(policy.max_file_size_gb * (1024**3)):
            size_gb = round(q.file_size / (1024**3), 2)
            return QualityDecision(
                action="skip_oversize",
                reason=f"单文件体积 {size_gb} GiB 超过上限 {policy.max_file_size_gb} GiB",
                ep_key=key,
                quality=q,
            )
        if policy.hdr_preference == "exclude_dv_only" and q.is_dv_only:
            return QualityDecision(
                action="skip_dv_excluded",
                reason="已启用排除纯杜比视界（纯 DV，无 HDR10 兼容层）",
                ep_key=key,
                quality=q,
            )

    has_existing = bool(existing_in_library) or bool(existing_metas)
    if has_existing:
        if policy.enabled and policy.mode in ("upgrade", "wait_then_upgrade") and existing_metas:
            return _evaluate_upgrade_decision(
                ep_key=key,
                quality=q,
                policy=policy,
                state=state,
                now=now,
                existing_metas=existing_metas,
                manual_full_upgrade=bool(manual_full_upgrade),
            )
        return QualityDecision(
            action="skip_existing",
            reason="目标媒体库已存在同集",
            ep_key=key,
            quality=q,
        )

    if force_bypass_quality_wait:
        if mutate_state:
            pending_map.pop(key, None)
        return QualityDecision(
            action="save",
            reason="已手动跳过等待窗口立刻转存",
            ep_key=key,
            quality=q,
        )

    wait_active = policy.enabled and policy.mode in ("wait_quality", "wait_then_upgrade")
    if not wait_active:
        return QualityDecision(action="save", reason="", ep_key=key, quality=q)

    target_rank = QUALITY_LABEL_TO_RANK.get(policy.target_quality, 4)
    if q.rank >= target_rank:
        if mutate_state:
            pending_map.pop(key, None)
            state["miss_high_streak"] = 0
        return QualityDecision(
            action="save",
            reason=f"画质达标（{q.label} >= {policy.target_quality.upper()}）",
            ep_key=key,
            quality=q,
        )

    existing_pending = pending_map.get(key) if isinstance(pending_map.get(key), Mapping) else None
    first_seen = _parse_utc_iso(existing_pending.get("first_seen_at")) if existing_pending else None
    if first_seen is None:
        first_seen = now

    deadline_utc = compute_wait_deadline(
        first_seen,
        wait_max_hours=policy.wait_max_hours,
        wait_cutoff_time=policy.wait_cutoff_time,
        tz=local_tz,
    )
    deadline_iso = _to_utc_iso(deadline_utc)
    local_hhmm = deadline_utc.astimezone(local_tz).strftime("%H:%M")

    if now < deadline_utc:
        if mutate_state:
            prev_rank = QUALITY_LABEL_TO_RANK.get(str((existing_pending or {}).get("best_seen_quality") or "").lower(), -1)
            prev_size = int((existing_pending or {}).get("best_seen_size") or 0)
            use_new = (existing_pending is None) or (q.rank > prev_rank) or (q.rank == prev_rank and (q.file_size or 0) > prev_size)
            pending_map[key] = {
                "first_seen_at": _to_utc_iso(first_seen),
                "deadline_at": deadline_iso,
                "best_seen_quality": q.label if use_new else str((existing_pending or {}).get("best_seen_quality") or q.label),
                "best_seen_size": int(q.file_size or 0) if use_new else prev_size,
                "best_seen_name": str(filename or "") if use_new else str((existing_pending or {}).get("best_seen_name") or filename or ""),
            }
        return QualityDecision(
            action="wait_higher_quality",
            reason=f"等待高画质（目标 {policy.target_quality.upper()}，当前 {q.label}，最晚 {local_hhmm} 兜底）",
            ep_key=key,
            quality=q,
            wait_deadline=deadline_iso,
        )

    # 已到截止时刻或首见已晚于当日黄金截止时刻 -> 兜底放行
    if mutate_state:
        pending_map.pop(key, None)
        streak = int(state.get("miss_high_streak") or 0) + 1
        state["miss_high_streak"] = streak
        if streak >= 3:
            state["high_quality_unavailable_hint"] = True
    return QualityDecision(
        action="save_wait_fallback",
        reason=f"等待高画质已到截止时刻（{local_hhmm}），兜底转存当前可用版本（{q.label}）",
        ep_key=key,
        quality=q,
        wait_deadline=deadline_iso,
    )


__all__ = [
    "DRAMA_QUALITY_POLICY_CONFIG_KEY",
    "EffectiveQualityPolicy",
    "MediaQualityInfo",
    "QUALITY_LABEL_TO_RANK",
    "QualityDecision",
    "ReplaceTarget",
    "VALID_HDR_PREFERENCES",
    "VALID_MODES",
    "VALID_OLD_FILE_ACTIONS",
    "VALID_PROFILES",
    "VALID_QUALITIES",
    "VALID_SCOPES",
    "VALID_TASK_OVERRIDES",
    "compute_wait_deadline",
    "default_drama_quality_policy",
    "derive_episode_key",
    "detect_resolution_rank",
    "evaluate_episode_quality_decision",
    "normalize_drama_quality_policy",
    "normalize_quality_state",
    "parse_media_quality",
    "prune_quality_state",
    "quality_candidate_sort_key",
    "record_upgraded_episode",
    "resolve_effective_quality_policy",
    "resolve_local_timezone",
    "resolve_task_content_profile",
]
