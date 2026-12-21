"""v2.58.2: STRM 刮削 AI 兜底两步预览→同意补全与统一识别来源标记工具。

设计要点：
1. 预览阶段绝不修改任何 `StrmScrapeItem` 业务行或本地 `.nfo` 文件（仅允许 TMDB/识别缓存层通过独立短会话写入可丢弃缓存）；
   LLM 外部 HTTP 请求阶段零 DB 连接持有，并受全局并发信号量限流保护（严守 AGENTS.md 长 I/O 零 get_db 红线）；
2. 按作品目录聚合（同剧 50 集仅调 1 次 AI），默认仅处理未锁定的「存疑 / 失败」作品（即使显式传 `item_ids` 也强制跳过 `locked=True` 与隐藏/备份目录），单次上限 20 部防烧 Token；
3. 用户肉眼确认后经 `apply_ai_fallback_approvals` 仅回填明确勾选同意且未锁定的可见作品条目并排队落盘 NFO，
   同时把 `identify_source`（`ai_hit` / `ai_miss` / `tmdb` / `rule` / `manual`）写入既有 `metadata_json`，零数据库迁移。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
import threading
import time
from typing import Any, Callable, Sequence

from sqlalchemy import false as sa_false, func, or_, select
from sqlalchemy.orm import Session

from app.core.net_safety import mask_secrets
from app.core.path_utils import escape_like as _escape_like
from app.models.strm_scrape import StrmScrapeItem
from app.schemas.strm_scrape import VALID_IDENTIFY_SOURCES, extract_identify_source
from app.services.monitor_organize import ai_provider, identify
from app.services.monitor_organize.identify_words import apply_global_identify_words, get_global_identify_words
from app.services.strm_scrape.batch_engine import ScrapeItemSnap, group_scrape_items_by_work
from app.services.tmdb_cache import classify_tmdb_detail_result, get_tmdb_detail_cached

logger = logging.getLogger(__name__)

# 全局并发限流：同时最多允许 2 个 /ai-preview 请求在途，防高并发打爆 DB/LLM
_AI_PREVIEW_MAX_CONCURRENT = 2
_AI_PREVIEW_SEM = threading.BoundedSemaphore(_AI_PREVIEW_MAX_CONCURRENT)


def _clean_positive_int_ids(raw_ids: Sequence[Any] | None, *, limit: int = 2000) -> list[int]:
    """提取合法正整数 ID 列表（严格排除 bool，去重排序并设上限）。"""
    out: set[int] = set()
    for x in raw_ids or ():
        if isinstance(x, bool) or not isinstance(x, int):
            continue
        if x > 0:
            out.add(int(x))
    return sorted(out)[:limit]


def _apply_visible_item_filter(stmt: Any) -> Any:
    """排除隐藏目录（.开头）与 `_artifacts-backup` 备份目录，防止越界预览或覆写。"""
    return stmt.where(
        ~StrmScrapeItem.dir_rel.like(".%", escape="\\"),
        ~StrmScrapeItem.dir_rel.like("\\_artifacts-backup%", escape="\\"),
        ~StrmScrapeItem.dir_rel.like("%/.%", escape="\\"),
        ~StrmScrapeItem.dir_rel.like("%/\\_artifacts-backup%", escape="\\"),
    )


def merge_metadata_identify_source(
    metadata_json: str | None,
    source: str,
    *,
    ai_note: str | None = None,
    preserve_sticky: bool = False,
) -> str:
    """在保留原有 overview/vote_average/genres 的前提下写入或保留 identify_source。"""
    data: dict[str, Any] = {}
    if metadata_json:
        try:
            parsed = json.loads(metadata_json)
            if isinstance(parsed, dict):
                data = parsed
        except (TypeError, ValueError) as exc:
            logger.debug("merge strm_scrape metadata_json parse skipped: %s", exc)
    existing = str(data.get("identify_source") or "").strip().lower()
    if preserve_sticky and existing in ("ai_hit", "manual"):
        data["identify_source"] = existing
    elif source in VALID_IDENTIFY_SOURCES:
        data["identify_source"] = source
    if ai_note is not None:
        note_clean = str(ai_note).strip()[:240]
        if note_clean:
            data["ai_note"] = note_clean
    return json.dumps(data, ensure_ascii=False)


def _snapshot_for_preview(row: StrmScrapeItem) -> ScrapeItemSnap:
    return ScrapeItemSnap(
        id=int(row.id),
        rel_path=str(row.rel_path or ""),
        file_name=str(row.file_name or ""),
        dir_rel=str(row.dir_rel or ""),
        media_type=row.media_type,
        title=row.title,
        year=row.year,
        season=row.season,
        episode=row.episode,
        tmdb_id=int(row.tmdb_id) if row.tmdb_id is not None else None,
        poster_path=row.poster_path,
        status=str(row.status or "pending"),
        locked=bool(row.locked),
        has_nfo=bool(row.has_nfo),
        has_poster=bool(row.has_poster),
    )


def preview_ai_fallback(
    *,
    session_factory: Callable[[], Session] | None = None,
    item_ids: Sequence[int] | None = None,
    dir_prefix: str | None = None,
    statuses: Sequence[str] | None = None,
    q: str | None = None,
    only_missing_nfo: bool = False,
    max_works: int = 10,
) -> dict[str, Any]:
    """AI 兜底预览：按作品目录聚合，最多评测 `max_works` 部（1~20），不修改业务行或本地 NFO；LLM 阶段零 DB 连接。"""
    if session_factory is None:
        from app.db.session import SessionLocal

        session_factory = SessionLocal
    started_all = time.perf_counter()
    safe_max = max(1, min(20, int(max_works or 10)))

    if not _AI_PREVIEW_SEM.acquire(timeout=0.5):
        return {
            "ok": False,
            "ai_configured": True,
            "ai_model": "",
            "elapsed_ms": int((time.perf_counter() - started_all) * 1000),
            "total_works": 0,
            "total_items": 0,
            "matched_works": 0,
            "ai_hit_works": 0,
            "tmdb_hit_works": 0,
            "unmatched_works": 0,
            "truncated_works": 0,
            "skipped_locked": 0,
            "message": "已有多个 AI 兜底预览请求正在进行，请稍候片刻再试",
            "items": [],
        }

    try:
        return _run_preview_ai_fallback_inner(
            session_factory=session_factory,
            started_all=started_all,
            safe_max=safe_max,
            item_ids=item_ids,
            dir_prefix=dir_prefix,
            statuses=statuses,
            q=q,
            only_missing_nfo=only_missing_nfo,
        )
    finally:
        _AI_PREVIEW_SEM.release()


def _run_preview_ai_fallback_inner(
    *,
    session_factory: Callable[[], Session],
    started_all: float,
    safe_max: int,
    item_ids: Sequence[int] | None = None,
    dir_prefix: str | None = None,
    statuses: Sequence[str] | None = None,
    q: str | None = None,
    only_missing_nfo: bool = False,
) -> dict[str, Any]:
    # 短会话 #1：仅读取 AI 配置、识别词与候选条目快照后立即关闭连接
    skipped_locked = 0
    with session_factory() as db:
        ai_cfg = ai_provider.load_ai_config(db)
        ai_model = str(ai_cfg.model or "").strip()
        if not ai_cfg.available:
            return {
                "ok": True,
                "ai_configured": False,
                "ai_model": ai_model,
                "elapsed_ms": int((time.perf_counter() - started_all) * 1000),
                "total_works": 0,
                "total_items": 0,
                "matched_works": 0,
                "ai_hit_works": 0,
                "tmdb_hit_works": 0,
                "unmatched_works": 0,
                "truncated_works": 0,
                "skipped_locked": 0,
                "message": "尚未启用或配置 AI 兜底识别模型，请前往「系统设置 → TMDB、搜源与 AI」完成配置",
                "items": [],
            }

        global_words = get_global_identify_words(db)
        bind = db.get_bind()
        bind_url = str(getattr(bind, "url", "") or "").lower()
        is_sqlite_db = bind_url.startswith("sqlite")

        empty_explicit = False
        clean_ids: list[int] | None = None
        if item_ids is not None:
            clean_ids = _clean_positive_int_ids(item_ids, limit=2000)
            if not clean_ids:
                empty_explicit = True

        norm_statuses: list[str] = []
        if statuses is not None:
            norm_statuses = [
                str(s).strip().lower()
                for s in statuses
                if str(s).strip().lower() in ("pending", "scraped", "failed", "doubt")
            ]
            if not norm_statuses:
                empty_explicit = True
        elif clean_ids is None:
            # 未显式勾选条目也未指定状态时，默认仅对疑难条目（存疑 + 失败）做 AI 兜底预览
            norm_statuses = ["doubt", "failed"]

        rows: list[StrmScrapeItem] = []
        if not empty_explicit:
            base_stmt = _apply_visible_item_filter(select(StrmScrapeItem))
            if clean_ids is not None:
                base_stmt = base_stmt.where(StrmScrapeItem.id.in_(clean_ids))
                skipped_locked = int(
                    db.scalar(
                        _apply_visible_item_filter(
                            select(func.count(StrmScrapeItem.id)).where(
                                StrmScrapeItem.id.in_(clean_ids),
                                StrmScrapeItem.locked.is_(True),
                            )
                        )
                    )
                    or 0
                )
            # 无论是否显式传 item_ids，均默认严格过滤 locked=False，避免把已锁定作品放入默认同意列表
            stmt = base_stmt.where(StrmScrapeItem.locked.is_(False))
            if norm_statuses:
                stmt = stmt.where(StrmScrapeItem.status.in_(norm_statuses))
            if dir_prefix and dir_prefix.strip():
                pref = dir_prefix.strip().strip("/")
                esc = _escape_like(pref)
                stmt = stmt.where(
                    or_(StrmScrapeItem.dir_rel == pref, StrmScrapeItem.dir_rel.like(f"{esc}/%", escape="\\"))
                )
            if only_missing_nfo:
                stmt = stmt.where(StrmScrapeItem.has_nfo.is_(False))
            if q and str(q).strip():
                like = f"%{_escape_like(str(q).strip())}%"
                stmt = stmt.where(
                    or_(
                        StrmScrapeItem.title.ilike(like, escape="\\"),
                        StrmScrapeItem.file_name.ilike(like, escape="\\"),
                        StrmScrapeItem.rel_path.ilike(like, escape="\\"),
                    )
                )
            # 最多取 2000 条再按作品聚合，避免极端大库拉爆内存
            rows = list(db.scalars(stmt.order_by(StrmScrapeItem.dir_rel.asc(), StrmScrapeItem.id.asc()).limit(2000)).all())

        errors_by_id = {int(r.id): str(r.error or "") for r in rows}
        snaps = [_snapshot_for_preview(r) for r in rows]

    if not snaps:
        empty_msg = (
            f"所选条目均已锁定（跳过 {skipped_locked} 条），如需 AI 兜底请先解锁"
            if skipped_locked > 0
            else "当前筛选下没有可进行 AI 兜底预览的条目"
        )
        return {
            "ok": True,
            "ai_configured": True,
            "ai_model": ai_model,
            "elapsed_ms": int((time.perf_counter() - started_all) * 1000),
            "total_works": 0,
            "total_items": 0,
            "matched_works": 0,
            "ai_hit_works": 0,
            "tmdb_hit_works": 0,
            "unmatched_works": 0,
            "truncated_works": 0,
            "skipped_locked": skipped_locked,
            "message": empty_msg,
            "items": [],
        }

    all_groups = group_scrape_items_by_work(snaps)
    truncated_works = max(0, len(all_groups) - safe_max)
    target_groups = all_groups[:safe_max]

    def _eval_one_group(idx: int, grp: Any) -> tuple[int, dict[str, Any]]:
        t0 = time.perf_counter()
        rep = grp.items[0]
        hint_mt = rep.media_type if rep.media_type in ("movie", "tv") else ("tv" if grp.kind == "tv" else "auto")
        work_title = identify.work_title_from_parent(rep.dir_rel)
        siblings = [it.file_name for it in grp.items[1:5]]

        verified = False
        ai_status = "ai_miss"
        media_type: str | None = None
        tmdb_id: int | None = None
        title: str | None = None
        year: int | None = None
        poster_path: str | None = None
        confidence = 0.0
        stage = "none"
        reason = ""

        try:
            # 阶段 1（短会话）：先跑规则阶 + TMDB 阶（不调 LLM），立即释放 DB 连接
            with session_factory() as rdb:
                res = identify.identify_file(
                    rdb,
                    file_name=rep.file_name,
                    parent_dir=rep.dir_rel,
                    directory_title=work_title,
                    media_type_hint=hint_mt,
                    use_tmdb=True,
                    ai_enabled=False,
                    global_words=global_words,
                    sibling_names=siblings,
                    local_nfo_dir="",
                )

            # 阶段 2（零 DB 连接）：仅在未通过 TMDB 阶时调用外部 LLM HTTP
            ai_attempted = False
            ai_res: dict[str, Any] | None = None
            homophone_hint = ""
            ai_candidates: list[dict[str, Any]] = []
            if not res.is_extra and (res.needs_confirm or res.stage != "tmdb"):
                ai_attempted = True
                eff_file_name = rep.file_name
                eff_parent_dir = rep.dir_rel
                if global_words:
                    words_out = apply_global_identify_words(
                        file_name=rep.file_name,
                        parent_dir=rep.dir_rel,
                        rules=global_words,
                    )
                    eff_file_name = words_out.file_name
                    eff_parent_dir = words_out.parent_dir
                homophone_hint, ai_parent, ai_candidates = identify.prepare_ai_stage_inputs(
                    res, parent_dir=eff_parent_dir
                )
                ai_res = ai_provider.identify_with_ai(
                    file_name=eff_file_name,
                    parent_dir=ai_parent,
                    candidates=ai_candidates,
                    config=ai_cfg,
                    sibling_names=siblings,
                )

            # 阶段 3（短会话）：拿 AI 候选经 TMDB 二次交叉核验并释放连接
            if ai_attempted:
                with session_factory() as vdb:
                    identify.apply_ai_result_with_tmdb(
                        vdb,
                        res,
                        ai_result=ai_res,
                        config=ai_cfg,
                        homophone_hint=homophone_hint,
                        input_candidates=ai_candidates,
                    )

            stage = str(res.stage or "none")
            confidence = round(float(res.confidence or 0.0), 3)
            reason = str(res.reason or "").strip()
            media_type = res.media_type if res.media_type in ("movie", "tv") else None
            title = str(res.title or "").strip() or None
            year = res.year
            cand_tid: int | None = None
            if res.tmdb_id:
                try:
                    parsed_tid = int(res.tmdb_id)
                    if parsed_tid > 0:
                        cand_tid = parsed_tid
                except (TypeError, ValueError) as exc:
                    logger.debug("ai_preview invalid tmdb_id=%r: %s", res.tmdb_id, exc)

            if cand_tid and media_type in ("movie", "tv"):
                with session_factory() as ddb:
                    configured, details, _uw, _ew, cache_row = get_tmdb_detail_cached(
                        ddb, media_type=media_type, tmdb_id=cand_tid  # type: ignore[arg-type]
                    )
                detail_status, detail_err, _detail_exc = classify_tmdb_detail_result(bool(configured), details, cache_row)
                if detail_status == "ok" and isinstance(details, dict):
                    verified = True
                    tmdb_id = cand_tid
                    det_title = str(details.get("title") or details.get("name") or "").strip()
                    if det_title:
                        title = det_title[:500]
                    dstr = str(details.get("release_date") or details.get("first_air_date") or "")
                    if len(dstr) >= 4 and dstr[:4].isdigit():
                        year = int(dstr[:4])
                    poster_path = str(details.get("poster_path") or "").strip() or None
                    ai_status = "ai_hit" if stage == "ai" else "tmdb_hit"
                elif detail_status in ("upstream_error", "busy"):
                    reason = "；".join(filter(None, (reason, f"候选 TMDB #{cand_tid} 详情校验暂不可用：{detail_err or '上游异常'}")))
                else:
                    reason = "；".join(filter(None, (reason, f"候选 TMDB #{cand_tid} 详情校验未通过")))
        except Exception as exc:
            safe_exc = mask_secrets(str(exc))
            logger.warning("strm_scrape ai_preview failed key=%s err=%s", grp.key, safe_exc)
            reason = f"预览识别异常：{safe_exc}"

        elapsed_item_ms = int((time.perf_counter() - t0) * 1000)
        return idx, {
            "work_key": grp.key,
            "sample_item_id": int(rep.id),
            "item_ids": [int(it.id) for it in grp.items],
            "item_count": len(grp.items),
            "rel_path": rep.rel_path,
            "dir_rel": grp.show_dir_rel or rep.dir_rel,
            "file_name": rep.file_name,
            "current_status": rep.status,
            "current_error": errors_by_id.get(int(rep.id), ""),
            "stage": stage,
            "ai_status": ai_status,
            "verified": verified,
            "media_type": media_type,
            "tmdb_id": tmdb_id,
            "title": title,
            "year": year,
            "poster_path": poster_path,
            "confidence": confidence,
            "reason": reason[:500],
            "elapsed_ms": elapsed_item_ms,
            "default_approved": bool(verified and tmdb_id and media_type in ("movie", "tv")),
        }

    results_by_idx: dict[int, dict[str, Any]] = {}
    # SQLite 单写者串行评测，避免多工作线程写 tmdb_search_cache 触发 database is locked / UNIQUE 冲突；MySQL 8.0 支持 3 并发
    workers = 1 if (is_sqlite_db or len(target_groups) <= 1) else min(3, len(target_groups))
    if workers <= 1:
        for i, g in enumerate(target_groups):
            idx_r, payload = _eval_one_group(i, g)
            results_by_idx[idx_r] = payload
    else:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="strm-ai-prev") as pool:
            futs = [pool.submit(_eval_one_group, i, g) for i, g in enumerate(target_groups)]
            for fut in as_completed(futs):
                idx_r, payload = fut.result()
                results_by_idx[idx_r] = payload

    ordered_items = [results_by_idx[i] for i in range(len(target_groups))]
    total_items = sum(int(x["item_count"]) for x in ordered_items)
    ai_hit_works = sum(1 for x in ordered_items if x["ai_status"] == "ai_hit")
    tmdb_hit_works = sum(1 for x in ordered_items if x["ai_status"] == "tmdb_hit")
    matched_works = ai_hit_works + tmdb_hit_works
    unmatched_works = len(ordered_items) - matched_works
    elapsed_ms = int((time.perf_counter() - started_all) * 1000)

    return {
        "ok": True,
        "ai_configured": True,
        "ai_model": ai_model,
        "elapsed_ms": elapsed_ms,
        "total_works": len(ordered_items),
        "total_items": total_items,
        "matched_works": matched_works,
        "ai_hit_works": ai_hit_works,
        "tmdb_hit_works": tmdb_hit_works,
        "unmatched_works": unmatched_works,
        "truncated_works": truncated_works,
        "skipped_locked": skipped_locked,
        "message": (
            f"预览完成：共 {len(ordered_items)} 部作品（{total_items} 条 STRM），"
            f"通过 TMDB 核验 {matched_works} 部（AI 救回 {ai_hit_works} / TMDB 命中 {tmdb_hit_works}），未命中 {unmatched_works} 部"
            + (f"（已跳过 {skipped_locked} 条已锁定条目）" if skipped_locked > 0 else "")
        ),
        "items": ordered_items,
    }


def apply_ai_fallback_approvals(
    db: Session,
    *,
    approvals: Sequence[dict[str, Any]],
    missed_item_ids: Sequence[int] | None = None,
    download_images: bool = True,
    download_episode_thumbs: bool = False,
    notify_emby: bool = True,
    concurrency: int = 3,
    tmdb_qps: float = 5.0,
    start_scrape: bool = True,
    before_commit: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """将用户在 AI 预览中勾选同意且未锁定的可见作品写回索引并排队补全 NFO 与海报（严禁覆盖或解锁 locked=True 条目）。"""
    from app.services.strm_scrape import scraper

    approved_all_ids: list[int] = []
    seen_approved_ids: set[int] = set()
    seen_locked_ids: set[int] = set()
    applied_works = 0
    applied_items = 0
    skipped_locked = 0

    for entry in approvals:
        raw_ids = entry.get("item_ids") or []
        valid_ids = [x for x in _clean_positive_int_ids(raw_ids, limit=2000) if x not in seen_approved_ids]
        if not valid_ids:
            continue
        mt = str(entry.get("media_type") or "").strip().lower()
        raw_tid = entry.get("tmdb_id")
        if isinstance(raw_tid, bool):
            continue
        try:
            tid = int(raw_tid or 0)
        except (TypeError, ValueError):
            tid = 0
        if mt not in ("movie", "tv") or tid <= 0:
            continue
        title = str(entry.get("title") or "").strip()[:500] or None
        year_raw = entry.get("year")
        year = (
            int(year_raw)
            if isinstance(year_raw, int) and not isinstance(year_raw, bool) and 1870 <= year_raw <= 2200
            else None
        )
        lock_flag = bool(entry.get("lock", True))
        src_raw = str(entry.get("source") or "ai_hit").strip().lower()
        eff_source = "ai_hit" if src_raw in ("ai", "ai_hit") else ("tmdb" if src_raw in ("tmdb", "tmdb_hit") else "ai_hit")
        ai_note = str(entry.get("reason") or "").strip() or None

        visible_rows = list(
            db.scalars(
                _apply_visible_item_filter(select(StrmScrapeItem).where(StrmScrapeItem.id.in_(valid_ids)))
            ).all()
        )
        rows = []
        for r in visible_rows:
            rid = int(r.id)
            if r.locked:
                if rid not in seen_locked_ids:
                    seen_locked_ids.add(rid)
                    skipped_locked += 1
                continue
            if rid in seen_approved_ids:
                continue
            rows.append(r)
        if not rows:
            continue
        applied_works += 1
        if eff_source == "ai_hit":
            from app.services.monitor_organize.learned_aliases import learn_alias_from_user_approval

            learn_alias_from_user_approval(
                db,
                file_name=str(rows[0].file_name or ""),
                parent_dir=str(rows[0].dir_rel or ""),
                media_type=mt,
                tmdb_id=tid,
                title=str(title or ""),
                year=year,
            )
        for row in rows:
            rid = int(row.id)
            row.media_type = mt
            row.tmdb_id = tid
            if title:
                row.title = title
            if year is not None:
                row.year = year
            row.locked = lock_flag
            row.error = None
            row.metadata_json = merge_metadata_identify_source(
                row.metadata_json,
                eff_source,
                ai_note=ai_note,
                preserve_sticky=False,
            )
            seen_approved_ids.add(rid)
            approved_all_ids.append(rid)
            applied_items += 1

    # 可选标记同批预览中 AI 确实未命中的未锁定非已刮削可见条目，便于列表中「AI 未命中」筛选追踪（不改其 status/tmdb_id）
    approved_set = seen_approved_ids
    marked_missed = 0
    if missed_item_ids:
        clean_missed = [x for x in _clean_positive_int_ids(missed_item_ids, limit=500) if x not in approved_set]
        if clean_missed:
            m_rows = list(
                db.scalars(
                    _apply_visible_item_filter(
                        select(StrmScrapeItem).where(
                            StrmScrapeItem.id.in_(clean_missed),
                            StrmScrapeItem.locked.is_(False),
                            StrmScrapeItem.status != "scraped",
                        )
                    )
                ).all()
            )
            for mrow in m_rows:
                mrow.metadata_json = merge_metadata_identify_source(
                    mrow.metadata_json,
                    "ai_miss",
                    preserve_sticky=False,
                )
                marked_missed += 1

    db.flush()

    if applied_items > 0 and before_commit is not None:
        before_commit(applied_works, applied_items)

    scrape_res: dict[str, Any] | None = None
    deferred_rescrape = False
    if start_scrape and approved_all_ids:
        db.commit()
        scrape_res = scraper.submit_scrape_job(
            item_ids=sorted(seen_approved_ids),
            mode="overwrite",
            download_images=bool(download_images),
            download_episode_thumbs=bool(download_episode_thumbs),
            notify_emby=bool(notify_emby),
            auto_refresh_index=False,
            concurrency=concurrency,
            tmdb_qps=tmdb_qps,
        )
        deferred_rescrape = bool(isinstance(scrape_res, dict) and scrape_res.get("reused"))

    if applied_items > 0:
        if deferred_rescrape:
            msg = f"已将 {applied_works} 部作品（{applied_items} 条 STRM）写回索引；因当前有刮削任务运行中，待完成后请手动补刮"
        else:
            msg = f"已同意并提交 {applied_works} 部作品（{applied_items} 条 STRM）写入 NFO 与海报"
        if skipped_locked > 0:
            msg += f"（已跳过 {skipped_locked} 条已锁定条目）"
    elif skipped_locked > 0:
        msg = f"所选条目均已锁定（跳过 {skipped_locked} 条），已拒绝覆盖；如需修改请先解锁"
    else:
        msg = "未匹配到可应用的有效条目"

    return {
        "ok": True,
        "applied_works": applied_works,
        "applied_items": applied_items,
        "skipped_locked": skipped_locked,
        "marked_missed": marked_missed,
        "deferred_rescrape": deferred_rescrape,
        "item_ids": sorted(seen_approved_ids),
        "scrape": scrape_res,
        "message": msg,
    }


def apply_identify_source_filter(stmt: Any, identify_source: str | None) -> Any:
    """为 StrmScrapeItem 查询附加 SQLite / MySQL 双库兼容的 identify_source 筛选条件。"""
    src = str(identify_source or "").strip().lower()
    if not src or src == "all":
        return stmt
    if src == "ai":
        return stmt.where(
            or_(
                StrmScrapeItem.metadata_json.like('%"identify\\_source": "ai\\_%"%', escape="\\"),
                StrmScrapeItem.metadata_json.like('%"identify\\_source":"ai\\_%"%', escape="\\"),
            )
        )
    if src in ("ai_hit", "ai_miss", "manual"):
        esc_src = _escape_like(src)
        return stmt.where(
            or_(
                StrmScrapeItem.metadata_json.like(f'%"identify\\_source": "{esc_src}"%', escape="\\"),
                StrmScrapeItem.metadata_json.like(f'%"identify\\_source":"{esc_src}"%', escape="\\"),
            )
        )
    if src == "tmdb":
        return stmt.where(
            or_(
                StrmScrapeItem.metadata_json.like('%"identify\\_source": "tmdb"%', escape="\\"),
                StrmScrapeItem.metadata_json.like('%"identify\\_source":"tmdb"%', escape="\\"),
                (
                    (StrmScrapeItem.status == "scraped")
                    & StrmScrapeItem.tmdb_id.is_not(None)
                    & or_(
                        StrmScrapeItem.metadata_json.is_(None),
                        ~StrmScrapeItem.metadata_json.like('%"identify\\_source"%', escape="\\"),
                    )
                ),
            )
        )
    if src == "rule":
        return stmt.where(
            or_(
                StrmScrapeItem.metadata_json.like('%"identify\\_source": "rule"%', escape="\\"),
                StrmScrapeItem.metadata_json.like('%"identify\\_source":"rule"%', escape="\\"),
                (
                    or_(StrmScrapeItem.status != "scraped", StrmScrapeItem.tmdb_id.is_(None))
                    & or_(
                        StrmScrapeItem.metadata_json.is_(None),
                        ~StrmScrapeItem.metadata_json.like('%"identify\\_source"%', escape="\\"),
                    )
                ),
            )
        )
    return stmt.where(sa_false())


__all__ = [
    "VALID_IDENTIFY_SOURCES",
    "apply_ai_fallback_approvals",
    "apply_identify_source_filter",
    "extract_identify_source",
    "merge_metadata_identify_source",
    "preview_ai_fallback",
]
