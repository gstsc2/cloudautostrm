"""v2.51.0: 可视化自定义洗版规则解析、综合评分与跨时间智能洗版比较引擎。

设计要点：
1. 零数据库迁移：洗版规则 JSON 存储在 MonitorOrganizeTask.redundant_config["_wash_rules"]，
   对旧任务完全向后兼容（未配置时自动退回「2160p > 1080p > 720p > 480p + 大体积优先」默认规则）；
2. 纯函数无 DB 副作用，可同时服务于：
   - 同批次洗版去重（runner._apply_dedupe_policy）
   - 跨时间智能洗版（applier.execute_item conflict_policy="upgrade"）
   - 试运行/执行日志的可读中文对比说明。
"""

from __future__ import annotations

from app.services import pro_engine_bridge as _pro

from dataclasses import dataclass
import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)


VALID_RESOLUTIONS: tuple[str, ...] = ("2160p", "1080p", "720p", "480p")
VALID_SOURCES: tuple[str, ...] = ("remux", "bluray", "webdl", "webrip", "hdtv")
VALID_SIZE_PREFS: frozenset[str] = frozenset({"larger", "smaller"})

DEFAULT_WASH_RULES: dict[str, Any] = {
    "resolution_order": ["2160p", "1080p", "720p", "480p"],
    "source_order": ["remux", "bluray", "webdl", "webrip", "hdtv"],
    "prefer_tags": ["dv", "hdr", "hevc"],
    "prefer_keywords": [],
    "exclude_keywords": ["tc", "ts", "cam", "hdcam", "抢先版", "枪版"],
    "reject_excluded": False,
    "size_preference": "larger",
    "min_size_mb": 0,
    "max_size_mb": 0,
}

_RES_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("2160p", re.compile(r"(?<![A-Za-z0-9])(2160p|4k|uhd|4320p|8k)(?![A-Za-z0-9])", re.I)),
    ("1080p", re.compile(r"(?<![A-Za-z0-9])(1080p|1080i|fhd)(?![A-Za-z0-9])", re.I)),
    ("720p", re.compile(r"(?<![A-Za-z0-9])(720p|hd)(?![A-Za-z0-9])", re.I)),
    ("480p", re.compile(r"(?<![A-Za-z0-9])(480p|576p|sd)(?![A-Za-z0-9])", re.I)),
)

_SOURCE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("remux", re.compile(r"(?<![A-Za-z0-9])(remux|bdremux)(?![A-Za-z0-9])", re.I)),
    ("bluray", re.compile(r"(?<![A-Za-z0-9])(blu[\-. ]?ray|bdrip|bdmv|uhdbd)(?![A-Za-z0-9])", re.I)),
    ("webdl", re.compile(r"(?<![A-Za-z0-9])(web[\-. ]?dl|webdl)(?![A-Za-z0-9])", re.I)),
    ("webrip", re.compile(r"(?<![A-Za-z0-9])(web[\-. ]?rip|webrip)(?![A-Za-z0-9])", re.I)),
    ("hdtv", re.compile(r"(?<![A-Za-z0-9])(hdtv|hdrip)(?![A-Za-z0-9])", re.I)),
)

_PREFER_TAG_PATTERNS: dict[str, tuple[str, re.Pattern[str]]] = {
    "dv": ("DV", re.compile(r"(?<![A-Za-z0-9])(dv|dovi|dolby[\-. ]?vision)(?![A-Za-z0-9])|杜比视界", re.I)),
    "hdr": ("HDR", re.compile(r"(?<![A-Za-z0-9])(hdr10\+?|hdr|hlg)(?![A-Za-z0-9])", re.I)),
    "hevc": ("HEVC", re.compile(r"(?<![A-Za-z0-9])(hevc|[hx]\.?265|10bit)(?![A-Za-z0-9])", re.I)),
    "60fps": ("60fps", re.compile(r"(?<![A-Za-z0-9])(60fps|120fps|hfr)(?![A-Za-z0-9])|高帧率", re.I)),
    "atmos": ("Atmos", re.compile(r"(?<![A-Za-z0-9])(atmos|truehd|dts[\-. ]?hd|dts[\-. ]?x)(?![A-Za-z0-9])|全景声", re.I)),
    "cn_sub": ("中字", re.compile(r"中字|中英|双语|特效字幕|简繁|简体|繁体|(?<![A-Za-z0-9])(chs|cht)(?![A-Za-z0-9])", re.I)),
}


