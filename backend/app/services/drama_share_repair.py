from __future__ import annotations

import logging
import os
import random
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.schemas.task_browse import SharePreviewBatchIn
from app.services import audit, drama_link_stability as stability_log, drama_share_repair_gates as repair_gates, operation_logs
from app.services.notifications.sender import send_runtime_async
from app.services.notifications.task_notify import DRAMA_NOTIFY_TITLE
from app.services.drama_share_expiry import (
    is_invalid_share,
    redact_share_url_for_log,
    rewrite_share_subdir_url_preserving_code,
    share_stability,
    stability_key,
)
from app.services.invalid_share_links import list_invalid_shareurls
from app.services.drama_update_progress import resolve_saved_task_progress
from app.services.resource_share_identity import confirmed_special_episodes, extract_explicit_target_season
from app.services.share_preview_batch import preview_share_batch
from app.services.share_preview_outcome import is_preview_usable_for_binding, preview_link_status
from app.services.task_share_links import (
    STATUS_INVALID,
    load_share_links,
    mark_link_status,
    replace_active_link,
)

logger = logging.getLogger(__name__)


def _debug_enabled() -> bool:
    return os.getenv("DEBUG", "0").strip().lower() in {"1", "true", "yes", "y", "on"}


def _latest_get(latest: Any, key: str) -> Any:
    if isinstance(latest, dict):
        return latest.get(key)
    return getattr(latest, key, None)


def _repair_url(row: Any) -> str:
    url, _ = rewrite_share_subdir_url_preserving_code(
        row.shareurl, getattr(row, "share_pwd", None), getattr(row, "resolved_pdir_fid", None),
    )
    return url


def _pick_drive_type(db: Session, task: Task) -> str | None:
    account_name = str(getattr(task, "account_name", "") or "").strip()
    if account_name:
        row = db.execute(select(DriveAccount.drive_type).where(DriveAccount.name == account_name)).scalars().first()
        if row:
            dt = str(row or "").strip()
            return dt or None
    dt2 = AdapterRegistry.detect_drive_type(str(getattr(task, "shareurl", "") or ""))
    return None if not dt2 else str(dt2)


def undispatchable_backups(db, task, dispatch, reconcile):
    """Filter before spending the external search preview budget on a known backup."""
    from app.services.task_share_links import _landing_key

    if dispatch is not None:
        return ()
    extra = repair_gates._parse_extra_json(getattr(task, "extra_json", None))
    auto = extra.get("auto_search")
    state = auto.get("repair_state") if isinstance(auto, dict) else None
    if reconcile and isinstance(state, dict) and state.get("pending_transfer"):
        return ()
    current = str(getattr(task, "shareurl", "") or "")
    drive = AdapterRegistry.detect_drive_type(current)
    landed = db.info.get("backup_landing")
    return tuple(link["url"] for link in load_share_links(task)
                 if not stability_log.same_share(link["url"], current)
                 and AdapterRegistry.detect_drive_type(link["url"]) == drive
                 and not (landed and landed == (False, _landing_key(db, task, link["url"]))))


