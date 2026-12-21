"""v3.3.0 WP-2: 低分 TMDB 副本 AI 兜底、TMDB 可用时二次实证硬锁、历史入库防撞与洗版分桶扩展。

从 identify.py / runner.py 拆薄而出，守住结构棘轮基线。
"""

from __future__ import annotations

import copy
import json
import logging
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.monitor_file_record import MonitorFileRecord
from app.services.media_parser import parse_media_path

logger = logging.getLogger(__name__)

LOW_TMDB_SCORE_AI_THRESHOLD = 0.70


def should_trigger_ai_fallback(result: Any, *, ai_enabled: bool) -> bool:
    """判断是否应触发 AI 兜底：修复原 `confidence < 0.72` 数学死代码，改判 `tmdb_score < 0.70`。"""
    if not ai_enabled:
        return False
    if bool(getattr(result, "needs_confirm", False)):
        return True
    stage = str(getattr(result, "stage", "") or "")
    if stage != "tmdb":
        return True
    tmdb_score = float(getattr(result, "tmdb_score", 1.0) or 0.0)
    return tmdb_score < LOW_TMDB_SCORE_AI_THRESHOLD


def _is_tmdb_configured(db: Session | None) -> bool:
    if db is None:
        return False
    try:
        from app.services.tmdb_cache import _get_runtime_tmdb_config

        configured, api_key, _lang, _plang = _get_runtime_tmdb_config(db)
        return bool(configured and api_key)
    except Exception as exc:
        logger.debug("check tmdb configured skipped: %s", exc)
        return False


def run_ai_stage_with_copy_guard(
    db: Session,
    result: Any,
    parse: Any,
    *,
    file_name: str,
    parent_dir: str,
    sibling_names: list[str] | None,
    use_tmdb: bool,
    apply_ai_fn: Callable[..., None],
) -> None:
    """执行 AI 兜底阶段（含低分 TMDB 副本试跑防毁原结果、显式 SxxExx 不可覆写与 TMDB 可用时二次实证硬锁）。"""
    orig_stage = str(getattr(result, "stage", "") or "")
    orig_explicit_season = bool(getattr(parse, "has_explicit_season", False) and not getattr(parse, "season_from_dir", False))
    orig_explicit_episode = bool(getattr(parse, "has_explicit_episode", False))
    orig_season = getattr(result, "season", None)
    orig_episode = getattr(result, "episode", None)

    if orig_stage == "tmdb":
        trial = copy.deepcopy(result)
        trial.tmdb_id = None
        trial.verified_detail, trial.season_years = False, ()
        trial.tmdb_score = trial.ai_verified_tmdb_score = 0.0
        apply_ai_fn(db, trial, parse, file_name=file_name, parent_dir=parent_dir, sibling_names=sibling_names)
        if getattr(trial, "tmdb_id", None):
            # 仅当 AI 产出经 TMDB 二次核验有效的 tmdb_id 时才替换原结果
            for attr in (
                "media_type", "tmdb_id", "title", "year", "season", "episode",
                "is_pack", "is_variety", "stage", "confidence", "needs_confirm",
                "details", "candidates", "reason", "ai_verified_tmdb_score", "tmdb_score",
                "verified_detail", "season_years",
            ):
                setattr(result, attr, getattr(trial, attr))
        else:
            result.needs_confirm = True
            note = "TMDB 低分候选经 AI 复核未获 TMDB 二次实证，已保留原候选并转人工确认"
            result.reason = "；".join(filter(None, (result.reason, note)))
    else:
        apply_ai_fn(db, result, parse, file_name=file_name, parent_dir=parent_dir, sibling_names=sibling_names)
        if use_tmdb and not getattr(result, "tmdb_id", None) and _is_tmdb_configured(db):
            # 仅在 use_tmdb=True 且 TMDB 已配置时对无 TMDB 实证的 AI 结果锁 needs_confirm（不破坏纯 AI 模式）
            result.needs_confirm = True
            if "未获 TMDB 二次实证" not in (result.reason or ""):
                result.reason = "；".join(filter(None, (result.reason, "AI 结果未获 TMDB 二次实证，需人工确认")))

    # 文件名已含显式 SxxExx 时，AI 绝不可覆写显式季集号
    if orig_explicit_season and orig_season is not None:
        result.season = orig_season
    if orig_explicit_episode and orig_episode is not None and not getattr(result, "is_pack", False):
        result.episode = orig_episode


def has_applied_episode_conflict(
    db: Session | None,
    *,
    source_id: int | None,
    season: int,
    episode: int,
    tmdb_id: str | int | None = None,
    current_fid: str = "",
) -> bool:
    """历史入库防撞门控：检测同监控源已 applied 记录是否已有不同 fid 落入目标 `(season, episode)`。"""
    if db is None or not source_id or season <= 0 or episode <= 0:
        return False
    try:
        rows = db.execute(
            select(MonitorFileRecord.fid, MonitorFileRecord.identified_json).where(
                MonitorFileRecord.source_id == int(source_id),
                MonitorFileRecord.status == "applied",
            )
        ).all()
    except Exception as exc:
        logger.debug("has_applied_episode_conflict query skipped: %s", exc)
        return False
    cur_f = str(current_fid or "").strip()
    want_tid = str(tmdb_id).strip() if tmdb_id not in (None, "") else ""
    for fid_val, id_json in rows:
        if cur_f and str(fid_val or "").strip() == cur_f:
            continue
        if not id_json:
            continue
        try:
            obj = json.loads(id_json)
        except (TypeError, ValueError) as exc:
            logger.debug("identify_enhancements skip malformed identified_json: %s", exc)
            continue
        if not isinstance(obj, dict):
            continue
        if want_tid:
            row_tid = str(obj.get("tmdb_id") or "").strip()
            if row_tid and row_tid != want_tid:
                continue
        try:
            rs = int(obj.get("season") or 0)
            re_ep = int(obj.get("episode") or 0)
        except (TypeError, ValueError) as exc:
            logger.debug("identify_enhancements skip invalid season/episode: %s", exc)
            continue
        if rs == int(season) and re_ep == int(episode):
            return True
    return False


def compute_dedupe_variant_key(item: Any) -> tuple[str, str, str]:
    """返回 `(edition.lower(), part.lower(), content_variant.lower())`，防不同剪辑版或 CD1/CD2 互相洗删。"""
    edition = ""
    part = ""
    variant = ""
    raw_json = getattr(item, "identified_json", None)
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            obj = json.loads(raw_json)
            if isinstance(obj, dict):
                edition = str(obj.get("edition") or obj.get("edit_version") or "").strip()
                part = str(obj.get("part") or "").strip()
                variant = str(obj.get("content_variant") or obj.get("version_tag") or "").strip()
        except (TypeError, ValueError) as exc:
            logger.debug("compute_dedupe_variant_key skip malformed identified_json: %s", exc)
    origin_name = str(getattr(item, "origin_name", "") or "").strip()
    if origin_name and not (edition and part):
        ir = parse_media_path(origin_name, treat_as_path=False)
        edition = edition or ir.edition or ir.edit_version
        part = part or ir.part
        variant = variant or ir.content_variant
    return (edition.lower(), part.lower(), variant.lower())


__all__ = [
    "LOW_TMDB_SCORE_AI_THRESHOLD",
    "compute_dedupe_variant_key",
    "has_applied_episode_conflict",
    "run_ai_stage_with_copy_guard",
    "should_trigger_ai_fallback",
]
