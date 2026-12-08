from __future__ import annotations

import logging
import os
import posixpath
import re
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.schemas.task import DramaUpdateProgressOut
from app.services import library_episode_dedup

logger = logging.getLogger(__name__)


_SH_TZ = ZoneInfo("Asia/Shanghai")


def _parse_air_date(value: Any) -> date | None:
    try:
        s = str(value or "").strip()
        if not s:
            return None
        return date.fromisoformat(s)
    except Exception as _exc:
        logger.debug("handled exception at services/drama_update_progress.py:31: %s", _exc)
        return None


def resolve_tmdb_latest_aired_episode(details: dict[str, Any] | None) -> tuple[int | None, int | None, str | None]:
    if not isinstance(details, dict):
        return None, None, "TMDB 缓存缺失"

    next_ep = details.get("next_episode_to_air") if isinstance(details.get("next_episode_to_air"), dict) else None
    last_ep = details.get("last_episode_to_air") if isinstance(details.get("last_episode_to_air"), dict) else None

    picked = None
    if isinstance(next_ep, dict):
        ad = _parse_air_date(next_ep.get("air_date"))
        if ad is not None and ad <= datetime.now().date():
            picked = next_ep
    if picked is None:
        picked = last_ep if isinstance(last_ep, dict) else None
    if not isinstance(picked, dict):
        return None, None, "TMDB 缓存缺少 last/next episode"

    try:
        season = int(picked.get("season_number") or 0)
        episode = int(picked.get("episode_number") or 0)
    except Exception:
        return None, None, "TMDB last/next episode 数据异常"
    if season <= 0 or episode <= 0:
        return None, None, "TMDB last/next episode 数据缺失"
    return season, episode, None


def resolve_saved_latest_episode_from_snapshot(
    *,
    snapshot: TaskSavepathSnapshot,
    tmdb_season: int,
) -> tuple[int | None, int | None, str | None]:
    try:
        saved_season = int(getattr(snapshot, "saved_latest_season", None) or 0)
    except Exception:
        saved_season = 0
    try:
        saved_episode = int(getattr(snapshot, "saved_latest_episode", None) or 0)
    except Exception:
        saved_episode = 0

    if saved_season <= 0 or saved_episode <= 0:
        return None, None, "快照未记录已存最新集数"
    if int(saved_season) != int(tmdb_season):
        return None, None, "当前季无匹配文件"
    return int(saved_season), int(saved_episode), None


def build_drama_update_progress(
    *,
    tmdb_details: dict[str, Any] | None,
    snapshot: TaskSavepathSnapshot | None,
) -> DramaUpdateProgressOut:
    tmdb_season, tmdb_episode, tmdb_reason = resolve_tmdb_latest_aired_episode(tmdb_details)
    if tmdb_season is None or tmdb_episode is None:
        return DramaUpdateProgressOut(
            available=False,
            tmdb_season=tmdb_season,
            tmdb_episode=tmdb_episode,
            snapshot_captured_at=snapshot.captured_at if snapshot is not None else None,
            reason=tmdb_reason or "TMDB 解析失败",
        )

    if snapshot is None:
        return DramaUpdateProgressOut(available=False, tmdb_season=tmdb_season, tmdb_episode=tmdb_episode, reason="无快照")

    saved_season, saved_episode, saved_reason = resolve_saved_latest_episode_from_snapshot(
        snapshot=snapshot,
        tmdb_season=int(tmdb_season),
    )

    if saved_season is None or saved_episode is None:
        return DramaUpdateProgressOut(
            available=False,
            tmdb_season=tmdb_season,
            tmdb_episode=tmdb_episode,
            saved_season=saved_season,
            saved_episode=saved_episode,
            snapshot_captured_at=snapshot.captured_at,
            reason=saved_reason or "快照解析失败",
        )

    behind = max(0, int(tmdb_episode) - int(saved_episode))
    is_latest = behind == 0
    return DramaUpdateProgressOut(
        available=True,
        tmdb_season=tmdb_season,
        tmdb_episode=tmdb_episode,
        saved_season=saved_season,
        saved_episode=saved_episode,
        behind_episodes=behind,
        is_latest=is_latest,
        snapshot_captured_at=snapshot.captured_at,
        reason=saved_reason,
    )