def _try_activate_backup_link(
    db: Session,
    task: Task,
    *,
    debug: bool,
    transfer_dispatch_fn: Any = None,
    transfer_reconcile_fn: Any = None,
    _meta: dict[str, Any] | None = None,
) -> tuple[dict | None, bool]:
    """优先启用任务自身的健康备用链接（零外部搜索成本）；返回 (repaired_item, db_changed)。"""
    from app.services.drama_share_autoupdate import (
        evaluate_share_candidate_upgrade, extract_share_quality_metrics, get_auto_search_config,
    )

    from app.services import drama_variety as variety
    from app.services.drama_candidate_log import CandidateLog
    from app.services.drama_run_policy import drama_runner
    runner = drama_runner(repair_gates._parse_extra_json(task.extra_json))
    if repair_gates.manual_search_locked(task):
        return None, False
    if runner.selected or (get_auto_search_config(task).get("repair_state") or {}).get("pending_transfer"):
        return None, False
    task_id = int(getattr(task, "id", 0) or 0)
    taskname = str(getattr(task, "taskname", "") or "")
    old_shareurl = str(getattr(task, "shareurl", "") or "").strip()
    binding_snapshot = repair_gates.capture_binding_snapshot(task)
    ban = str(getattr(task, "shareurl_ban", "") or "").strip()
    db_changed = False

    # 历史任务可能把其他盘的账号列为首选。预览直接提主只能比较两条链接本身。
    drive = AdapterRegistry.detect_drive_type(old_shareurl)
    if not drive:
        return None, False
    urls = [x["url"] for x in load_share_links(task)
            if x["status"] != STATUS_INVALID and not stability_log.same_share(x["url"], old_shareurl)
            and AdapterRegistry.detect_drive_type(x["url"]) == drive]
    dead = list_invalid_shareurls(db, shareurls=[old_shareurl, *urls])
    urls = [url for url in urls if url not in dead]
    if not urls:
        return None, False
    failed = old_shareurl in dead or is_invalid_share(ban)
    media_type = str(task.tmdb_media_type or "tv").strip().lower()
    expected_season = (
        repair_gates.resolve_effective_target_season(task, extract_explicit_target_season(task))
        if media_type != "movie"
        else None
    )
    season, episode = resolve_saved_task_progress(db, task)
    current = extract_share_quality_metrics(None, shareurl=old_shareurl, fallback_title="" if runner.automatic else taskname,
                                            season=season, episode=episode)
    if runner.restore_quality(failed or ban):
        stability_log.restore_bound_quality(current, get_auto_search_config(task))
    logger.info("[repair] try_backup task_id=%s candidates=%s", task_id, len(urls))
    batch_out, batch_changed = preview_share_batch(db, SharePreviewBatchIn(shareurls=urls, account_name=None))
    rows = {row.shareurl: row for row in batch_out.items or [] if row.shareurl in urls}
    scores = stability_log.observe_previews(db, [{"shareurl": u} for u in urls], rows)
    db_changed = bool(batch_changed or scores)

    candidate_log = CandidateLog([{"shareurl": u} for u in urls])
    dispositions = {}
    best_candidate = None
    best_key = None
    for row in rows.values():
        url = str(getattr(row, "shareurl", "") or "").strip()
        candidate_log.preview(url, row)
        if not is_preview_usable_for_binding(row):
            reason = str(getattr(row, "message", "") or "").strip() or None
            status = preview_link_status(row)
            if mark_link_status(db, task_id, url, status=status, reason=reason):
                db_changed = True
            continue
        if share_stability(row) < 0:
            continue
        latest = getattr(row, "latest_video", None)
        season = _latest_get(latest, "season") if latest is not None else None
        episode = _latest_get(latest, "episode") if latest is not None else None
        size = _latest_get(latest, "size") if latest is not None else None
        periods = variety.preview_periods(row)
        if expected_season == 0:
            episode = max(confirmed_special_episodes(row).values(), default=None)
            if episode is None:
                logger.info("[repair] task_id=%s 未确认备用链接仅含目标特别篇（S00），未自动换链", task_id)
                continue
            season = 0
        elif periods:
            matches = variety.target_periods(periods, expected_season, variety.period_of(taskname), variety.part_of(taskname))
            evidence = max(matches or periods, key=lambda r: r.episode)
            season, episode = evidence.season, evidence.episode
        metrics = extract_share_quality_metrics(row, season=season, episode=episode)
        if not metrics["files"] or (media_type != "movie" and not metrics["episode"]):
            continue
        id_res = repair_gates.verify_commit_identity(
            tmdb_names=[taskname], suggestion_title=taskname, preview=row,
            expected_season=expected_season, candidate_season=metrics["season"],
            candidate_episode=metrics["episode"], media_type=media_type,
        )
        candidate_log.gate(url, id_res.season_source, id_res)
        if not id_res.verified:
            continue
        accepted, _, _ = evaluate_share_candidate_upgrade(
            current, metrics, recover_equivalent=failed or bool(ban), media_type=media_type,
            expected_episodes=metrics["episode"], healthy_main=False,
        )
        dispositions[url] = {"disposition": "candidate_verified" if accepted else "not_higher"}
        if not accepted:
            continue
        key = (int(metrics["season"]) if metrics["season"] is not None else -1, *stability_key(share_stability(row), metrics["episode"] or 0),
               scores.get(url, 0), metrics["resolution_rank"], int(size or 0))
        if best_key is None or key > best_key:
            best_key = key
            best_candidate = row, metrics
    if best_candidate is None:
        logger.info("[repair] try_backup task_id=%s no_usable_backup", task_id)
        return (None, db_changed)

    ok_lock, lock_reason = repair_gates.verify_binding_lock_before_switch(db, task, binding_snapshot, automatic=True)
    if not ok_lock:
        logger.info("[repair] try_backup task_id=%s aborted reason=%s", task_id, lock_reason)
        return (None, db_changed)

    best, best_metrics = best_candidate
    backup_url = str(best.shareurl or "").strip()
    new_shareurl = _repair_url(best)
    if transfer_dispatch_fn is None:
        if _meta is not None:
            _meta["verified_same_drive_backup"] = True
        # A preview alone cannot switch the primary. Let the caller try other sources.
        return None, db_changed
    tr_res = repair_gates.reconcile_or_dispatch_transfer(
        db,
        task,
        candidate_url=new_shareurl,
        target_path=str(getattr(task, "savepath", "") or ""),
        dispatch_fn=transfer_dispatch_fn,
        reconcile_fn=transfer_reconcile_fn or (lambda _pending: {"state": "in_progress"}),
    )
    if not bool(tr_res.get("resource_ready")):
        return (None, True)
    replace_active_link(
        db,
        task,
        new_shareurl,
        replace_url=backup_url if backup_url != new_shareurl else None,
        mark_old_invalid=failed,
        old_reason=ban or "分享链接失效",
        source="repair",
    )
    if failed:
        stability_log.record_link_confirmed_invalid(db, url=old_shareurl, reason="分享已失效")
    stability_log.bind_preview(db, new_shareurl, best)
    stage_state = repair_gates.build_repair_stage_state(
        candidate_found=True, resource_ready=True, binding_switched=True, library_verified=False,
        detail={"url_redacted": redact_share_url_for_log(new_shareurl), "used_backup": True,
                "season": best_metrics["season"], "episode": best_metrics["episode"]},
    )
    repair_gates.update_task_repair_stage(task, stage_state)
    db_changed = True
    latest = best.latest_video
    if debug:
        logger.debug("[repair] task_id=%s backup_activated new=%s", task_id, redact_share_url_for_log(new_shareurl))
    logger.info(
        "[repair] repaired_by_backup task_id=%s name=%s old=%s new=%s",
        task_id, taskname, redact_share_url_for_log(old_shareurl), redact_share_url_for_log(new_shareurl),
    )
    item = {
        "task_id": task_id,
        "taskname": taskname,
        "drive_type": _pick_drive_type(db, task),
        "old_shareurl": redact_share_url_for_log(old_shareurl),
        "new_shareurl": redact_share_url_for_log(new_shareurl),
        "season": best_metrics["season"],
        "episode": best_metrics["episode"],
        "size": _latest_get(latest, "size") if latest is not None else None,
        "used_backup": True,
        "candidate_log": candidate_log.detail(dispositions),
        "outcome_state": repair_gates.OUTCOME_REPLACEABLE_FOUND,
        "stage": stage_state["stage"],
        "library_verified": False,
    }
    return (item, db_changed)


