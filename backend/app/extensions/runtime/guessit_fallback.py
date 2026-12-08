from __future__ import annotations

from datetime import date as _date
import json
import logging
import os
import re
from functools import lru_cache
from typing import Any


logger = logging.getLogger(__name__)

_RE_CJK = re.compile(r"[\u4e00-\u9fff]+")
_RE_SPECIAL = re.compile(r"[\|\%\$]+")
_RE_INVALID_FS = re.compile(r'[\\/:*?"<>|]+')
_RE_SPACES = re.compile(r"\s+")
_RE_EPISODE_VERSION_MARKER = r"(?:\(\s*v\d+\s*\)|v\d+)"

# v2.38.3: 中文季/集/期/日期与综艺多版本信号提取（在剥离中文前执行，专治综艺/中文集号刮削）
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_RE_CN_SEASON = re.compile(r"第\s*([一二三四五六七八九十百零〇\d]{1,4})\s*季")
_RE_CN_EPISODE = re.compile(r"第\s*([一二三四五六七八九十百零〇\d]{1,4})\s*[集话話]")
_RE_VARIETY_PERIOD_MMDD = re.compile(r"(?<!\d)(?:第\s*)?(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])\s*期(?!\d)")
_RE_CN_PERIOD = re.compile(r"第\s*([一二三四五六七八九十百零〇\d]{1,8})\s*期")
_RE_FULL_DATE_SEP = re.compile(r"(?<!\d)((?:19|20)\d{2})[-._/年](\d{1,2})[-._/月](\d{1,2})日?(?!\d)")
_RE_FULL_DATE_COMPACT = re.compile(r"(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)")
_RE_SHORT_DATE_CN = re.compile(r"(?<!\d)(\d{1,2})月(\d{1,2})日")
_RE_SHORT_DATE_PREFIX = re.compile(r"^\s*(0?[1-9]|1[0-2])[.-](0?[1-9]|[12]\d|3[01])(?:\b|[\s._\-（(\u4e00-\u9fff])")
_RE_VARIETY_PART = re.compile(
    r"(?:[\(（\[【]\s*([上中下])\s*[\)）\]】]|(?:期|集|\d{4,8})[\s._\-]*([上中下])(?![\u4e00-\u9fff]*海)|([上中下])\s*[集期篇])"
)
from app.services.monitor_organize.episode_seq import (
    SHARED_VARIETY_VERSION_TAGS as _SHARED_VARIETY_VERSION_TAGS,
)
_VARIETY_SPECIAL_TAGS = ("先导片", "超前企划", "超前营业", "先导", "番外篇", "番外", "特别篇", "特辑")
_VARIETY_VERSION_TAGS = tuple(t for t in _SHARED_VARIETY_VERSION_TAGS if t not in _VARIETY_SPECIAL_TAGS)
_VARIETY_PROMO_JUNK = ("预告", "花絮", "彩蛋", "幕后", "片花", "抢先看", "精彩看点")


def _cn_num_to_int(raw: str | None) -> int | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.isdigit():
        val = int(s)
        return val if val > 0 else None
    total = 0
    current = 0
    for ch in s:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
        elif ch == "十":
            total += (current if current > 0 else 1) * 10
            current = 0
        elif ch == "百":
            total += (current if current > 0 else 1) * 100
            current = 0
        else:
            return None
    total += current
    return total if total > 0 else None


