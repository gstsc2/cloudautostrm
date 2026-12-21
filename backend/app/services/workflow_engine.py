"""Persist workflow progress between synchronous service calls. No worker waits on another job."""
from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import threading
import time

from sqlalchemy import select

from app.core.errors import ApiError, bad_request, conflict, not_found
from app.db.session import session_scope
from app.models import WorkflowDefinition, WorkflowRun
from app.schemas.workflow import (
    PRESETS, _LEGACY_PRESET_MAP, WorkflowCreate, WorkflowDefinitionOut, WorkflowRunOut, WorkflowStarted, WorkflowUpdate,
    WorkflowStepTrialOut, scrub, workflow_cron_trigger,
)
from app.services import audit, workflow_actions as actions
from app.services.background_jobs import background_job_manager

logger = logging.getLogger(__name__)
_LOCK = threading.RLock()
_ACTIVE_EVENT_TYPES: set[str] | None = None
_IN_WORKFLOW = ContextVar("in_workflow", default=False)
_LAST_TRIAL_MS = 0


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def in_workflow() -> bool:
    return _IN_WORKFLOW.get()


def _definition(db, workflow_id):
    row = db.get(WorkflowDefinition, workflow_id, with_for_update=True)
    if not row:
        raise not_found("WORKFLOW_NOT_FOUND", "工作流不存在")
    return row


def _ensure_idle(db, workflow_id):
    if db.scalar(select(WorkflowRun.id).where(WorkflowRun.workflow_id == workflow_id, WorkflowRun.status == "running")):
        raise conflict("WORKFLOW_ALREADY_RUNNING", "工作流正在运行")


def list_workflows():
    with session_scope(auto_commit=False) as db:
        return [WorkflowDefinitionOut.from_row(row) for row in db.scalars(select(WorkflowDefinition).order_by(WorkflowDefinition.id))]


def _reload():
    global _ACTIVE_EVENT_TYPES
    _ACTIVE_EVENT_TYPES = None
    from app.extensions.runtime.task_scheduler import task_scheduler_manager
    if task_scheduler_manager.scheduler is not None:
        sync_workflow_cron_jobs(task_scheduler_manager.scheduler)


def save_workflow(payload: WorkflowCreate | WorkflowUpdate, workflow_id=None, *, preset_key=None, actor=None, ip=None):
    with _LOCK:
        with session_scope() as db:
            if workflow_id is None:
                action = "workflow.create"
                row = WorkflowDefinition(preset_key=preset_key)
                db.add(row)
            else:
                row = _definition(db, workflow_id)
                action = "workflow.toggle" if payload.model_fields_set == {"enabled"} else "workflow.update"
                payload = payload.merge(WorkflowDefinitionOut.from_row(row))
            row.name, row.description, row.enabled = payload.name, payload.description, payload.enabled
            row.trigger_type = payload.trigger_type
            row.trigger_config_json = json.dumps(payload.trigger_config, ensure_ascii=False)
            row.steps_json = json.dumps([s.model_dump() for s in payload.steps], ensure_ascii=False)
            db.flush()
            result = WorkflowDefinitionOut.from_row(row)
            audit.audit_log(db, actor=actor, action=action, target_type="workflow", target_id=row.id,
                            target_name=row.name, enabled=row.enabled, ip=ip)
        _reload()
        return result


def create_from_preset(payload, *, actor=None, ip=None):
    preset = _LEGACY_PRESET_MAP.get(payload.preset_key) or next(
        (item for item in PRESETS if item.preset_key == payload.preset_key), None)
    if not preset:
        raise bad_request("WORKFLOW_MODULE_INVALID", "工作流模板不存在")
    return save_workflow(preset.model_copy(update={"enabled": payload.enabled}),
                         preset_key=preset.preset_key, actor=actor, ip=ip)


