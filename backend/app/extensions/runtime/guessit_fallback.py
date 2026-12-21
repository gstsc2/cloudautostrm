"""v2.65.0: 追剧重命名与集号提取门面（彻底拔除 4 处盲猜最新季，全量委托无状态 media_parser 5 级定季）。"""

from __future__ import annotations

from datetime import date as _date
import json
import logging
import os
import re
from typing import Any, Sequence

from app.services.media_parser import (
    DirEpisodeSummary,
    VIDEO_EXTS_WITH_CAS,
    parse_media_path,
    resolve_season_single,
)
from app.services.media_parser.normalizers import parse_cn_number
from app.services.media_tags import (
    clean_rendered_filename,
    escape_tmdb_id_wrapper,
    extract_media_tags,
    template_tmdb_id,
)
from app.services.monitor_organize.episode_seq import (
    SHARED_VARIETY_VERSION_TAGS as _SHARED_VARIETY_VERSION_TAGS,
)

logger = logging.getLogger(__name__)

_RE_CJK = re.compile(r"[\u4e00-\u9fff]+")
_RE_SPECIAL = re.compile(r"[\|\%\$]+")
_RE_INVALID_FS = re.compile(r'[\\/:*?"<>|]+')
_RE_SPACES = re.compile(r"\s+")
_RE_EPISODE_VERSION_MARKER = r"(?:\(\s*v\d+\s*\)|v\d+)"
_RE_EXPLICIT_SE = re.compile(r"(?<![A-Za-z0-9])S\d{1,2}E\d{1,4}(?![A-Za-z0-9])", re.I)

_VARIETY_SPECIAL_TAGS = ("先导片", "超前企划", "超前营业", "先导", "番外篇", "番外", "特别篇", "特辑")
_VARIETY_EGG_TAGS = ("超前彩蛋版", "超前彩蛋", "彩蛋版", "彩蛋")
_VARIETY_VERSION_TAGS = tuple(t for t in _SHARED_VARIETY_VERSION_TAGS if t not in _VARIETY_SPECIAL_TAGS)
_VARIETY_PROMO_JUNK = ("预告", "花絮", "彩蛋", "幕后", "片花", "抢先看", "精彩看点")

_TRACE = os.getenv("DEBUG", "0").strip().lower() in {"1", "true", "yes", "y", "on"}


def _max_episode_number() -> int:
    raw = str(os.getenv("XXM_GUESSIT_MAX_EPISODE") or "").strip()
    if not raw:
        return 9999
    try:
        n = int(raw)
    except ValueError as exc:
        logger.debug("invalid XXM_GUESSIT_MAX_EPISODE=%r: %s", raw, exc)
        return 9999
    return 9999 if n < 1 else min(999999, n)


_MAX_EPISODE_NUMBER = _max_episode_number()
_VIDEO_EXTS = VIDEO_EXTS_WITH_CAS | frozenset({".zip"})


class _SafeDict(dict):
    def __missing__(self, key: object) -> str:
        return ""


def _trace(tag: str | None, message: str) -> None:
    if not _TRACE:
        return
    prefix = f"[guessit_fallback][{tag}]" if tag else "[guessit_fallback]"
    logger.debug("%s %s", prefix, message)


def sanitize_for_guessit(name: str) -> str:
    s = str(name or "")
    s = _RE_CJK.sub(" ", s)
    s = _RE_SPECIAL.sub(" ", s)
    s = _RE_INVALID_FS.sub(" ", s)
    return _RE_SPACES.sub(" ", s).strip()


def _clean_title(title: str) -> str:
    s = _RE_INVALID_FS.sub(" ", str(title or ""))
    return _RE_SPACES.sub(" ", s).strip().strip(".")


def _dot_title(title: str) -> str:
    s = _clean_title(title)
    if not s:
        return ""
    return re.sub(r"\.+", ".", s.replace(" ", ".")).strip(".")