def _safe_make_date(year: int, month: int, day: int) -> _date | None:
    if not (1990 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    try:
        return _date(year, month, day)
    except ValueError as exc:
        logger.debug("忽略非法日期 (%s-%s-%s): %s", year, month, day, exc)
        return None


def parse_variety_signals(base: str) -> dict[str, Any]:
    """在剥离中文前提取综艺/中文剧集结构化信号（播出日期、期数、中文季集、上中下、版本词、先导/预告）。"""
    text = str(base or "").strip()
    out: dict[str, Any] = {
        "air_date": None,
        "short_mmdd": None,
        "cn_season": None,
        "cn_episode": None,
        "period_no": None,
        "part": "",
        "version_tag": "",
        "special_tag": "",
        "is_promo_junk": False,
        "variety_suffix": "",
    }
    if not text:
        return out

    m_s = _RE_CN_SEASON.search(text)
    if m_s:
        out["cn_season"] = _cn_num_to_int(m_s.group(1))

    m_e = _RE_CN_EPISODE.search(text)
    if m_e:
        ep_v = _cn_num_to_int(m_e.group(1))
        if ep_v and ep_v <= _MAX_EPISODE_NUMBER:
            out["cn_episode"] = ep_v

    m_mmdd_p = _RE_VARIETY_PERIOD_MMDD.search(text)
    mmdd_period_matched = False
    if m_mmdd_p:
        mm_v, dd_v = int(m_mmdd_p.group(1)), int(m_mmdd_p.group(2))
        if _safe_make_date(2024, mm_v, dd_v) is not None:
            out["short_mmdd"] = (mm_v, dd_v)
            mmdd_period_matched = True

    if not mmdd_period_matched:
        m_p = _RE_CN_PERIOD.search(text)
        if m_p:
            raw_p = m_p.group(1)
            if raw_p.isdigit() and len(raw_p) == 8:
                dt = _safe_make_date(int(raw_p[:4]), int(raw_p[4:6]), int(raw_p[6:8]))
                if dt is not None:
                    out["air_date"] = dt
            else:
                p_v = _cn_num_to_int(raw_p)
                if p_v and p_v <= _MAX_EPISODE_NUMBER:
                    out["period_no"] = p_v

    if out["air_date"] is None:
        m_d = _RE_FULL_DATE_SEP.search(text)
        if m_d:
            out["air_date"] = _safe_make_date(int(m_d.group(1)), int(m_d.group(2)), int(m_d.group(3)))
    if out["air_date"] is None:
        m_c = _RE_FULL_DATE_COMPACT.search(text)
        if m_c:
            out["air_date"] = _safe_make_date(int(m_c.group(1)), int(m_c.group(2)), int(m_c.group(3)))

    if out["air_date"] is None and out["short_mmdd"] is None:
        m_sd = _RE_SHORT_DATE_CN.search(text) or _RE_SHORT_DATE_PREFIX.search(text)
        if m_sd:
            mm, dd = int(m_sd.group(1)), int(m_sd.group(2))
            if _safe_make_date(2024, mm, dd) is not None:
                out["short_mmdd"] = (mm, dd)

    m_part = _RE_VARIETY_PART.search(text)
    if m_part:
        out["part"] = m_part.group(1) or m_part.group(2) or m_part.group(3) or ""

    for tag in _VARIETY_VERSION_TAGS:
        if tag in text:
            out["version_tag"] = tag
            break

    for tag in _VARIETY_SPECIAL_TAGS:
        if tag in text:
            out["special_tag"] = tag
            break

    if any(k in text for k in _VARIETY_PROMO_JUNK):
        out["is_promo_junk"] = True

    suffix_parts = [p for p in (out["part"], out["version_tag"]) if p]
    out["variety_suffix"] = ".".join(suffix_parts)
    return out


def _iter_tmdb_episodes(tv_seasons_full: list[dict] | None) -> list[dict[str, Any]]:
    eps: list[dict[str, Any]] = []
    if not tv_seasons_full:
        return eps
    for season_obj in tv_seasons_full:
        if not isinstance(season_obj, dict):
            continue
        try:
            sn = int(season_obj.get("season_number"))
        except (TypeError, ValueError) as exc:
            logger.debug("跳过非法 season_number: %s", exc)
            continue
        raw_eps = season_obj.get("episodes")
        if not isinstance(raw_eps, list):
            continue
        for ep in raw_eps:
            if not isinstance(ep, dict):
                continue
            try:
                en = int(ep.get("episode_number") or 0)
            except (TypeError, ValueError) as exc:
                logger.debug("跳过非法 episode_number: %s", exc)
                continue
            if en <= 0:
                continue
            ad_raw = str(ep.get("air_date") or "").strip()
            ad_dt: _date | None = None
            if len(ad_raw) >= 10:
                try:
                    ad_dt = _date.fromisoformat(ad_raw[:10])
                except ValueError:
                    ad_dt = None
            eps.append(
                {
                    "season_number": sn,
                    "episode_number": en,
                    "air_date": ad_dt,
                    "air_date_str": ad_raw[:10] if ad_dt else "",
                    "name": str(ep.get("name") or "").strip(),
                }
            )
    return eps


def match_tmdb_episode_from_seasons_full(
    tv_seasons_full: list[dict] | None,
    *,
    air_date: _date | None = None,
    short_mmdd: tuple[int, int] | None = None,
    cn_season: int | None = None,
    period_no: int | None = None,
    special_tag: str = "",
    date_tolerance_days: int = 2,
) -> dict[str, Any] | None:
    """用 TMDB `seasons_full` 真实单集列表精准反查综艺/剧集 `(season, episode, air_date, ep_title)`。

    策略优先级：
    1. 播出日期 `air_date` 精确命中（±0 天）→ 100% 对齐 TMDB 真实 SxxEyy；
    2. 播出日期 `air_date` 容差窗口命中（±1~2 天，兼容网播 VIP 提前 1 天 / 时区差）→ 唯一最近集命中；
    3. `先导片`/`超前企划` 在 S00 特别篇按关键词匹配；
    4. `第N期` 在目标季单集标题中匹配 `第N期`（解决 E01 为先导片导致期数与集号偏移 +1 的综艺经典坑）。
    """
    episodes = _iter_tmdb_episodes(tv_seasons_full)
    if not episodes:
        return None

    # 若仅有 MM-DD（如 `04.12` / `4月12日`），结合目标季或最新季年份尝试补全完整日期
    target_date = air_date
    if target_date is None and short_mmdd is not None:
        cand_eps = [e for e in episodes if (cn_season is None or e["season_number"] == cn_season) and e["air_date"] is not None]
        if cand_eps:
            cand_years = sorted({e["air_date"].year for e in cand_eps}, reverse=True)
            mm, dd = short_mmdd
            for yr in cand_years:
                dt = _safe_make_date(yr, mm, dd)
                if dt is not None and any(e["air_date"] == dt for e in cand_eps):
                    target_date = dt
                    break

    # 1) & 2) 按播出日期 air_date 精确 / ±2 天窗口匹配
    if target_date is not None:
        pool = [e for e in episodes if e["air_date"] is not None]
        if cn_season is not None:
            season_pool = [e for e in pool if e["season_number"] == cn_season]
            if season_pool:
                pool = season_pool

        exact = [e for e in pool if e["air_date"] == target_date]
        if exact:
            # 特别篇优先 S00，常规期数优先正片季（sn > 0）
            if special_tag:
                exact.sort(key=lambda e: (0 if e["season_number"] == 0 else 1, -e["season_number"], e["episode_number"]))
            else:
                exact.sort(key=lambda e: (0 if e["season_number"] > 0 else 1, -e["season_number"], e["episode_number"]))
            picked = exact[0]
            return {
                "season": picked["season_number"],
                "episode": picked["episode_number"],
                "air_date": picked["air_date_str"],
                "ep_title": picked["name"],
                "match_source": "tmdb_air_date_exact",
            }

        if date_tolerance_days > 0:
            near: list[tuple[int, dict[str, Any]]] = []
            for e in pool:
                if not special_tag and e["season_number"] == 0:
                    continue
                diff = abs((e["air_date"] - target_date).days)
                if 1 <= diff <= date_tolerance_days:
                    near.append((diff, e))
            if near:
                near.sort(key=lambda pair: (pair[0], -pair[1]["season_number"], pair[1]["episode_number"]))
                best_diff = near[0][0]
                tied = [pair[1] for pair in near if pair[0] == best_diff]
                # 仅当最小日期差唯一命中（或同季仅 1 集）时采纳，避免双播日误判
                if len(tied) == 1:
                    picked = tied[0]
                    return {
                        "season": picked["season_number"],
                        "episode": picked["episode_number"],
                        "air_date": picked["air_date_str"],
                        "ep_title": picked["name"],
                        "match_source": f"tmdb_air_date_window_{best_diff}d",
                    }

    # 3) 先导片 / 超前企划匹配 S00 特别篇
    if special_tag and period_no is None:
        kw = "先导" if "先导" in special_tag else ("超前" if "超前" in special_tag else special_tag[:2])
        s00_matches = [e for e in episodes if e["season_number"] == 0 and kw in e["name"]]
        if s00_matches:
            s00_matches.sort(key=lambda e: e["episode_number"], reverse=True)
            picked = s00_matches[0]
            return {
                "season": 0,
                "episode": picked["episode_number"],
                "air_date": picked["air_date_str"],
                "ep_title": picked["name"],
                "match_source": "tmdb_s00_special",
            }

    # 4) 第N期按 TMDB 单集标题反查（解决 E01 是先导片导致「第1期」实为 E02 的偏移问题）
    if period_no is not None and period_no > 0:
        regular_seasons = sorted({e["season_number"] for e in episodes if e["season_number"] > 0})
        target_sn = cn_season if (cn_season is not None and cn_season in regular_seasons) else (regular_seasons[-1] if regular_seasons else None)
        if target_sn is not None:
            season_eps = [e for e in episodes if e["season_number"] == target_sn]
            period_pat = re.compile(rf"第\s*0*{period_no}\s*期(?!\d)")
            by_title = [e for e in season_eps if period_pat.search(e["name"])]
            if by_title:
                picked = by_title[0]
                return {
                    "season": picked["season_number"],
                    "episode": picked["episode_number"],
                    "air_date": picked["air_date_str"],
                    "ep_title": picked["name"],
                    "match_source": "tmdb_period_title",
                }
            # 标题未写明第N期时，如目标季已有该集号直接返回对应元数据
            by_num = [e for e in season_eps if e["episode_number"] == period_no]
            if by_num:
                picked = by_num[0]
                return {
                    "season": picked["season_number"],
                    "episode": picked["episode_number"],
                    "air_date": picked["air_date_str"],
                    "ep_title": picked["name"],
                    "match_source": "tmdb_period_number",
                }
    return None

_TRACE = os.getenv("DEBUG", "0").strip().lower() in {"1", "true", "yes", "y", "on"}

def _max_episode_number() -> int:
    raw = str(os.getenv("XXM_GUESSIT_MAX_EPISODE") or "").strip()
    if not raw:
        return 9999
    try:
        n = int(raw)
    except Exception:
        return 9999
    if n < 1:
        return 9999
    if n > 999999:
        return 999999
    return n


_MAX_EPISODE_NUMBER = _max_episode_number()

_VIDEO_EXTS = {
    ".3g2",
    ".3gp",
    ".asf",
    ".mp4",
    ".mkv",
    ".avi",
    ".divx",
    ".f4v",
    ".flv",
    ".m4v",
    ".m2t",
    ".m2ts",
    ".mk3d",
    ".mov",
    ".mp2ts",
    ".mpeg",
    ".mpg",
    ".mts",
    ".ogm",
    ".ogv",
    ".qt",
    ".rm",
    ".rmvb",
    ".tp",
    ".trp",
    ".ts",
    ".vob",
    ".webm",
    ".wmv",
    ".xvid",
    ".iso",
    ".cas",
    ".zip"
}


class _SafeDict(dict):
    def __missing__(self, key: object) -> str:
        return ""


def _join_guessit_value(value: object, *, sep: str = ".") -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        parts = []
        for x in value:
            s = str(x or "").strip()
            if s:
                parts.append(s)
        return sep.join(parts)
    return str(value).strip()


def _build_guessit_tags(info: dict) -> dict[str, str]:
    screen_size = _join_guessit_value(info.get("screen_size"))
    source = _join_guessit_value(info.get("source"))
    video_codec = _join_guessit_value(info.get("video_codec"))
    audio_codec = _join_guessit_value(info.get("audio_codec"))
    audio_channels = _join_guessit_value(info.get("audio_channels"))
    release_group = _join_guessit_value(info.get("release_group"))
    container = _join_guessit_value(info.get("container"))
    language = _join_guessit_value(info.get("language"))
    subtitle_language = _join_guessit_value(info.get("subtitle_language"))
    other = _join_guessit_value(info.get("other"))

    flat = [screen_size, source, video_codec, audio_codec, audio_channels, language, subtitle_language, other, release_group]
    flat = [x for x in flat if x]
    tags_dot = ".".join(flat)
    tags_space = " ".join(flat)
    return {
        "screen_size": screen_size,
        "source": source,
        "video_codec": video_codec,
        "audio_codec": audio_codec,
        "audio_channels": audio_channels,
        "release_group": release_group,
        "container": container,
        "language": language,
        "subtitle_language": subtitle_language,
        "other": other,
        "tags_dot": tags_dot,
        "tags_space": tags_space,
        "tags": tags_dot,
    }


def _trace(tag: str | None, message: str) -> None:
    if not _TRACE:
        return
    prefix = "[guessit_fallback]"
    if tag:
        prefix = f"{prefix}[{tag}]"
    logger.debug("%s %s", prefix, message)


def sanitize_for_guessit(name: str) -> str:
    s = str(name or "")
    s = _RE_CJK.sub(" ", s)
    s = _RE_SPECIAL.sub(" ", s)
    s = _RE_INVALID_FS.sub(" ", s)
    s = _RE_SPACES.sub(" ", s).strip()
    return s


def _clean_title(title: str) -> str:
    s = str(title or "")
    s = _RE_INVALID_FS.sub(" ", s)
    s = _RE_SPACES.sub(" ", s).strip()
    return s.strip(".")


def _dot_title(title: str) -> str:
    s = _clean_title(title)
    if not s:
        return ""
    s = s.replace(" ", ".")
    s = re.sub(r"\.+", ".", s).strip(".")
    return s


def _pick_episode(value: object) -> int | None:
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, list):
        eps = []
        for x in value:
            if isinstance(x, int) and x > 0:
                eps.append(x)
        return min(eps) if eps else None
    return None