def delete_workflow(workflow_id, *, actor=None, ip=None):
    with _LOCK:
        with session_scope() as db:
            row = _definition(db, workflow_id)
            _ensure_idle(db, workflow_id)
            audit.audit_log(db, actor=actor, action="workflow.delete", target_type="workflow",
                            target_id=row.id, target_name=row.name, ip=ip)
            db.delete(row)
        _reload()
    return {"ok": True}


def list_runs(workflow_id=None, limit=30):
    stmt = select(WorkflowRun).order_by(WorkflowRun.id.desc()).limit(limit)
    if workflow_id is not None:
        stmt = stmt.where(WorkflowRun.workflow_id == workflow_id)
    with session_scope(auto_commit=False) as db:
        return [WorkflowRunOut.from_row(row) for row in db.scalars(stmt)]


def get_run(run_id):
    with session_scope(auto_commit=False) as db:
        row = db.get(WorkflowRun, run_id)
        if not row:
            raise not_found("WORKFLOW_RUN_NOT_FOUND", "执行记录不存在")
        return WorkflowRunOut.from_row(row)


def _finish(db, run, results, status, error=None):
    for item in results:
        if item["status"] in ("pending", "running"):
            item["status"] = "cancelled" if status == "cancelled" else "skipped"
    run.step_results_json = json.dumps(results, ensure_ascii=False)
    run.status, run.finished_at = status, _now()
    run.duration_ms = max(0, min(2147483647, int((run.finished_at - run.started_at).total_seconds() * 1000)))
    run.error_message = scrub(error) if error else None
    defn = db.get(WorkflowDefinition, run.workflow_id)
    if defn is not None:
        defn.last_run_status = status


def recover_running_workflow_runs_on_startup(db):
    global _ACTIVE_EVENT_TYPES
    _ACTIVE_EVENT_TYPES = None
    rows = db.scalars(select(WorkflowRun).where(WorkflowRun.status == "running")).all()
    for run in rows:
        _finish(db, run, json.loads(run.step_results_json), "cancelled", "服务重启，执行已中断")
    return len(rows)


def _persist(run_id, results, status=None, error=None):
    with session_scope() as db:
        run = db.get(WorkflowRun, run_id)
        if run and run.status == "running":
            if status:
                _finish(db, run, results, status, error)
            else:
                run.step_results_json = json.dumps(results, ensure_ascii=False)


def cancel_workflow_run(run_id):
    with _LOCK:
        if get_run(run_id).status != "running":
            return {"ok": True, "run_id": run_id}
        background_job_manager.cancel("workflow_run", f"wf-run-{run_id}")
    actions.cancel_action(run_id)
    return {"ok": True, "run_id": run_id}


def run_workflow(workflow_id, trigger_source="manual", ctx=None):
    source = scrub(trigger_source)[:64]
    with _LOCK:
        reservation = _reserve(workflow_id, source)
        if reservation is None:
            return None
        return _submit(*reservation, source, ctx)


def _reserve(workflow_id, source):
    with session_scope() as db:
        row = _definition(db, workflow_id)
        if not row.enabled:
            raise bad_request("WORKFLOW_DISABLED", "工作流已停用")
        _ensure_idle(db, workflow_id)
        wf = WorkflowDefinitionOut.from_row(row)
        now = _now()
        if source.startswith("event:"):
            if wf.trigger_type != "event" or source != "event:" + wf.trigger_config["event_type"]:
                return None
            if row.last_run_at and (now - row.last_run_at).total_seconds() < wf.trigger_config["cooldown_sec"]:
                return None
        if source == "cron" and wf.trigger_type != "cron":
            return None
        results = [dict(id=scrub(s.id), name=scrub(s.name), type=s.type, status="pending", duration_ms=0) for s in wf.steps]
        run = WorkflowRun(workflow_id=workflow_id, trigger_source=source, started_at=now,
                          step_results_json=json.dumps(results, ensure_ascii=False))
        db.add(run)
        row.last_run_status, row.last_run_at = "running", now
        db.flush()
        return run.id, wf, results


