"""CAS 多选批量删除独立路由模块（挂载在 `/api/dl302`，路由层零直查 DB）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from app.core.deps import CurrentUser, get_current_user_scoped, require_permissions_scoped
from app.core.errors import bad_request
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db, session_scope
from app.services import audit, cas_replica_gc, core_client, pro_engine_bridge

router = APIRouter()
_CAS_GC_PRO_MESSAGE = "CAS 冷门副本自动回收与水位治理属于 Pro 进阶能力，请在『设置 → 授权与版本』激活授权后使用"


class DL302CasAssetBatchDeleteIn(BaseModel):
    store_rel_paths: list[str] = Field(default_factory=list, max_length=200)
    delete_remote_replicas: bool = False
    dry_run: bool = True


def _run_with_optional_override_db(request: Request, fn):
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    override_get_db = overrides.get(get_db)
    if callable(override_get_db):
        gen = override_get_db()
        db = next(gen)
        try:
            return fn(db)
        finally:
            next(gen, None)
    return fn(None)


@router.post("/cas/assets/batch-delete", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_dl302_cas_assets_batch_delete(
    request: Request,
    payload: DL302CasAssetBatchDeleteIn,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, object]:
    """多选批量预演或删除指定 `.cas` 清单与备源台账（空数组严格返回 0 条、上限 200 条、绝不碰主盘原片）。"""
    try:
        res = _run_with_optional_override_db(
            request,
            lambda db: core_client.batch_delete_cas_assets(
                db,
                store_rel_paths=payload.store_rel_paths,
                delete_remote_replicas=bool(payload.delete_remote_replicas),
                dry_run=bool(payload.dry_run),
            ),
        )
    except ValueError as exc:
        raise bad_request("CAS_BATCH_DELETE_INVALID", str(exc)) from exc

    if not payload.dry_run and int(res.get("deleted_manifests") or 0) > 0:
        with session_scope(auto_commit=True) as adb:
            audit.write_audit_log(
                adb,
                actor_user_id=current.user.id,
                action="dl302.cas.batch_delete",
                target_type="cas_assets",
                target_id=f"batch:{len(payload.store_rel_paths)}",
                ip=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                success=True,
                detail=(
                    f"requested={res.get('requested_count', 0)} deleted={res.get('deleted_manifests', 0)} "
                    f"replicas={res.get('replicas_marked_deleted', 0)} remote_deleted={res.get('remote_deleted', 0)}"
                ),
            )
    return res


class CasGcRunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dry_run: StrictBool = True
    target_account_ids: list[StrictInt] | None = Field(None, min_length=1)
    override_cold_days: StrictInt | None = Field(None, ge=0, le=3650)
    limit: StrictInt = Field(500, ge=1, le=5000)


@router.get("/cas/topology", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_cas_topology() -> dict:
    return cas_replica_gc.get_cas_topology()


@router.get("/cas/replica-gc/config", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_cas_gc_config() -> dict:
    return cas_replica_gc.get_cas_replica_gc_config()


@router.put("/cas/replica-gc/config", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def put_cas_gc_config(payload: dict) -> dict:
    pro_engine_bridge.require_pro(_CAS_GC_PRO_MESSAGE)
    try:
        return cas_replica_gc.save_cas_replica_gc_config(payload)
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", str(exc)) from exc


@router.post("/cas/replica-gc/run", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def run_cas_gc(payload: CasGcRunIn) -> dict:
    pro_engine_bridge.require_pro(_CAS_GC_PRO_MESSAGE)
    try:
        return cas_replica_gc.run_cas_replica_gc(**payload.model_dump())
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", str(exc)) from exc


@router.get("/cas/replica-gc/history", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_cas_gc_history(limit: int = Query(20, ge=1, le=80)) -> dict:
    return cas_replica_gc.get_cas_replica_gc_history(limit=limit)