def _pick_leading_episode(base: str) -> int | None:
    s = sanitize_for_guessit(base)
    if not s:
        return None
    m = re.match(
        rf"^\s*(\d{{1,4}})(?:\s*{_RE_EPISODE_VERSION_MARKER})?\s*(?:[-._\s]+|$)",
        s,
        re.IGNORECASE,
    )
    if not m:
        return None
    try:
        ep = int(m.group(1))
    except Exception as exc:
        logger.debug("guessit int episode parse skipped: %s", exc)
        return None
    if ep <= 0 or ep > _MAX_EPISODE_NUMBER:
        return None
    return ep


_DEFAULT_STRICT_KNOWN_EP_PATTERNS = [
    rf"^\s*(\d{{1,4}})(?:\s*{_RE_EPISODE_VERSION_MARKER})?[\s._\-\\/／~]+(?:4k|8k|2160p|1080p|720p)(?:$|[\s._\-\\/／].*$)",
    rf"^\s*(\d{{1,4}})(?:\s*{_RE_EPISODE_VERSION_MARKER})?\s*$",
]


def _load_strict_known_ep_patterns() -> list[str]:
    raw = str(os.getenv("XXM_GUESSIT_STRICT_KNOWN_EP_PATTERNS") or "").strip()
    if not raw:
        return list(_DEFAULT_STRICT_KNOWN_EP_PATTERNS)

    if raw.startswith("["):
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                out: list[str] = []
                for x in data:
                    s = str(x or "").strip()
                    if s:
                        out.append(s)
                if out:
                    return out
        except Exception as exc:
            logger.debug("guessit fallback parse skipped: %s", exc)

    parts: list[str] = []
    for p in re.split(r"(?:\r?\n|;;)+", raw):
        s = str(p or "").strip()
        if s:
            parts.append(s)
    return parts or list(_DEFAULT_STRICT_KNOWN_EP_PATTERNS)


def _compile_strict_known_ep_rules() -> list[re.Pattern[str]]:
    from app.core.net_safety import safe_compile_regex

    rules: list[re.Pattern[str]] = []
    for p in _load_strict_known_ep_patterns():
        try:
            rules.append(safe_compile_regex(p, re.IGNORECASE, max_length=2048))
        except Exception as exc:
            logger.warning("guessit_fallback 跳过不安全或非法扩展正则 pattern=%r err=%s", str(p)[:120], exc)
            continue
    return rules


_RE_STRICT_KNOWN_EP_RULES = _compile_strict_known_ep_rules()


def _pick_known_episode_strict_detail(base: str) -> tuple[int | None, str | None]:
    origin = str(base or "").strip()
    if not origin:
        return None, None
    s = origin
    root, ext = os.path.splitext(origin)
    if root and ext and ext.lower() in _VIDEO_EXTS:
        s = root.strip()
    if not s:
        return None, None
    for rule in _RE_STRICT_KNOWN_EP_RULES:
        m = rule.match(s)
        if not m:
            continue
        try:
            ep = int(m.group(1))
        except Exception as exc:
            logger.debug("guessit strict episode parse skipped: %s", exc)
            continue
        if ep <= 0 or ep > _MAX_EPISODE_NUMBER:
            continue
        return ep, None
    return None, None