def repair_banned_drama_tasks(
    db: Session,
    *,
    task_ids: set[int] | None = None,
    audit_actor: object = None,
    audit_source: str = audit.SOURCE_AUTO,
    transfer_dispatch_fn: Any = None,
    transfer_reconcile_fn: Any = None,
    allow_backup_requeue: bool = True,
) -> dict:
    """修复封禁/失效的追剧任务分享链接。task_ids 非空时仅处理指定任务（单任务手动运行后触发）。"""
    from app.services.drama_share_autoupdate import resolve_drama_shareurl_update

    debug = _debug_enabled()
    stmt = select(Task).where(Task.enabled.is_(True), Task.task_type == "drama")
    if task_ids is not None:
        clean_ids = [int(x) for x in task_ids if x is not None]
        if not clean_ids:
            return {"checked": 0, "repaired": 0, "items": [], "skipped": []}
        stmt = stmt.where(Task.id.in_(clean_ids))
    rows = db.execute(stmt.order_by(Task.id.asc())).scalars().all()
    logger.info("[repair] start scanned=%s", len(rows))
    if debug:
        logger.debug(f"[repair] scanned_rows={len(rows)}")
    invalid_shareurls = list_invalid_shareurls(db, shareurls=[str(getattr(t, "shareurl", "") or "").strip() for t in rows])
    logger.info("[repair] invalid_shareurls_matched=%s", len(invalid_shareurls))
    if debug:
        logger.debug(f"[repair] invalid_shareurls_matched={len(invalid_shareurls)}")
    targets: list[Task] = []
    for task in rows:
        task_id = int(getattr(task, "id", 0) or 0)
        taskname = str(getattr(task, "taskname", "") or "")
        ban = str(getattr(task, "shareurl_ban", "") or "").strip()
        shareurl = str(getattr(task, "shareurl", "") or "").strip()
        is_invalid = bool(shareurl and shareurl in invalid_shareurls)
        if not ban and not is_invalid:
            if debug:
                logger.debug(f"[repair] skip task_id={task_id} name={taskname} reason=no_ban_and_not_invalid")
            continue
        if debug:
            logger.debug("[repair] target task_id=%s name=%s is_invalid=%s url=%s", task_id, taskname, is_invalid, redact_share_url_for_log(shareurl))
        targets.append(task)

    if not targets:
        if debug:
            logger.debug("[repair] no_targets")
        logger.info("[repair] done checked=0 repaired=0 targets=0")
        return {"checked": 0, "repaired": 0, "items": [], "skipped": []}

    logger.info("[repair] targets=%s", len(targets))
    repaired: list[dict] = []
    skipped: list[dict] = []
    db_changed = False

    for task in targets:
        try:
            task_id = int(getattr(task, "id", 0) or 0)
            taskname = str(getattr(task, "taskname", "") or "")
            if repair_gates.manual_search_locked(task) or repair_gates._parse_extra_json(task.extra_json).get("selected_fids"):
                continue
            old_shareurl = str(getattr(task, "shareurl", "") or "").strip()
            drive_type = _pick_drive_type(db, task)
            if not drive_type:
                if debug:
                    logger.debug("[repair] skip task_id=%s name=%s reason=drive_type_unknown", task_id, taskname)
                logger.info("[repair] skip task_id=%s name=%s reason=drive_type_unknown", task_id, taskname)
                continue
            if debug:
                logger.debug("[repair] task_id=%s name=%s drive_type=%s old=%s", task_id, taskname, drive_type, redact_share_url_for_log(old_shareurl))
            logger.info(
                "[repair] process task_id=%s name=%s drive_type=%s",
                task_id, taskname, drive_type,
            )
            backup_meta: dict[str, Any] = {}
            backup_item, backup_changed = _try_activate_backup_link(
                db, task, debug=debug,
                transfer_dispatch_fn=transfer_dispatch_fn,
                transfer_reconcile_fn=transfer_reconcile_fn,
                _meta=backup_meta,
            )
            if backup_changed:
                db_changed = True
            if backup_item is not None:
                repaired.append(backup_item)
                continue
            from app.services.drama_cross_drive import backup_urls, targets as drive_targets
            from app.services.drama_share_queue_policy import transfer_after_commit

            urls = backup_urls(task)
            dead = list_invalid_shareurls(db, shareurls=urls) if urls else set()
            if allow_backup_requeue and any(drive_targets(db, task, url) for url in urls if url not in dead):
                # 跨盘需真实试存，交给统一执行器，预览不能标记修复成功。
                transfer_after_commit(db, [task_id])
                db_changed = True
                continue
            result = resolve_drama_shareurl_update(
                db, task, respect_toggle=False, repair_drive=drive_type, trigger="repair",
                transfer_dispatch_fn=transfer_dispatch_fn,
                transfer_reconcile_fn=transfer_reconcile_fn,
            )
            db_changed |= bool(result.get("db_changed"))
            if result.get("queued"):
                if allow_backup_requeue:
                    transfer_after_commit(db, [task_id])
                    db_changed = True
                continue
            if not result.get("updated"):
                if allow_backup_requeue and backup_meta.get("verified_same_drive_backup"):
                    # 同盘备链预览已通过但未在事务内完成真实试存，交给统一执行器落地确认后再自动切主链。
                    transfer_after_commit(db, [task_id])
                    db_changed = True
                    skipped.append({
                        "task_id": task_id, "taskname": taskname, "reason": "backup_transfer_queued",
                        "outcome_state": repair_gates.OUTCOME_UNVERIFIED_OR_BUDGET,
                        "has_unpreviewed_candidates": False,
                    })
                    operation_logs.write_operation_log(
                        db, module="drama_share_repair", action="replace", status="skipped", trigger=audit_source,
                        target_type="task", target_id=str(task_id), target_name=taskname,
                        summary="原分享链接已失效，已安排使用同盘备用链接试存，确认保存成功后自动切换",
                        detail={"reason": "backup_transfer_queued", "verified_same_drive_backup": True},
                    )
                    continue
                outcome_state = result.get("outcome_state")
                report = result.get("repair_report")
                logger.info("[repair] skip task_id=%s reason=%s outcome=%s", task_id, result.get("reason"), outcome_state)
                skipped.append({
                    "task_id": task_id, "taskname": taskname, "reason": result.get("reason"),
                    "outcome_state": outcome_state,
                    "has_unpreviewed_candidates": bool(result.get("has_unpreviewed_candidates")),
                })
                operation_logs.write_operation_log(
                    db, module="drama_share_repair", action="replace", status="skipped", trigger=audit_source,
                    target_type="task", target_id=str(task_id), target_name=taskname,
                    summary=str((report or {}).get("user_message") or "原分享链接已失效，暂未找到可替换的链接"),
                    detail={**(result.get("candidate_log") or {}), "reason": result.get("reason"), "outcome_state": outcome_state, "stage_counts": (report or {}).get("stage_counts")},
                )
                db_changed = True
                continue
            repaired.append({
                "task_id": task_id, "taskname": taskname, "drive_type": drive_type,
                "old_shareurl": redact_share_url_for_log(old_shareurl),
                "new_shareurl": redact_share_url_for_log(result["new_shareurl"]),
                "season": result.get("season"), "episode": result.get("episode"), "size": result.get("size"),
                "outcome_state": result.get("outcome_state") or repair_gates.OUTCOME_REPLACEABLE_FOUND,
                "stage": result.get("stage") or "binding_switched",
                "library_verified": bool(result.get("library_verified", False)),
                "candidate_log": result.get("candidate_log"),
            })
        except Exception as e:
            logger.warning("[repair] error task_id=%s name=%s err=%s", int(getattr(task, "id", 0) or 0), str(getattr(task, "taskname", "") or ""), str(e))
            continue
        finally:
            time.sleep(random.uniform(0.2, 0.6))

    for item in repaired:
        operation_logs.write_operation_log(
            db, module="drama_share_repair", action="replace", status="success", trigger=audit_source,
            target_type="task", target_id=str(item["task_id"]), target_name=item["taskname"],
            summary="原分享链接已失效，已换用可用的新链接",
            detail={**(item.get("candidate_log") or {}), "used_backup": bool(item.get("used_backup")), "drive_type": item["drive_type"]},
        )

    if not repaired:
        if db_changed:
            db.commit()
        if debug:
            logger.debug(f"[repair] done checked={len(targets)} repaired=0 db_changed={db_changed}")
        logger.info("[repair] done checked=%s repaired=0 db_changed=%s", len(targets), db_changed)
        return {"checked": len(targets), "repaired": 0, "items": [], "skipped": skipped}

    db.commit()
    if debug:
        logger.debug(f"[repair] done checked={len(targets)} repaired={len(repaired)}")
    logger.info("[repair] done checked=%s repaired=%s", len(targets), len(repaired))
    lines: list[str] = []
    for item in repaired:
        s = item.get("season")
        e = item.get("episode")
        se = ""
        if s is not None and e is not None:
            se = f"S{int(s):02d}E{int(e):02d}"
        size = item.get("size")
        size_text = f" size={int(size)}" if size is not None else ""
        backup_text = "（启用备用链接）" if item.get("used_backup") else ""
        lines.append(f"✅《{item.get('taskname')}》 {se}{size_text}{backup_text}\n{redact_share_url_for_log(item.get('new_shareurl'))}")
    content = "🔧自动修复封禁分享链接：\n\n" + "\n\n".join(lines)
    try:
        send_runtime_async(DRAMA_NOTIFY_TITLE, content, event_key="drama_share_repaired", ctx={"count": len(repaired), "summary": content}, bind=db.get_bind(), job_name="自动换链修复通知")
    except Exception as _exc:
        logger.warning("handled exception at services/drama_share_repair.py:595: %s", _exc)
    _audit_repair_items(repaired, actor=audit_actor, source=audit_source)
    return {"checked": len(targets), "repaired": len(repaired), "items": repaired, "skipped": skipped}


def _audit_repair_items(repaired: list[dict], *, actor: object = None, source: str = audit.SOURCE_AUTO) -> None:
    """为每个成功修复的任务写一条自动换链审计（严禁落完整链接/提取码）。"""
    for item in repaired or []:
        try:
            taskname = str(item.get("taskname") or "")
            drive_type = str(item.get("drive_type") or "").strip()
            new_url_red = redact_share_url_for_log(item.get("new_shareurl"))
            suffix = f"（{drive_type}）" if drive_type else ""
            audit.audit_log_standalone(
                actor=audit.actor_for_source(actor, source),
                action="task.shareurl_repair",
                summary=f"自动修复任务《{taskname}》的失效分享链接{suffix}",
                target_type="task",
                target_id=item.get("task_id"),
                target_name=taskname,
                source=source,
                detail=(f"新分享链接：{new_url_red}" if new_url_red else None),
                success=True,
            )
        except Exception as e:
            logger.debug("[audit] task.shareurl_repair 审计写入失败: %s", e)