_GENERIC_SAVE_DIR_TOKENS = {"转存目录", "媒体库", "待整理", "电视剧", "电影", "综艺", "动漫", "未分类", "media", "video", "downloads"}


def load_library_video_cache_rows(db: Session) -> tuple[list[tuple[int, str, str]], dict[str, int]]:
    """一次性批量加载 lsdir 视频缓存与账号名映射，供追剧进度汇总复用（避免 N+1 查询）。"""
    acc_id_by_name: dict[str, int] = {}
    for aid, name in db.execute(select(DriveAccount.id, DriveAccount.name)).all():
        if name:
            acc_id_by_name[str(name).strip()] = int(aid)
    rows = db.execute(
        select(
            DriveAccountLsdirCache.account_id,
            DriveAccountLsdirCache.full_path,
            DriveAccountLsdirCache.name,
        ).where(DriveAccountLsdirCache.is_dir.is_(False))
    ).all()
    video_rows: list[tuple[int, str, str]] = []
    for aid, fp, fn in rows:
        full_p = str(fp or "")
        fname = str(fn or posixpath.basename(full_p))
        ext = os.path.splitext(fname)[1].lower()
        if ext in library_episode_dedup._VIDEO_EXTS:
            video_rows.append((int(aid), full_p, fname))
    return video_rows, acc_id_by_name