def _pick_known_episode_strict(base: str) -> int | None:
    ep, _ = _pick_known_episode_strict_detail(base)
    return ep


def _map_absolute_episode_to_season(abs_episode: int, tv_seasons: list[dict] | None) -> int | None:
    if not tv_seasons or abs_episode <= 0:
        return None
    seasons: list[tuple[int, int]] = []
    for raw in tv_seasons:
        if not isinstance(raw, dict):
            continue
        sn = raw.get("season_number")
        ec = raw.get("episode_count")
        if not isinstance(sn, int) or not isinstance(ec, int):
            continue
        if sn <= 0 or ec <= 0:
            continue
        seasons.append((sn, ec))
    if not seasons:
        return None
    seasons.sort(key=lambda x: x[0])
    remaining = abs_episode
    for sn, ec in seasons:
        if remaining <= ec:
            return sn
        remaining -= ec
    return None


def _pick_latest_season(tv_seasons: list[dict] | None) -> tuple[int, int] | None:
    if not tv_seasons:
        return None
    seasons: list[tuple[int, int]] = []
    for raw in tv_seasons:
        if not isinstance(raw, dict):
            continue
        sn = raw.get("season_number")
        ec = raw.get("episode_count")
        if not isinstance(sn, int) or not isinstance(ec, int):
            continue
        if sn <= 0 or ec <= 0:
            continue
        seasons.append((sn, ec))
    if not seasons:
        return None
    seasons.sort(key=lambda x: x[0])
    return seasons[-1]


def _pick_year(value: object) -> int | None:
    try:
        y = int(value) if value is not None else 0
    except Exception as exc:
        logger.debug("guessit year parse skipped: %s", exc)
        return None
    if y < 1900 or y > 2100:
        return None
    return y


@lru_cache(maxsize=4096)
def _guessit_parse(
    sanitized: str,
    *,
    media_type: str | None = None,
    trace_tag: str | None = None,
) -> dict:
    try:
        from guessit import guessit
    except Exception as exc:
        _trace(trace_tag, f"error: import guessit failed: {type(exc).__name__}: {exc}")
        return {}

    mt = str(media_type or "").strip().lower()
    try:
        if mt == "tv":
            info = guessit(sanitized) or {}
            if str(info.get("type") or "").lower() == "episode":
                return info
            return guessit(sanitized, options={"type": "episode"}) or {}
        if mt == "movie":
            return guessit(sanitized, options={"type": "movie"}) or {}
        return guessit(sanitized) or {}
    except Exception as exc:
        _trace(trace_tag, f"error: guessit() failed: {type(exc).__name__}: {exc}")
        return {}


