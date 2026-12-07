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
    """按自定义洗版规则对单个候选文件计算排序键与可读摘要。"""
    eff = normalize_wash_rules(rules) if isinstance(rules, dict) else DEFAULT_WASH_RULES
    name = str(filename or "").strip()
    hint = str(screen_size_hint or "").strip()
    probe_text = f"{name} {hint}".strip()
    sz = max(0, int(size_bytes or 0))

    # 1. 黑名单关键词检测
    matched_excluded = ""
    for kw in eff["exclude_keywords"]:
        if _match_keyword(name, kw):
            matched_excluded = kw
            break
    excluded = bool(matched_excluded)

    # 2. 体积区间检测
    min_b = int(eff["min_size_mb"] or 0) * 1024 * 1024
    max_b = int(eff["max_size_mb"] or 0) * 1024 * 1024
    out_of_range = False
    if sz > 0:
        if min_b > 0 and sz < min_b:
            out_of_range = True
        if max_b > 0 and sz > max_b:
            out_of_range = True

    # 3. 分辨率命中与优先级分
    res_order: list[str] = eff["resolution_order"]
    res_hit = ""
    for code, pat in _RES_PATTERNS:
        if pat.search(probe_text):
            res_hit = code
            break
    if res_hit and res_hit in res_order:
        res_score = len(res_order) - res_order.index(res_hit)
    else:
        res_score = 0

    # 4. 片源命中与优先级分
    src_order: list[str] = eff["source_order"]
    src_hit = ""
    for code, pat in _SOURCE_PATTERNS:
        if pat.search(name):
            src_hit = code
            break
    if src_hit and src_hit in src_order:
        src_score = len(src_order) - src_order.index(src_hit)
    else:
        src_score = 0

    # 5. 加分特性标签（顺序靠前权重略高）
    prefer_tags: list[str] = eff["prefer_tags"]
    tag_score = 0
    matched_tags: list[str] = []
    for idx, tag_key in enumerate(prefer_tags):
        meta = _PREFER_TAG_PATTERNS.get(tag_key)
        if meta is None:
            continue
        label, pat = meta
        if pat.search(name):
            tag_score += max(1, len(prefer_tags) - idx)
            matched_tags.append(label)

    # 6. 自定义加分关键词（例如压制组 FRDS/CHD/WiKi）
    prefer_kws: list[str] = eff["prefer_keywords"]
    kw_score = 0
    for idx, kw in enumerate(prefer_kws):
        if _match_keyword(name, kw):
            kw_score += max(1, len(prefer_kws) - idx)
            matched_tags.append(kw)

    # 7. 体积比较值（larger=越大越优；smaller=有效体积越小越优，0 视为未知排最后）
    if eff["size_preference"] == "smaller":
        size_tie = -sz if sz > 0 else -(10 ** 15)
    else:
        size_tie = sz

    sort_key = (
        0 if excluded else 1,
        0 if out_of_range else 1,
        res_score,
        src_score,
        tag_score,
        kw_score,
        size_tie,
    )

    parts: list[str] = []
    if excluded:
        parts.append(f"黑名单:{matched_excluded}")
    if res_hit:
        parts.append(res_hit)
    if src_hit:
        parts.append(src_hit.upper())
    if matched_tags:
        parts.append("/".join(matched_tags[:3]))
    if sz > 0:
        parts.append(_format_size_short(sz))
    if out_of_range:
        parts.append("超体积区间")
    summary = "·".join(parts) if parts else "默认"

    return CandidateScore(
        excluded=excluded,
        out_of_size_range=out_of_range,
        resolution=res_hit,
        resolution_score=res_score,
        source=src_hit,
        source_score=src_score,
        tag_score=tag_score,
        keyword_score=kw_score,
        size_bytes=sz,
        matched_tags=tuple(matched_tags),
        matched_excluded=matched_excluded,
        sort_key=sort_key,
        summary=summary,
    )


def compare_for_upgrade(
    *,
    incoming_name: str,
    incoming_size: int | None,
    existing_name: str,
    existing_size: int | None,
    rules: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """跨时间智能洗版比较：返回 `(should_upgrade, 可读对比摘要)`。

    安全兜底：
    - 若新文件命中洗版黑名单且旧文件未命中，直接判不升级；
    - 若双方体积几乎相同（差值 <= 1%）且非质量分更高，不无谓搬动，判不升级；
    - 仅当新文件综合分严格高于旧文件（或同质分且满足体积偏好且体积差 > 1%）时才触发升级替换。
    """
    eff = normalize_wash_rules(rules) if isinstance(rules, dict) else DEFAULT_WASH_RULES
    inc = score_candidate(incoming_name, incoming_size, eff)
    ext = score_candidate(existing_name, existing_size, eff)
    detail = f"新[{inc.summary}] vs 旧[{ext.summary}]"

    if inc.excluded and not ext.excluded:
        return False, detail
    if inc.out_of_size_range and not ext.out_of_size_range:
        return False, detail

    # 质量主维度（不含体积 tie-breaker）：(非黑名单, 体积合规, 分辨率, 片源, 特性标签, 自定义关键词)
    inc_quality = inc.sort_key[:6]
    ext_quality = ext.sort_key[:6]

    # 若目标库文件名已被模板洗掉画质词（existing 无分辨率/片源/标签）而新文件有明确画质词，
    # 为防误把旧 4K（文件名不含 4K）覆盖成新 1080p，结合体积做额外守卫：
    existing_tags_stripped = (ext.resolution_score == 0 and ext.source_score == 0 and ext.tag_score == 0 and ext.keyword_score == 0)
    if existing_tags_stripped and inc.size_bytes > 0 and ext.size_bytes > 0:
        size_diff_ratio = abs(inc.size_bytes - ext.size_bytes) / max(inc.size_bytes, ext.size_bytes, 1)
        if size_diff_ratio <= 0.01:
            return False, detail
        if eff["size_preference"] == "larger":
            # 库内旧文件已被重命名看不出画质时，若新文件体积反而比旧文件小，绝不盲目覆盖旧文件
            if inc.size_bytes < ext.size_bytes:
                return False, f"{detail}（旧文件无画质标签且体积更大，保守不覆盖）"
            return True, detail
        # smaller 偏好：同合规区间内新文件更小即升级
        if inc.size_bytes < ext.size_bytes:
            return True, detail
        return False, detail

    if inc_quality > ext_quality:
        return True, detail
    if inc_quality < ext_quality:
        return False, detail

    # 同质量分：看体积偏好，且要求体积差 > 1% 防重复无谓搬动
    if inc.size_bytes > 0 and ext.size_bytes > 0:
        diff_ratio = abs(inc.size_bytes - ext.size_bytes) / max(inc.size_bytes, ext.size_bytes, 1)
        if diff_ratio <= 0.01:
            return False, detail
        if eff["size_preference"] == "smaller":
            return inc.size_bytes < ext.size_bytes, detail
        return inc.size_bytes > ext.size_bytes, detail
    return False, detail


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
