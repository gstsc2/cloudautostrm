"""v3.3.0 Stage 2: 一站式「多账号分流与防风控」工作台 REST API（挂载于 `/api/dl302`）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import BaseModel, Field, StrictBool, StrictInt
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, get_current_user_scoped, require_permissions, require_permissions_scoped
from app.core.routing_v2_contracts import PolicyPatch, RoutingPolicyV2
from app.services.background_jobs import background_job_manager
from app.services.routing_v2 import drive_tuning, replica_cleanup_history, replica_jobs
from app.services.routing_v2.workbench import (
    get_basic_deployment_state,
    patch_policy,
    save_basic_deployment_state,
)
from app.core.errors import forbidden, not_found
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db, session_scope
from app.models.drive_account import DriveAccount
from app.services import audit, core_client, pro_engine_bridge as _pro, routing_orchestration, routing_simulator

router = APIRouter()


def _require_engine():
    core_client.require_core_available("分流工作台写入")


def _require_routing_pro():
    if not _pro.enabled("routing"):
        raise forbidden(
            "LICENSE_PRO_REQUIRED",
            "「分流与风控工作台」为 Pro 专属能力；标准版个人 NAS 请直接在「系统设置 → 302 与播放路由」使用默认播放与基础环境设置。",
        )


class BasicDeploymentUpdateIn(BaseModel):
    environment: str = Field(..., min_length=1, max_length=32)
    verified_home_egress: StrictBool | None = None
    lan_bandwidth_exempt: StrictBool | None = None
    lan_exempt_cidrs: list[str] | None = None
    trusted_proxy_cidrs: list[str] | None = None
    proxy_enabled_drives: list[str] | None = None
    proxy_max_streams: StrictInt | None = Field(default=None, ge=0, le=128)
    proxy_max_mbps: StrictInt | None = Field(default=None, ge=0, le=10000)


@router.get("/basic-deployment", dependencies=[Depends(require_permissions(TASK_READ))])
def get_basic_deployment(request: Request, db: Session = Depends(get_db)) -> dict[str, Any]:
    """获取个人基础运行环境与可信反代设置（标准版与 Pro 均可用，无需进入 Pro 分流工作台）。"""
    return get_basic_deployment_state(db, request=request)


@router.put("/basic-deployment", dependencies=[Depends(require_permissions(TASK_WRITE)), Depends(_require_engine)])
def put_basic_deployment(
    request: Request,
    payload: BasicDeploymentUpdateIn = Body(...),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """保存个人基础运行环境（家里 NAS 默认播放 / 小带宽纯 302）与可信反代白名单（不要求 Pro，不改多账号拓扑）。"""
    with session_scope(bind=db.get_bind().engine, auto_commit=False) as writer:
        result = save_basic_deployment_state(writer, **payload.model_dump(), request=request)
    with session_scope(bind=db.get_bind().engine, auto_commit=True) as adb:
        audit.write_audit_log(
            adb,
            actor_user_id=current.user.id,
            action="dl302.basic_deployment.update",
            target_type="dl302_deployment",
            target_id=str(result.get("environment") or ""),
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail=f"env={result.get('environment')} home={result.get('verified_home_egress')} trusted={len(result.get('trusted_proxy_cidrs') or [])}",
        )
    return result


class RoutingAccountPatchIn(BaseModel):
    account_id: int = Field(..., ge=1)
    priority: int | None = Field(default=None, ge=0, le=9999)
    capacity_warning_threshold: int | None = Field(default=None, ge=1, le=100)
    dl2_weight: int | None = Field(default=None, ge=0, le=100)
    dl2_max_qps: float | None = Field(default=None, ge=0, le=50)
    dl2_daily_redirect_limit: int | None = Field(default=None, ge=0, le=1_000_000)
    master_playback_policy: str | None = None
    strict_lease_max_ips: int | None = Field(default=None, ge=-1, le=100)
    ip_switch_cooldown_sec: int | None = Field(default=None, ge=0, le=86400)
    account_group: str | None = Field(default=None, max_length=48)
    proxy_url: str | None = Field(default=None, max_length=512)
    clear_proxy: bool | None = None
    scan_rps: float | None = Field(default=None, ge=0, le=20)
    scan_concurrency: int | None = Field(default=None, ge=0, le=16)
    offload_mode: str | None = Field(default=None, max_length=32)
    replica_cache_dir: str | None = Field(default=None, max_length=256)
    replica_quota_gb: int | None = Field(default=None, ge=0, le=1_000_000)
    seed_max_file_size_gb: int | None = Field(default=None, ge=0, le=10_000)
    seed_min_free_gb: int | None = Field(default=None, ge=0, le=100_000)
    daily_share_limit: int | None = Field(default=None, ge=-1, le=2_000)
    always_proxy: StrictBool | None = None


class RoutingWorkbenchUpdateIn(BaseModel):
    expected_policy_revision: int = Field(ge=1)
    policy_v2: RoutingPolicyV2 | None = None
    expected_revision: str = Field(..., min_length=4, max_length=64)
    global_policy: dict[str, Any] | None = None
    account_updates: list[RoutingAccountPatchIn] = Field(default_factory=list)


class RoutingAccountRoleUpdateIn(BaseModel):
    expected_policy_revision: int = Field(ge=1)
    account_id: int = Field(..., ge=1)
    account_role: str = Field(..., min_length=1, max_length=32)
    master_account_id: int | None = Field(default=None, ge=1)
    master_account_ids: list[int] | None = None
    master_playback_policy: str | None = None
    expected_revision: str = Field(..., min_length=4, max_length=64)


class RoutingAutoAssignIn(BaseModel):
    expected_policy_revision: int = Field(ge=1)
    dry_run: bool = False
    expected_revision: str = Field(..., min_length=4, max_length=64)


class RoutingSimulateIn(BaseModel):
    drive_type: str = Field(..., min_length=1, max_length=32)
    client_ips: list[str] = Field(default_factory=lambda: ["113.108.1.10", "221.130.1.20"], min_length=1, max_length=5)
    is_intranet: bool | None = None
    sample_path: str = Field(default="", max_length=1024)
    policy_v2: RoutingPolicyV2 | None = None
    draft_global_policy: dict[str, Any] | None = None
    draft_accounts: list[dict[str, Any]] | None = None


@router.get("/routing-workbench", dependencies=[Depends(require_permissions(TASK_READ))])
def get_routing_workbench(request: Request, db: Session = Depends(get_db), reconcile_sync: bool = False) -> dict[str, Any]:
    """获取一站式多账号分流与防风控工作台全量状态（含 `routing_revision`、活跃严格租约与播种预算快照）。"""
    return routing_orchestration.get_routing_workbench_state(db, request=request, reconcile_sync=reconcile_sync)


@router.patch("/routing-workbench", dependencies=[Depends(require_permissions(TASK_WRITE)), Depends(_require_engine), Depends(_require_routing_pro)])
def patch_routing_workbench(payload: PolicyPatch, request: Request, db: Session = Depends(get_db)):
    with session_scope(bind=db.get_bind().engine, auto_commit=False) as writer:
        return patch_policy(writer, payload, request)


@router.put("/routing-workbench", dependencies=[Depends(require_permissions(TASK_WRITE)), Depends(_require_engine), Depends(_require_routing_pro)])
def put_routing_workbench(
    request: Request,
    payload: RoutingWorkbenchUpdateIn = Body(...),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """单一写入入口保存全局分流策略、防风控护栏与变更账号行（强制 `expected_revision` 乐观锁）。"""
    fields = dict(actor_user_id=current.user.id, ip=get_client_ip(request), user_agent=request.headers.get("user-agent"))
    with session_scope(bind=db.get_bind().engine, auto_commit=False) as writer:
        return routing_orchestration.apply_routing_workbench_update(
            writer, expected_revision=payload.expected_revision, require_revision=True,
            global_policy=payload.global_policy, policy_v2=payload.policy_v2, request=request,
            expected_policy_revision=payload.expected_policy_revision, audit_fields=fields,
            account_updates=[item.model_dump(exclude_unset=True) for item in payload.account_updates],
        )


@router.put("/routing-workbench/account-role", dependencies=[Depends(require_permissions(TASK_WRITE)), Depends(_require_engine), Depends(_require_routing_pro)])
@router.post("/routing-workbench/account-role", dependencies=[Depends(require_permissions(TASK_WRITE)), Depends(_require_engine), Depends(_require_routing_pro)])
def post_routing_workbench_account_role(
    request: Request,
    payload: RoutingAccountRoleUpdateIn = Body(...),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """工作台轻量改角色入口（保住切灾备清目录、选子号必绑同盘主号等全部防呆约束）。"""
    fields = dict(actor_user_id=current.user.id, ip=get_client_ip(request), user_agent=request.headers.get("user-agent"))
    with session_scope(bind=db.get_bind().engine, auto_commit=False) as writer:
        res = routing_orchestration.update_account_role_lightweight(
            writer, **payload.model_dump(), require_revision=True, audit_fields=fields)
    return res


@router.post("/routing-workbench/auto-assign-roles", dependencies=[Depends(require_permissions(TASK_WRITE)), Depends(_require_engine), Depends(_require_routing_pro)])
def post_routing_workbench_auto_assign_roles(
    request: Request,
    payload: RoutingAutoAssignIn = Body(...),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """一键按网盘自动分配「1 主存号 + N 播放子号」（仅处理未组队的多账号网盘，零覆写已配置拓扑）。"""
    fields = dict(actor_user_id=current.user.id, ip=get_client_ip(request), user_agent=request.headers.get("user-agent"))
    with session_scope(bind=db.get_bind().engine, auto_commit=False) as writer:
        res = routing_orchestration.auto_assign_multi_account_roles(
            writer, **payload.model_dump(), require_revision=True, audit_fields=fields)
    return res


@router.get("/routing-workbench/replica-cleanup/history", dependencies=[Depends(require_permissions(TASK_READ))])
def get_replica_cleanup_history(
    db: Session = Depends(get_db),
    limit: int = Query(50, ge=1, le=80),
    drive_type: str | None = Query(None, max_length=32),
    account_id: int | None = Query(None, ge=1),
) -> dict[str, Any]:
    return replica_cleanup_history.list_replica_cleanup_history(
        db, limit=limit, drive_type=drive_type, account_id=account_id,
    )


@router.post("/routing-workbench/replica-cleanup", dependencies=[Depends(require_permissions_scoped(TASK_WRITE)), Depends(_require_engine), Depends(_require_routing_pro)])
def post_routing_workbench_replica_cleanup(
    request: Request,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    """立即执行一次子号/跨盘缓存热冷分层安全自净（长 I/O 零 get_db，经 core_client 遵守 Open-Core 边界）。"""
    res = core_client.run_playback_replica_lru_cleanup_sync()
    with session_scope(auto_commit=True) as adb:
        audit.write_audit_log(
            adb,
            actor_user_id=current.user.id,
            action="dl302.routing_workbench.replica_cleanup",
            target_type="playback_replica",
            target_id="all",
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail=(
                f"evicted={res.get('evicted_count', 0)} freed={res.get('freed_bytes', 0)} "
                f"hot_kept={res.get('skipped_hot', 0)} trigger={res.get('trigger_pct', 80)}%"
            ),
        )
    return res


@router.post(
    "/routing-workbench/accounts/{account_id}/release-leases",
    dependencies=[Depends(require_permissions_scoped(TASK_WRITE)), Depends(_require_engine), Depends(_require_routing_pro)],
)
def post_routing_workbench_release_account_leases(
    account_id: int, request: Request, current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    """一键清空指定账号当前的活跃 IP 锁定与跨 IP 冷却窗（运维应急解冻入口）。"""
    with session_scope(auto_commit=False) as reader:
        acc = reader.get(DriveAccount, int(account_id))
        if acc is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", f"网盘账号 #{account_id} 不存在")
        name = acc.name
    cleared = core_client.clear_dataplane_account(account_id)
    cleared["cleared_legacy"] = cleared["cleared_active"] + cleared["cleared_cooldown"]
    cleared["cleared_total"] = cleared["cleared_legacy"] + cleared.get("cleared_ledger", 0)
    with session_scope(auto_commit=True) as db:
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="dl302.routing_workbench.release_leases",
            target_type="drive_account",
            target_id=str(account_id),
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail=(
                f"active={cleared['cleared_active']} cooldown={cleared['cleared_cooldown']} "
                f"total={cleared['cleared_total']}"
            ),
        )
    core_client.evict_account_playback_cache(account_id, push_snapshot=True)
    return {"ok": True, "account_id": account_id, "account_name": name or f"#{account_id}",
            "active_strict_leases": 0, **cleared}


@router.post("/routing-workbench/simulate", dependencies=[Depends(require_permissions(TASK_READ)), Depends(_require_routing_pro)])
def post_routing_workbench_simulate(
    payload: RoutingSimulateIn = Body(...),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """纯只读路由仿真预演（零云盘网络请求、零数据库写操作，支持带入未保存草稿推演 1–5 个模拟 IP 决策链）。"""
    return routing_simulator.simulate_routing_decisions(
        db,
        drive_type=payload.drive_type,
        client_ips=payload.client_ips,
        is_intranet=payload.is_intranet,
        sample_path=payload.sample_path,
        policy_v2=payload.policy_v2,
        draft_global_policy=payload.draft_global_policy,
        draft_accounts=payload.draft_accounts,
    )


class DriveTuningApplyIn(BaseModel):
    expected_routing_revision: str | None = Field(None, min_length=1, max_length=64)
    suggestion_id: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=1)


@router.get("/routing-workbench/replica-jobs", dependencies=[Depends(require_permissions(TASK_READ))])
def get_replica_jobs(state: str | None = None, drive_type: str | None = None, priority: str | None = None,
                     page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
                     db: Session = Depends(get_db)) -> dict[str, Any]:
    if core_client.get_core_mode() == "external":
        return core_client.routing_rpc("GET", "replica-jobs", state=state, drive_type=drive_type,
                                       priority=priority, page=page, page_size=page_size)
    return replica_jobs.list_replica_jobs(db, state=state, drive_type=drive_type, priority=priority,
                                          page=page, page_size=page_size)


def _audit_change(db, current, request, operation, target):
    audit.write_audit_log(db, actor_user_id=current.user.id, action=f"dl302.routing_workbench.{operation}",
        target_type="dl302_routing", target_id=str(target), ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"), success=True, detail=str(target))


@router.post("/routing-workbench/replica-jobs/{job_id}/retry", dependencies=[Depends(require_permissions(TASK_WRITE)), Depends(_require_engine), Depends(_require_routing_pro)])
def retry_replica_job(job_id: int, request: Request, current: CurrentUser = Depends(get_current_user),
                      db: Session = Depends(get_db)) -> dict[str, Any]:
    result = (core_client.routing_rpc("POST", f"replica-jobs/{job_id}/retry")
              if core_client.get_core_mode() == "external" else replica_jobs.retry_replica_job(db, job_id))
    _audit_change(db, current, request, "replica_retry", job_id)
    db.commit()
    return result


@router.post("/routing-workbench/replica-jobs/{job_id}/cancel", dependencies=[Depends(require_permissions(TASK_WRITE)), Depends(_require_engine), Depends(_require_routing_pro)])
def cancel_replica_job(job_id: int, request: Request, current: CurrentUser = Depends(get_current_user),
                       db: Session = Depends(get_db)) -> dict[str, Any]:
    result = (core_client.routing_rpc("POST", f"replica-jobs/{job_id}/cancel")
              if core_client.get_core_mode() == "external" else replica_jobs.cancel_replica_job(db, job_id))
    _audit_change(db, current, request, "replica_cancel", job_id)
    db.commit()
    return result


@router.post("/routing-workbench/replica-jobs/run-once", dependencies=[Depends(require_permissions_scoped(TASK_WRITE)), Depends(_require_engine), Depends(_require_routing_pro)])
def run_replica_batch(current: CurrentUser = Depends(get_current_user_scoped)) -> dict[str, Any]:
    if core_client.get_core_mode() == "external":
        return core_client.routing_rpc("POST", "replica-jobs/run-once")
    core_client.require_inprocess()
    return background_job_manager.submit("replica_jobs",
        lambda ctx: replica_jobs.run_replica_jobs_batch_once(cancel_event=ctx.cancel_event),
        name="后台铺片", dedup_key="manual_batch", max_concurrency=1)


@router.get("/routing-workbench/drive-tuning", dependencies=[Depends(require_permissions(TASK_READ))])
def get_drive_tuning(hours: int = 24, db: Session = Depends(get_db)) -> dict[str, Any]:
    return drive_tuning.build_drive_tuning_response(db, hours=hours)


@router.post("/routing-workbench/drive-tuning/apply", dependencies=[Depends(require_permissions_scoped(TASK_WRITE)), Depends(_require_engine), Depends(_require_routing_pro)])
def apply_drive_tuning(payload: DriveTuningApplyIn, request: Request,
                       current: CurrentUser = Depends(get_current_user_scoped)) -> dict[str, Any]:
    with session_scope(auto_commit=False) as db:
        _audit_change(db, current, request, "drive_tuning", payload.suggestion_id)
        return drive_tuning.apply_drive_tuning_suggestion(db, **payload.model_dump())