def _escape_like_pattern(raw: str) -> str:
    return str(raw or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _extract_task_sql_search_anchors(
    task: Any,
    tmdb_payload: dict[str, Any] | None,
) -> tuple[str | None, list[str], bool]:
    """从追剧任务提取可下推 SQL LIKE 的安全前缀与已转义 LIKE 模式（严格覆盖 `_norm_title` 匹配集合）。

    返回 `(savepath, like_patterns, unfilterable)`：
    - 常规词（去标点后含长度 >=2 的连续段）：取最长连续段构造 `%escaped%`；
    - 标点分隔单字片名（如 `9-1-1` / `S.H.I.E.L.D.`，`_norm_title` 长度 2..12）：构造字符保序子序列模式 `%9%1%1%`，
      确保无论库内是 `9-1-1`、`9.1.1` 还是 `911` 均 100% 命中且零全表扫；
    - 极端超长单字缩写（`_norm_title` 长度 >12 且无 >=2 连续段）：返回 `unfilterable=True` 安全回退全量加载。
    """
    savepath = str(getattr(task, "savepath", "") or "").strip().replace("\\", "/").rstrip("/")
    eff_savepath = savepath if (savepath and savepath != "/") else None

    raw_candidates: list[str] = [str(getattr(task, "taskname", "") or "")]
    if isinstance(tmdb_payload, dict):
        for k in ("name", "original_name", "title", "original_title"):
            v = tmdb_payload.get(k)
            if isinstance(v, str) and v.strip():
                raw_candidates.append(v.strip())
    if eff_savepath:
        base_seg = posixpath.basename(eff_savepath)
        if base_seg and base_seg.lower() not in _GENERIC_SAVE_DIR_TOKENS:
            raw_candidates.append(base_seg)

    like_patterns: list[str] = []
    seen: set[str] = set()
    unfilterable = False
    for cand in raw_candidates:
        cleaned = re.sub(r"[（(]\s*(?:19|20)\d{2}\s*[）)]", " ", str(cand or "").strip())
        cleaned = re.sub(r"[（(][^）)]{0,24}[）)]", " ", cleaned)
        parts = [p.strip().lower() for p in re.split(r"[\s._\-·:：,，!！?？/\\]+", cleaned) if len(p.strip()) >= 2]
        if parts:
            # 选最长连续片段作为 SQL 预筛锚点：若整串规范名命中路径，其最长连续子词必然出现在路径中
            anchor = max(parts, key=len)
            pat = f"%{_escape_like_pattern(anchor)}%"
            if pat not in seen:
                seen.add(pat)
                like_patterns.append(pat)
            continue

        # 标点分隔单字片名（如 9-1-1 / S.H.I.E.L.D.）：若 _norm_title 长度 >=2，用转义子序列 LIKE 保底覆盖全部变体
        norm_cand = library_episode_dedup._norm_title(cand)
        if len(norm_cand) < 2:
            continue
        if len(norm_cand) <= 12:
            subseq_pat = "%" + "%".join(_escape_like_pattern(ch) for ch in norm_cand) + "%"
            if subseq_pat not in seen:
                seen.add(subseq_pat)
                like_patterns.append(subseq_pat)
        else:
            unfilterable = True
    return eff_savepath, like_patterns, unfilterable


def load_library_video_cache_rows_for_tasks(
    db: Session,
    tasks: list[Any],
    tmdb_payload_map: dict[Any, Any] | None = None,
) -> tuple[list[tuple[int, str, str]], dict[str, int]]:
    """按追剧任务的 savepath 前缀与作品锚点下推 SQL 过滤加载 lsdir 视频缓存，避免每次打开 /tasks 全表扫数十万行。"""
    if not tasks:
        return [], {}

    from sqlalchemy import func, or_

    acc_id_by_name: dict[str, int] = {}
    for aid, name in db.execute(select(DriveAccount.id, DriveAccount.name)).all():
        if name:
            acc_id_by_name[str(name).strip()] = int(aid)

    savepaths: set[str] = set()
    like_patterns: set[str] = set()
    has_unfilterable_task = False
    for it in tasks:
        mt = str(getattr(it, "tmdb_media_type", "") or "").strip().lower()
        tid = getattr(it, "tmdb_id", None)
        tmdb_payload = None
        if isinstance(tmdb_payload_map, dict) and tid is not None:
            tmdb_payload = tmdb_payload_map.get((mt or "tv", int(tid))) or tmdb_payload_map.get(("tv", int(tid)))
        sp, task_patterns, task_unfilterable = _extract_task_sql_search_anchors(
            it,
            tmdb_payload if isinstance(tmdb_payload, dict) else None,
        )
        if task_unfilterable or (not sp and not task_patterns):
            has_unfilterable_task = True
            break
        if sp:
            savepaths.add(sp)
        for pat in task_patterns:
            like_patterns.add(pat)

    if has_unfilterable_task:
        return load_library_video_cache_rows(db)

    predicates: list[Any] = []
    lower_fp = func.lower(DriveAccountLsdirCache.full_path)
    for sp in sorted(savepaths):
        sp_low = sp.lower()
        esc_sp = _escape_like_pattern(sp_low)
        predicates.append(lower_fp == sp_low)
        predicates.append(lower_fp.like(f"{esc_sp}/%", escape="\\"))
    for pat in sorted(like_patterns):
        predicates.append(lower_fp.like(pat, escape="\\"))

    if not predicates:
        return [], acc_id_by_name

    # 分批执行 OR 谓词（每批 40 条），兼容 SQLite/MySQL 表达式树深度上限并去重
    video_rows: list[tuple[int, str, str]] = []
    seen_ids: set[int] = set()
    chunk_size = 40
    for idx in range(0, len(predicates), chunk_size):
        chunk = predicates[idx : idx + chunk_size]
        rows = db.execute(
            select(
                DriveAccountLsdirCache.id,
                DriveAccountLsdirCache.account_id,
                DriveAccountLsdirCache.full_path,
                DriveAccountLsdirCache.name,
            ).where(
                DriveAccountLsdirCache.is_dir.is_(False),
                or_(*chunk),
            )
        ).all()
        for row_id, aid, fp, fn in rows:
            rid = int(row_id)
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
            full_p = str(fp or "")
            fname = str(fn or posixpath.basename(full_p))
            ext = os.path.splitext(fname)[1].lower()
            if ext in library_episode_dedup._VIDEO_EXTS:
                video_rows.append((int(aid), full_p, fname))
    return video_rows, acc_id_by_name


def compute_task_library_progress(
    *,
    task: Any,
    tmdb_payload: dict[str, Any] | None,
    extra: dict[str, Any] | None,
    video_rows: list[tuple[int, str, str]],
    acc_id_by_name: dict[str, int],
    norm_fp_cache: dict[str, str] | None = None,
) -> dict[str, Any]:
    """F-045: 从真实媒体库缓存计算任务的已入库集数、集号清单、版本计数、总集数来源与缺集明细。"""
    ext_cfg = extra if isinstance(extra, dict) else {}
    raw_mt = str(getattr(task, "tmdb_media_type", "") or ext_cfg.get("media_type") or "").strip().lower()
    if not raw_mt and isinstance(tmdb_payload, dict):
        if tmdb_payload.get("number_of_episodes") is not None or tmdb_payload.get("seasons") is not None:
            raw_mt = "tv"
        elif tmdb_payload.get("title") and not tmdb_payload.get("name"):
            raw_mt = "movie"
    is_series = raw_mt != "movie"

    # 构造该任务对应的作品匹配词
    work_tokens: list[str] = []
    candidates: list[str] = [str(getattr(task, "taskname", "") or "")]
    if isinstance(tmdb_payload, dict):
        for k in ("name", "original_name", "title", "original_title"):
            v = tmdb_payload.get(k)
            if isinstance(v, str) and v.strip():
                candidates.append(v.strip())
    savepath = str(getattr(task, "savepath", "") or "").strip().replace("\\", "/").rstrip("/")
    if savepath:
        base_seg = posixpath.basename(savepath)
        if base_seg and base_seg.lower() not in _GENERIC_SAVE_DIR_TOKENS:
            candidates.append(base_seg)
    for raw_name in candidates:
        tok = library_episode_dedup._norm_title(raw_name)
        if tok and len(tok) >= 2 and tok not in work_tokens:
            work_tokens.append(tok)

    # 账号过滤：若任务绑定了有效账号，优先在该账号的缓存中匹配，匹配不到再回退全部账号
    bound_acc_name = str(getattr(task, "account_name", "") or "").strip()
    bound_acc_id = acc_id_by_name.get(bound_acc_name) if bound_acc_name else None

    def _match_rows(target_acc_id: int | None) -> list[tuple[str, str]]:
        matched: list[tuple[str, str]] = []
        valid_tokens = [tok for tok in work_tokens if len(tok) >= 2]
        for aid, fp, fn in video_rows:
            if target_acc_id is not None and aid != target_acc_id:
                continue
            by_savepath = bool(savepath and savepath != "/" and (fp == savepath or fp.startswith(f"{savepath}/")))
            if by_savepath:
                matched.append((fp, fn))
                continue
            if not valid_tokens:
                continue
            if norm_fp_cache is not None:
                norm_p = norm_fp_cache.get(fp)
                if norm_p is None:
                    norm_p = library_episode_dedup._norm_title(fp)
                    norm_fp_cache[fp] = norm_p
            else:
                norm_p = library_episode_dedup._norm_title(fp)
            if norm_p and any(tok in norm_p for tok in valid_tokens):
                matched.append((fp, fn))
        return matched

    matched_files = _match_rows(bound_acc_id)
    if not matched_files and bound_acc_id is not None:
        matched_files = _match_rows(None)

    # 电影任务单独口径：不显示剧集百分比
    if not is_series:
        saved_movies = len(matched_files)
        return {
            "is_series": False,
            "media_type": "movie",
            "saved_episodes": saved_movies,
            "saved_files_count": saved_movies,
            "saved_episode_numbers": [],
            "missing_episodes": [],
            "variant_counts": {},
            "total_episodes": 0,
            "total_source": "movie",
            "progress_percent": None,
        }

    # 剧集 / 综艺：用 extract_episode_signature 精确统计正片集号与各版本计数
    main_eps: set[int] = set()
    all_eps: set[int] = set()
    variant_keys: dict[str, set[tuple[Any, ...]]] = {}

    for fp, fn in matched_files:
        sig = library_episode_dedup.extract_episode_signature(fn)
        ep = sig.get("episode")
        sn = int(sig.get("season") or 1)
        period = sig.get("period")
        ver = str(sig.get("version") or "").strip()

        if ep is not None and int(ep) > 0:
            ep_int = int(ep)
            all_eps.add(ep_int)
            if not ver:
                main_eps.add(ep_int)

        if ver:
            vset = variant_keys.setdefault(ver, set())
            if ep is not None and int(ep) > 0:
                vset.add(("se", sn, int(ep)))
            elif period:
                vset.add(("period", str(period)))
            else:
                vset.add(("file", fp))

    # 正片集号优先；若所有文件都带版本标签则回退全部集号
    effective_eps = sorted(main_eps if main_eps else all_eps)
    saved_eps_count = len(effective_eps)
    variant_counts = {k: len(v) for k, v in sorted(variant_keys.items())}

    # 总集数：TMDB 权威 number_of_episodes 优先
    total_eps = 0
    total_source = "unknown"
    if isinstance(tmdb_payload, dict) and int(tmdb_payload.get("number_of_episodes") or 0) > 0:
        total_eps = int(tmdb_payload.get("number_of_episodes") or 0)
        total_source = "tmdb"
    elif isinstance(ext_cfg.get("total_episodes"), (int, float)) and int(ext_cfg["total_episodes"]) > 0:
        total_eps = int(ext_cfg["total_episodes"])
        total_source = "extra"

    # 缺集明细：[1..max(saved ∪ aired)] - saved_episode_numbers（上限 200）
    aired_ep = 0
    if isinstance(tmdb_payload, dict):
        _sn, t_ep, _err = resolve_tmdb_latest_aired_episode(tmdb_payload)
        if t_ep is not None and int(t_ep) > 0:
            aired_ep = int(t_ep)
    saved_max = effective_eps[-1] if effective_eps else 0
    upper = max(saved_max, aired_ep)
    saved_set = set(effective_eps)
    missing_episodes = [n for n in range(1, min(upper, 2000) + 1) if n not in saved_set][:200] if upper > 0 else []

    progress_percent = min(100, int(round((saved_eps_count / total_eps) * 100))) if total_eps > 0 else None

    return {
        "is_series": True,
        "media_type": "tv",
        "saved_episodes": saved_eps_count,
        "saved_files_count": len(matched_files),
        "saved_episode_numbers": effective_eps,
        "missing_episodes": missing_episodes,
        "variant_counts": variant_counts,
        "total_episodes": total_eps,
        "total_source": total_source,
        "progress_percent": progress_percent,
    }


def apply_library_fallback(
    progress: DramaUpdateProgressOut,
    *,
    library_episode_numbers: list[int] | None,
) -> DramaUpdateProgressOut:
    """快照（转存目录）没有集数时，用媒体库缓存的已入库集号补齐进度。

    场景：追剧任务整理完成后转存目录被清空/删除，`task_savepath_snapshots` 抓不到文件，
    卡片就会显示「未知」。此时用库内缓存的最新集号兜底，reason 说明来源。
    """
    if progress.available:
        return progress
    eps = [int(n) for n in (library_episode_numbers or []) if int(n or 0) > 0]
    if not eps or progress.tmdb_episode is None:
        return progress
    # 综艺「每文件一集」下库内集号会多于 TMDB 已播期数，按已播期数封顶避免显示「已存 E36 / 最新 E12」
    latest_saved = min(max(eps), int(progress.tmdb_episode))
    behind = max(0, int(progress.tmdb_episode) - latest_saved)
    return DramaUpdateProgressOut(
        available=True,
        tmdb_season=progress.tmdb_season,
        tmdb_episode=progress.tmdb_episode,
        saved_season=progress.tmdb_season,
        saved_episode=latest_saved,
        behind_episodes=behind,
        is_latest=behind == 0,
        snapshot_captured_at=progress.snapshot_captured_at,
        reason="已存集数取自媒体库缓存（转存目录快照为空）",
    )


def _parse_task_extra_dict(task: Any) -> dict[str, Any]:
    import json

    raw = getattr(task, "extra_json", None)
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except Exception as exc:
        logger.debug("parse task.extra_json failed: %s", exc)
        return {}


def is_auto_delete_on_complete_enabled(task: Any) -> bool:
    """检查追剧任务是否开启「订阅完成后自动删除追剧任务」开关。"""
    if str(getattr(task, "task_type", "") or "").strip().lower() != "drama":
        return False
    extra = _parse_task_extra_dict(task)
    return bool(extra.get("auto_delete_on_complete"))


def evaluate_drama_task_completed(
    db: Session,
    task: Any,
    *,
    execution: Any = None,
) -> tuple[bool, str]:
    """严格判定追剧任务是否已达到「订阅完成」状态，宁保守不误删连载中或未集齐的任务。

    判定口径：
    1. 若传入 execution，状态必须为 `success`（failed / partial / skipped 一律不删）；
    2. 电影任务（tmdb_media_type == "movie"）：本次已转存新文件，或媒体库/历史记录中已有已转存文件；
    3. 剧集任务：
       - 关联 TMDB 时：必须 TMDB 状态为 `Ended`/`Canceled`（或 extra.ended=True）**且**已追至最新集
         （`progress.available and progress.is_latest`，或 `total_episodes > 0` 且 `saved_episodes >= total_episodes` 且无缺集）；
       - 未关联 TMDB 但显式设了 `extra.total_episodes > 0` 时：已入库集数 `>= total_episodes` 且无缺集。
    """
    import json

    if str(getattr(task, "task_type", "") or "").strip().lower() != "drama":
        return False, "非追剧任务"

    if execution is not None:
        exec_status = str(getattr(execution, "status", "") or "").strip().lower()
        if exec_status != "success":
            return False, f"执行状态为 {exec_status or 'unknown'}，不触发自动删除"

    extra = _parse_task_extra_dict(task)
    media_type = str(getattr(task, "tmdb_media_type", "") or extra.get("media_type") or "").strip().lower()
    tmdb_id = int(getattr(task, "tmdb_id", 0) or 0)
    task_uid = str(getattr(task, "task_uid", "") or "").strip()

    # 读取转存目录快照（如有）
    snapshot = None
    if task_uid:
        snapshot = (
            db.execute(
                select(TaskSavepathSnapshot)
                .where(TaskSavepathSnapshot.task_uid == task_uid)
                .order_by(TaskSavepathSnapshot.captured_at.desc(), TaskSavepathSnapshot.id.desc())
            )
            .scalars()
            .first()
        )

    # 读取 TMDB 缓存详情（如有）
    tmdb_detail: dict[str, Any] | None = None
    if tmdb_id > 0 and media_type in {"tv", "movie"}:
        try:
            from app.services.tmdb_cache import get_tmdb_detail_cached

            _cfg, detail_obj, _uw, _ew, _row = get_tmdb_detail_cached(db, media_type=media_type, tmdb_id=tmdb_id)
            if isinstance(detail_obj, dict):
                tmdb_detail = detail_obj
        except Exception as tmdb_exc:
            logger.debug("evaluate_drama_task_completed load tmdb detail failed: %s", tmdb_exc)

    video_rows, acc_id_by_name = load_library_video_cache_rows(db)
    lib_prog = compute_task_library_progress(
        task=task,
        tmdb_payload=tmdb_detail,
        extra=extra,
        video_rows=video_rows,
        acc_id_by_name=acc_id_by_name,
    )

    # 电影任务：成功执行且已实际转存到文件即视为订阅完成
    if media_type == "movie" or not lib_prog.get("is_series", True):
        has_new = bool(getattr(execution, "_has_new_files", False)) if execution is not None else False
        saved_movies = int(lib_prog.get("saved_files_count") or 0)
        hist_count = 0
        raw_hist = getattr(task, "transferred_history_json", None)
        if raw_hist:
            try:
                h_obj = json.loads(str(raw_hist))
                if isinstance(h_obj, (list, dict)):
                    hist_count = len(h_obj)
            except Exception as h_exc:
                logger.debug("parse transferred_history_json failed: %s", h_exc)
        if has_new or saved_movies >= 1 or hist_count >= 1:
            return True, "电影已完成转存"
        return False, "电影尚未检测到已转存文件"

    # 剧集 / 综艺任务
    tmdb_status = str((tmdb_detail or {}).get("status") or "").strip().lower()
    is_ended = (tmdb_status in {"ended", "canceled"}) or bool(extra.get("ended"))
    saved_ep_nums = [int(n) for n in (lib_prog.get("saved_episode_numbers") or []) if int(n or 0) > 0]
    total_eps = int(lib_prog.get("total_episodes") or 0)
    saved_eps = int(lib_prog.get("saved_episodes") or 0)
    missing_eps = list(lib_prog.get("missing_episodes") or [])

    if tmdb_id > 0:
        if not is_ended:
            return False, f"TMDB 剧集尚未完结（status={tmdb_status or 'unknown'}）"
        progress = build_drama_update_progress(tmdb_details=tmdb_detail, snapshot=snapshot)
        if not progress.available and saved_ep_nums:
            progress = apply_library_fallback(progress, library_episode_numbers=saved_ep_nums)
        if progress.available and progress.is_latest is True:
            sn = int(progress.saved_season or 1)
            ep = int(progress.saved_episode or 0)
            return True, f"剧集已完结且已追至最新 S{sn:02d}E{ep:02d}"
        if total_eps > 0 and saved_eps >= total_eps and not missing_eps:
            return True, f"剧集已完结且已集齐全部 {saved_eps}/{total_eps} 集"
        return False, f"剧集虽已完结但尚未集齐全部集数（{progress.reason or f'已存 {saved_eps}/{total_eps}'}）"

    # 未关联 TMDB 时：仅在用户显式设置了总集数且已全部集齐时才允许自动删除
    if total_eps > 0 and saved_eps >= total_eps and not missing_eps:
        return True, f"已集齐设定的全部 {saved_eps}/{total_eps} 集"
    return False, "未关联 TMDB 且未达设定总集数，暂不自动删除"


def maybe_auto_delete_completed_drama_task(
    db: Session,
    task_id: int,
    *,
    execution: Any = None,
    trigger: str = "task_run",
) -> tuple[bool, str]:
    """若追剧任务开启了「订阅完成后自动删除」且已满足完结+集齐条件，则写操作日志并安全删除任务本身（不删网盘文件/STRM）。"""
    from app.models.task import Task
    from app.services import operation_logs
    from app.services.tasks import delete_task

    task = db.get(Task, int(task_id))
    if task is None:
        return False, "任务不存在"
    if not is_auto_delete_on_complete_enabled(task):
        return False, ""

    completed, reason = evaluate_drama_task_completed(db, task, execution=execution)
    if not completed:
        logger.debug("追剧任务暂不自动删除 task_id=%s reason=%s", task_id, reason)
        return False, reason

    task_name = str(getattr(task, "taskname", "") or f"task#{task_id}")
    task_uid = str(getattr(task, "task_uid", "") or "")
    savepath = str(getattr(task, "savepath", "") or "")
    tmdb_id = getattr(task, "tmdb_id", None)

    summary = f"追剧任务「{task_name}」订阅已完成（{reason}），已按开关自动删除（保留网盘文件与 STRM）"
    operation_logs.write_operation_log(
        db,
        module="drama",
        action="auto_delete_completed",
        status="success",
        trigger=trigger,
        target_type="task",
        target_id=str(task_id),
        target_name=task_name,
        summary=summary,
        detail={
            "task_id": int(task_id),
            "task_uid": task_uid,
            "savepath": savepath,
            "tmdb_id": tmdb_id,
            "reason": reason,
        },
        entries=[("INFO", "auto_delete", summary)],
    )
    delete_task(db, int(task_id))
    try:
        from app.services.notifications.sender import send_runtime_async

        send_runtime_async(
            f"✅ {task_name} 已完结",
            f"追剧任务《{task_name}》已完结并集齐（{reason}），已自动清理任务（保留网盘文件与 STRM）。",
            event_key="sub_completed",
            ctx={
                "task_name": task_name,
                "title_year": task_name,
                "reason": reason,
                "save_path": savepath,
            },
            bind=db.get_bind(),
            job_name=f"完结通知:{task_name[:24]}",
        )
    except Exception as notify_exc:
        logger.debug("追剧完结通知跳过 task_id=%s err=%s", task_id, notify_exc)
    logger.info("已自动删除订阅完成的追剧任务 task_id=%s name=%s reason=%s", task_id, task_name, reason)
    return True, reason