def _submit(run_id, wf, results, source, ctx):
    workflow_id = wf.id
    cancel_event = threading.Event()
    context = actions.build_initial_context(wf.name, source, ctx)
    try:
        job = background_job_manager.submit(
            "workflow_run", lambda job: _execute(run_id, wf.steps, results, context, cancel_event),
            name=context["workflow_name"], job_id=f"wf-run-{run_id}", dedup_key=f"wf:{workflow_id}",
            max_concurrency=2, cancel_event=cancel_event, on_duplicate="raise",
            duplicate_exc_factory=lambda _: conflict("WORKFLOW_ALREADY_RUNNING", "工作流正在运行"),
            on_cancel=lambda: _persist(run_id, results, "cancelled"),
        )
    except Exception as exc:
        _persist(run_id, results, "failed", exc)
        raise
    return WorkflowStarted(run_id=run_id, job_id=job["job_id"])


def _action_error(exc):
    message = scrub(exc.message if isinstance(exc, ApiError) else exc)
    if any("\u4e00" <= c <= "\u9fff" for c in message):
        return message
    logger.warning("工作流步骤异常：%s", scrub(exc))
    return "步骤执行失败，请查看对应模块的运行记录"


def _execute(run_id, steps, results, ctx, cancel):
    status, error = "success", None
    token = _IN_WORKFLOW.set(True)
    try:
        for step, item in zip(steps, results):
            if cancel.is_set():
                break
            if not step.enabled:
                item["status"] = "skipped"
                continue
            item["status"] = "running"
            _persist(run_id, results)
            if cancel.is_set():
                break
            start = time.monotonic()
            try:
                item["status"] = actions.run_action(step.type, step.config, ctx, cancel, run_id)
                item["summary"] = scrub(ctx["summary"])
                if step.type == "condition_gate" and not ctx["gate_passed"]:
                    break
            except Exception as exc:
                error = _action_error(exc)
                item.update(status="failed", error_message=error, summary=error)
                status = "partial" if step.on_error == "continue" else "failed"
                if status == "failed":
                    break
            finally:
                item["metrics"] = _metrics(ctx)
                item["duration_ms"] = int((time.monotonic() - start) * 1000)
                if cancel.is_set():
                    item.update(status="cancelled", summary="已取消")
    except Exception as exc:
        status, error = "failed", _action_error(exc)
    finally:
        _IN_WORKFLOW.reset(token)
    if cancel.is_set():
        status = "cancelled"
    _persist(run_id, results, status, error)
    return dict(ok=status != "failed", status=status, run_id=run_id, error=error)


def _metrics(ctx):
    return {k: v for k, v in ctx.items() if isinstance(v, int) and k != "account_id"}


def _trial(job, payload):
    token = _IN_WORKFLOW.set(True)
    try:
        step = payload.step
        ctx = actions.build_initial_context("单步试跑", "trial", payload.mock_metrics)
        if not step.enabled:
            return dict(status="skipped", summary="步骤已停用", metrics=_metrics(ctx))
        status = actions.run_action(step.type, step.config, ctx, job.cancel_event, job.job_id)
        return dict(status=status, summary=scrub(ctx["summary"]), metrics=_metrics(ctx))
    except Exception as exc:
        return dict(ok=False, status="failed", summary="试跑失败", error=_action_error(exc))
    finally:
        _IN_WORKFLOW.reset(token)