def _safe_make_date(year: int, month: int, day: int) -> _date | None:
    if not (1990 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    try:
        return _date(year, month, day)
    except ValueError as exc:
        logger.debug("忽略非法日期 (%s-%s-%s): %s", year, month, day, exc)
        return None


def parse_variety_signals(base: str) -> dict[str, Any]:
    """向后兼容综艺/中文剧集结构化信号提取（底层委托 media_parser）。"""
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
        "content_variant": "",
        "is_promo_junk": False,
        "variety_suffix": "",
    }
    if not text:
        return out

    ir = parse_media_path(text)
    if ir.has_explicit_season and ir.season is not None and ir.season > 0:
        out["cn_season"] = ir.season
    if ir.ep_start is not None and not ir.is_variety and ir.ep_start <= _MAX_EPISODE_NUMBER:
        if re.search(r"第\s*[0-9一二两三四五六七八九十百千零〇]{1,7}\s*[集话話]", text):
            out["cn_episode"] = ir.ep_start

    if ir.period_no is not None:
        if ir.period_no >= 10000000:
            out["air_date"] = _safe_make_date(ir.period_no // 10000, (ir.period_no // 100) % 100, ir.period_no % 100)
        elif 0 < ir.period_no <= _MAX_EPISODE_NUMBER:
            out["period_no"] = ir.period_no
    if out["period_no"] is None:
        m_cnp = re.search(r"第\s*([0-9一二两三四五六七八九十百零〇]{1,6})\s*期", text)
        if m_cnp:
            from app.services.media_parser.normalizers import parse_cn_number

            p_val = parse_cn_number(m_cnp.group(1))
            if p_val and 0 < p_val <= _MAX_EPISODE_NUMBER:
                out["period_no"] = p_val

    if ir.variety_date is not None:
        if ir.variety_date >= 10000000 and out["air_date"] is None:
            out["air_date"] = _safe_make_date(
                ir.variety_date // 10000, (ir.variety_date // 100) % 100, ir.variety_date % 100
            )
        elif 101 <= ir.variety_date <= 1231 and out["short_mmdd"] is None:
            out["short_mmdd"] = (ir.variety_date // 100, ir.variety_date % 100)

    out["part"] = ir.part or ""
    if not out["part"]:
        m_part_cn = re.search(r"第\s*[0-9一二两三四五六七八九十百零〇]{1,6}\s*[期集话話回]\s*[\(\[（【]?\s*([上中下])", text)
        if m_part_cn:
            out["part"] = m_part_cn.group(1)
    has_var_anchor = bool(out["period_no"] is not None or out["air_date"] is not None or out["short_mmdd"] is not None)
    if ir.variety_tag and ir.variety_tag not in _VARIETY_SPECIAL_TAGS:
        out["version_tag"] = ir.variety_tag
    if not out["version_tag"] and has_var_anchor:
        for vtag in _VARIETY_EGG_TAGS:
            if vtag in text:
                out["version_tag"] = vtag
                break
    for tag in _VARIETY_SPECIAL_TAGS:
        if tag in text:
            out["special_tag"] = tag
            break
    promo_hits = [k for k in _VARIETY_PROMO_JUNK if k in text]
    if promo_hits and not (has_var_anchor and promo_hits == ["彩蛋"]):
        out["is_promo_junk"] = True

    out["content_variant"] = ir.content_variant or ""
    # M-2: 一等 content_variant（如 Plus / Pure / Preview / Extra / Immersive）透传至 variety_suffix 防同集衍生版撞名吞片
    suffix_parts: list[str] = []
    for p in (out["part"], out["version_tag"]):
        if p and p not in suffix_parts:
            suffix_parts.append(p)
    for cv_tok in (out["content_variant"].split(".") if out["content_variant"] else ()):
        tok = cv_tok.strip()
        if tok and tok not in suffix_parts and tok not in _VARIETY_SPECIAL_TAGS:
            suffix_parts.append(tok)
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
    part: str = "",
    date_tolerance_days: int = 2,
) -> dict[str, Any] | None:
    """用 TMDB `seasons_full` 真实单集列表精准反查综艺/剧集 `(season, episode, air_date, ep_title)`。"""
    episodes = _iter_tmdb_episodes(tv_seasons_full)
    if not episodes:
        return None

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

    if target_date is not None:
        pool = [e for e in episodes if e["air_date"] is not None]
        if cn_season is not None:
            season_pool = [e for e in pool if e["season_number"] == cn_season]
            if season_pool:
                pool = season_pool
        exact = [e for e in pool if e["air_date"] == target_date]
        if exact:
            exact.sort(
                key=lambda e: (
                    0 if (e["season_number"] == 0 if special_tag else e["season_number"] > 0) else 1,
                    -e["season_number"],
                    e["episode_number"],
                )
            )
            picked = exact[0]
            return {
                "season": picked["season_number"],
                "episode": picked["episode_number"],
                "air_date": picked["air_date_str"],
                "ep_title": picked["name"],
                "match_source": "tmdb_air_date_exact",
            }
        if date_tolerance_days > 0:
            near = [
                (abs((e["air_date"] - target_date).days), e)
                for e in pool
                if (special_tag or e["season_number"] != 0) and 1 <= abs((e["air_date"] - target_date).days) <= date_tolerance_days
            ]
            if near:
                near.sort(key=lambda pair: (pair[0], -pair[1]["season_number"], pair[1]["episode_number"]))
                best_diff = near[0][0]
                tied = [pair[1] for pair in near if pair[0] == best_diff]
                if len(tied) == 1:
                    picked = tied[0]
                    return {
                        "season": picked["season_number"],
                        "episode": picked["episode_number"],
                        "air_date": picked["air_date_str"],
                        "ep_title": picked["name"],
                        "match_source": f"tmdb_air_date_window_{best_diff}d",
                    }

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

    if period_no is not None and period_no > 0:
        from app.services.media_parser.normalizers import parse_cn_number

        regular_seasons = sorted({e["season_number"] for e in episodes if e["season_number"] > 0})
        target_sn = cn_season if (cn_season is not None and cn_season in regular_seasons) else (regular_seasons[0] if regular_seasons else None)
        if target_sn is not None:
            season_eps = [e for e in episodes if e["season_number"] == target_sn]
            period_cn_re = re.compile(r"第\s*([0-9一二两三四五六七八九十百零〇]{1,6})\s*期(?![0-9])")
            by_title = [
                e
                for e in season_eps
                if any(parse_cn_number(m.group(1)) == int(period_no) for m in period_cn_re.finditer(str(e.get("name") or "")))
            ]
            clean_part = str(part or "").strip()
            picked = None
            if by_title and clean_part:
                part_pat = re.compile(rf"(?:期|\s|[（(\[【._\-])\s*{re.escape(clean_part)}(?:$|[）)\]】\s._\-:：,，、—–|集篇部半])")
                part_hits = [e for e in by_title if part_pat.search(str(e.get("name") or ""))]
                if part_hits:
                    picked = part_hits[0]
            if picked is None:
                picked = by_title[0] if by_title else next((e for e in season_eps if e["episode_number"] == period_no), None)
            if picked is not None:
                return {
                    "season": picked["season_number"],
                    "episode": picked["episode_number"],
                    "air_date": picked["air_date_str"],
                    "ep_title": picked["name"],
                    "match_source": "tmdb_period_title" if by_title else "tmdb_period_number",
                }
    return None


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
                out = [str(x or "").strip() for x in data if str(x or "").strip()]
                if out:
                    return out
        except Exception as exc:
            logger.debug("guessit fallback parse skipped: %s", exc)
    parts = [str(p or "").strip() for p in re.split(r"(?:\r?\n|;;)+", raw) if str(p or "").strip()]
    return parts or list(_DEFAULT_STRICT_KNOWN_EP_PATTERNS)


def _compile_strict_known_ep_rules() -> list[re.Pattern[str]]:
    from app.core.net_safety import safe_compile_regex

    rules: list[re.Pattern[str]] = []
    for p in _load_strict_known_ep_patterns():
        try:
            rules.append(safe_compile_regex(p, re.IGNORECASE, max_length=2048))
        except Exception as exc:
            logger.warning("guessit_fallback 跳过不安全或非法扩展正则 pattern=%r err=%s", str(p)[:120], exc)
    return rules


_RE_STRICT_KNOWN_EP_RULES = _compile_strict_known_ep_rules()


def _pick_known_episode_strict(base: str) -> int | None:
    origin = str(base or "").strip()
    if not origin:
        return None
    root, ext = os.path.splitext(origin)
    s = root.strip() if (root and ext and ext.lower() in _VIDEO_EXTS) else origin
    for rule in _RE_STRICT_KNOWN_EP_RULES:
        m = rule.match(s)
        if not m:
            continue
        ep = parse_cn_number(m.group(1))
        if ep is not None and 0 < ep <= _MAX_EPISODE_NUMBER:
            return ep
    return None


def _has_explicit_tv_season_number(tv_seasons: list[dict] | None, season_number: int) -> bool:
    for raw in tv_seasons or ():
        if not isinstance(raw, dict):
            continue
        try:
            if int(raw.get("season_number") or 0) == season_number:
                return True
        except (TypeError, ValueError) as exc:
            logger.debug("guessit season_number parse skipped: %s", exc)
    return False


def _sanitize_guessit_season(season_raw: object, tv_seasons: list[dict] | None = None) -> int:
    """INV-09A: 防止将年份（1900–2100）误判为季号（如 S2026E05）。"""
    if not isinstance(season_raw, int) or isinstance(season_raw, bool) or season_raw <= 0:
        return 0
    if 1900 <= season_raw <= 2100 and not _has_explicit_tv_season_number(tv_seasons, season_raw):
        return 0
    return season_raw


def _pick_year(value: object) -> int | None:
    try:
        y = int(value) if value is not None else 0
    except (TypeError, ValueError) as exc:
        logger.debug("guessit year parse skipped: %s", exc)
        return None
    return y if 1900 <= y <= 2100 else None


def check_variety_extra_excluded(
    file_name: str,
    *,
    variety_extra_policy: str | None = None,
    variety_extra_keywords: list[str] | tuple[str, ...] | None = None,
) -> tuple[bool, str]:
    """同步监控整理的综艺加更/衍生版排除策略（policy='exclude' 时返回 True + 命中关键词）。"""
    if str(variety_extra_policy or "").strip().lower() != "exclude":
        return False, ""
    from app.services.monitor_organize import episode_seq

    ir = parse_media_path(file_name)
    is_var = bool(ir.is_variety or ir.period_no is not None or ir.variety_date is not None or ir.variety_tag)
    hit, kw = episode_seq.is_variety_extra_file(
        file_name,
        version_tag=ir.variety_tag if is_var else "",
        extra_keywords=variety_extra_keywords,
    )
    return (hit, kw) if hit else (False, "")


def _try_tmdb_season_direct_target(
    origin: str,
    base: str,
    ext: str,
    *,
    series_title: str | None,
    signals: dict[str, Any],
    tv_seasons_full: list[dict] | None,
    variety_episode_mode: str | None,
    parent_dir: str,
    trace_tag: str | None,
    rename_template: str | None = None,
    tmdb_id: int | str | None = None,
) -> tuple[bool, str | None]:
    """追剧 tmdb_season 精确对齐模式。返回 `(handled, target_name)`。"""
    if str(variety_episode_mode or "").strip().lower() != "tmdb_season" or not tv_seasons_full:
        return False, None
    from app.services.monitor_organize import tmdb_season_matcher
    from app.services.monitor_organize.naming import add_variety_template_id

    has_explicit_regular_se = bool(re.search(r"(?<![A-Za-z0-9])S0*[1-9]\d?E\d{1,4}(?![A-Za-z0-9])", base, re.I))
    has_var_sig = bool(
        signals.get("period_no")
        or signals.get("part")
        or signals.get("version_tag")
        or any(kw in base for kw in tmdb_season_matcher._SPECIAL_KEYWORDS)
    )
    has_var_or_date = bool(
        has_var_sig
        or (not has_explicit_regular_se and (signals.get("air_date") is not None or signals.get("short_mmdd") is not None))
    )
    if not has_var_or_date:
        return False, None

    show_title_clean = _clean_title(series_title or "")
    idx = tmdb_season_matcher.TmdbEpisodeIndex(tv_seasons_full, show_title=show_title_clean)
    mres = tmdb_season_matcher.match_file_to_tmdb_episode(idx, origin, parent_dir=parent_dir or show_title_clean)
    if mres.matched and mres.season is not None and mres.episode is not None and not mres.needs_confirm:
        min_w = (3 if idx.max_episode_in_season(0) >= 100 else 2) if mres.season == 0 else 2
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
        target_name = add_variety_template_id(target_name, rename_template, tmdb_id)
        _trace(trace_tag, f"tmdb_season matched S{mres.season:02d}E{mres.episode:0{min_w}d} -> {target_name!r}")
        return True, target_name
    return True, None


def _resolve_episode_season_pair(
    origin: str,
    base: str,
    *,
    parent_dir: str,
    tv_seasons: list[dict] | None,
    tv_seasons_full: list[dict] | None,
    signals: dict[str, Any],
    variety_episode_mode: str | None,
    bound_season: int | None,
    locked_season: int | None,
    dir_summary: DirEpisodeSummary | None,
    sibling_names: Sequence[str] | None,
    existing_dest_episodes: set[tuple[int, int]] | frozenset[tuple[int, int]] | None,
    ongoing_latest_mode: bool,
    parsed_ir: Any | None = None,
) -> tuple[int | None, int | None, str, str, bool]:
    """统一走 media_parser + 5 级确定性定季，返回 `(season, episode, air_date, ep_title, use_slot_pad)`。"""
    ir = parsed_ir if parsed_ir is not None else parse_media_path(base, parent_dir=parent_dir)
    is_variety_egg = bool(
        signals.get("version_tag") in _VARIETY_EGG_TAGS
        and (signals.get("period_no") is not None or signals.get("air_date") is not None or signals.get("short_mmdd") is not None)
    )
    if ir.is_extra and not _RE_EXPLICIT_SE.search(base) and not is_variety_egg:
        return None, None, "", "", False

    matched_air_date = signals["air_date"].isoformat() if signals.get("air_date") else ""
    matched_ep_title = ""
    use_slot_pad = False
    eff_v_mode = str(variety_episode_mode or "").strip().lower()

    # 1. 显式 SxxExx 优先于宽松规则
    if ir.has_explicit_season and ir.has_explicit_episode and ir.season is not None and ir.ep_start is not None and _RE_EXPLICIT_SE.search(base):
        return ir.season, ir.ep_start, matched_air_date, matched_ep_title, False

    # 2. 综艺/日期 TMDB seasons_full 精准反查
    if tv_seasons_full and (
        signals.get("air_date") is not None
        or signals.get("short_mmdd") is not None
        or signals.get("period_no") is not None
        or signals.get("special_tag")
    ):
        vm = match_tmdb_episode_from_seasons_full(
            tv_seasons_full,
            air_date=signals["air_date"],
            short_mmdd=signals["short_mmdd"],
            cn_season=signals["cn_season"],
            period_no=signals["period_no"],
            special_tag=signals["special_tag"],
            part=str(signals.get("part") or ""),
        )
        if vm:
            return (
                int(vm["season"]),
                int(vm["episode"]),
                str(vm.get("air_date") or matched_air_date),
                str(vm.get("ep_title") or ""),
                False,
            )

    # 3. 仅有 MMDD 短日期（无期号无集号）：仅 slot 模式产出槽位集号，其余保守跳过
    if signals.get("short_mmdd") is not None and signals.get("cn_episode") is None and signals.get("period_no") is None and ir.ep_start is None:
        if eff_v_mode == "slot":
            from app.services.monitor_organize import episode_seq

            mm, dd = signals["short_mmdd"]
            slot_ep = episode_seq.compute_variety_slot_episode(
                None, mm * 100 + dd, str(signals.get("part") or ""), str(signals.get("version_tag") or "")
            )
            if slot_ep and slot_ep > 0:
                dec = resolve_season_single(
                    ir.with_updates(ep_start=int(slot_ep)),
                    tv_seasons=tv_seasons,
                    parent_dir=parent_dir,
                    bound_season=bound_season,
                    locked_season=locked_season,
                    dir_summary=dir_summary,
                    sibling_names=sibling_names,
                    existing_dest_episodes=existing_dest_episodes,
                    ongoing_latest_mode=ongoing_latest_mode,
                )
                return dec.season, int(slot_ep), matched_air_date, "", True
        return None, None, matched_air_date, "", False

    # 4. 常规/动漫/中文集号统一走 media_parser + 5 级确定性定季（彻底零盲猜最新季）
    eff_ir = ir
    if is_variety_egg and eff_ir.ep_start is None and signals.get("period_no"):
        eff_ir = eff_ir.with_updates(ep_start=int(signals["period_no"]), has_explicit_episode=True, is_extra=False, media_type_hint="tv")
    if eff_ir.ep_start is None:
        strict_ep = _pick_known_episode_strict(base)
        if strict_ep is not None:
            eff_ir = eff_ir.with_updates(ep_start=strict_ep, has_explicit_episode=True, media_type_hint="tv")
    if eff_ir.ep_start is None:
        return None, None, matched_air_date, "", False

    dec = resolve_season_single(
        eff_ir,
        tv_seasons=tv_seasons,
        parent_dir=parent_dir,
        bound_season=bound_season,
        locked_season=locked_season,
        dir_summary=dir_summary,
        sibling_names=sibling_names,
        existing_dest_episodes=existing_dest_episodes,
        ongoing_latest_mode=ongoing_latest_mode,
    )
    # M-3: 分割放送冲突/多篇章歧义置 needs_confirm=True 时保守不自动改名，彻底防洗版覆删前序集
    if dec.needs_confirm:
        return None, None, matched_air_date, "", False
    return dec.season, dec.episode, matched_air_date, matched_ep_title, use_slot_pad


def guessit_episode_target(
    file_name: str,
    *,
    series_title: str | None = None,
    tmdb_id: int | str | None = None,
    tv_seasons: list[dict] | None = None,
    tv_seasons_full: list[dict] | None = None,
    rename_template: str | None = None,
    variety_episode_mode: str | None = None,
    variety_extra_policy: str | None = None,
    variety_extra_keywords: list[str] | tuple[str, ...] | None = None,
    global_identify_rules: list[dict[str, Any]] | None = None,
    trace_tag: str | None = None,
    parent_dir: str = "",
    sibling_names: Sequence[str] | None = None,
    dir_summary: DirEpisodeSummary | None = None,
    ongoing_latest_mode: bool = False,
    locked_season: int | None = None,
    existing_dest_episodes: set[tuple[int, int]] | frozenset[tuple[int, int]] | None = None,
) -> str | None:
    """追剧剧集目标文件名生成（全量委托 media_parser + 5 级定季，零盲猜最新季）。"""
    origin = str(file_name or "").strip()
    base, ext = os.path.splitext(origin)
    if not base or not ext or ext.lower() not in _VIDEO_EXTS:
        return None

    ep_offset = 0
    ep_override: int | None = None
    bound_season: int | None = None
    words_outcome = None
    if global_identify_rules:
        from app.services.monitor_organize.identify_words import apply_global_identify_words

        words_outcome = apply_global_identify_words(file_name=base, parent_dir=parent_dir, rules=global_identify_rules)
        if words_outcome.file_name and words_outcome.file_name.strip():
            base = words_outcome.file_name.strip()
        ep_offset = int(words_outcome.episode_offset or 0)
        ep_override = words_outcome.episode_override
        if words_outcome.bound_season is not None:
            bound_season = int(words_outcome.bound_season)

    signals = parse_variety_signals(base)
    if signals["is_promo_junk"] and not _RE_EXPLICIT_SE.search(base):
        return None

    handled, tmdb_season_target = _try_tmdb_season_direct_target(
        origin, base, ext,
        series_title=series_title, signals=signals, tv_seasons_full=tv_seasons_full,
        variety_episode_mode=variety_episode_mode, parent_dir=parent_dir, trace_tag=trace_tag,
        rename_template=rename_template, tmdb_id=tmdb_id,
    )
    if handled:
        return tmdb_season_target

    ir = parse_media_path(base, parent_dir=parent_dir)
    season, episode, matched_air_date, matched_ep_title, use_slot_pad = _resolve_episode_season_pair(
        origin, base,
        parent_dir=parent_dir, tv_seasons=tv_seasons, tv_seasons_full=tv_seasons_full,
        signals=signals, variety_episode_mode=variety_episode_mode,
        bound_season=bound_season, locked_season=locked_season,
        dir_summary=dir_summary, sibling_names=sibling_names,
        existing_dest_episodes=existing_dest_episodes, ongoing_latest_mode=ongoing_latest_mode,
        parsed_ir=ir,
    )
    if ep_override is None and words_outcome is not None and words_outcome.pending_mpv2_rules and episode is not None:
        from app.services.monitor_organize.identify_words import apply_pending_mpv2_offset_words

        p_ep, p_season = apply_pending_mpv2_offset_words(words_outcome, current_ep=episode)
        if p_ep is not None:
            ep_override = p_ep
        if p_season is not None:
            season = p_season
    if ep_override is not None and ep_override > 0:
        episode = ep_override
    elif ep_offset and episode is not None and episode > 0:
        episode = max(1, int(episode) + ep_offset)
    if season is None or episode is None or season < 0 or episode <= 0:
        return None

    title = _clean_title(series_title or ir.clean_title or "")
    if not title:
        return None

    template = str(rename_template or "").strip() or "{title}.S{season}E{episode}{ext}"
    if "{ext}" not in template:
        template = f"{template}{{ext}}"

    eff_v_mode = str(variety_episode_mode or "").strip().lower()
    eff_v_extra = str(variety_extra_policy or "").strip().lower()
    has_variety_hint = bool(signals.get("period_no") or signals.get("short_mmdd") is not None or signals.get("part") or signals.get("version_tag"))
    if has_variety_hint:
        from app.services.monitor_organize import episode_seq

        if eff_v_extra == "season00":
            is_extra_hit, _ = episode_seq.is_variety_extra_file(
                origin, version_tag=str(signals.get("version_tag") or ""), extra_keywords=variety_extra_keywords
            )
            if is_extra_hit:
                season = 0
        if eff_v_mode == "slot":
            short_dp = signals["short_mmdd"][0] * 100 + signals["short_mmdd"][1] if signals.get("short_mmdd") is not None else None
            slot_ep = episode_seq.compute_variety_slot_episode(
                signals.get("period_no") or ir.period_no or (episode if episode < 100 and signals.get("short_mmdd") is None else None),
                ir.variety_date or short_dp,
                str(signals.get("part") or ir.part or ""),
                str(signals.get("version_tag") or ir.variety_tag or ""),
            )
            if slot_ep and slot_ep > 0:
                episode, use_slot_pad = int(slot_ep), True

    variety_suffix = str(signals.get("variety_suffix") or "").strip()
    if variety_suffix and not any(tok in template for tok in ("{variety_suffix}", "{part}", "{version_tag}", "{variant}", "{orig}", "{orig_base}")):
        if use_slot_pad:
            period_prefix = f"第{int(signals['period_no'])}期" if signals.get("period_no") else ""
            slot_tail = ".".join(p for p in (period_prefix, str(signals.get("part") or ""), str(signals.get("version_tag") or "")) if p)
            if slot_tail:
                template = template.replace("{ext}", f".{slot_tail}{{ext}}", 1)
        else:
            template = template.replace("{ext}", " - {variety_suffix}{ext}", 1)

    from app.services.monitor_organize.naming import truncate_filename_utf8

    tags = extract_media_tags(origin)
    ep_str = f"{episode:04d}" if use_slot_pad else f"{episode:02d}"
    season_str = f"{season:02d}"
    ctx = _SafeDict(
        {
            **tags,
            "tmdb_id": template_tmdb_id(tmdb_id),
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
            "period": f"{int(signals['period_no']):02d}" if signals.get("period_no") else "",
            "period_num": str(signals.get("period_no") or ""),
            "part": str(signals.get("part") or ""),
            "version_tag": str(signals.get("version_tag") or ""),
            "content_variant": str(signals.get("content_variant") or ""),
            "variant": str(signals.get("version_tag") or signals.get("content_variant") or ""),
            "variant_suffix": f".{signals['version_tag']}" if signals.get("version_tag") else (f".{signals['content_variant']}" if signals.get("content_variant") else ""),
            "variety_suffix": variety_suffix,
            "ep_title": _clean_title(matched_ep_title),
            "ext": ext,
            "orig": origin,
            "orig_base": base,
            "orig_base_dot": _dot_title(base),
        }
    )
    try:
        target = escape_tmdb_id_wrapper(template).format_map(ctx)
    except Exception as exc:
        _trace(trace_tag, f"template.format failed: {exc}")
        target = f"{title}.S{season:02d}E{episode:02d}{ext}"
    return truncate_filename_utf8(clean_rendered_filename(target, ext=ext))


def guessit_episode_numbers(
    file_name: str,
    *,
    tv_seasons: list[dict] | None = None,
    tv_seasons_full: list[dict] | None = None,
    trace_tag: str | None = None,
    parent_dir: str = "",
    sibling_names: Sequence[str] | None = None,
    dir_summary: DirEpisodeSummary | None = None,
    ongoing_latest_mode: bool = False,
) -> tuple[int | None, int | None]:
    """提取视频文件 `(season, episode)`（委托 media_parser + 5 级定季，绝不盲猜最新季）。"""
    origin = str(file_name or "").strip()
    base, ext = os.path.splitext(origin)
    if not base or not ext or ext.lower() not in _VIDEO_EXTS:
        return None, None
    signals = parse_variety_signals(base)
    if signals["is_promo_junk"] and not _RE_EXPLICIT_SE.search(base):
        return None, None
    season, episode, _ad, _et, _slot = _resolve_episode_season_pair(
        origin, base,
        parent_dir=parent_dir, tv_seasons=tv_seasons, tv_seasons_full=tv_seasons_full,
        signals=signals, variety_episode_mode=None,
        bound_season=None, locked_season=None,
        dir_summary=dir_summary, sibling_names=sibling_names,
        existing_dest_episodes=None, ongoing_latest_mode=ongoing_latest_mode,
    )
    if season is None or episode is None or season <= 0 or episode <= 0:
        return None, None
    return int(season), int(episode)


def guessit_title_episode_numbers(
    title: str,
    *,
    tv_seasons: list[dict] | None = None,
    trace_tag: str | None = None,
    parent_dir: str = "",
    ongoing_latest_mode: bool = False,
) -> tuple[int | None, int | None]:
    """从分享标题（无扩展名）提取 `(season, episode)`（委托 media_parser + 5 级定季，绝不盲猜最新季）。"""
    origin = str(title or "").strip()
    if not origin:
        return None, None
    ir = parse_media_path(origin, parent_dir=parent_dir, treat_as_path=False)
    if ir.ep_start is None or ir.ep_start <= 0 or (1900 <= ir.ep_start <= 2100):
        return None, None
    dec = resolve_season_single(ir, tv_seasons=tv_seasons, parent_dir=parent_dir, ongoing_latest_mode=ongoing_latest_mode)
    if dec.season <= 0 or dec.episode is None or dec.episode <= 0:
        return None, None
    return int(dec.season), int(dec.episode)


def guessit_media_target(
    file_name: str,
    *,
    media_type: str | None = None,
    tmdb_id: int | str | None = None,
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
    parent_dir: str = "",
    sibling_names: Sequence[str] | None = None,
    dir_summary: DirEpisodeSummary | None = None,
    ongoing_latest_mode: bool = False,
    locked_season: int | None = None,
    existing_dest_episodes: set[tuple[int, int]] | frozenset[tuple[int, int]] | None = None,
) -> str | None:
    mt = str(media_type or "").strip().lower()
    if mt not in {"movie", "tv"}:
        mt = "tv"
    if mt == "tv":
        return guessit_episode_target(
            file_name,
            series_title=tmdb_title,
            tmdb_id=tmdb_id,
            tv_seasons=tv_seasons,
            tv_seasons_full=tv_seasons_full,
            rename_template=tv_rename_template,
            variety_episode_mode=variety_episode_mode,
            variety_extra_policy=variety_extra_policy,
            variety_extra_keywords=variety_extra_keywords,
            global_identify_rules=global_identify_rules,
            trace_tag=trace_tag,
            parent_dir=parent_dir,
            sibling_names=sibling_names,
            dir_summary=dir_summary,
            ongoing_latest_mode=ongoing_latest_mode,
            locked_season=locked_season,
            existing_dest_episodes=existing_dest_episodes,
        )

    origin = str(file_name or "").strip()
    base, ext = os.path.splitext(origin)
    if not base or not ext or ext.lower() not in _VIDEO_EXTS:
        return None
    if global_identify_rules:
        from app.services.monitor_organize.identify_words import apply_global_identify_words

        wo = apply_global_identify_words(file_name=base, parent_dir=parent_dir, rules=global_identify_rules)
        if wo.file_name and wo.file_name.strip():
            base = wo.file_name.strip()

    ir = parse_media_path(base, parent_dir=parent_dir)
    if ir.is_extra:
        return None
    title = _clean_title(tmdb_title or ir.clean_title or "")
    if not title:
        return None
    year = _pick_year(tmdb_year) or _pick_year(ir.year)
    dot = _dot_title(title)
    template = str(movie_rename_template or "").strip() or "{title_dot}.{year}{ext}"
    if "{ext}" not in template:
        template = f"{template}{{ext}}"

    tags = extract_media_tags(origin)
    ctx = _SafeDict(
        {
            **tags,
            "tmdb_id": template_tmdb_id(tmdb_id),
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
            "orig": origin,
            "orig_base": base,
            "orig_base_dot": _dot_title(base),
        }
    )
    try:
        target = escape_tmdb_id_wrapper(template).format_map(ctx)
    except Exception as exc:
        _trace(trace_tag, f"movie template.format failed: {exc}")
        target = f"{dot}.{year}{ext}" if year else f"{dot}{ext}"
    return clean_rendered_filename(target, ext=ext)


def resolve_drama_ai_fallback_target(
    filename: str,
    *,
    media_type: str | None = None,
    tmdb_id: int | str | None = None,
    tmdb_title: str | None = None,
    tmdb_year: int | None = None,
    parent_dir: str = "",
    tv_rename_template: str | None = None,
    movie_rename_template: str | None = None,
    sibling_names: list[str] | None = None,
    circuit_state: dict[str, int] | None = None,
) -> str | None:
    """追剧任务可选 AI 识别兜底（仅当规则与 media_parser 均无法提取有效季/集号时调用，含 3 次失败熔断）。"""
    state = circuit_state if circuit_state is not None else {}
    if int(state.get("failures") or 0) >= 3:
        return None
    title = str(tmdb_title or "").strip()
    if not filename or not title:
        return None
    id_text = template_tmdb_id(tmdb_id)
    try:
        from app.db.session import SessionLocal
        from app.services.monitor_organize import ai_provider

        with SessionLocal() as db:
            cfg = ai_provider.load_ai_config(db)
            if not cfg.enabled or not cfg.api_key:
                state["failures"] = 3
                return None
            candidates = (
                [{"tmdb_id": int(id_text), "media_type": "movie" if str(media_type or "").lower() == "movie" else "tv", "title": title, "year": tmdb_year}]
                if id_text
                else []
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
    rendered = _SafeDict(title=title, title_dot=_dot_title(title), tmdb_id=id_text, ext=ext)
    if mt == "movie":
        tpl = str(movie_rename_template or "").strip() or "{title}.{year}{ext}"
        yr = str(tmdb_year or ai_res.get("year") or "").strip()
        try:
            rendered["year"] = yr
            return clean_rendered_filename(escape_tmdb_id_wrapper(tpl).format_map(rendered), ext=ext) or None
        except Exception as exc:
            logger.debug("drama AI fallback movie format failed: %s", exc)
            return f"{title}.{yr}{ext}" if yr else f"{title}{ext}"

    try:
        ep = int(ai_res.get("episode"))
        sn = max(0, int(ai_res.get("season") or 1))
    except (TypeError, ValueError) as exc:
        logger.debug("drama AI fallback invalid ep/sn: %s", exc)
        return None
    if ep <= 0:
        return None
    tpl = str(tv_rename_template or "").strip() or "{title}.S{season}E{episode}{ext}"
    rendered.update(
        year=str(tmdb_year or ""), season=f"{sn:02d}", episode=f"{ep:02d}", season_episode=f"S{sn:02d}E{ep:02d}",
    )
    try:
        out = clean_rendered_filename(escape_tmdb_id_wrapper(tpl).format_map(rendered), ext=ext)
        return out or f"{title}.S{sn:02d}E{ep:02d}{ext}"
    except Exception as exc:
        logger.debug("drama AI fallback tv format failed: %s", exc)
        return f"{title}.S{sn:02d}E{ep:02d}{ext}"
