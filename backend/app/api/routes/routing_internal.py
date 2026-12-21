"""Authenticated loopback endpoints for a separate control process."""
from fastapi import APIRouter, Depends, Query

from app.core.internal_token import verify_internal_loopback_request
from app.db.session import session_scope
from app.services import core_client
from app.services.background_jobs import background_job_manager
from app.services.routing_v2 import replica_jobs


router = APIRouter(include_in_schema=False, dependencies=[Depends(verify_internal_loopback_request)])


@router.get("/admission")
def admission(reconcile_sync: bool = False):
    live, status = core_client.read_admission_authority(reconcile_sync=reconcile_sync)
    return dict(live=live, status=status)


@router.post("/accounts/{account_id}/release-leases")
def release(account_id: int):
    return core_client.clear_dataplane_account(account_id)


@router.get("/accounts/playback-runtime")
def playback_runtime(ids: list[int] = Query(...)):
    from app.services.playback_sync import local_playback_overlays
    with session_scope(auto_commit=False) as db:
        return local_playback_overlays(db, ids)


@router.post("/accounts/{account_id}/clear-cooldown")
def clear_cooldown(account_id: int):
    from app.services.drive_accounts import clear_drive_account_cooldown
    with session_scope(auto_commit=False) as db:
        return clear_drive_account_cooldown(db, account_id)


@router.get("/replica-stats")
def stats():
    return core_client.get_multi_account_topology_stats()


@router.post("/replica-cleanup")
def cleanup(synchronous: bool = True):
    if synchronous:
        return core_client.run_playback_replica_lru_cleanup_sync()
    return core_client.trigger_playback_replica_lru_cleanup()


@router.get("/replica-jobs")
def jobs(state: str | None = None, drive_type: str | None = None, priority: str | None = None,
         page: int = 1, page_size: int = 20):
    with session_scope(auto_commit=False) as db:
        return replica_jobs.list_replica_jobs(db, state=state, drive_type=drive_type,
                                              priority=priority, page=page, page_size=page_size)


@router.post("/replica-jobs/{job_id}/retry")
def retry(job_id: int):
    with session_scope() as db:
        return replica_jobs.retry_replica_job(db, job_id)


@router.post("/replica-jobs/{job_id}/cancel")
def cancel(job_id: int):
    with session_scope() as db:
        return replica_jobs.cancel_replica_job(db, job_id)


@router.post("/replica-jobs/run-once")
def run_batch():
    return background_job_manager.submit("replica_jobs",
        lambda ctx: replica_jobs.run_replica_jobs_batch_once(cancel_event=ctx.cancel_event),
        name="后台铺片", dedup_key="manual_batch", max_concurrency=1)