def _clean_str_list(raw: Any, *, max_items: int = 30, lower: bool = False) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[\r\n,，;；]+", raw)
    elif isinstance(raw, (list, tuple)):
        parts = [str(x or "") for x in raw]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        val = str(part or "").strip()
        if not val:
            continue
        norm = val.lower() if lower else val
        key = norm.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(norm)
        if len(out) >= max_items:
            break
    return out


def _normalize_order(raw: Any, valid: tuple[str, ...]) -> list[str]:
    items = _clean_str_list(raw, max_items=len(valid), lower=True)
    valid_set = set(valid)
    ordered: list[str] = [x for x in items if x in valid_set]
    for fallback in valid:
        if fallback not in ordered:
            ordered.append(fallback)
    return ordered


def _safe_nonneg_int(raw: Any, *, cap: int = 1024 * 1024) -> int:
    try:
        val = int(float(raw or 0))
    except (TypeError, ValueError, OverflowError) as exc:
        logger.debug("wash_rules ignore non-int size value raw=%r err=%s", raw, exc)
        return 0
    return max(0, min(cap, val))


def normalize_wash_rules(raw: Any) -> dict[str, Any]:
    """将用户输入或存储的洗版规则规范化为完整安全字典。"""
    src = raw if isinstance(raw, dict) else {}
    res_order = _normalize_order(src.get("resolution_order"), VALID_RESOLUTIONS)
    source_order = _normalize_order(src.get("source_order"), VALID_SOURCES)
    prefer_tags = [
        t for t in _clean_str_list(src.get("prefer_tags"), max_items=16, lower=True) if t in _PREFER_TAG_PATTERNS
    ]
    if "prefer_tags" not in src:
        prefer_tags = list(DEFAULT_WASH_RULES["prefer_tags"])
    prefer_keywords = _clean_str_list(src.get("prefer_keywords"), max_items=30, lower=False)
    if "exclude_keywords" in src:
        exclude_keywords = _clean_str_list(src.get("exclude_keywords"), max_items=30, lower=False)
    else:
        exclude_keywords = list(DEFAULT_WASH_RULES["exclude_keywords"])
    size_pref = str(src.get("size_preference") or "larger").strip().lower()
    if size_pref not in VALID_SIZE_PREFS:
        size_pref = "larger"
    min_mb = _safe_nonneg_int(src.get("min_size_mb"))
    max_mb = _safe_nonneg_int(src.get("max_size_mb"))
    if min_mb > 0 and max_mb > 0 and min_mb > max_mb:
        min_mb, max_mb = max_mb, min_mb
    return {
        "resolution_order": res_order,
        "source_order": source_order,
        "prefer_tags": prefer_tags,
        "prefer_keywords": prefer_keywords,
        "exclude_keywords": exclude_keywords,
        "reject_excluded": bool(src.get("reject_excluded", False)),
        "size_preference": size_pref,
        "min_size_mb": min_mb,
        "max_size_mb": max_mb,
    }


