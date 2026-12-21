"""Batch C1：追剧任务执行与 SSE 流式编排服务（从 api/routes/tasks.py 下沉）。

职责：
1. 统一封装 `run-all`、`run-all/stream`、`{task_id}/run`、`{task_id}/run/stream`、`run/stream`；
2. 内部短事务统一走 `session_scope(bind=..., auto_commit=False)`，保持测试库与主库隔离；
   同时支持可选 `session_factory` 覆写以 100% 兼容既有单测对 `tasks_route.SessionLocal` 的 monkeypatch；
3. 复用统一 SSE 生成器和受管后台作业。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json

from app.services.drama_run_policy import drama_runner
import logging
import queue
import time
from typing import Any, Callable, Iterator
import uuid

from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import session_scope
from app.extensions.runtime.drama_orchestrator import DramaRunOrchestrator
from app.extensions.runtime.execution_log import ExecutionLog, safe_event_data
from app.extensions.runtime.task_executor import TaskExecutor
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.schemas.task import TaskCreateIn, TaskExecutionOut
from app.services import audit
from app.services.background_jobs import background_job_manager
from app.services.drama_linked_pipeline import resolve_drama_linked_account_id, run_drama_linked_pipeline
from app.services.drama_update_progress import maybe_auto_delete_completed_drama_task
from app.services.notifications.sender import send_runtime_async
from app.services.notifications.task_notify import (
    DRAMA_NOTIFY_TITLE,
    build_quality_sections,
    build_task_quality_tg_reply_markup,
    build_task_section,
    extract_root_new_files,
    summarize_saved_files_for_notify,
)
from app.services.sync_task_triggers import (
    should_trigger_linked_sync_for_drama_execution,
    trigger_sync_tasks_by_sync_uids,
)
from app.services.task_drama_ops import execution_out
from app.services.task_share_links import new_link as _new_share_link
from app.services.tasks import get_task

logger = logging.getLogger(__name__)


def _resolve_execution_saved_count(execution: Any) -> int:
    """v2.61.3 (WP-2.4 #3): 替代不存在的幽灵字段 execution.saved_count，精准统计本次实际新增文件数。"""
    if execution is None:
        return 0
    counts: list[int] = []
    for raw in (
        getattr(execution, "_transfer_count", None),
        getattr(getattr(execution, "_runtime_tree", None), "_transfer_count", None),
        getattr(execution, "saved_count", None),
    ):
        if isinstance(raw, bool) or raw is None:
            continue
        raw_s = str(raw).strip()
        if raw_s.isdigit() and int(raw_s) > 0:
            counts.append(int(raw_s))
    tree_summary = getattr(execution, "tree_summary", None)
    if tree_summary:
        new_files = extract_root_new_files(str(tree_summary))
        if new_files:
            counts.append(len(new_files))
    return max(counts) if counts else 0


@contextmanager
def _open_short_session(
    *,
    bind: Any = None,
    session_factory: Callable[[], Any] | None = None,
) -> Iterator[Session]:
    if session_factory is not None:
        with session_factory() as sess:
            yield sess
        return
    with session_scope(bind=bind, auto_commit=False) as sess:
        yield sess


def _sse_bytes(event: str, data: object) -> bytes:
    # 直接调用 emit_line / emit_done 的分支也必须经过同一出口。
    return f"event: {event}\ndata: {json.dumps(safe_event_data(data), ensure_ascii=False)}\n\n".encode("utf-8")


def _build_sse_streaming_response(
    init_payload: dict[str, Any],
    worker_builder: Callable[[Callable[[str], None], Callable[[str], None], Callable[[dict[str, Any]], None]], None],
) -> StreamingResponse:
    q: queue.Queue[tuple[str, object]] = queue.Queue()
    done_sentinel = object()

    def emit_line(line: str) -> None:
        q.put(("log", line))

    def emit_stage(stage: str) -> None:
        q.put(("stage", stage))

    def emit_done(payload: dict[str, Any]) -> None:
        q.put(("done", payload))

    def _runner(_ctx) -> None:
        try:
            worker_builder(emit_line, emit_stage, emit_done)
        finally:
            q.put(("done_sentinel", done_sentinel))

    background_job_manager.submit("drama_stream", _runner, name="追剧流式执行", stoppable=False)

    def _gen():
        yield _sse_bytes("init", init_payload)
        started_mono = time.monotonic()
        while True:
            try:
                kind, value = q.get(timeout=10)
            except queue.Empty:
                elapsed_s = int(time.monotonic() - started_mono)
                yield b": ping\n\n"
                yield _sse_bytes("log", {"line": f"⏳ 仍在等待网盘接口响应（已耗时 {elapsed_s}s）…"})
                continue
            if kind == "log":
                yield _sse_bytes("log", {"line": str(value)})
            elif kind == "stage":
                yield _sse_bytes("stage", {"stage": str(value)})
            elif kind == "done":
                yield _sse_bytes("done", value)
            elif kind == "done_sentinel":
                break

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def execution_destination(task, execution):
    data = getattr(execution, "_runtime_task_data", None) or {}
    name = data.get("_runtime_account_name") or data.get("account_name") or getattr(task, "account_name", None)
    path = data.get("savepath") or getattr(task, "savepath", None)
    return str(name or "").strip(), str(path or "").strip()


def execution_handoff(db, task, execution, action):
    from app.services.ingest_ownership import resolve_ingest_ownership

    data = getattr(execution, "_runtime_task_data", None) or {}
    for key in (f"_ingest_handoff_{action}", "_ingest_handoff_rename"):
        if key in data:
            return bool(data[key])
    name, path = execution_destination(task, execution)
    ownership = resolve_ingest_ownership(db, account_name=name, savepath=path)
    return getattr(ownership, f"handoff_{action}")


def _extract_linked_context(
    task: Any,
    execution: Any,
    *,
    bind: Any = None,
    session_factory: Callable[[], Any] | None = None,
) -> tuple[str, int | None, str, list[str]]:
    tid_val = int(getattr(task, "id", 0) or 0)
    drama_uid = str(getattr(task, "task_uid", "") or "").strip() or (f"task-{tid_val}" if tid_val > 0 else "")
    _, savepath = execution_destination(task, execution)
    tree = getattr(execution, "_runtime_tree", None)
    changed_dirs = getattr(tree, "_changed_relative_dirs", None) if tree is not None else None
    changed_relative_dirs = changed_dirs if isinstance(changed_dirs, list) else []
    data = getattr(execution, "_runtime_task_data", None) or {}
    account_id = data.get("_runtime_account_id")
    if not account_id:
        with _open_short_session(bind=bind, session_factory=session_factory) as tdb:
            runtime_name = data.get("_runtime_account_name") or data.get("account_name")
            if runtime_name:
                account_id = tdb.scalar(select(DriveAccount.id).where(DriveAccount.name == runtime_name))
            else:
                account_id = resolve_drama_linked_account_id(tdb, task=task, execution=execution)
    return drama_uid, (int(account_id) if account_id else None), savepath, changed_relative_dirs


def _try_auto_delete_completed(
    task_id: int,
    execution: Any,
    *,
    trigger: str,
    bind: Any = None,
    session_factory: Callable[[], Any] | None = None,
) -> tuple[bool, str]:
    if task_id <= 0:
        return False, ""
    try:
        with _open_short_session(bind=bind, session_factory=session_factory) as ddb:
            del_ok, del_reason = maybe_auto_delete_completed_drama_task(
                ddb,
                int(task_id),
                execution=execution,
                trigger=trigger,
            )
            if del_ok:
                ddb.commit()
                return True, str(del_reason or "")
    except Exception as del_exc:
        logger.warning("运行后检查完结自动删除失败 task_id=%s trigger=%s err=%s", task_id, trigger, del_exc)
    return False, ""


def run_all_drama_tasks(
    db: Session,
    *,
    actor_user_id: int,
    actor_username: str | None,
    client_ip: str | None,
    user_agent: str | None,
    session_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """顺序执行全部已启用的追剧任务（与前端 runAllDramaTasks 对齐）。"""
    bind_engine = db.get_bind()
    tasks = (
        db.execute(select(Task).where(Task.task_type == "drama", Task.enabled.is_(True)).order_by(Task.id.asc()))
        .scalars()
        .all()
    )
    ok_cnt = fail_cnt = skipped_cnt = 0
    results: list[dict[str, object]] = []
    for task in tasks:
        try:
            exe = DramaRunOrchestrator.run_task_unified(
                None,
                task,
                entrypoint="run_all",
                keep_runtime_tree=True,
                persist_execution=True,
                repair_banned_after=True,
                audit_enabled=True,
                audit_actor=audit.user_actor(actor_user_id, actor_username),
                audit_source=audit.SOURCE_MANUAL,
                audit_ip=client_ip,
            )
            st = str(getattr(exe, "status", "") or "failed")
            task_deleted = False
            if st in ("success", "partial"):
                _post_process_stream_drama(
                    task,
                    exe,
                    log=ExecutionLog(),
                    source_tag="drama:run_all",
                    sync_task_uids=None,
                    notify_in_stream=False,
                    session_factory=session_factory,
                )
            if st == "success":
                ok_cnt += 1
                task_deleted, _ = _try_auto_delete_completed(
                    int(task.id),
                    exe,
                    trigger="run_all",
                    bind=bind_engine,
                    session_factory=session_factory,
                )
            elif st == "skipped":
                skipped_cnt += 1
            else:
                fail_cnt += 1
            results.append(
                {
                    "task_id": task.id,
                    "taskname": task.taskname,
                    "status": st,
                    "message": getattr(exe, "message", None),
                    "task_deleted": task_deleted,
                }
            )
        except Exception as exc:
            fail_cnt += 1
            results.append({"task_id": task.id, "taskname": task.taskname, "status": "failed", "message": str(exc)})

    audit.write_audit_log(
        db,
        actor_user_id=actor_user_id,
        action="task.run_all",
        target_type="task",
        target_id="*",
        ip=client_ip,
        user_agent=user_agent,
        success=(fail_cnt == 0),
        detail=f"total={len(tasks)} ok={ok_cnt} skipped={skipped_cnt} failed={fail_cnt}",
    )
    db.commit()
    return {
        "ok": fail_cnt == 0,
        "total": len(tasks),
        "success": ok_cnt,
        "skipped": skipped_cnt,
        "failed": fail_cnt,
        "results": results,
    }


def stream_run_all_drama_tasks(
    *,
    actor_user_id: int,
    actor_username: str | None,
    client_ip: str | None,
    session_factory: Callable[[], Any] | None = None,
) -> StreamingResponse:
    """流式顺序执行全部已启用的追剧任务（SSE 输出进度与日志）。"""
    init_payload = {
        "task_id": 0,
        "taskname": "执行全部追剧任务",
        "started_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "preview": False,
    }

    def _worker(emit_line: Callable[[str], None], emit_stage: Callable[[str], None], emit_done: Callable[[dict[str, Any]], None]) -> None:
        log = ExecutionLog(emit_line=emit_line, emit_stage=emit_stage)
        try:
            with _open_short_session(session_factory=session_factory) as wdb:
                tasks = (
                    wdb.execute(select(Task).where(Task.task_type == "drama", Task.enabled.is_(True)).order_by(Task.id.asc()))
                    .scalars()
                    .all()
                )
                task_ids = [(int(t.id), str(t.taskname or f"任务 #{t.id}")) for t in tasks]

            total = len(task_ids)
            if total == 0:
                log.line("没有已启用的追剧任务可执行")
                emit_done(
                    {
                        "status": "success",
                        "message": "没有已启用的追剧任务",
                        "execution": {
                            "id": 0,
                            "task_id": 0,
                            "status": "success",
                            "started_at": log.started_at.isoformat(),
                            "finished_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                            "message": "没有已启用的追剧任务",
                            "stage": "完成",
                            "run_log": log.render(),
                        },
                    }
                )
                return

            ok_cnt = fail_cnt = skipped_cnt = 0
            for idx, (tid, tname) in enumerate(task_ids, start=1):
                emit_stage(f"执行 {idx}/{total}：{tname}")
                log.section(f"[{idx}/{total}] {tname}")
                try:
                    # P1-3 (M-16): 短会话读出脱管 Task 并立即归还连接池，严禁持连接跨越整轮网盘转存任务
                    task_row = None
                    with _open_short_session(session_factory=session_factory) as tdb:
                        task_row = tdb.get(Task, tid)
                        if task_row is not None:
                            tdb.expunge(task_row)
                    if task_row is None:
                        skipped_cnt += 1
                        log.line("任务已不存在，跳过")
                        continue
                    exe = DramaRunOrchestrator.run_task_unified(
                        None,
                        task_row,
                        entrypoint="stream_run_all",
                        log=log,
                        keep_runtime_tree=True,
                        persist_execution=True,
                        repair_banned_after=True,
                        audit_enabled=True,
                        audit_actor=audit.user_actor(actor_user_id, actor_username),
                        audit_source=audit.SOURCE_MANUAL,
                        audit_ip=client_ip,
                    )
                    st = str(getattr(exe, "status", "") or "failed")
                    if st in ("success", "partial"):
                        _post_process_stream_drama(
                            task_row,
                            exe,
                            log=log,
                            source_tag="drama:run_all",
                            sync_task_uids=None,
                            notify_in_stream=False,
                            session_factory=session_factory,
                        )
                    if st == "success":
                        ok_cnt += 1
                        try:
                            with _open_short_session(session_factory=session_factory) as ddb:
                                del_ok, del_reason = maybe_auto_delete_completed_drama_task(
                                    ddb, int(tid), execution=exe, trigger="run_all_stream"
                                )
                                if del_ok:
                                    ddb.commit()
                                    log.line(f"订阅已完成（{del_reason}），已按开关自动删除该追剧任务（保留网盘文件与 STRM）")
                        except Exception as del_exc:
                            logger.warning("流式批量运行后检查完结自动删除失败 task_id=%s err=%s", tid, del_exc)
                    elif st == "skipped":
                        skipped_cnt += 1
                    else:
                        fail_cnt += 1
                except Exception as exc:
                    fail_cnt += 1
                    log.line(f"任务执行异常：{exc}")

            summary = f"全部执行完成：共 {total} 个（成功 {ok_cnt} / 跳过 {skipped_cnt} / 失败 {fail_cnt}）"
            log.section("汇总")
            log.line(summary)
            final_status = "success" if fail_cnt == 0 else ("partial" if (ok_cnt + skipped_cnt) > 0 else "failed")
            emit_done(
                {
                    "status": final_status,
                    "message": summary,
                    "execution": {
                        "id": 0,
                        "task_id": 0,
                        "status": final_status,
                        "started_at": log.started_at.isoformat(),
                        "finished_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "message": summary,
                        "stage": "完成",
                        "run_log": log.render(),
                    },
                }
            )
        except Exception as exc:
            msg = str(exc) or type(exc).__name__
            log.line(f"批量执行异常：{msg}")
            emit_done({"status": "failed", "message": msg})

    return _build_sse_streaming_response(init_payload, _worker)


def run_single_task(
    db: Session,
    *,
    task_id: int,
    actor_user: Any,
    client_ip: str | None,
    session_factory: Callable[[], Any] | None = None,
    audit_source: str = audit.SOURCE_MANUAL,
) -> TaskExecutionOut:
    bind_engine = db.get_bind()
    task = get_task(db, task_id)
    is_drama = str(getattr(task, "task_type", "") or "") == "drama"
    execution = DramaRunOrchestrator.run_task_unified(
        db,
        task,
        entrypoint="run_single",
        keep_runtime_tree=is_drama,
        repair_banned_after=True,
        audit_actor=actor_user,
        audit_source=audit_source,
        audit_ip=client_ip,
    )
    with _open_short_session(bind=bind_engine, session_factory=session_factory) as adb:
        if is_drama:
            try:
                section, should_notify = build_task_section(task, execution)
                saved_cnt = _resolve_execution_saved_count(execution)
                ex_status = str(getattr(execution, "status", "") or "success").lower()
                quality_waiting_cnt = int(getattr(execution, "_quality_waiting_count", 0) or 0)
                tg_markup = build_task_quality_tg_reply_markup(task, execution)
                account_name, savepath = execution_destination(task, execution)
                # v2.66.0 (INV-32): 追剧目录落入活跃监控源时将入库通知权移交监控整理，仅失败/待画质时通知
                if execution_handoff(adb, task, execution, "notify") and ex_status == "success" and quality_waiting_cnt <= 0:
                    should_notify = False
                if should_notify and (saved_cnt > 0 or ex_status != "success" or quality_waiting_cnt > 0):
                    ev_key = (
                        "drama_saved"
                        if (ex_status == "success" and saved_cnt > 0)
                        else ("task_done" if (ex_status == "success" and quality_waiting_cnt > 0) else "task_partial")
                    )
                    tname = str(getattr(task, "taskname", "") or "")
                    mt_val = str(getattr(task, "tmdb_media_type", "") or "").lower()
                    mt_lbl = "电影" if mt_val == "movie" else ("剧集" if mt_val == "tv" else "追剧")
                    upgrade_sec, waiting_sec = build_quality_sections(task, execution)
                    new_files = extract_root_new_files(getattr(execution, "tree_summary", None))
                    season_episode, detail_preview = summarize_saved_files_for_notify(new_files)
                    file_preview = _append_quality_sections_to_preview(detail_preview or section[:260], upgrade_sec, waiting_sec)
                    send_runtime_async(
                        DRAMA_NOTIFY_TITLE,
                        section,
                        event_key=ev_key,
                        ctx={
                            "task_name": tname,
                            "title_year": tname,
                            "season_episode": season_episode,
                            "media_type_label": mt_lbl,
                            "type": mt_lbl,
                            "category": "追剧转存",
                            "count": saved_cnt,
                            "file_count": saved_cnt,
                            "status": ex_status,
                            "reason": section,
                            "account": account_name,
                            "storage_label": account_name or "云盘",
                            "save_path": savepath,
                            "file_list_preview": file_preview,
                        },
                        bind=bind_engine or adb.get_bind(),
                        job_name=f"追剧通知:{tname[:24]}",
                        tg_reply_markup=tg_markup,
                    )
            except Exception as notify_exc:
                logger.debug("manual task run notify skipped: %s", notify_exc)
        adb.commit()

    linked_started = False
    if is_drama and should_trigger_linked_sync_for_drama_execution(execution):
        drama_uid, account_id, savepath, changed_relative_dirs = _extract_linked_context(
            task, execution, bind=bind_engine, session_factory=session_factory
        )
        if drama_uid and account_id and savepath:
            linked_started = True
            tid_for_auto_del = int(getattr(task, "id", 0) or 0)

            def _linked_worker(_ctx) -> None:
                log = ExecutionLog()
                try:
                    run_drama_linked_pipeline(
                        drama_task_uid=drama_uid,
                        drama_task_id=tid_for_auto_del or None,
                        drama_account_id=int(account_id),
                        drama_savepath=savepath,
                        changed_relative_dirs=changed_relative_dirs,
                        source="api.tasks.run",
                        log=log,
                    )
                    # v2.66.0 (IngestOwnership): 取消 run_single_task 冗余技术日志通知，仅在失败时走标准 event_key 告警
                    _try_auto_delete_completed(
                        tid_for_auto_del,
                        execution,
                        trigger="manual_run",
                        bind=bind_engine,
                        session_factory=session_factory,
                    )
                except Exception as exc:
                    message = str(getattr(exc, "message", None) or str(exc) or type(exc).__name__).strip()
                    send_runtime_async(
                        DRAMA_NOTIFY_TITLE,
                        f"追剧联动后置流程失败 drama_uid={drama_uid}\nerr={message}",
                        event_key="task_partial",
                        ctx={"task_name": drama_uid, "status": "failed", "reason": message},
                        bind=bind_engine,
                        job_name=f"联动异常:{drama_uid[:16]}",
                    )

            background_job_manager.submit("drama_linked", _linked_worker, name=f"追剧联动:{drama_uid}", stoppable=False)

    if (not linked_started) and is_drama:
        _emit_direct_save(task, execution, bind=bind_engine, session_factory=session_factory)
        _try_auto_delete_completed(
            int(getattr(task, "id", 0) or 0),
            execution,
            trigger="manual_run",
            bind=bind_engine,
            session_factory=session_factory,
        )
    return execution_out(execution)


def _append_quality_sections_to_preview(base_preview: str, upgrade_section: str, waiting_section: str) -> str:
    """将完整的洗版升级与等待高画质明细追加到 file_list_preview，避免被前缀截断或模板丢弃。"""
    parts: list[str] = []
    base = str(base_preview or "").strip()
    if base:
        parts.append(base)
    if upgrade_section and upgrade_section not in base:
        parts.append(upgrade_section)
    if waiting_section and waiting_section not in base:
        parts.append(waiting_section)
    return "\n".join(parts)


def _send_drama_run_notification(db: Session, task: Any, execution: Any) -> None:
    """v2.41.4: 统一追剧执行（同步/流式/运行一次）富文本通知，透出片名、新增文件与转存/入库状态。"""
    from app.services.dl302_strm import is_staging_path

    section, should_notify = build_task_section(task, execution)
    ex_status = str(getattr(execution, "status", "") or "success").lower()
    new_files = extract_root_new_files(getattr(execution, "tree_summary", None))
    saved_cnt = max(int(getattr(execution, "saved_count", 0) or 0), len(new_files))
    quality_waiting_cnt = int(getattr(execution, "_quality_waiting_count", 0) or 0)
    tg_markup = build_task_quality_tg_reply_markup(task, execution)
    account_name, sp_raw = execution_destination(task, execution)
    if execution_handoff(db, task, execution, "notify") and ex_status == "success" and quality_waiting_cnt <= 0:
        return
    if not should_notify or (saved_cnt <= 0 and ex_status == "success" and quality_waiting_cnt <= 0):
        return
    ev_key = (
        "drama_saved"
        if (ex_status == "success" and saved_cnt > 0)
        else ("task_done" if (ex_status == "success" and quality_waiting_cnt > 0) else "task_partial")
    )
    tname = str(getattr(task, "taskname", "") or "")
    mt_val = str(getattr(task, "tmdb_media_type", "") or "").lower()
    mt_lbl = "电影" if mt_val == "movie" else ("剧集" if mt_val == "tv" else "追剧")
    ingest_note = "已落转存目录（等待监控整理入库）" if (sp_raw and is_staging_path(sp_raw)) else "已直达媒体库（将自动同步 STRM/刷库）"
    season_episode, detail_preview = summarize_saved_files_for_notify(new_files)
    preview_lines = f"{detail_preview or section[:220]}\n状态：{ingest_note}"
    upgrade_sec, waiting_sec = build_quality_sections(task, execution)
    preview_lines = _append_quality_sections_to_preview(preview_lines, upgrade_sec, waiting_sec)
    send_runtime_async(
        DRAMA_NOTIFY_TITLE,
        section,
        event_key=ev_key,
        ctx={
            "task_name": tname,
            "title_year": tname,
            "season_episode": season_episode,
            "media_type_label": mt_lbl,
            "type": mt_lbl,
            "category": "追剧转存",
            "count": saved_cnt,
            "file_count": saved_cnt,
            "status": ex_status,
            "reason": section,
            "account": account_name,
            "storage_label": account_name or "云盘",
            "save_path": sp_raw,
            "file_list_preview": preview_lines,
        },
        bind=db.get_bind(),
        job_name=f"追剧通知:{tname[:24]}",
        tg_reply_markup=tg_markup,
    )


def _post_process_stream_drama(
    wtask: Task,
    execution: Any,
    *,
    log: ExecutionLog,
    source_tag: str,
    sync_task_uids: list[str] | None,
    notify_in_stream: bool,
    session_factory: Callable[[], Any] | None,
) -> None:
    if str(getattr(wtask, "task_type", "") or "") != "drama":
        return
    if notify_in_stream:
        with _open_short_session(session_factory=session_factory) as ndb:
            try:
                _send_drama_run_notification(ndb, wtask, execution)
                ndb.commit()
            except Exception as exc:
                logger.debug("stream task notify rollback: %s", exc)
                ndb.rollback()
    if should_trigger_linked_sync_for_drama_execution(execution):
        drama_uid, account_id, savepath, changed_relative_dirs = _extract_linked_context(
            wtask, execution, session_factory=session_factory
        )
        if drama_uid and account_id and savepath:
            run_drama_linked_pipeline(
                drama_task_uid=drama_uid,
                drama_task_id=int(getattr(wtask, "id", 0) or 0) or None,
                drama_account_id=int(account_id),
                drama_savepath=savepath,
                changed_relative_dirs=changed_relative_dirs,
                source=source_tag,
                log=log,
                sync_task_uids=sync_task_uids or None,
            )
            return
        if sync_task_uids:
            trigger_sync_tasks_by_sync_uids(list(sync_task_uids), source=source_tag)
            return
    _emit_direct_save(wtask, execution, source_tag=source_tag, session_factory=session_factory)


def _emit_direct_save(task, execution, *, source_tag="drama:direct_save", bind=None, session_factory=None) -> None:
    if _resolve_execution_saved_count(execution) <= 0:
        return
    try:
        from app.services.dl302_strm import is_staging_path
        from app.services.drive_account_lsdir_scan import _build_target_paths
        from app.services.storage_mutation_bus import emit_simple_mutation

        _, account_id, savepath, changed_relative_dirs = _extract_linked_context(
            task, execution, bind=bind, session_factory=session_factory,
        )
        if not savepath or is_staging_path(savepath):
            return
        account_name, _ = execution_destination(task, execution)
        with _open_short_session(bind=bind, session_factory=session_factory) as db:
            if execution_handoff(db, task, execution, "media_refresh"):
                return
            paths = _build_target_paths(savepath, changed_relative_dirs, recursive_savepath=False)
            emit_simple_mutation(
                source="drama:run_all" if source_tag == "drama:run_all" else "drama:direct_save",
                ops=["create"], paths=[path for path, _ in paths], account_id=account_id or 0,
                account_name=account_name, write_through_done=False, db=db,
            )
    except Exception as exc:
        logger.warning("drama direct save mutation bus skipped: %s", exc)


def stream_run_task(
    *,
    task_id: int,
    actor_user_id: int,
    actor_username: str | None,
    client_ip: str | None,
    session_factory: Callable[[], Any] | None = None,
) -> StreamingResponse:
    with _open_short_session(session_factory=session_factory) as adb:
        task = get_task(adb, task_id)
        init_payload = {
            "task_id": int(task.id),
            "taskname": str(task.taskname),
            "started_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }

    def _worker(emit_line: Callable[[str], None], emit_stage: Callable[[str], None], emit_done: Callable[[dict[str, Any]], None]) -> None:
        log = ExecutionLog(emit_line=emit_line, emit_stage=emit_stage)
        try:
            with _open_short_session(session_factory=session_factory) as wdb:
                wtask = get_task(wdb, task_id)
            keep_tree = str(getattr(wtask, "task_type", "") or "") == "drama"
            execution = DramaRunOrchestrator.run_task_unified(
                None,
                wtask,
                entrypoint="stream_run_single",
                log=log,
                keep_runtime_tree=keep_tree,
                repair_banned_after=True,
                audit_actor=audit.user_actor(actor_user_id, actor_username),
                audit_source=audit.SOURCE_MANUAL,
                audit_ip=client_ip,
            )
            snapshot_row_id = int(getattr(execution, "_snapshot_row_id", 0) or 0) or None
            if snapshot_row_id and int(getattr(execution, "id", 0) or 0) > 0:
                try:
                    TaskExecutor(db=None)._attach_snapshot_execution(
                        snapshot_id=snapshot_row_id,
                        execution_id=int(getattr(execution, "id", 0) or 0),
                    )
                except Exception as exc:
                    logger.warning(
                        "快照执行关联回填失败 task_id=%s execution_id=%s snapshot_id=%s err=%s",
                        task_id,
                        int(getattr(execution, "id", 0) or 0),
                        snapshot_row_id,
                        str(exc).strip() or type(exc).__name__,
                    )
            _post_process_stream_drama(
                wtask,
                execution,
                log=log,
                source_tag="api.tasks.run.stream",
                sync_task_uids=None,
                notify_in_stream=True,
                session_factory=session_factory,
            )
            task_deleted, task_deleted_reason = (
                _try_auto_delete_completed(int(task_id), execution, trigger="manual_stream", session_factory=session_factory)
                if keep_tree
                else (False, "")
            )
            if task_deleted:
                log.section("自动清理")
                log.line(f"订阅已完成（{task_deleted_reason}），已按开关自动删除本追剧任务（保留网盘文件与 STRM）")
            emit_done(
                {
                    "status": execution.status,
                    "message": execution.message,
                    "task_deleted": task_deleted,
                    "task_deleted_reason": task_deleted_reason or None,
                    "execution": execution_out(execution).model_dump(mode="json"),
                }
            )
        except Exception as exc:
            message = getattr(exc, "message", None) or str(exc).strip() or type(exc).__name__
            log.section("异常")
            log.line(message)
            emit_done(
                {
                    "status": "failed",
                    "message": message,
                    "execution": {
                        "id": 0,
                        "task_id": task_id,
                        "status": "failed",
                        "started_at": log.started_at.isoformat(),
                        "finished_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "tree_summary": None,
                        "message": message,
                        "stage": log.stage,
                        "run_log": log.render(),
                        "adapter_snapshot": {},
                        "plugins_snapshot": [],
                    },
                }
            )

    return _build_sse_streaming_response(init_payload, _worker)


def _materialize_payload_task(
    payload: TaskCreateIn,
    *,
    session_factory: Callable[[], Any] | None,
) -> tuple[Task, int]:
    task_uid = str(payload.task_uid or "").strip() or f"preview-{uuid.uuid4().hex}"
    existing_task_id = 0
    existing_shareurl_list_json: str | None = None
    existing_task_type: str | None = None
    row = None
    if str(payload.task_uid or "").strip():
        with _open_short_session(session_factory=session_factory) as wdb:
            row = wdb.execute(select(Task).where(Task.task_uid == task_uid)).scalars().first()
            existing_task_id = int(getattr(row, "id", 0) or 0)
            existing_shareurl_list_json = getattr(row, "shareurl_list_json", None) if row is not None else None
            existing_task_type = str(getattr(row, "task_type", "") or "").strip() if row is not None else None

    raw_payload_type = str(payload.task_type or "").strip()
    eff_task_type = (
        existing_task_type
        if (existing_task_id > 0 and existing_task_type and raw_payload_type in ("", "generic"))
        else (raw_payload_type or "generic")
    )
    wtask = Task(
        task_uid=task_uid,
        task_type=eff_task_type,
        taskname=str(payload.taskname or ""),
        shareurl=str(payload.shareurl or ""),
        savepath=str(payload.savepath or ""),
        pattern=(str(payload.pattern) if payload.pattern is not None else None),
        replace=(str(payload.replace) if payload.replace is not None else None),
        enddate=(str(payload.enddate) if payload.enddate is not None else None),
        ignore_extension=bool(payload.ignore_extension),
        sort_index=(int(payload.sort_index) if payload.sort_index is not None else None),
        startfid=(str(payload.startfid) if payload.startfid is not None else None),
        account_name=(str(payload.account_name) if payload.account_name is not None else None),
        update_subdir=(str(payload.update_subdir) if payload.update_subdir is not None else None),
        tmdb_id=(int(payload.tmdb_id) if payload.tmdb_id is not None else None),
        tmdb_media_type=(str(payload.tmdb_media_type) if payload.tmdb_media_type is not None else None),
        enabled=True,
        addition_json=json.dumps(payload.addition or {}, ensure_ascii=False),
        extra_json=json.dumps(payload.extra or {}, ensure_ascii=False),
    )
    payload_shareurls = [str(x or "").strip() for x in (getattr(payload, "shareurls", None) or []) if str(x or "").strip()]
    if drama_runner(payload.extra or {}).selected:
        if not wtask.shareurl and payload_shareurls:
            wtask.shareurl = payload_shareurls[0]
        wtask.shareurl_list_json = json.dumps([_new_share_link(wtask.shareurl)] if wtask.shareurl else [])
    elif payload_shareurls:
        if not str(wtask.shareurl or "").strip():
            wtask.shareurl = payload_shareurls[0]
        wtask.shareurl_list_json = json.dumps([_new_share_link(u) for u in payload_shareurls], ensure_ascii=False)
    elif existing_shareurl_list_json:
        wtask.shareurl_list_json = existing_shareurl_list_json
    wtask.id = existing_task_id
    if row is not None and wtask.task_type == "drama" and wtask.shareurl == row.shareurl:
        # “运行一次”仅临时覆盖日程。保留已保存任务的封禁状态、集组和并发核验依据。
        if not drama_runner(payload.extra or {}).selected:
            wtask.shareurl_ban = row.shareurl_ban
        wtask.episode_order_mode, wtask.tmdb_episode_group_id = row.episode_order_mode, row.tmdb_episode_group_id
        wtask.created_at, wtask.updated_at = row.created_at, row.updated_at
        if wtask.account_name == row.account_name and wtask.savepath == row.savepath:
            wtask.transferred_history_json = row.transferred_history_json
    if wtask.account_name and wtask.shareurl:
        from app.services.tasks import _check_share_account

        with _open_short_session(session_factory=session_factory) as db:
            _check_share_account(db, wtask.account_name, wtask.shareurl)
    return wtask, existing_task_id


def stream_run_task_by_payload(
    *,
    payload: TaskCreateIn,
    actor_user_id: int,
    actor_username: str | None,
    client_ip: str | None,
    user_agent: str | None,
    session_factory: Callable[[], Any] | None = None,
) -> StreamingResponse:
    is_run_once = bool(str(payload.task_uid or "").strip())
    init_payload = {
        "task_id": 0,
        "taskname": str(payload.taskname),
        "started_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "preview": True,
    }
    if not is_run_once:
        with _open_short_session(session_factory=session_factory) as adb:
            audit.write_audit_log(
                adb,
                actor_user_id=actor_user_id,
                action="task.run.preview_stream",
                target_type="task",
                target_id="0",
                ip=client_ip,
                user_agent=user_agent,
                success=True,
                detail=str(payload.taskname or ""),
            )
            adb.commit()

    def _worker(emit_line: Callable[[str], None], emit_stage: Callable[[str], None], emit_done: Callable[[dict[str, Any]], None]) -> None:
        log = ExecutionLog(emit_line=emit_line, emit_stage=emit_stage)
        try:
            wtask, existing_task_id = _materialize_payload_task(payload, session_factory=session_factory)
            keep_tree = str(getattr(wtask, "task_type", "") or "") == "drama"
            execution = DramaRunOrchestrator.run_task_unified(
                None,
                wtask,
                entrypoint="run_once",
                log=log,
                keep_runtime_tree=keep_tree,
                persist_execution=bool(existing_task_id > 0),
                repair_banned_after=bool(existing_task_id > 0 and not drama_runner(payload.extra or {}).selected),
                audit_enabled=is_run_once,
                audit_actor=audit.user_actor(actor_user_id, actor_username),
                audit_source=audit.SOURCE_MANUAL,
                audit_ip=client_ip,
            )
            payload_sync_uids = [str(u) for u in (getattr(payload, "sync_task_uids", None) or []) if str(u or "").strip()]
            _post_process_stream_drama(
                wtask,
                execution,
                log=log,
                source_tag="api.tasks.run.stream.preview",
                sync_task_uids=payload_sync_uids or None,
                # v2.41.4: 真实已保存追剧任务通过「运行一次」执行时必须正常推送转存通知（仅临时未保存预览才静默）
                notify_in_stream=bool(existing_task_id > 0),
                session_factory=session_factory,
            )
            task_deleted, task_deleted_reason = (False, "")
            if existing_task_id > 0 and str(getattr(wtask, "task_type", "") or "") == "drama":
                task_deleted, task_deleted_reason = _try_auto_delete_completed(
                    int(existing_task_id),
                    execution,
                    trigger="manual_run_stream",
                    session_factory=session_factory,
                )
                if task_deleted:
                    log.section("自动清理")
                    log.line(f"订阅已完成（{task_deleted_reason}），已按开关自动删除本追剧任务（保留网盘文件与 STRM）")
            emit_done(
                {
                    "status": execution.status,
                    "message": execution.message,
                    "task_deleted": task_deleted,
                    "task_deleted_reason": task_deleted_reason or None,
                    "execution": execution_out(execution).model_dump(mode="json"),
                }
            )
        except Exception as exc:
            message = getattr(exc, "message", None) or str(exc).strip() or type(exc).__name__
            log.section("异常")
            log.line(message)
            emit_done(
                {
                    "status": "failed",
                    "message": message,
                    "execution": {
                        "id": 0,
                        "task_id": 0,
                        "status": "failed",
                        "started_at": log.started_at.isoformat(),
                        "finished_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "tree_summary": None,
                        "message": message,
                        "stage": log.stage,
                        "run_log": log.render(),
                        "adapter_snapshot": {},
                        "plugins_snapshot": [],
                    },
                }
            )

    return _build_sse_streaming_response(init_payload, _worker)
