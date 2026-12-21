"""监控整理 TMDB 命中后的 4 项后置定季与集号反查辅助（综艺播出日期 / S00 特别篇 / 绝对集号 / 5 级确定性定季）。"""

from __future__ import annotations

from datetime import date as _date
import logging
import re
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.services.media_parser import parse_media_path, resolve_season_single

logger = logging.getLogger(__name__)

_RE_SEASON_EPISODE = re.compile(r"(?<![A-Za-z0-9])[Ss](\d{1,2})[\s._\-]*[Ee](\d{1,6})(?![\d])")


def post_match_variety_air_date(
    db: Session,
    result: Any,
    parse: Any,
    *,
    file_name: str,
    date_only_variety: bool,
    path_type_conflict: bool,
    get_detail_fn: Callable[..., Any],
) -> None:
    if not (
        result.media_type == "tv"
        and result.is_variety
        and result.tmdb_id
        and str(result.tmdb_id).isdigit()
        and not _RE_SEASON_EPISODE.search(str(file_name or ""))
        and (parse.date_period is not None or (parse.period_no is not None and parse.period_no > 0))
    ):
        return
    try:
        from app.extensions.runtime.guessit_fallback import match_tmdb_episode_from_seasons_full

        configured, detail, _uw, _ew, _row = get_detail_fn(db, media_type="tv", tmdb_id=int(result.tmdb_id))
        seasons_full = detail.get("seasons_full") if (configured and isinstance(detail, dict)) else None
        if not (isinstance(seasons_full, list) and seasons_full):
            return
        air_dt, short_mmdd = None, None
        dp = parse.date_period
        if dp is not None:
            if dp >= 10000000:
                try:
                    air_dt = _date(dp // 10000, (dp // 100) % 100, dp % 100)
                except ValueError as exc:
                    logger.debug("ignore invalid air_dt dp=%s: %s", dp, exc)
            elif 101 <= dp <= 1231:
                short_mmdd = (dp // 100, dp % 100)
        pno = parse.period_no if (parse.period_no is not None and parse.period_no < 10000000) else None
        matched_ep = match_tmdb_episode_from_seasons_full(
            seasons_full, air_date=air_dt, short_mmdd=short_mmdd, cn_season=result.season, period_no=pno
        )
        if matched_ep is None:
            return
        # 反查函数在指定季缺失时会回退到其他季。此时连集号也不能照搬。
        if parse.explicit_season and int(matched_ep["season"]) != parse.explicit_season:
            result.needs_confirm = True
            result.confidence = min(result.confidence, 0.6)
            result.reason = "；".join(filter(None, (
                result.reason, f"TMDB 期数反查命中其他季，保留文件名 S{parse.explicit_season:02d}，需人工确认",
            )))
            return
        result.season = int(matched_ep["season"])
        result.episode = int(matched_ep["episode"])
        result.has_explicit_episode = True
        if date_only_variety and not (parse.is_pack or parse.is_split or parse.episode_range or path_type_conflict) and result.title:
            result.needs_confirm = False
        result.reason = "；".join(
            filter(None, (result.reason, f"TMDB 播出日期/期数命中 S{result.season:02d}E{result.episode:02d}（{matched_ep.get('match_source')}）"))
        )
    except Exception as exc:
        logger.debug("综艺 TMDB 播出日期反查跳过（降级沿用规则/序集）：%s", exc)


def post_match_special_s00(
    db: Session,
    result: Any,
    parse: Any,
    *,
    file_name: str,
    get_detail_fn: Callable[..., Any],
    match_special_fn: Callable[..., Any],
) -> None:
    if not (
        result.media_type == "tv"
        and (result.is_special or result.season == 0)
        and result.tmdb_id
        and str(result.tmdb_id).isdigit()
        and not _RE_SEASON_EPISODE.search(str(file_name or ""))
    ):
        return
    try:
        configured, detail, _uw, _ew, _row = get_detail_fn(db, media_type="tv", tmdb_id=int(result.tmdb_id))
        seasons_full = detail.get("seasons_full") if (configured and isinstance(detail, dict)) else None
        if not (isinstance(seasons_full, list) and seasons_full):
            return
        air_dt, short_mmdd = None, None
        dp = parse.date_period
        if dp is not None:
            if dp >= 10000000:
                try:
                    air_dt = _date(dp // 10000, (dp // 100) % 100, dp % 100)
                except ValueError as exc:
                    logger.debug("ignore invalid special air_dt dp=%s: %s", dp, exc)
            elif 101 <= dp <= 1231:
                short_mmdd = (dp // 100, dp % 100)
        explicit_sp = parse.episode if (parse.has_explicit_episode and parse.episode is not None and parse.episode > 1) else None
        sp_match = match_special_fn(
            seasons_full, file_name=str(file_name or ""), show_title=str(result.title or ""),
            air_date=air_dt, short_mmdd=short_mmdd, explicit_sp_ep=explicit_sp,
        )
        if sp_match is None:
            return
        result.season = 0
        result.episode = int(sp_match["episode"])
        result.has_explicit_episode = True
        src_tag = str(sp_match.get("match_source") or "tmdb_s00")
        ep_hint = f"《{sp_match['name']}》" if sp_match.get("name") else ""
        result.reason = "；".join(filter(None, (result.reason, f"TMDB 特别篇反查命中 S00E{result.episode:02d}{ep_hint}（{src_tag}）")))
    except Exception as exc:
        logger.debug("特别篇 TMDB Season 0 反查跳过（降级沿用规则集号）：%s", exc)


def post_convert_absolute_episode(
    db: Session,
    result: Any,
    *,
    file_name: str,
    get_detail_fn: Callable[..., Any],
    convert_abs_fn: Callable[..., Any],
) -> None:
    if not (
        result.media_type == "tv"
        and not result.is_variety
        and not result.is_special
        and result.tmdb_id
        and str(result.tmdb_id).isdigit()
        and isinstance(result.episode, int)
        and result.episode > 1
        and len(str(result.episode)) != 8
        and not _RE_SEASON_EPISODE.search(str(file_name or ""))
    ):
        return
    try:
        configured, detail, _uw, _ew, _row = get_detail_fn(db, media_type="tv", tmdb_id=int(result.tmdb_id))
        seasons_full = detail.get("seasons_full") if (configured and isinstance(detail, dict)) else None
        converted = convert_abs_fn(seasons_full, int(result.episode), current_season=result.season)
        if converted is not None:
            orig_ep = int(result.episode)
            result.season, result.episode = converted
            result.reason = "；".join(filter(None, (result.reason, f"绝对集号 E{orig_ep} 自动折算为 S{result.season:02d}E{result.episode:02d}")))
    except Exception as exc:
        logger.debug("绝对集号跨季折算跳过：%s", exc)


def post_resolve_season_5tier(
    db: Session,
    result: Any,
    *,
    file_name: str,
    parent_dir: str,
    sibling_names: list[str] | None,
    bound_season: int | None,
    get_detail_fn: Callable[..., Any],
    manual_ep_adjusted: bool = False,
    episode_group_id: str | None = None,
    source_id: int | None = None,
    current_fid: str = "",
) -> bool:
    """M-3 / R2-M1 / v3.3.0 WP-2: 接入 TMDB Episode Group 与 5 级确定性定季（含累计集号历史冲突保护）。"""
    if not (
        result.media_type == "tv"
        and not result.is_variety
        and not result.is_special
        and not result.is_extra
        and not result.is_pack
        and result.tmdb_id
        and str(result.tmdb_id).isdigit()
        and result.episode is not None
    ):
        return False
    try:
        seasons: Any = None
        eff_group_id = str(episode_group_id or getattr(result, "episode_group_id", "") or "").strip() or None
        ir = parse_media_path(file_name, parent_dir=parent_dir, sibling_names=sibling_names)
        if result.episode is not None and ir.ep_start != int(result.episode):
            ir = ir.with_updates(ep_start=int(result.episode), has_explicit_episode=True, media_type_hint="tv")
        tier1_self_contained = not eff_group_id and (
            (bound_season is not None and bound_season >= 0)
            or (ir.embedded_season is not None and ir.embedded_season >= 0)
            or (ir.has_explicit_season and not ir.season_from_dir and ir.season is not None)
        )
        used_episode_group = False
        if eff_group_id:
            try:
                from app.services.monitor_organize.episode_groups import fetch_tv_episode_group_seasons

                grp_seasons = fetch_tv_episode_group_seasons(db, group_id=eff_group_id)
                if isinstance(grp_seasons, list) and grp_seasons:
                    seasons = grp_seasons
                    used_episode_group = True
                    result.episode_group_id = eff_group_id
            except Exception as grp_exc:
                logger.debug("加载 TMDB Episode Group %s 失败，回落标准季：%s", eff_group_id, grp_exc)
        if not tier1_self_contained and not (isinstance(seasons, list) and seasons):
            if isinstance(result.details, dict):
                seasons = result.details.get("seasons_full") or result.details.get("seasons")
            if not (isinstance(seasons, list) and seasons):
                configured, detail, _uw, _ew, _row = get_detail_fn(db, media_type="tv", tmdb_id=int(result.tmdb_id))
                if configured and isinstance(detail, dict):
                    seasons = detail.get("seasons_full") or detail.get("seasons")
        if not tier1_self_contained and not (isinstance(seasons, list) and seasons):
            return False
        dec = resolve_season_single(
            ir,
            tv_seasons=seasons,
            parent_dir=parent_dir,
            sibling_names=sibling_names,
            bound_season=bound_season,
            episode_group_id=eff_group_id,
        )
        if dec.converted_from_abs and manual_ep_adjusted:
            return True
        if dec.converted_from_abs and dec.season is not None and dec.episode is not None and source_id:
            from app.services.monitor_organize.identify_enhancements import has_applied_episode_conflict

            if has_applied_episode_conflict(
                db, source_id=source_id, season=int(dec.season), episode=int(dec.episode), tmdb_id=result.tmdb_id, current_fid=current_fid
            ):
                result.needs_confirm = True
                result.reason = "；".join(
                    filter(None, (result.reason, f"累计集号折算目标 S{int(dec.season):02d}E{int(dec.episode):02d} 与历史入库冲突，需人工确认"))
                )
                return True
        if dec.season is not None and (result.season is None or (not ir.has_explicit_season and result.season != dec.season) or dec.converted_from_abs):
            result.season = int(dec.season)
            if dec.episode is not None and dec.converted_from_abs:
                result.episode = int(dec.episode)
            if used_episode_group:
                result.reason = "；".join(filter(None, (result.reason, f"TMDB 剧集组({eff_group_id}) 映射 S{result.season:02d}")))
            elif dec.tier in (2, 3, 4) and dec.reason and (dec.tier in (3, 4) or dec.converted_from_abs):
                result.reason = "；".join(filter(None, (result.reason, f"5级定季 Tier{dec.tier} 锁定 S{result.season:02d}（{dec.reason}）")))
        elif used_episode_group:
            result.reason = "；".join(filter(None, (result.reason, f"已应用 TMDB 剧集组({eff_group_id})")))
        if dec.needs_confirm:
            result.needs_confirm = True
            result.reason = "；".join(filter(None, (result.reason, f"5级定季存在歧义（{dec.reason}），需人工确认")))
        return bool(dec.converted_from_abs or dec.tier in (1, 2, 3))
    except Exception as exc:
        logger.debug("5级定季后置校验跳过（降级沿用规则季号）：%s", exc)
        return False