def extract_wash_rules_from_raw_rc(raw_rc: Any) -> dict[str, Any] | None:
    """从 MonitorOrganizeTask.redundant_config（JSON 串或 dict）提取可选自定义洗版规则。"""
    parsed: dict[str, Any] | None = None
    if isinstance(raw_rc, dict):
        parsed = raw_rc
    elif isinstance(raw_rc, str) and raw_rc.strip():
        try:
            obj = json.loads(raw_rc)
            if isinstance(obj, dict):
                parsed = obj
        except (ValueError, TypeError) as exc:
            logger.debug("wash_rules ignore invalid redundant_config json: %s", exc)
            parsed = None
    if not parsed:
        return None
    inner = parsed.get("_wash_rules")
    if isinstance(inner, dict) and inner:
        return normalize_wash_rules(inner)
    return None


def parse_task_wash_rules(task: Any) -> dict[str, Any]:
    """从任务对象解析生效的洗版规则（未自定义时返回默认规则）。"""
    extracted = extract_wash_rules_from_raw_rc(getattr(task, "redundant_config", None))
    return extracted if extracted is not None else dict(DEFAULT_WASH_RULES)


def _match_keyword(text: str, kw: str) -> bool:
    clean_kw = str(kw or "").strip()
    if not clean_kw:
        return False
    # 纯 ASCII 短词（如 ts/tc/cam）使用词边界，防止误伤含 ts 的普通词（如 secrets/hits）
    if clean_kw.isascii() and len(clean_kw) <= 5 and clean_kw.isalnum():
        return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(clean_kw)}(?![A-Za-z0-9])", text, re.I))
    return clean_kw.lower() in text.lower()


def _format_size_short(size_bytes: int | None) -> str:
    sz = int(size_bytes or 0)
    if sz <= 0:
        return "未知体积"
    if sz >= 1024 ** 3:
        return f"{sz / (1024 ** 3):.2f}G"
    return f"{sz / (1024 ** 2):.0f}M"


@dataclass(frozen=True, slots=True)
class CandidateScore:
    excluded: bool
    out_of_size_range: bool
    resolution: str
    resolution_score: int
    source: str
    source_score: int
    tag_score: int
    keyword_score: int
    size_bytes: int
    matched_tags: tuple[str, ...]
    matched_excluded: str
    sort_key: tuple[int, int, int, int, int, int, int]
    summary: str


def score_candidate(
    filename: str | None,
    size_bytes: int | None = None,
    rules: dict[str, Any] | None = None,
    *,
    screen_size_hint: str | None = None,
) -> CandidateScore:
    score = _pro.call("quality", "score_candidate", None, filename, size_bytes, rules,
                      screen_size_hint=screen_size_hint)
    return score if score is not None else _basic_score(filename, size_bytes, rules)


def compare_for_upgrade(
    *,
    incoming_name: str,
    incoming_size: int | None,
    existing_name: str,
    existing_size: int | None,
    rules: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    return _pro.call("quality",
        "compare_for_upgrade",
        (False,
        "保留现有文件"),
        incoming_name=incoming_name,
        incoming_size=incoming_size,
        existing_name=existing_name,
        existing_size=existing_size,
        rules=rules)


__all__ = [
    "CandidateScore",
    "DEFAULT_WASH_RULES",
    "VALID_RESOLUTIONS",
    "VALID_SIZE_PREFS",
    "VALID_SOURCES",
    "compare_for_upgrade",
    "extract_wash_rules_from_raw_rc",
    "normalize_wash_rules",
    "parse_task_wash_rules",
    "score_candidate",
]


def _basic_score(filename, size_bytes, rules):
    eff = normalize_wash_rules(rules) if isinstance(rules, dict) else DEFAULT_WASH_RULES
    size = max(0, int(size_bytes or 0))
    low, high = eff["min_size_mb"] * 1048576, eff["max_size_mb"] * 1048576
    outside = bool(size and (size < low or high and size > high))
    excluded = next((kw for kw in eff["exclude_keywords"] if _match_keyword(str(filename or ""), kw)), "")
    return CandidateScore(bool(excluded), outside, "", 0, "", 0, 0, 0, size, (), excluded,
                          (int(not excluded), int(not outside), 0, 0, 0, 0, 0), _format_size_short(size))