def _resolve_variety_or_cn_episode(
    base: str,
    *,
    tv_seasons: list[dict] | None = None,
    tv_seasons_full: list[dict] | None = None,
    trace_tag: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """前置解析中文季集/综艺日期/期数，并优先用 TMDB `seasons_full` 精准反查 SxxEyy。"""
    signals = parse_variety_signals(base)
    if signals["is_promo_junk"]:
        _trace(trace_tag, f"skip promo/trailer extra base={base!r}")
        return signals, None

    matched: dict[str, Any] | None = None
    if tv_seasons_full and (
        signals["air_date"] is not None
        or signals["short_mmdd"] is not None
        or signals["period_no"] is not None
        or signals["special_tag"]
    ):
        matched = match_tmdb_episode_from_seasons_full(
            tv_seasons_full,
            air_date=signals["air_date"],
            short_mmdd=signals["short_mmdd"],
            cn_season=signals["cn_season"],
            period_no=signals["period_no"],
            special_tag=signals["special_tag"],
        )
        if matched:
            _trace(
                trace_tag,
                f"variety tmdb match ({matched.get('match_source')}): S{matched['season']:02d}E{matched['episode']:02d}",
            )
            return signals, matched

    # 无 seasons_full 命中时，若存在明确的「第N期」或中文「第N集」，直接按目标季映射
    ep_candidate = signals["period_no"] or signals["cn_episode"]
    if ep_candidate is not None and ep_candidate > 0:
        sn = signals["cn_season"] or 0
        if sn <= 0:
            latest = _pick_latest_season(tv_seasons)
            if latest:
                # 综艺期数或连载中新季常领先 TMDB episode_count，优先落到最新正片季
                if signals["period_no"] is not None or ep_candidate <= latest[1]:
                    sn = latest[0]
                else:
                    sn = _map_absolute_episode_to_season(ep_candidate, tv_seasons) or latest[0]
            else:
                sn = 1
        matched = {
            "season": int(sn),
            "episode": int(ep_candidate),
            "air_date": signals["air_date"].isoformat() if signals["air_date"] else "",
            "ep_title": "",
            "match_source": "cn_period" if signals["period_no"] is not None else "cn_episode",
        }
        _trace(trace_tag, f"cn/period match ({matched['match_source']}): S{sn:02d}E{ep_candidate:02d}")
    return signals, matched


def check_variety_extra_excluded(
    file_name: str,
    *,
    variety_extra_policy: str | None = None,
    variety_extra_keywords: list[str] | tuple[str, ...] | None = None,
) -> tuple[bool, str]:
    """同步监控整理的综艺加更/衍生版排除策略（policy='exclude' 时返回 True + 命中关键词）。"""
    pol = str(variety_extra_policy or "").strip().lower()
    if pol != "exclude":
        return False, ""
    from app.services.monitor_organize import episode_seq, identify

    parsed = identify.parse_media_name(file_name)
    is_var = bool(parsed.is_variety or parsed.period_no is not None or parsed.date_period is not None or parsed.version_tag)
    if not is_var:
        # 即使不含期号，只要文件名明确命中加更/纯享/花絮等衍生关键词也按策略判定
        hit, kw = episode_seq.is_variety_extra_file(file_name, extra_keywords=variety_extra_keywords)
        return (hit, kw) if hit else (False, "")
    hit, kw = episode_seq.is_variety_extra_file(
        file_name,
        version_tag=parsed.version_tag,
        extra_keywords=variety_extra_keywords,
    )
    return (hit, kw) if hit else (False, "")


def guessit_episode_target(
    file_name: str,
    *,
    series_title: str | None = None,
    tv_seasons: list[dict] | None = None,
    tv_seasons_full: list[dict] | None = None,
    rename_template: str | None = None,
    variety_episode_mode: str | None = None,
    variety_extra_policy: str | None = None,
    variety_extra_keywords: list[str] | tuple[str, ...] | None = None,
    global_identify_rules: list[dict[str, Any]] | None = None,
    trace_tag: str | None = None,
) -> str | None:
    origin = str(file_name or "").strip()
    _trace(trace_tag, f"start file_name={origin!r} series_title={str(series_title or '').strip()!r} tv_seasons={len(tv_seasons or [])}")
    base, ext = os.path.splitext(origin)
    if not base or not ext:
        _trace(trace_tag, "skip: missing base/ext")
        return None
    if ext.lower() not in _VIDEO_EXTS:
        _trace(trace_tag, f"skip: non-video ext={ext.lower()!r}")
        return None

    # v2.39.11: 追剧转存与监控整理共享全站「片名纠正」规则（屏蔽词/替换词/集号偏移/指定季号）
    ep_offset = 0
    bound_season: int | None = None
    if global_identify_rules:
        from app.services.monitor_organize.identify_words import apply_global_identify_words

        words_outcome = apply_global_identify_words(file_name=base, rules=global_identify_rules)
        if words_outcome.file_name and words_outcome.file_name.strip():
            base = words_outcome.file_name.strip()
        ep_offset = int(words_outcome.episode_offset or 0)
        if words_outcome.bound_season is not None:
            try:
                bound_season = int(words_outcome.bound_season)
            except (TypeError, ValueError) as exc:
                logger.debug("guessit bound_season parse skipped: %s", exc)

    # v2.38.3: 前置中文/综艺信号解析（播出日期 air_date → TMDB 真实 SxxEyy / 期数 / 中文集号 / 多版本防覆盖）
    signals, variety_match = _resolve_variety_or_cn_episode(
        base,
        tv_seasons=tv_seasons,
        tv_seasons_full=tv_seasons_full,
        trace_tag=trace_tag,
    )
    if signals["is_promo_junk"] and not re.search(r"S\d{1,2}E\d{1,4}", base, re.IGNORECASE):
        _trace(trace_tag, "skip: promo/trailer extra without explicit SxxExx")
        return None

    # 追剧任务支持 tmdb_season（TMDB 全季与特别篇按播出日期+标题+上下部精准对齐 S00 / SXX 绝对集号）
    if (
        str(variety_episode_mode or "").strip().lower() == "tmdb_season"
        and isinstance(tv_seasons_full, list)
        and tv_seasons_full
    ):
        from app.services.monitor_organize import tmdb_season_matcher

        has_explicit_regular_se = bool(
            re.search(r"(?<![A-Za-z0-9])S0*[1-9]\d?E\d{1,4}(?![A-Za-z0-9])", base, re.IGNORECASE)
        )
        has_variety_or_special_sig = bool(
            signals.get("period_no")
            or signals.get("part")
            or signals.get("version_tag")
            or any(kw in base for kw in tmdb_season_matcher._SPECIAL_KEYWORDS)
        )
        has_var_or_date = bool(
            has_variety_or_special_sig
            or (
                not has_explicit_regular_se
                and (signals.get("air_date") is not None or signals.get("short_mmdd") is not None)
            )
        )
        if has_var_or_date:
            show_title_clean = _clean_title(series_title or "")
            idx = tmdb_season_matcher.TmdbEpisodeIndex(tv_seasons_full, show_title=show_title_clean)
            mres = tmdb_season_matcher.match_file_to_tmdb_episode(idx, origin)
            if mres.matched and mres.season is not None and mres.episode is not None and not mres.needs_confirm:
                s00_pad = 3 if idx.max_episode_in_season(0) >= 100 else 2
                min_w = s00_pad if mres.season == 0 else 2
                target_name = tmdb_season_matcher.format_tmdb_season_filename(
                    show_title=show_title_clean or "video",
                    season=mres.season,
                    episode=mres.episode,
                    air_date=mres.tmdb_air_date or mres.parsed_date,
                    tmdb_title=mres.tmdb_title,
                    quality=mres.quality,
                    ext=ext,
                    min_ep_width=min_w,
                )
                _trace(
                    trace_tag,
                    f"tmdb_season matched S{mres.season:02d}E{mres.episode:0{min_w}d} -> {target_name!r}",
                )
                return target_name
            _trace(
                trace_tag,
                f"tmdb_season skip(needs_confirm={mres.needs_confirm}): {'; '.join(mres.reasons)}",
            )
            return None

    sanitized = sanitize_for_guessit(base)
    _trace(trace_tag, f"sanitize base={base!r} -> sanitized={sanitized!r}")
    info = _guessit_parse(sanitized, media_type="tv", trace_tag=trace_tag) if sanitized else {}
    guessed_is_episode = str(info.get("type") or "").lower() == "episode"
    _trace(trace_tag, f"guessit type={str(info.get('type') or '').lower()!r} title={info.get('title')!r} series={info.get('series')!r} season={info.get('season')!r} episode={info.get('episode')!r}")

    season: int | None = None
    episode: int | None = None
    matched_air_date = signals["air_date"].isoformat() if signals["air_date"] else ""
    matched_ep_title = ""

    # 显式 SxxExx 优先于宽松规则，但若 TMDB 播出日期/期数已命中则直接采用
    explicit_se_season = info.get("season") if isinstance(info.get("season"), int) and info.get("season") > 0 else None
    explicit_se_episode = _pick_episode(info.get("episode")) if (guessed_is_episode and explicit_se_season) else None

    if explicit_se_season is not None and explicit_se_episode is not None and re.search(r"S\d{1,2}E\d{1,4}", base, re.IGNORECASE):
        season = int(explicit_se_season)
        episode = int(explicit_se_episode)
    elif variety_match is not None:
        season = int(variety_match["season"])
        episode = int(variety_match["episode"])
        if variety_match.get("air_date"):
            matched_air_date = str(variety_match["air_date"])
        if variety_match.get("ep_title"):
            matched_ep_title = str(variety_match["ep_title"])
    elif signals.get("short_mmdd") is not None and signals.get("cn_episode") is None:
        if str(variety_episode_mode or "").strip().lower() == "slot":
            from app.services.monitor_organize import episode_seq

            mm, dd = signals["short_mmdd"]
            slot_ep = episode_seq.compute_variety_slot_episode(
                None,
                mm * 100 + dd,
                str(signals.get("part") or ""),
                str(signals.get("version_tag") or ""),
            )
            if slot_ep and slot_ep > 0:
                season = signals["cn_season"] or 1
                episode = int(slot_ep)
        if season is None or episode is None:
            _trace(trace_tag, "skip: short_mmdd variety without TMDB seasons_full match")
            return None
    else:
        if not sanitized:
            _trace(trace_tag, "skip: sanitized empty")
            return None
        strict_known_episode, _ = _pick_known_episode_strict_detail(base)
        if strict_known_episode is not None:
            _trace(trace_tag, f"match strict-known pattern -> episode={strict_known_episode!r}")

        season_raw = info.get("season")
        season = int(season_raw) if isinstance(season_raw, int) and season_raw > 0 else (signals["cn_season"] or 0)
        episode = _pick_episode(info.get("episode")) if guessed_is_episode else None
        inferred_abs = False
        if strict_known_episode is not None:
            episode = strict_known_episode
            season = signals["cn_season"] or 0
            inferred_abs = True
            _trace(trace_tag, f"episode override strict-known -> season={season!r} episode={episode!r}")
        if episode is None:
            episode = _pick_known_episode_strict(base)
            if episode is not None:
                inferred_abs = True
                _trace(trace_tag, f"episode strict-known -> episode={episode!r}")
            else:
                # 若文件名含完整播出日期（如 20250412）或 MMDD 短日期但 TMDB 未命中，禁止把日期前导数字误当集号
                if signals["air_date"] is None and signals["short_mmdd"] is None:
                    episode = _pick_leading_episode(base)
                    inferred_abs = True
                    _trace(trace_tag, f"episode fallback leading-number -> episode={episode!r}")
        if episode is None:
            _trace(trace_tag, "skip: episode not found")
            return None
        if season <= 0:
            mapped_season = None
            if inferred_abs or guessed_is_episode:
                latest = _pick_latest_season(tv_seasons)
                if latest and episode <= latest[1]:
                    mapped_season = latest[0]
                else:
                    mapped_season = _map_absolute_episode_to_season(episode, tv_seasons)
            if mapped_season:
                season = mapped_season
                _trace(trace_tag, f"season missing -> mapped by tmdb seasons: S{season:02d}E{episode:02d}")
            else:
                if tv_seasons:
                    _trace(trace_tag, "skip: season missing and tmdb seasons can't map")
                    return None
                season = 1
                _trace(trace_tag, "season missing -> default season=1")

    if bound_season is not None and bound_season >= 0:
        season = bound_season
    if ep_offset and episode is not None and episode > 0:
        episode = max(1, int(episode) + int(ep_offset))

    if season is None or episode is None or season < 0 or episode <= 0:
        _trace(trace_tag, "skip: invalid resolved season/episode")
        return None

    title = _clean_title(series_title or info.get("title") or info.get("series") or "")
    if not title:
        _trace(trace_tag, "skip: title empty")
        return None

    template = str(rename_template or "").strip() or "{title}.S{season}E{episode}{ext}"
    if "{ext}" not in template:
        template = f"{template}{{ext}}"

    # 同步监控整理的综艺命名策略（slot Emby 4 位槽位编号 + season00 加更归入特别篇）
    use_slot_pad = False
    eff_v_mode = str(variety_episode_mode or "").strip().lower()
    eff_v_extra = str(variety_extra_policy or "").strip().lower()
    has_variety_hint = bool(
        signals.get("period_no")
        or signals.get("short_mmdd") is not None
        or signals.get("part")
        or signals.get("version_tag")
        or (variety_match is not None)
    )
    if eff_v_mode == "slot" and signals.get("short_mmdd") is not None and not signals.get("period_no") and variety_match is None:
        use_slot_pad = True
    if has_variety_hint:
        from app.services.monitor_organize import episode_seq, identify

        if eff_v_extra == "season00":
            is_extra_hit, _ = episode_seq.is_variety_extra_file(
                origin,
                version_tag=str(signals.get("version_tag") or ""),
                extra_keywords=variety_extra_keywords,
            )
            if is_extra_hit:
                season = 0
        if eff_v_mode == "slot":
            parsed_var = identify.parse_media_name(origin)
            short_dp = (
                signals["short_mmdd"][0] * 100 + signals["short_mmdd"][1]
                if signals.get("short_mmdd") is not None
                else None
            )
            slot_ep = episode_seq.compute_variety_slot_episode(
                signals.get("period_no") or parsed_var.period_no or (episode if episode and episode < 100 and signals.get("short_mmdd") is None else None),
                parsed_var.date_period or short_dp,
                str(signals.get("part") or parsed_var.part or ""),
                str(signals.get("version_tag") or parsed_var.version_tag or ""),
            )
            if slot_ep is not None and slot_ep > 0:
                episode = int(slot_ep)
                use_slot_pad = True

    # 综艺多版本防碰撞（Emby/Jellyfin 原生多版本规范 `<name> SxxEyy - <label>.ext`）：
    # 若文件名包含「上/中/下」或「加更版/纯享版/沉浸版」且模板未显式引用相关变量，自动在扩展名前附加 ` - <suffix>`，
    # 既避免同集上下半场/加更版被判重吞掉，又让媒体库自动合并为同一 TMDB 剧集的多版本下拉项。
    variety_suffix = str(signals.get("variety_suffix") or "").strip()
    if (
        variety_suffix
        and not any(tok in template for tok in ("{variety_suffix}", "{part}", "{version_tag}", "{variant}", "{orig}", "{orig_base}"))
    ):
        if use_slot_pad:
            period_prefix = f"第{int(signals['period_no'])}期." if signals.get("period_no") else ""
            slot_tail = ".".join(p for p in (period_prefix.rstrip("."), str(signals.get("part") or ""), str(signals.get("version_tag") or "")) if p)
            if slot_tail:
                template = template.replace("{ext}", f".{slot_tail}{{ext}}", 1)
        else:
            template = template.replace("{ext}", " - {variety_suffix}{ext}", 1)

    from app.services.media_tags import merge_media_tags

    tags = merge_media_tags(_build_guessit_tags(info), origin)
    origin_full = origin
    origin_base = base
    period_str = f"{int(signals['period_no']):02d}" if signals.get("period_no") else ""
    ep_str = f"{episode:04d}" if use_slot_pad else f"{episode:02d}"
    season_str = f"{season:02d}"
    ctx = _SafeDict(
        {
            **tags,
            "title": title,
            "title_dot": _dot_title(title),
            "title_clean": title.replace(" ", ""),
            "season": season_str,
            "episode": ep_str,
            "season_num": str(season),
            "episode_num": str(episode),
            "season_episode": f"S{season_str}E{ep_str}",
            "year": matched_air_date[:4] if matched_air_date else "",
            "air_date": matched_air_date,
            "period": period_str,
            "period_num": str(signals.get("period_no") or ""),
            "part": str(signals.get("part") or ""),
            "version_tag": str(signals.get("version_tag") or ""),
            "variant": str(signals.get("version_tag") or ""),
            "variant_suffix": f".{signals['version_tag']}" if signals.get("version_tag") else "",
            "variety_suffix": variety_suffix,
            "ep_title": _clean_title(matched_ep_title),
            "ext": ext,
            "orig": origin_full,
            "orig_base": origin_base,
            "orig_base_dot": _dot_title(origin_base),
        }
    )
    try:
        target = template.format_map(ctx)
    except Exception as exc:
        _trace(trace_tag, f"error: template.format failed: {type(exc).__name__}: {exc}")
        target = f"{title}.S{season:02d}E{episode:02d}{ext}"
    target = _RE_INVALID_FS.sub(" ", str(target or ""))
    target = re.sub(r"\s*\.\s*", ".", target)
    target = re.sub(r"\.{2,}", ".", target)
    target = _RE_SPACES.sub(" ", target).strip()
    if ext and not target.lower().endswith(ext.lower()):
        target = f"{target}{ext}"
    target = target.strip(". ")
    from app.services.monitor_organize.naming import truncate_filename_utf8

    target = truncate_filename_utf8(target)
    _trace(trace_tag, f"done target={target!r}")
    return target


@lru_cache(maxsize=4096)
def _guessit_episode_numbers_cached(
    sanitized_base: str,
    tv_seasons_tuple: tuple | None,
) -> tuple[int | None, int | None]:
    """Cached implementation - tv_seasons must be tuple or None."""
    tv_seasons = (
        [{"season_number": s, "episode_count": e} for s, e in tv_seasons_tuple]
        if tv_seasons_tuple
        else None
    )
    info = _guessit_parse(sanitized_base, media_type="tv")
    guessed_is_episode = str(info.get("type") or "").lower() == "episode"

    season_raw = info.get("season")
    season = int(season_raw) if isinstance(season_raw, int) and season_raw > 0 else 0
    episode = _pick_episode(info.get("episode")) if guessed_is_episode else None
    inferred_abs = False

    strict_known_episode, _ = _pick_known_episode_strict_detail(sanitized_base)
    if strict_known_episode is not None:
        episode = strict_known_episode
        season = 0
        inferred_abs = True
    if episode is None:
        episode = _pick_known_episode_strict(sanitized_base)
        if episode is not None:
            inferred_abs = True
        else:
            episode = _pick_leading_episode(sanitized_base)
            if episode is not None:
                inferred_abs = True

    if episode is None:
        return None, None

    if season <= 0:
        mapped_season = None
        if inferred_abs or guessed_is_episode:
            latest = _pick_latest_season(tv_seasons)
            if latest and episode <= latest[1]:
                mapped_season = latest[0]
            else:
                mapped_season = _map_absolute_episode_to_season(episode, tv_seasons)
        if mapped_season:
            season = mapped_season
        else:
            if tv_seasons:
                return None, None
            season = 1

    if season <= 0 or episode <= 0:
        return None, None
    return season, episode


@lru_cache(maxsize=4096)
def _guessit_title_episode_numbers_cached(
    sanitized_title: str,
    tv_seasons_tuple: tuple | None,
) -> tuple[int | None, int | None]:
    """Parse season/episode from a share title without requiring a video extension."""
    tv_seasons = (
        [{"season_number": s, "episode_count": e} for s, e in tv_seasons_tuple]
        if tv_seasons_tuple
        else None
    )
    info = _guessit_parse(sanitized_title, media_type="tv")
    guessed_is_episode = str(info.get("type") or "").lower() == "episode"
    if not guessed_is_episode:
        return None, None

    season_raw = info.get("season")
    season = int(season_raw) if isinstance(season_raw, int) and season_raw > 0 else 0
    episode = _pick_episode(info.get("episode"))
    if episode is None:
        return None, None

    if season <= 0:
        mapped_season = None
        latest = _pick_latest_season(tv_seasons)
        if latest and episode <= latest[1]:
            mapped_season = latest[0]
        else:
            mapped_season = _map_absolute_episode_to_season(episode, tv_seasons)
        if mapped_season:
            season = mapped_season
        else:
            if tv_seasons:
                return None, None
            season = 1

    if season <= 0 or episode <= 0:
        return None, None
    return season, episode


def guessit_episode_numbers(
    file_name: str,
    *,
    tv_seasons: list[dict] | None = None,
    tv_seasons_full: list[dict] | None = None,
    trace_tag: str | None = None,
) -> tuple[int | None, int | None]:
    origin = str(file_name or "").strip()
    base, ext = os.path.splitext(origin)
    if not base or not ext:
        return None, None
    if ext.lower() not in _VIDEO_EXTS:
        return None, None

    signals, variety_match = _resolve_variety_or_cn_episode(
        base,
        tv_seasons=tv_seasons,
        tv_seasons_full=tv_seasons_full,
        trace_tag=trace_tag,
    )
    if signals["is_promo_junk"] and not re.search(r"S\d{1,2}E\d{1,4}", base, re.IGNORECASE):
        return None, None
    if variety_match is not None and not re.search(r"S\d{1,2}E\d{1,4}", base, re.IGNORECASE):
        sn = int(variety_match["season"])
        ep = int(variety_match["episode"])
        if sn > 0 and ep > 0:
            return sn, ep

    # v2.39.10: 行首短集号（如 `26—老猫.iso` / `02-老猫.mkv` / `08_无水印.mp4`）
    if signals["air_date"] is None and signals["short_mmdd"] is None and not re.search(r"S\d{1,2}E\d{1,4}", base, re.IGNORECASE):
        m_lead = re.match(r"^\s*0*(\d{1,3})\s*(?:—+|–+|-+|_+|\s+|\.)\s*(.+)$", base)
        if m_lead:
            ep_val = int(m_lead.group(1))
            tail = m_lead.group(2).strip()
            is_unit_tail = bool(re.match(r"^(?:p|k|fps|bit|hz|mb|gb|tb|月|日|年)(?:\b|[\s._\-]|$)", tail, re.I))
            is_year_tail = bool(re.match(r"^(?:19|20)\d{2}(?:\b|[\s._\-]|$)", tail))
            if (
                1 <= ep_val <= 999
                and ep_val not in (480, 576, 720)
                and not is_unit_tail
                and not is_year_tail
                and not re.match(r"^\d", tail)
            ):
                return 1, ep_val

    sanitized = sanitize_for_guessit(base)
    _trace(trace_tag, f"file sanitize origin={origin!r} -> sanitized={sanitized!r}")
    if not sanitized:
        return None, None

    # Convert tv_seasons to hashable tuple for caching
    if tv_seasons:
        tv_seasons_tuple = tuple(
            (s.get("season_number", 0), s.get("episode_count", 0))
            for s in tv_seasons
            if isinstance(s, dict)
        )
    else:
        tv_seasons_tuple = None

    return _guessit_episode_numbers_cached(sanitized, tv_seasons_tuple)


def guessit_title_episode_numbers(
    title: str,
    *,
    tv_seasons: list[dict] | None = None,
    trace_tag: str | None = None,
) -> tuple[int | None, int | None]:
    origin = str(title or "").strip()
    if not origin:
        return None, None

    sanitized = sanitize_for_guessit(origin)
    _trace(trace_tag, f"title sanitize origin={origin!r} -> sanitized={sanitized!r}")
    if not sanitized:
        return None, None

    if tv_seasons:
        tv_seasons_tuple = tuple(
            (s.get("season_number", 0), s.get("episode_count", 0))
            for s in tv_seasons
            if isinstance(s, dict)
        )
    else:
        tv_seasons_tuple = None

    return _guessit_title_episode_numbers_cached(sanitized, tv_seasons_tuple)


def guessit_media_target(
    file_name: str,
    *,
    media_type: str | None = None,
    tmdb_title: str | None = None,
    tmdb_year: int | None = None,
    tv_seasons: list[dict] | None = None,
    tv_seasons_full: list[dict] | None = None,
    tv_rename_template: str | None = None,
    movie_rename_template: str | None = None,
    variety_episode_mode: str | None = None,
    variety_extra_policy: str | None = None,
    variety_extra_keywords: list[str] | tuple[str, ...] | None = None,
    global_identify_rules: list[dict[str, Any]] | None = None,
    trace_tag: str | None = None,
) -> str | None:
    mt = str(media_type or "").strip().lower()
    if mt not in {"movie", "tv"}:
        mt = "tv"
    if mt == "tv":
        return guessit_episode_target(
            file_name,
            series_title=tmdb_title,
            tv_seasons=tv_seasons,
            tv_seasons_full=tv_seasons_full,
            rename_template=tv_rename_template,
            variety_episode_mode=variety_episode_mode,
            variety_extra_policy=variety_extra_policy,
            variety_extra_keywords=variety_extra_keywords,
            global_identify_rules=global_identify_rules,
            trace_tag=trace_tag,
        )

    origin = str(file_name or "").strip()
    _trace(trace_tag, f"start(movie) file_name={origin!r} tmdb_title={str(tmdb_title or '').strip()!r} tmdb_year={tmdb_year!r}")
    base, ext = os.path.splitext(origin)
    if not base or not ext:
        _trace(trace_tag, "skip(movie): missing base/ext")
        return None
    if ext.lower() not in _VIDEO_EXTS:
        _trace(trace_tag, f"skip(movie): non-video ext={ext.lower()!r}")
        return None

    if global_identify_rules:
        from app.services.monitor_organize.identify_words import apply_global_identify_words

        words_outcome = apply_global_identify_words(file_name=base, rules=global_identify_rules)
        if words_outcome.file_name and words_outcome.file_name.strip():
            base = words_outcome.file_name.strip()

    sanitized = sanitize_for_guessit(base)
    _trace(trace_tag, f"sanitize(movie) base={base!r} -> sanitized={sanitized!r}")
    if not sanitized:
        _trace(trace_tag, "skip(movie): sanitized empty")
        return None

    info = _guessit_parse(sanitized, media_type="movie", trace_tag=trace_tag)
    _trace(trace_tag, f"guessit(movie) type={str(info.get('type') or '').lower()!r} title={info.get('title')!r} year={info.get('year')!r}")
    if str(info.get("type") or "").lower() != "movie":
        _trace(trace_tag, "skip(movie): guessit type is not movie")
        return None

    title = _clean_title(tmdb_title or info.get("title") or info.get("movie") or "")
    if not title:
        _trace(trace_tag, "skip(movie): title empty")
        return None

    year = _pick_year(tmdb_year) or _pick_year(info.get("year"))
    dot = _dot_title(title)
    template = str(movie_rename_template or "").strip() or "{title_dot}.{year}{ext}"
    if "{ext}" not in template:
        template = f"{template}{{ext}}"
    from app.services.media_tags import merge_media_tags

    tags = merge_media_tags(_build_guessit_tags(info), origin)
    origin_full = origin
    origin_base = base
    ctx = _SafeDict(
        {
            **tags,
            "title": title,
            "title_dot": dot,
            "title_clean": title.replace(" ", ""),
            "season": "",
            "episode": "",
            "season_num": "",
            "episode_num": "",
            "season_episode": "",
            "year": str(year) if year else "",
            "ext": ext,
            "orig": origin_full,
            "orig_base": origin_base,
            "orig_base_dot": _dot_title(origin_base),
        }
    )
    try:
        target = template.format_map(ctx)
    except Exception as exc:
        _trace(trace_tag, f"error: movie template.format failed: {type(exc).__name__}: {exc}")
        target = f"{dot}.{year}{ext}" if year else f"{dot}{ext}"
    target = _RE_INVALID_FS.sub(" ", str(target or ""))
    target = re.sub(r"\s*\.\s*", ".", target)
    target = re.sub(r"\.{2,}", ".", target)
    target = _RE_SPACES.sub(" ", target).strip()
    target = re.sub(r"\.(?:\s*\.)+", ".", target)
    target = re.sub(r"\(\s*\)", "", target).strip()
    if ext and not target.lower().endswith(ext.lower()):
        target = f"{target}{ext}"
    target = target.strip(". ")
    _trace(trace_tag, f"done(movie) target={target!r}")
    return target


def resolve_drama_ai_fallback_target(
    filename: str,
    *,
    media_type: str | None = None,
    tmdb_id: int | None = None,
    tmdb_title: str | None = None,
    tmdb_year: int | None = None,
    parent_dir: str = "",
    tv_rename_template: str | None = None,
    movie_rename_template: str | None = None,
    sibling_names: list[str] | None = None,
    circuit_state: dict[str, int] | None = None,
) -> str | None:
    """v2.40.0: 追剧任务可选 AI 识别兜底（仅当规则与 guessit 均无法提取有效季/集号时调用全局大模型，含 3 次失败熔断）。"""
    state = circuit_state if circuit_state is not None else {}
    if int(state.get("failures") or 0) >= 3:
        return None
    title = str(tmdb_title or "").strip()
    if not filename or not title:
        return None
    try:
        from app.db.session import SessionLocal
        from app.services.monitor_organize import ai_provider

        with SessionLocal() as db:
            cfg = ai_provider.load_ai_config(db)
            if not cfg.enabled or not cfg.api_key:
                state["failures"] = 3
                return None
            candidates = []
            if tmdb_id and int(tmdb_id) > 0:
                candidates.append(
                    {
                        "tmdb_id": int(tmdb_id),
                        "media_type": "movie" if str(media_type or "").lower() == "movie" else "tv",
                        "title": title,
                        "year": tmdb_year,
                    }
                )
            ai_res = ai_provider.identify_with_ai(
                config=cfg,
                file_name=filename,
                parent_dir=parent_dir or title,
                candidates=candidates,
                sibling_names=(sibling_names or [])[:8],
            )
    except Exception as exc:
        state["failures"] = int(state.get("failures") or 0) + 1
        logger.debug("drama AI fallback failed (%s): %s", filename, exc)
        return None

    if not ai_res:
        state["failures"] = int(state.get("failures") or 0) + 1
        return None

    state["failures"] = 0
    mt = "movie" if str(media_type or ai_res.get("media_type") or "").lower() == "movie" else "tv"
    ext = os.path.splitext(filename)[1] or ""
    if mt == "movie":
        tpl = str(movie_rename_template or "").strip() or "{title}.{year}{ext}"
        yr = str(tmdb_year or ai_res.get("year") or "").strip()
        rendered = _SafeDict({"title": title, "title_dot": _dot_title(title), "year": yr, "ext": ext})
        try:
            out = tpl.format_map(rendered)
            out = re.sub(r"\.{2,}", ".", out).strip(".")
            return out if out else None
        except Exception as exc:
            logger.debug("drama AI fallback movie format failed: %s", exc)
            return f"{title}.{yr}{ext}" if yr else f"{title}{ext}"

    ep_raw = ai_res.get("episode")
    sn_raw = ai_res.get("season") or 1
    try:
        ep = int(ep_raw)
        sn = max(0, int(sn_raw))
    except (TypeError, ValueError) as exc:
        logger.debug("drama AI fallback invalid episode/season ep=%r sn=%r err=%s", ep_raw, sn_raw, exc)
        return None
    if ep <= 0:
        return None
    tpl = str(tv_rename_template or "").strip() or "{title}.S{season}E{episode}{ext}"
    rendered = _SafeDict(
        {
            "title": title,
            "title_dot": _dot_title(title),
            "year": str(tmdb_year or ""),
            "season": f"{sn:02d}",
            "episode": f"{ep:02d}",
            "season_episode": f"S{sn:02d}E{ep:02d}",
            "ext": ext,
        }
    )
    try:
        out = tpl.format_map(rendered)
        out = re.sub(r"\.{2,}", ".", out).strip(".")
        return out if out else f"{title}.S{sn:02d}E{ep:02d}{ext}"
    except Exception as exc:
        logger.debug("drama AI fallback tv format failed: %s", exc)
        return f"{title}.S{sn:02d}E{ep:02d}{ext}"
