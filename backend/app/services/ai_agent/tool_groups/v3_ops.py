"""Routing, runtime, workflow and replica tools for the shared agent approval loop."""
from __future__ import annotations

from datetime import datetime, timedelta
from importlib import import_module
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError, model_validator
from sqlalchemy import select

from app.core.errors import not_found
from app.core.net_safety import mask_secrets, scrub_sensitive_text
from app.core.permissions import DRIVE_ACCOUNT_READ, DRIVE_ACCOUNT_WRITE, TASK_READ, TASK_RUN
from app.models.workflow import WorkflowDefinition, WorkflowRun
from app.services import audit, core_client
from app.services.ai_agent.tool_groups.common import AgentToolSpec


class _Args(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class _Routing(_Args):
    drive_type: str = ""
    include_cleanup_history: bool = True
    history_limit: int = Field(5, ge=1, le=20)


class _Runtime(_Args):
    refresh_memory: bool = False
    horizon_hours: int = Field(24, ge=1, le=168)


class _Workflows(_Args):
    enabled_only: bool = False
    limit: int = Field(20, ge=1, le=50)


class _Trigger(_Args):
    workflow_id: PositiveInt
    reason: str = Field("", max_length=120)


class _Cleanup(_Args):
    scope: Literal["sub_player_lru", "cas_replica_gc", "cas_replica"] = "cas_replica_gc"
    dry_run: bool = True
    target_account_ids: list[PositiveInt] = Field(default_factory=list, min_length=1)
    cold_unplayed_days: int | None = Field(None, ge=7, le=3650)

    @model_validator(mode="after")
    def check_filters(self):
        if "cold_unplayed_days" in self.model_fields_set and self.cold_unplayed_days is None:
            raise ValueError("请指定有效的未播放天数")
        if self.scope == "sub_player_lru" and (self.target_account_ids or self.cold_unplayed_days):
            raise ValueError("子号清理不支持限定账号或天数")
        return self


def _safe(value: Any) -> Any:
    if isinstance(value, str):
        return scrub_sensitive_text(mask_secrets(value))
    if isinstance(value, list):
        return [_safe(item) for item in value]
    if isinstance(value, dict):
        return {key: _safe(item) for key, item in value.items()}
    return value


def _pick(row, *fields):
    return {key: row[key] for key in fields if key in row and not isinstance(row[key], (dict, list))}


def _community_rules():
    try:
        bundle = import_module("app.services.community_rules_bundle")
        rules = bundle.get_compiled_community_rules()
    except ImportError:
        return {"available": False}
    return {"available": True, "version": rules.version, "alias_count": len(rules.aliases)}


def _routing(db, _current, args: _Routing):
    from app.services.routing_orchestration import get_routing_workbench_state
    from app.services.routing_v2.replica_cleanup_history import list_replica_cleanup_history

    drive = args.drive_type.strip().lower()
    state = get_routing_workbench_state(db)
    accounts, cooldowns = [], []
    for row in state["accounts"]:
        if drive and row["drive_type"] != drive:
            continue
        account = _pick(row, "id", "name", "drive_type", "enabled", "account_role", "master_account_id",
                        "effective_master_policy", "active_strict_leases", "risk_frozen", "risk_freeze_remaining_sec")
        account["master_account_ids"] = [i for i in row["master_account_ids"] if type(i) is int]
        accounts.append(account)
        remaining = max([row["risk_freeze_remaining_sec"]] +
                        [lease["cooldown_remaining_sec"] for lease in row["cooldown_leases"]])
        if remaining > 0:
            cooldowns.append({"account_id": row["id"], "remaining_sec": remaining})
    warnings = [w for w in state["readiness_summary"]["warnings"] if isinstance(w, str)]
    if not state["go_snapshot_synced"]:
        warnings.append("分流配置尚未同步到数据面")
    result = dict(ok=True, accounts=accounts, cooldowns=cooldowns, health_warnings=warnings,
                  authority_source=state["authority_source"])
    if args.include_cleanup_history:
        history = list_replica_cleanup_history(db, drive_type=drive, limit=args.history_limit)
        result["cleanup_history"] = {
            "total_items": history["total_items"], "total_freed_bytes": history["total_freed_bytes"],
            "runs": [_pick(r, "ts", "evicted_count", "freed_bytes", "skipped_hot", "skipped_protected")
                     for r in history["runs"][:args.history_limit]],
            "items": [_pick(r, "ts", "drive_type", "account_id", "freed_bytes", "reason") for r in history["items"]],
        }
    return result


def _runtime(db, _current, args: _Runtime):
    from app.services import runtime_memory_profile as memory
    from app.services.background_jobs import background_job_manager
    from app.services.scheduler_calendar import build_scheduler_calendar

    profile = memory._report(memory._read_mode(db), force=args.refresh_memory)
    stats = background_job_manager.stats()
    running = [
        _pick(job, "namespace", "name", "stage", "done", "total", "started_at")
        for ns, counts in stats["namespaces"].items() if counts["running"]
        for job in background_job_manager.list_jobs(ns, limit=200)
        if job["status"] == "running" and not job["finished"]
    ]
    calendar = build_scheduler_calendar(db, hours=args.horizon_hours)
    start = datetime.fromisoformat(calendar["generated_at"])
    end = start + timedelta(hours=args.horizon_hours)
    jobs = [_pick(job, "id", "name", "next_run_time") for job in calendar["jobs"]
            if job["enabled"] and job["next_run_time"] and start <= datetime.fromisoformat(job["next_run_time"]) <= end]
    jobs.sort(key=lambda job: job["next_run_time"])
    return dict(ok=True, memory=profile.model_dump(), community_rules=_community_rules(),
                running_total=stats["running_total"], running_jobs=running,
                calendar=dict(hours=calendar["hours"], conflict_count=calendar["conflict_count"],
                              total_upcoming=len(jobs), jobs=jobs[:50]))


def _workflows(db, _current, args: _Workflows):
    wf, run = WorkflowDefinition, WorkflowRun
    latest = (select(run.id).where(run.workflow_id == wf.id).order_by(run.started_at.desc(), run.id.desc())
              .correlate(wf).limit(1).scalar_subquery())
    query = (select(wf.id, wf.name, wf.enabled, wf.trigger_type, wf.steps_json,
                    run.id.label("run_id"), run.status, run.duration_ms, run.trigger_source)
             .outerjoin(run, run.id == latest).order_by(wf.updated_at.desc(), wf.id.desc()).limit(args.limit))
    if args.enabled_only:
        query = query.where(wf.enabled.is_(True))
    items = []
    for row in db.execute(query).mappings():
        item = _pick(row, "id", "name", "enabled", "trigger_type")
        # Never serialize trigger settings, node configs, errors or step results.
        steps = json.loads(row["steps_json"])
        item["steps"] = [_pick(step, "type", "enabled") for step in steps if isinstance(step, dict)]
        item["last_run"] = _pick(row, "run_id", "status", "duration_ms", "trigger_source") if row["run_id"] else None
        items.append(item)
    return {"ok": True, "workflows": items}


def _trigger(db, current, args: _Trigger):
    from app.services import workflow_engine

    if db.scalar(select(WorkflowDefinition.id).where(WorkflowDefinition.id == args.workflow_id)) is None:
        raise not_found("WORKFLOW_NOT_FOUND", "工作流不存在")
    actor = audit.user_actor(current.user.id, current.user.username)
    db.commit()
    started = workflow_engine.run_workflow(args.workflow_id, trigger_source="ai_agent")
    audit.audit_log(db, actor=actor, action="ai_agent.trigger_visual_workflow", source="ai_agent",
                    target_type="workflow", target_id=args.workflow_id, summary=f"已提交工作流，运行编号 {started.run_id}",
                    detail=_safe(args.reason))
    db.commit()
    return {"ok": True, "workflow_id": args.workflow_id, "run_id": started.run_id, "job_id": started.job_id}


def _inventory(scope, ids):
    """Older bridges expose inventory but cannot predict eligible deletions."""
    if scope == "sub_player_lru":
        stats = core_client.get_multi_account_topology_stats()
        summary = _pick(stats, "sub_player_count", "total_active_replicas", "total_replica_bytes")
    else:
        stats = core_client.list_cas_assets(limit=1)
        assets = stats["summary"]
        summary = {} if ids else _pick(assets, "total_manifests", "multi_source_count", "orphan_count")
        summary["replica_accounts"] = [
            _pick(row, "account_id", "drive_type", "count", "total_bytes")
            for row in assets["replica_accounts"] if not ids or row["account_id"] in ids
        ]
    return dict(ok=stats.get("ok", True) and stats.get("available", True), inventory_only=True, summary=summary,
                message="当前版本仅提供库存统计，未评估可清理数量，未删除任何副本。")


def _run_cleanup(args: _Cleanup, bind):
    if core_client.get_core_mode() == "absent":
        return {"ok": False, "available": False}
    if args.scope == "sub_player_lru":
        runner = getattr(core_client, "run_sub_player_lru_cleanup", None)
        if runner:
            return runner(dry_run=args.dry_run)
        # The synchronous bridge has no dry-run argument and always mutates.
        if args.dry_run:
            return _inventory(args.scope, [])
        return core_client.run_playback_replica_lru_cleanup_sync()

    try:
        gc = import_module("app.services.cas_replica_gc")
    except ModuleNotFoundError as exc:
        if exc.name != "app.services.cas_replica_gc":
            raise
        if args.dry_run:
            return _inventory(args.scope, args.target_account_ids)
        return {"ok": False, "available": False}
    return gc.run_cas_replica_gc(
        dry_run=args.dry_run, target_account_ids=args.target_account_ids or None,
        override_cold_days=args.cold_unplayed_days, trigger="ai_agent", session_bind=bind,
    )


def _cleanup(db, current, args: _Cleanup):
    actor = audit.user_actor(current.user.id, current.user.username)
    bind = db.get_bind()
    db.commit()
    raw = _run_cleanup(args, bind)
    result = _pick(raw, "ok", "available", "skipped", "evicted_count", "deleted_count", "failed_count",
                   "freed_bytes", "candidate_count", "reclaimable_bytes", "dormant_count", "skipped_protected",
                   "skipped_hot", "skipped_disabled", "skipped_lease", "skipped_unmanaged",
                   "skipped_blocked", "skipped_unresurrectable", "blocked_unsafe_drives")
    result.update(scope=args.scope, dry_run=args.dry_run)
    if raw.get("inventory_only"):
        result.update(inventory_only=True, summary=raw["summary"], message=raw["message"])
    if raw.get("skipped") and raw.get("reason") == "pro_required":
        result.update(ok=False, error="CAS 冷门副本自动回收属于 Pro 进阶能力，请在『设置 → 授权与版本』激活授权后使用")
    elif raw.get("ok") is not True:
        result.update(ok=False, error="副本服务不可用，未执行清理。" if raw.get("available") is False else "副本清理未完成")
    if not args.dry_run:
        audit.audit_log(db, actor=actor, action="ai_agent.cleanup_cas_or_replica_cache", source="ai_agent",
                        target_type=args.scope, summary=f"副本清理 {args.scope}", success=result["ok"],
                        detail=args.model_dump_json(exclude_unset=True))
        db.commit()
    return result


def _approval(args):
    # The shared approval table stores titles and summaries in clear text.
    try:
        options = _Cleanup.model_validate(args)
    except ValidationError:
        return "清理副本缓存", "参数无效，即使批准也不会执行清理。"
    accounts = ", ".join(map(str, options.target_account_ids)) or "全部适用账号"
    days = options.cold_unplayed_days or "按配置"
    mode = "仅预演" if options.dry_run else "将删除符合条件的缓存副本"
    return "清理副本缓存", f"{mode}。范围 {options.scope}，账号 {accounts}，未播放天数 {days}。"


def _trigger_approval(args):
    try:
        options = _Trigger.model_validate(args)
    except ValidationError:
        return "运行工作流", "工作流参数无效，无法执行。"
    return "运行工作流", f"将异步运行工作流 #{options.workflow_id}。{_safe(options.reason)}"


def _tool(name, category, label, description, risk, permission, schema, handler, **kwargs):
    def invoke(db, current, arguments):
        try:
            options = schema.model_validate(arguments)
        except ValidationError:
            # Pydantic's error text includes raw input, including unexpected credentials.
            return {"ok": False, "error": "工具参数无效，请核对字段、类型及取值范围。"}
        return _safe(handler(db, current, options))

    labels = {"strm_playback": "STRM 与 302 播放", "system_drive": "系统与网盘运维", "tasks_workflow": "任务与工作流"}
    return AgentToolSpec(name=name, category=category, category_label=labels[category], label=label,
                         description=description, default_risk=risk, required_permission=permission,
                         parameters=schema.model_json_schema(), handler=invoke, **kwargs)


def build_v3_ops_tools() -> list[AgentToolSpec]:
    return [
        _tool("inspect_routing_and_cooldowns", "strm_playback", "检查分流与冷却",
              "按网盘类型查看主子号拓扑、剩余冷却秒数、健康告警及近期清理摘要。", "read", DRIVE_ACCOUNT_READ,
              _Routing, _routing),
        _tool("inspect_runtime_and_schedule", "system_drive", "查看运行状态与计划",
              "查看进程 RSS、运行中的后台作业及未来指定小时内的计划任务。", "read", TASK_READ, _Runtime, _runtime),
        _tool("list_visual_workflows", "tasks_workflow", "列出可视化工作流",
              "查看工作流步骤类型和最近一次运行的状态、耗时及触发方式。", "read", TASK_READ, _Workflows, _workflows),
        _tool("trigger_visual_workflow", "tasks_workflow", "运行可视化工作流",
              "按工作流编号异步运行，原因中请勿填写敏感信息。", "medium", TASK_RUN, _Trigger, _trigger,
              summary_builder=_trigger_approval),
        _tool("cleanup_cas_or_replica_cache", "strm_playback", "清理副本缓存",
              "清理子号缓存或 /cas（含 _legacy_casx）冷副本。账号和天数仅适用于 CAS。"
              "请显式传 dry_run=true 预演，实际清理必须人工批准。", "high", DRIVE_ACCOUNT_WRITE, _Cleanup, _cleanup,
              risk_resolver=lambda args: "read" if args.get("dry_run") is True else "high", summary_builder=_approval),
    ]