def start_trial_step(payload, uid):
    global _LAST_TRIAL_MS
    with _LOCK:
        _LAST_TRIAL_MS = max(time.time_ns() // 1_000_000, _LAST_TRIAL_MS + 1)
        job_id = f"wf-trial-{uid}-{_LAST_TRIAL_MS}"
        background_job_manager.submit(
            "workflow_run", lambda job: _trial(job, payload), name="工作流单步试跑",
            job_id=job_id, dedup_key=f"wf-trial:{uid}", max_concurrency=1, cancel_event=threading.Event(),
            on_duplicate="raise", duplicate_exc_factory=lambda _: conflict("WORKFLOW_ALREADY_RUNNING", "已有步骤正在试跑"),
            on_cancel=lambda: actions.cancel_action(job_id),
        )
    return dict(ok=True, job_id=job_id, status="running")


def get_trial_step(job_id, uid):
    job = background_job_manager.get("workflow_run", job_id) if job_id.startswith(f"wf-trial-{uid}-") else None
    if not job:
        raise not_found("WORKFLOW_RUN_NOT_FOUND", "试跑记录不存在")
    result = job["result"] or {}
    if job["status"] == "cancelled" or job["cancel_requested"]:
        status, summary = "cancelled", "已取消"
    elif not job["finished"]:
        status, summary = "running", "正在试跑"
    else:
        status, summary = result.get("status", "failed"), result.get("summary", "试跑失败")
    return WorkflowStepTrialOut(job_id=job_id, status=status, duration_ms=job["duration_ms"] or 0,
                                summary=scrub(summary), error_message=scrub(job["error"]) if job["error"] else None,
                                metrics=result.get("metrics", {}))


def cancel_trial_step(job_id, uid):
    if get_trial_step(job_id, uid).status == "running":
        background_job_manager.cancel("workflow_run", job_id)
        actions.cancel_action(job_id)
    return dict(ok=True, job_id=job_id)


def _trigger(workflow_id, source, ctx=None):
    try:
        return run_workflow(workflow_id, source, ctx) is not None
    except ApiError as exc:
        logger.debug("Workflow %d skipped: %s", workflow_id, exc.code)
    except Exception as exc:
        logger.warning("Workflow %d dispatch failed: %s", workflow_id, scrub(exc))
    return False


def _enabled(kind):
    with session_scope(auto_commit=False) as db:
        return {wid: json.loads(config) for wid, config in db.execute(
            select(WorkflowDefinition.id, WorkflowDefinition.trigger_config_json).where(
                WorkflowDefinition.trigger_type == kind, WorkflowDefinition.enabled.is_(True)))}


def is_event_subscribed(event_type: str) -> bool:
    global _ACTIVE_EVENT_TYPES
    active = _ACTIVE_EVENT_TYPES
    if active is None:
        with _LOCK:
            if _ACTIVE_EVENT_TYPES is None:
                _ACTIVE_EVENT_TYPES = {cfg["event_type"] for cfg in _enabled("event").values()}
            active = _ACTIVE_EVENT_TYPES
    return event_type in active


def emit_workflow_event(event_type, ctx, *, ephemeral=False):
    """提交后的可选联动不得改变业务操作的结果。"""
    try:
        if not is_event_subscribed(event_type) or in_workflow():
            return
        if ephemeral:
            background_job_manager.submit_ephemeral(lambda: dispatch_workflow_event(event_type, ctx), name="工作流事件")
        else:
            dispatch_workflow_event(event_type, ctx)
    except Exception as exc:
        logger.warning("工作流事件分发失败：%s", scrub(exc))


def dispatch_workflow_event(event_type, ctx):
    if in_workflow() or any(str(ctx.get(key, "")).startswith("workflow") for key in ("trigger", "trigger_source")):
        return 0
    if not is_event_subscribed(event_type):
        return 0
    events = _enabled("event")
    return sum(_trigger(wid, "event:" + event_type, ctx) for wid, cfg in events.items() if cfg["event_type"] == event_type)


def sync_workflow_cron_jobs(scheduler):
    with _LOCK:
        wanted = {f"workflow_cron:{wid}": (wid, cfg) for wid, cfg in _enabled("cron").items()}
        for job in scheduler.get_jobs():
            if job.id.startswith("workflow_cron:") and job.id not in wanted:
                scheduler.remove_job(job.id)
        for job_id, (wid, cfg) in wanted.items():
            scheduler.add_job(_trigger, trigger=workflow_cron_trigger(cfg), id=job_id, args=[wid, "cron"],
                              replace_existing=True, max_instances=1, coalesce=True, misfire_grace_time=300)
