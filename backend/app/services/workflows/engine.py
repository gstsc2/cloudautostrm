"""工作流编排执行引擎：校验、并发互斥、协同停止、分步执行、追剧钩子触发与 Cron 调度加载。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
import threading
import time
from typing import Any
import uuid

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.errors import bad_request
from app.db.session import SessionLocal, is_lock_error, with_db_retry
from app.services.write_gate import run_in_write_gate, write_gate
from app.models.workflow import WORKFLOW_ON_FAILURE, WORKFLOW_TRIGGER_TYPES, Workflow, WorkflowRun, WorkflowRunStep
from app.models.workflow_lock import WorkflowTaskLock
from app.services import operation_logs, quota_scheduler, task_heartbeat
from app.services.workflows.modules import MODULE_HANDLERS, VALID_MODULE_KEYS, WORKFLOW_MODULES_META

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_ACTIVE_WORKFLOWS: dict[int, threading.Event] = {}
_DEFAULT_LOCK_TTL_SECONDS = 7200.0
_RUN_CHAIN_LOCAL = threading.local()
_MODULE_LABELS = {m["key"]: m["label"] for m in WORKFLOW_MODULES_META}

WORKFLOW_MAX_STEPS = 20
WORKFLOW_MAX_CHAIN_DEPTH = 3
WORKFLOW_MIN_CRON_INTERVAL_SECONDS = 300
_CLOUD_API_MODULES = {"drama_tasks", "sync_tasks", "monitor_organize", "refresh_cache"}
_INT_LIST_KEYS = {"task_ids", "sync_task_ids", "account_ids", "target_ids"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _lock_owner() -> str:
    return f"pid:{os.getpid()}:tid:{threading.get_ident()}"[:64]


def _db_get_active_lock(db: Session, workflow_id: int) -> WorkflowTaskLock | None:
    try:
        row = db.get(WorkflowTaskLock, int(workflow_id))
    except Exception:
        return None
    if row is None:
        return None
    if float(row.expires_at_epoch or 0.0) <= time.time():
        return None
    return row


def _to_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def recover_zombie_workflow_runs(
    db: Session,
    *,
    workflow_id: int | None = None,
    max_run_seconds: float = 600.0,
) -> int:
    """R2-69: 运行期回收超过 max_run_seconds（默认 600s）仍停在 running 态的僵尸工作流与锁，防止定时链永久停摆。"""
    now = _now()
    cutoff_s = max(30.0, float(max_run_seconds or 600.0))
    stmt = select(WorkflowRun).where(
        WorkflowRun.status == "running",
        WorkflowRun.finished_at.is_(None),
    )
    if workflow_id is not None:
        stmt = stmt.where(WorkflowRun.workflow_id == int(workflow_id))
    runs = list(db.scalars(stmt).all())
    recovered = 0
    for r in runs:
        started = _to_utc(r.started_at)
        if started is None:
            continue
        elapsed_s = (now - started).total_seconds()
        if elapsed_s < cutoff_s:
            continue
        r.status = "stopped"
        r.finished_at = now
        r.duration_ms = max(0, int(round(elapsed_s * 1000)))
        r.summary = f"stopped: zombie run auto-recovered (>{int(cutoff_s)}s)"
        for st in db.scalars(
            select(WorkflowRunStep).where(WorkflowRunStep.run_id == r.id, WorkflowRunStep.status == "running")
        ).all():
            st.status = "stopped"
            st.finished_at = now
            st.message = r.summary
        wf_row = db.get(Workflow, int(r.workflow_id))
        if wf_row is not None:
            wf_row.last_run_at = now
            wf_row.last_status = "stopped"
        with _LOCK:
            _ACTIVE_WORKFLOWS.pop(int(r.workflow_id), None)
        db.execute(delete(WorkflowTaskLock).where(WorkflowTaskLock.workflow_id == int(r.workflow_id)))
        recovered += 1
        logger.warning(
            "R2-69 回收僵尸工作流运行 workflow_id=%s run_id=%s elapsed_s=%.1f",
            r.workflow_id,
            r.id,
            elapsed_s,
        )
    if recovered:
        db.flush()
    return recovered


def _open_bound_session(db: Session | None) -> Session:
    if db is not None:
        return sessionmaker(bind=db.get_bind(), autoflush=False, autocommit=False)()
    return SessionLocal()


def is_workflow_running(
    workflow_id: int,
    *,
    db: Session | None = None,
    max_run_seconds: float = 600.0,
) -> bool:
    wid = int(workflow_id)
    # v2.38.2 P1-4: 绑定调用方 db 所在 engine 启独立短事务，既不隐式提交调用方会话又保持多库/测试引擎隔离
    try:
        with _open_bound_session(db) as sess:
            recovered = recover_zombie_workflow_runs(sess, workflow_id=wid, max_run_seconds=max_run_seconds)
            if recovered:
                sess.commit()
    except Exception as exc:
        logger.debug("workflow zombie recovery skipped wid=%s: %s", wid, exc)
    with _LOCK:
        if wid in _ACTIVE_WORKFLOWS:
            return True
    if db is not None:
        row = _db_get_active_lock(db, wid)
        if row is not None and (time.time() - float(row.locked_at_epoch or 0.0)) >= max(30.0, float(max_run_seconds or 600.0)):
            try:
                with _open_bound_session(db) as sess:
                    sess.execute(delete(WorkflowTaskLock).where(WorkflowTaskLock.workflow_id == wid))
                    sess.commit()
            except Exception as exc:
                logger.debug("workflow stale lock cleanup failed wid=%s: %s", wid, exc)
            return False
        return row is not None
    try:
        with SessionLocal() as sess:
            row = _db_get_active_lock(sess, wid)
            if row is not None and (time.time() - float(row.locked_at_epoch or 0.0)) >= max(30.0, float(max_run_seconds or 600.0)):
                sess.execute(delete(WorkflowTaskLock).where(WorkflowTaskLock.workflow_id == wid))
                sess.commit()
                return False
            return row is not None
    except Exception:
        return False


def release_all_workflow_locks_on_startup(db: Session) -> int:
    """F-005: 服务启动时清理残留的工作流数据库互斥锁。"""
    with _LOCK:
        _ACTIVE_WORKFLOWS.clear()
    try:
        res = db.execute(delete(WorkflowTaskLock))
        db.flush()
        return int(getattr(res, "rowcount", 0) or 0)
    except Exception:
        return 0


def recover_running_workflow_runs_on_startup(db: Session) -> int:
    """服务启动时回收异常中断遗留在 `running` 态的工作流执行记录与步骤。"""
    runs = list(
        db.scalars(
            select(WorkflowRun).where(
                WorkflowRun.status == "running",
                WorkflowRun.finished_at.is_(None),
            )
        ).all()
    )
    if not runs:
        return 0
    now = _now()
    for r in runs:
        r.status = "stopped"
        r.finished_at = now
        r.summary = "stopped: server restarted"
        for st in db.scalars(
            select(WorkflowRunStep).where(WorkflowRunStep.run_id == r.id, WorkflowRunStep.status == "running")
        ).all():
            st.status = "stopped"
            st.finished_at = now
            st.message = "stopped: server restarted"
    db.flush()
    return len(runs)


def request_stop_workflow(workflow_id: int, *, db: Session | None = None) -> bool:
    wid = int(workflow_id)
    hit = False
    with _LOCK:
        ev = _ACTIVE_WORKFLOWS.get(wid)
        if ev is not None:
            ev.set()
            hit = True
    try:
        if db is not None:
            row = _db_get_active_lock(db, wid)
            if row is not None:
                row.stop_requested = True
                db.flush()
                hit = True
        else:
            with SessionLocal() as sess:
                row = _db_get_active_lock(sess, wid)
                if row is not None:
                    row.stop_requested = True
                    sess.commit()
                    hit = True
    except Exception:
        pass
    return hit


def _is_db_stop_requested(db: Session, workflow_id: int) -> bool:
    row = _db_get_active_lock(db, int(workflow_id))
    return bool(row is not None and row.stop_requested)


def _acquire_workflow(
    workflow_id: int,
    *,
    db: Session | None = None,
    run_id: int = 0,
    ttl_seconds: float = _DEFAULT_LOCK_TTL_SECONDS,
) -> threading.Event | None:
    wid = int(workflow_id)
    with _LOCK:
        if wid in _ACTIVE_WORKFLOWS:
            return None
        ev = threading.Event()
        _ACTIVE_WORKFLOWS[wid] = ev

    # F-005: 同步写入跨进程数据库互斥锁（支持 TTL 过期覆盖）
    now = time.time()
    exp = now + max(30.0, float(ttl_seconds))
    owner = _lock_owner()
    try:
        sess = db
        owns_sess = False
        if sess is None:
            sess = SessionLocal()
            owns_sess = True
        try:
            row = sess.get(WorkflowTaskLock, wid)
            if row is not None:
                if float(row.expires_at_epoch or 0.0) > now:
                    with _LOCK:
                        _ACTIVE_WORKFLOWS.pop(wid, None)
                    return None
                row.run_id = int(run_id or 0)
                row.owner = owner
                row.stop_requested = False
                row.locked_at_epoch = now
                row.expires_at_epoch = exp
                sess.flush()
            else:
                try:
                    with sess.begin_nested():
                        sess.add(
                            WorkflowTaskLock(
                                workflow_id=wid,
                                run_id=int(run_id or 0),
                                owner=owner,
                                stop_requested=False,
                                locked_at_epoch=now,
                                expires_at_epoch=exp,
                            )
                        )
                        sess.flush()
                except IntegrityError:
                    with _LOCK:
                        _ACTIVE_WORKFLOWS.pop(wid, None)
                    return None
            if owns_sess:
                sess.commit()
        finally:
            if owns_sess:
                sess.close()
    except Exception as exc:
        logger.debug("工作流数据库锁写入降级为进程锁 workflow_id=%s err=%s", wid, exc)
    return ev


def _release_workflow(workflow_id: int, *, db: Session | None = None) -> None:
    wid = int(workflow_id)
    with _LOCK:
        _ACTIVE_WORKFLOWS.pop(wid, None)
    try:
        if db is not None:
            db.execute(delete(WorkflowTaskLock).where(WorkflowTaskLock.workflow_id == wid))
            db.flush()
        else:
            with SessionLocal() as sess:
                sess.execute(delete(WorkflowTaskLock).where(WorkflowTaskLock.workflow_id == wid))
                sess.commit()
    except Exception:
        pass


def parse_steps(workflow: Workflow) -> list[dict[str, Any]]:
    try:
        raw = json.loads(workflow.steps_json or "[]")
        return raw if isinstance(raw, list) else []
    except Exception:
        return []


def parse_hook_task_uids(workflow: Workflow) -> list[str]:
    if not workflow.hook_task_uids_json:
        return []
    try:
        raw = json.loads(workflow.hook_task_uids_json)
        return [str(x).strip() for x in raw if str(x).strip()] if isinstance(raw, list) else []
    except Exception:
        return []


def _validate_step_config(idx: int, mod: str, cfg: Any) -> None:
    if cfg is None:
        return
    if not isinstance(cfg, dict):
        raise bad_request("WORKFLOW_STEP_CONFIG_INVALID", f"第 {idx + 1} 步配置必须是对象")
    for key in _INT_LIST_KEYS:
        if key in cfg and cfg[key] is not None:
            val = cfg[key]
            if not isinstance(val, list) or any(not isinstance(x, int) or isinstance(x, bool) or x <= 0 for x in val):
                raise bad_request("WORKFLOW_STEP_CONFIG_INVALID", f"第 {idx + 1} 步参数 {key} 必须为正整数数组")
    if "paths" in cfg and cfg["paths"] is not None:
        paths = cfg["paths"]
        if not isinstance(paths, list) or any(not isinstance(p, str) or not p.strip() for p in paths):
            raise bad_request("WORKFLOW_STEP_CONFIG_INVALID", f"第 {idx + 1} 步参数 paths 必须为非空字符串数组")
    if mod == "monitor_organize" and "mode" in cfg and cfg["mode"] is not None:
        if str(cfg["mode"]).strip().lower() not in ("apply", "plan"):
            raise bad_request("WORKFLOW_STEP_CONFIG_INVALID", f"第 {idx + 1} 步监控整理模式仅支持 apply 或 plan")
    if mod == "monitor_organize" and "skip_post_actions" in cfg and cfg["skip_post_actions"] is not None:
        if not isinstance(cfg["skip_post_actions"], bool):
            raise bad_request("WORKFLOW_STEP_CONFIG_INVALID", f"第 {idx + 1} 步参数 skip_post_actions 必须为布尔值")
    if mod == "strm_scrape" and "mode" in cfg and cfg["mode"] is not None:
        if str(cfg["mode"]).strip().lower() not in ("missing_only", "overwrite"):
            raise bad_request("WORKFLOW_STEP_CONFIG_INVALID", f"第 {idx + 1} 步刮削模式仅支持 missing_only 或 overwrite")
    if mod == "notify":
        text_blob = json.dumps(cfg, ensure_ascii=False).lower()
        if "/api/workflows/webhook/" in text_blob:
            raise bad_request("WORKFLOW_WEBHOOK_SELF_CYCLE", f"第 {idx + 1} 步通知配置禁止指向本系统工作流 Webhook，避免回调死循环")


def validate_workflow_steps(steps: list[dict[str, Any]]) -> None:
    """O-4: 独立复用步骤参数校验（供 check-conflicts 预检与创建/更新工作流保持完全一致）。"""
    if len(steps) > WORKFLOW_MAX_STEPS:
        raise bad_request("WORKFLOW_STEPS_LIMIT", f"单个工作流最多允许 {WORKFLOW_MAX_STEPS} 个步骤")
    for idx, step in enumerate(steps):
        mod = str((step or {}).get("module") or "").strip()
        cfg = (step or {}).get("config")
        if mod not in VALID_MODULE_KEYS:
            raise bad_request("WORKFLOW_MODULE_INVALID", f"第 {idx + 1} 步模块不支持：{mod}")
        _validate_step_config(idx, mod, cfg)


def validate_workflow_spec(
    *,
    trigger_type: str,
    crontab: str | None,
    timezone_name: str,
    on_failure: str,
    steps: list[dict[str, Any]],
) -> None:
    if trigger_type not in WORKFLOW_TRIGGER_TYPES:
        raise bad_request("WORKFLOW_TRIGGER_INVALID", f"不支持的触发类型：{trigger_type}")
    if on_failure not in WORKFLOW_ON_FAILURE:
        raise bad_request("WORKFLOW_ON_FAILURE_INVALID", f"不支持的失败策略：{on_failure}")
    if len(steps) > WORKFLOW_MAX_STEPS:
        raise bad_request("WORKFLOW_STEPS_LIMIT", f"单个工作流最多允许 {WORKFLOW_MAX_STEPS} 个步骤")

    cron_trigger: CronTrigger | None = None
    if trigger_type == "cron":
        cron_str = str(crontab or "").strip()
        if not cron_str:
            raise bad_request("WORKFLOW_CRON_REQUIRED", "定时触发工作流必须填写 crontab 表达式")
        try:
            cron_trigger = CronTrigger.from_crontab(cron_str, timezone=str(timezone_name or "Asia/Shanghai"))
        except Exception as exc:
            raise bad_request("WORKFLOW_CRON_INVALID", f"无效的 crontab 表达式：{exc}")

    prev_enabled_sig: tuple[str, str] | None = None
    has_cloud_api_step = False
    for idx, step in enumerate(steps):
        mod = str((step or {}).get("module") or "").strip()
        enabled = bool((step or {}).get("enabled", True))
        cfg = (step or {}).get("config")
        if mod not in VALID_MODULE_KEYS:
            raise bad_request("WORKFLOW_MODULE_INVALID", f"第 {idx + 1} 步模块不支持：{mod}")
        _validate_step_config(idx, mod, cfg)

        if enabled:
            # 规则 1：追剧钩子禁止包含追剧任务，防直接环路
            if trigger_type == "drama_hook" and mod == "drama_tasks":
                raise bad_request(
                    "WORKFLOW_HOOK_CYCLE",
                    "追剧钩子触发的工作流禁止包含「追剧任务」模块，避免循环触发",
                )
            # 规则 2：连续重复相同模块+配置拦截，防误配重复刷盘/死循环
            sig = (mod, json.dumps(cfg or {}, sort_keys=True, ensure_ascii=False))
            if prev_enabled_sig is not None and sig == prev_enabled_sig:
                raise bad_request(
                    "WORKFLOW_DUPLICATE_CONSECUTIVE_STEP",
                    f"第 {idx + 1} 步与上一步模块和配置完全相同，请合并或删除重复步骤",
                )
            prev_enabled_sig = sig
            if mod in _CLOUD_API_MODULES:
                has_cloud_api_step = True

    # 规则 3：含网盘 API 操作的定时工作流禁止小于 5 分钟高频触发，防风控风暴
    if cron_trigger is not None and has_cloud_api_step:
        now_utc = _now()
        t1 = cron_trigger.get_next_fire_time(None, now_utc)
        t2 = cron_trigger.get_next_fire_time(t1, t1) if t1 else None
        if t1 and t2 and (t2 - t1).total_seconds() < WORKFLOW_MIN_CRON_INTERVAL_SECONDS:
            raise bad_request(
                "WORKFLOW_CRON_TOO_FREQUENT",
                "包含网盘/整理步骤的定时工作流触发间隔不能小于 5 分钟，避免高频调用触发网盘风控",
            )


_WORKFLOW_POST_ACTION_MAP: dict[str, str] = {
    "strm_generate": "strm",
    "strm_scrape": "nfo",
    "media_refresh": "refresh",
    "notify": "notify",
}
_POST_ACTION_LABELS: dict[str, str] = {
    "strm": "STRM 生成",
    "nfo": "NFO 刮削",
    "refresh": "媒体库刷新",
    "notify": "消息通知",
}


def detect_workflow_conflicts(
    db: Session,
    *,
    enabled: bool = True,
    trigger_type: str = "manual",
    crontab: str | None = None,
    steps: list[dict[str, Any]] | None = None,
    include_disabled: bool = False,
) -> list[dict[str, Any]]:
    """v2.38.1: 方案 A 零迁移冲突检测——识别工作流与原生监控整理主链路之间的重叠与覆盖风险。"""
    if not enabled and not include_disabled:
        return []
    step_list = list(steps or [])
    if not step_list:
        return []

    org_steps: list[tuple[int, dict[str, Any]]] = []
    for idx, st in enumerate(step_list):
        if not isinstance(st, dict):
            continue
        if not bool(st.get("enabled", True)):
            continue
        if str(st.get("module") or "").strip() == "monitor_organize":
            cfg = st.get("config") if isinstance(st.get("config"), dict) else {}
            org_steps.append((idx, cfg))

    if not org_steps:
        return []

    from app.models.monitor_organize_task import MonitorOrganizeTask
    from app.models.monitor_source import MonitorSource
    from app.services.media_post.pipeline import parse_post_actions

    all_enabled_tasks = list(
        db.scalars(
            select(MonitorOrganizeTask)
            .where(MonitorOrganizeTask.enabled.is_(True))
            .order_by(MonitorOrganizeTask.id.asc())
        ).all()
    )
    if not all_enabled_tasks:
        return []

    source_ids = {int(t.source_id) for t in all_enabled_tasks if getattr(t, "source_id", None)}
    sources_by_id: dict[int, MonitorSource] = {}
    if source_ids:
        for src in db.scalars(select(MonitorSource).where(MonitorSource.id.in_(source_ids))).all():
            sources_by_id[int(src.id)] = src

    conflicts: list[dict[str, Any]] = []
    seen_poll_task_ids: set[int] = set()

    for step_idx, cfg in org_steps:
        raw_ids = cfg.get("task_ids")
        task_ids: set[int] = set()
        if isinstance(raw_ids, list):
            for x in raw_ids:
                if isinstance(x, bool):
                    continue
                if isinstance(x, int) and x > 0:
                    task_ids.add(x)
                elif isinstance(x, str) and x.strip().isdigit() and int(x.strip()) > 0:
                    task_ids.add(int(x.strip()))
        matched = [t for t in all_enabled_tasks if (not task_ids or int(t.id) in task_ids)]
        if not matched:
            continue

        step_mode = str(cfg.get("mode") or "apply").strip().lower()

        # 1) 定时工作流 vs 监控源自带周期轮询重叠（按任务维度去重，避免多步骤漏报，且仅纳入真实轮询任务）
        if str(trigger_type or "").strip().lower() == "cron":
            polling_descs: list[str] = []
            polling_names: list[str] = []
            for t in matched:
                if int(t.id) in seen_poll_task_ids:
                    continue
                src = sources_by_id.get(int(t.source_id)) if getattr(t, "source_id", None) else None
                if src is not None and bool(src.enabled) and int(getattr(src, "poll_seconds", 0) or 0) > 0:
                    seen_poll_task_ids.add(int(t.id))
                    polling_descs.append(f"{t.name}（源「{src.name}」每 {int(src.poll_seconds)}s 轮询）")
                    polling_names.append(t.name)
            if polling_descs:
                conflicts.append(
                    {
                        "code": "monitor_poll_overlap",
                        "severity": "warning",
                        "title": "定时工作流与监控源原生轮询重叠",
                        "message": (
                            f"工作流启用了定时触发（{crontab or 'cron'}）并包含「监控整理」步骤，"
                            f"但关联监控源已开启原生周期轮询：{', '.join(polling_descs[:4])}"
                            + (f" 等 {len(polling_descs)} 项" if len(polling_descs) > 4 else "")
                            + "，两条定时通道会重复扫描同一目录。"
                        ),
                        "suggestion": "常规追剧与整理无需再建定时工作流；若希望由工作流统一编排，请将对应监控源轮询间隔设为 0 或停用本工作流。",
                        "step_index": step_idx,
                        "affected_tasks": polling_names,
                        "overlapping_actions": [],
                    }
                )

        # 2) 工作流后续步骤 vs 整理任务自带 post_actions / refresh_config 重复执行（仅 apply 模式会执行后置动作）
        skip_post = bool(cfg.get("skip_post_actions", False))
        downstream_actions: list[str] = []
        for later in step_list[step_idx + 1 :]:
            if not isinstance(later, dict) or not bool(later.get("enabled", True)):
                continue
            mapped = _WORKFLOW_POST_ACTION_MAP.get(str(later.get("module") or "").strip())
            if mapped and mapped not in downstream_actions:
                downstream_actions.append(mapped)

        if step_mode == "apply" and not skip_post and downstream_actions:
            dup_tasks: list[str] = []
            dup_actions_set: list[str] = []
            for t in matched:
                native_actions = list(parse_post_actions(t))
                if "refresh" not in native_actions and getattr(t, "refresh_config", None):
                    try:
                        rc = json.loads(str(t.refresh_config or "{}"))
                        if isinstance(rc, dict) and rc.get("enabled") and rc.get("plugin"):
                            native_actions.append("refresh")
                    except (TypeError, ValueError) as exc:
                        logger.debug("workflow conflict check parse refresh_config failed task=%s: %s", t.id, exc)
                overlap = [a for a in downstream_actions if a in native_actions]
                if overlap:
                    dup_tasks.append(t.name)
                    for a in overlap:
                        if a not in dup_actions_set:
                            dup_actions_set.append(a)
            if dup_tasks and dup_actions_set:
                labels = "、".join(_POST_ACTION_LABELS.get(a, a) for a in dup_actions_set)
                conflicts.append(
                    {
                        "code": "post_actions_duplicate",
                        "severity": "warning",
                        "title": f"后置动作重复执行风险（{labels}）",
                        "message": (
                            f"第 {step_idx + 1} 步「监控整理」关联任务（{', '.join(dup_tasks[:4])}）自带后置动作「{labels}」，"
                            f"且本工作流后续步骤也编排了相同动作；每次运行将触发两次 {labels}。"
                        ),
                        "suggestion": "点击下方「一键开启工作流接管」，或在监控整理步骤勾选「工作流接管后置动作（skip_post_actions）」即可跳过任务自带后置动作。",
                        "step_index": step_idx,
                        "affected_tasks": dup_tasks,
                        "overlapping_actions": dup_actions_set,
                    }
                )

        # 3) 工作流以 apply 模式运行原本处于 dry_run（仅计划）保护态的整理任务
        if step_mode == "apply":
            dry_tasks = [t.name for t in matched if str(getattr(t, "mode", "") or "").strip().lower() == "dry_run"]
            if dry_tasks:
                conflicts.append(
                    {
                        "code": "mode_override_plan",
                        "severity": "warning",
                        "title": "工作流将绕过整理任务的「仅计划 (dry_run)」保护",
                        "message": (
                            f"第 {step_idx + 1} 步「监控整理」配置为真实执行 (apply)，"
                            f"但关联任务（{', '.join(dry_tasks[:4])}）当前处于仅出计划 (dry_run) 模式，"
                            f"触发工作流后将直接移动/重命名网盘文件。"
                        ),
                        "suggestion": "若仍需人工审核计划，请将该步骤模式改为「仅出计划 (plan)」，或在「监控整理」页确认无误后再切为正式执行。",
                        "step_index": step_idx,
                        "affected_tasks": dry_tasks,
                        "overlapping_actions": [],
                    }
                )

    return conflicts


def _current_chain() -> list[int]:
    chain = getattr(_RUN_CHAIN_LOCAL, "chain", None)
    if chain is None:
        chain = []
        _RUN_CHAIN_LOCAL.chain = chain
    return chain


def run_workflow(
    db: Session,
    workflow: Workflow,
    *,
    trigger_source: str = "manual",
    initial_context: dict[str, Any] | None = None,
) -> WorkflowRun:
    """按步骤顺序同步执行一条工作流，并将运行记录与每步耗时写入数据库。"""
    chain = _current_chain()
    if int(workflow.id) in chain:
        raise bad_request("WORKFLOW_REENTRANT_CYCLE", f"检测到工作流循环重入（调用链：{chain + [workflow.id]}），已自动拦截")
    if len(chain) >= WORKFLOW_MAX_CHAIN_DEPTH:
        raise bad_request("WORKFLOW_CHAIN_DEPTH_EXCEEDED", f"工作流嵌套触发深度超过上限（{WORKFLOW_MAX_CHAIN_DEPTH}），已自动熔断")

    stop_ev = _acquire_workflow(workflow.id, db=db)
    if stop_ev is None:
        raise bad_request("WORKFLOW_ALREADY_RUNNING", f"工作流「{workflow.name}」正在运行中")

    chain.append(int(workflow.id))

    t0 = time.monotonic()
    ctx: dict[str, Any] = {
        "workflow_id": workflow.id,
        "workflow_name": workflow.name,
        "trigger_source": trigger_source,
        "changed_dirs": [],
        "step_summaries": [],
        **(initial_context or {}),
    }
    run = WorkflowRun(
        run_uid=uuid.uuid4().hex,
        workflow_id=workflow.id,
        trigger_source=trigger_source[:64],
        status="running",
        started_at=_now(),
    )
    db.add(run)
    db.flush()
    lock_row = db.get(WorkflowTaskLock, int(workflow.id))
    if lock_row is not None:
        lock_row.run_id = int(run.id)
        db.flush()

    steps = parse_steps(workflow)
    ok_steps = 0
    partial_steps = 0
    failed_steps = 0
    skipped_steps = 0
    stopped = False

    try:
        for seq, step_def in enumerate(steps, start=1):
            mod = str((step_def or {}).get("module") or "").strip()
            step_name = str((step_def or {}).get("name") or _MODULE_LABELS.get(mod) or mod)[:255]
            enabled = bool((step_def or {}).get("enabled", True))
            step_cfg = step_def.get("config") if isinstance(step_def.get("config"), dict) else {}

            if stop_ev.is_set() or _is_db_stop_requested(db, workflow.id):
                stopped = True
                break

            step_row = WorkflowRunStep(
                run_id=run.id,
                seq=seq,
                module=mod[:64],
                step_name=step_name,
                status="running",
                started_at=_now(),
            )
            db.add(step_row)
            db.flush()

            if not enabled:
                step_row.status = "skipped"
                step_row.message = "步骤已禁用，跳过"
                step_row.finished_at = _now()
                step_row.duration_ms = 0
                skipped_steps += 1
                ctx["step_summaries"].append(f"{step_name}: 已跳过")
                continue

            handler = MODULE_HANDLERS.get(mod)
            if handler is None:
                step_row.status = "failed"
                step_row.message = f"未知模块：{mod}"
                step_row.finished_at = _now()
                step_row.duration_ms = 0
                failed_steps += 1
                if workflow.on_failure == "stop":
                    break
                continue

            # R2-21: 进入 handler 之前先提交当前事务，释放 SQLite 写锁，
            # 防止 refresh_cache / strm_generate 等步骤内部 SessionLocal() 写入时撞锁超时。
            try:
                db.commit()
            except Exception:
                db.rollback()
                raise

            # R2-66 + v2.24 R2-144: 工作流步骤级超时（默认 120s，refresh_cache 因对齐 600s 扫描锁等待默认 660s）
            default_step_timeout = 660.0 if mod == "refresh_cache" else 120.0
            raw_timeout = step_cfg.get("timeout_seconds")
            if raw_timeout is None:
                raw_timeout = (step_def or {}).get("timeout_seconds")
            try:
                step_timeout_s = float(raw_timeout) if raw_timeout is not None else default_step_timeout
            except (TypeError, ValueError):
                step_timeout_s = default_step_timeout
            step_timeout_s = max(0.1, min(3600.0, step_timeout_s))

            hb_handle = task_heartbeat.start_task(
                f"workflow:{workflow.id}:run:{run.id}:step:{seq}",
                kind="workflow_step",
                module="workflow",
                action=f"step:{mod}",
                name=f"{workflow.name} · {step_name}",
                stage=mod,
                stoppable=True,
                stop_target=f"workflow:{workflow.id}",
                timeout_seconds=step_timeout_s,
            )
            ctx["heartbeat"] = hb_handle.beat

            worker_result: dict[str, Any] = {}
            worker_error: list[BaseException] = []
            bind_engine = db.get_bind()
            StepSession = sessionmaker(bind=bind_engine, autoflush=False, future=True)

            def _run_step_worker() -> None:
                step_db = StepSession()
                try:
                    with task_heartbeat.heavy_write_slot("workflow", f"step:{mod}", name=workflow.name):
                        out = handler(step_db, step_cfg, ctx)
                        try:
                            step_db.commit()
                        except Exception:
                            step_db.rollback()
                            raise
                    worker_result["outcome"] = out if isinstance(out, dict) else {"ok": True}
                except BaseException as exc:  # noqa: BLE001
                    try:
                        step_db.rollback()
                    except Exception:
                        pass
                    worker_error.append(exc)
                finally:
                    try:
                        step_db.close()
                    except Exception:
                        pass

            st_start = time.monotonic()
            step_row_id = int(step_row.id)
            worker_thread = threading.Thread(
                target=_run_step_worker,
                name=f"wf-{workflow.id}-step-{seq}",
                daemon=True,
            )
            try:
                worker_thread.start()
                worker_thread.join(timeout=step_timeout_s)
                if worker_thread.is_alive():
                    st_ms = int(round((time.monotonic() - st_start) * 1000))
                    timeout_msg = f"步骤执行超时（超过 {step_timeout_s:g}s）"
                    step_row.duration_ms = max(0, st_ms)
                    step_row.finished_at = _now()
                    step_row.status = "failed"
                    step_row.message = timeout_msg
                    failed_steps += 1
                    ctx["step_summaries"].append(f"{step_name}: timeout ({timeout_msg})")
                    logger.error(
                        "工作流步骤超时 workflow_id=%s run_id=%s step=%s timeout_s=%s",
                        workflow.id,
                        run.id,
                        mod,
                        step_timeout_s,
                    )
                    try:
                        with_db_retry(
                            db,
                            lambda: (
                                operation_logs.write_operation_log(
                                    db,
                                    module="workflow",
                                    action="timeout",
                                    status="failed",
                                    trigger=str(trigger_source or "manual")[:64],
                                    target_type="workflow",
                                    target_id=str(workflow.id),
                                    target_name=workflow.name,
                                    summary=f"工作流「{workflow.name}」步骤「{step_name}」{timeout_msg}",
                                    error_message=timeout_msg,
                                    duration_ms=st_ms,
                                ),
                                db.commit(),
                            ),
                            module="workflow",
                            action="step_timeout_commit",
                        )
                    except Exception:
                        try:
                            db.rollback()
                        except Exception:
                            pass
                    if workflow.on_failure == "stop":
                        break
                    continue

                if worker_error:
                    raise worker_error[0]

                outcome = worker_result.get("outcome") or {"ok": True}
                st_ms = int(round((time.monotonic() - st_start) * 1000))
                step_row.duration_ms = max(0, st_ms)
                step_row.finished_at = _now()
                step_row.message = str(outcome.get("message") or "")[:2000] or None
                if outcome.get("detail") is not None:
                    step_row.detail_json = json.dumps(outcome["detail"], ensure_ascii=False, default=str)
                if outcome.get("skipped"):
                    step_row.status = "skipped"
                    skipped_steps += 1
                elif outcome.get("partial") or str(outcome.get("status") or "").strip().lower() == "partial":
                    # v2.24 R2-144: 部分完成/降级步骤记 partial，不触发 on_failure=stop，继续执行后续步骤
                    step_row.status = "partial"
                    partial_steps += 1
                elif outcome.get("ok", True):
                    step_row.status = "success"
                    ok_steps += 1
                else:
                    step_row.status = "failed"
                    failed_steps += 1
                ctx["step_summaries"].append(f"{step_name}: {step_row.status} ({step_row.message or ''})")
                run_in_write_gate(
                    db,
                    db.commit,
                    task=f"{workflow.name} · {step_name}",
                    module="workflow",
                    action=f"step_commit:{mod}",
                    register_heartbeat=False,
                )
                if step_row.status == "failed" and workflow.on_failure == "stop":
                    break
            except Exception as exc:
                # R2-69: 撞锁或任何异常立即 rollback，绝不让 Session 卡死在 PendingRollbackError
                try:
                    db.rollback()
                except Exception:
                    pass
                st_ms = int(round((time.monotonic() - st_start) * 1000))
                root_err = getattr(exc, "orig", exc) or exc
                if is_lock_error(exc):
                    err_text = f"数据库繁忙，已回滚重试：{str(root_err)[:1800]}"
                else:
                    err_text = str(root_err)[:2000]
                failed_steps += 1
                ctx["step_summaries"].append(f"{step_name}: failed ({err_text})")
                logger.warning("工作流步骤异常 workflow_id=%s step=%s err=%s", workflow.id, mod, err_text)
                # R2-69: 使用独立短会话 + 重试回写步骤失败状态，避免被原会话毒化影响
                try:
                    with StepSession() as err_db:
                        def _persist_step_fail() -> None:
                            s_row = err_db.get(WorkflowRunStep, step_row_id)
                            if s_row is not None:
                                s_row.duration_ms = max(0, st_ms)
                                s_row.finished_at = _now()
                                s_row.status = "failed"
                                s_row.message = err_text
                            err_db.commit()

                        run_in_write_gate(
                            err_db,
                            _persist_step_fail,
                            task=f"{workflow.name} · {step_name}",
                            module="workflow",
                            action=f"step_fail:{mod}",
                            register_heartbeat=False,
                        )
                except Exception as persist_exc:
                    logger.warning("回写工作流步骤失败状态异常 workflow_id=%s step=%s err=%s", workflow.id, mod, persist_exc)
                if workflow.on_failure == "stop":
                    break
            finally:
                hb_handle.stop()

        final_status = "stopped" if stopped else ("failed" if failed_steps > 0 else "success")
        final_finished_at = _now()
        final_duration_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
        partial_seg = f" / 部分 {partial_steps}" if partial_steps > 0 else ""
        final_summary = f"成功 {ok_steps}{partial_seg} / 跳过 {skipped_steps} / 失败 {failed_steps}" + ("（已停止）" if stopped else "")
        final_context_json = json.dumps(
            {"changed_dirs": ctx.get("changed_dirs", []), "step_summaries": ctx.get("step_summaries", [])},
            ensure_ascii=False,
        )
        run_id_val = int(run.id)
        wf_id_val = int(workflow.id)
        wf_name_val = str(workflow.name or "")

        # R2-69: 使用全新独立 Session + 写锁重试持久化终态与 workflows.last_run_at/last_status，杜绝 run 永久卡 running
        FinalSession = sessionmaker(bind=db.get_bind(), autoflush=False, future=True)
        try:
            with FinalSession() as fdb:
                def _persist_finalize() -> None:
                    r_row = fdb.get(WorkflowRun, run_id_val)
                    if r_row is not None:
                        r_row.status = final_status
                        r_row.finished_at = final_finished_at
                        r_row.duration_ms = final_duration_ms
                        r_row.summary = final_summary
                        r_row.context_json = final_context_json
                    w_row = fdb.get(Workflow, wf_id_val)
                    if w_row is not None:
                        w_row.last_run_at = final_finished_at
                        w_row.last_status = final_status
                    operation_logs.write_operation_log(
                        fdb,
                        module="workflow",
                        action=f"run:{trigger_source}",
                        status=final_status,
                        trigger=trigger_source,
                        target_type="workflow",
                        target_id=str(wf_id_val),
                        target_name=wf_name_val,
                        summary=final_summary,
                        duration_ms=final_duration_ms,
                        entries=[{"level": "info", "message": s} for s in ctx.get("step_summaries", [])],
                    )
                    fdb.commit()

                run_in_write_gate(
                    fdb,
                    _persist_finalize,
                    task=f"{wf_name_val} · finalize",
                    module="workflow",
                    action="finalize",
                    budget_s=8.0,
                    base_delay=0.35,
                    register_heartbeat=False,
                )
                # F-042: 工作流执行失败时走 workflow_failed 事件模板通知
                if final_status == "failed":
                    try:
                        from app.services.notifications.sender import send_runtime as _send_wf_notify

                        _send_wf_notify(
                            fdb,
                            f"工作流执行失败：{wf_name_val}",
                            final_summary,
                            event_key="workflow_failed",
                            ctx={
                                "task_name": wf_name_val,
                                "workflow_name": wf_name_val,
                                "status": final_status,
                                "reason": final_summary,
                                "error": final_summary,
                            },
                        )
                        fdb.commit()
                    except Exception:
                        fdb.rollback()
                        logger.debug("发送 workflow_failed 通知失败 workflow_id=%s", wf_id_val, exc_info=True)
        except Exception as fin_exc:
            logger.error("工作流终态落库失败 workflow_id=%s run_id=%s err=%s", wf_id_val, run_id_val, fin_exc)

        # 同步刷新调用方 Session 中的 run/workflow 视图
        try:
            db.rollback()
            refreshed = db.get(WorkflowRun, run_id_val)
            if refreshed is not None:
                return refreshed
        except Exception:
            pass
        run.status = final_status
        run.finished_at = final_finished_at
        run.duration_ms = final_duration_ms
        run.summary = final_summary
        run.context_json = final_context_json
        return run
    finally:
        if chain and chain[-1] == int(workflow.id):
            chain.pop()
        # R2-69: 使用独立 Session 释放锁，防止外部会话处于回滚态导致锁释放失败
        try:
            RelSession = sessionmaker(bind=db.get_bind(), autoflush=False, future=True)
            with RelSession() as rdb:
                _release_workflow(workflow.id, db=rdb)
                rdb.commit()
        except Exception:
            _release_workflow(workflow.id, db=None)


def trigger_drama_hook_workflows(
    db: Session,
    *,
    task_uids: list[str],
    has_new_files: bool,
    changed_dirs: list[str] | None = None,
    source: str = "scheduler.run_drama_tasks",
) -> dict[str, Any]:
    """在追剧任务批次结束后触发匹配条件的 `drama_hook` 工作流。"""
    workflows = list(
        db.scalars(
            select(Workflow)
            .where(Workflow.enabled.is_(True), Workflow.trigger_type == "drama_hook")
            .order_by(Workflow.id.asc())
        ).all()
    )
    triggered: list[int] = []
    skipped: list[int] = []
    uid_set = {str(u).strip() for u in (task_uids or []) if str(u).strip()}

    for wf in workflows:
        hook_uids = parse_hook_task_uids(wf)
        if hook_uids and not (uid_set & set(hook_uids)):
            skipped.append(wf.id)
            continue
        if bool(wf.hook_require_new_files) and not has_new_files:
            skipped.append(wf.id)
            continue
        if is_workflow_running(wf.id):
            skipped.append(wf.id)
            continue
        try:
            run_workflow(
                db,
                wf,
                trigger_source=f"drama_hook:{source}",
                initial_context={"changed_dirs": list(changed_dirs or []), "hook_task_uids": sorted(uid_set)},
            )
            triggered.append(wf.id)
        except Exception as exc:
            logger.warning("追剧钩子触发工作流失败 workflow_id=%s err=%s", wf.id, exc)
    return {"triggered": triggered, "skipped": skipped}


def _run_scheduled_workflow(workflow_id: int) -> None:
    with SessionLocal() as db:
        if quota_scheduler.is_scheduler_paused(db):
            logger.info("定时工作流跳过（全局调度已暂停） workflow_id=%s", workflow_id)
            return
        wf = db.get(Workflow, int(workflow_id))
        if wf is None or not wf.enabled or wf.trigger_type != "cron":
            return
        if is_workflow_running(wf.id, db=db):
            logger.info("定时工作流跳过（正在运行） workflow_id=%s", wf.id)
            return
        try:
            run_workflow(db, wf, trigger_source="cron")
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning("定时工作流执行失败 workflow_id=%s err=%s", workflow_id, exc)


def apply_workflow_cron_jobs(scheduler: Any) -> int:
    """按数据库中启用的 `cron` 类型工作流同步注册/回收 APScheduler 任务。"""
    if scheduler is None:
        return 0
    prefix = "workflow_cron_"
    desired_ids: set[str] = set()
    loaded = 0

    with SessionLocal() as db:
        rows = list(
            db.scalars(
                select(Workflow).where(Workflow.enabled.is_(True), Workflow.trigger_type == "cron")
            ).all()
        )
        for wf in rows:
            cron_str = str(wf.crontab or "").strip()
            if not cron_str:
                continue
            job_id = f"{prefix}{wf.id}"
            try:
                trigger = CronTrigger.from_crontab(cron_str, timezone=str(wf.timezone or "Asia/Shanghai"))
                scheduler.add_job(
                    _run_scheduled_workflow,
                    trigger=trigger,
                    args=[int(wf.id)],
                    id=job_id,
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=120,
                    jitter=30,
                )
                desired_ids.add(job_id)
                loaded += 1
            except Exception as exc:
                logger.warning("工作流定时任务加载失败 workflow_id=%s crontab=%s err=%s", wf.id, cron_str, exc)

    # 回收已停用或删除的工作流 job
    for job in list(scheduler.get_jobs()):
        if str(job.id).startswith(prefix) and job.id not in desired_ids:
            try:
                scheduler.remove_job(job.id)
            except Exception:
                pass
    logger.info("[workflow] workflow scheduler reloaded %d cron jobs", loaded)
    return loaded
