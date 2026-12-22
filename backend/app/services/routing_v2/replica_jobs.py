"""Durable demand queue. Target zero means waiting for a bound player."""
import time
from datetime import datetime, timedelta, timezone
import hashlib
import logging
from pathlib import PurePosixPath

from sqlalchemy import case, or_, func, select, tuple_, update
from sqlalchemy.exc import IntegrityError

from app.core.drive_content import valid_115_fid
from app.core.routing_v2_contracts import is_existing_only
from app.core.net_safety import scrub_sensitive_text
from app.core.errors import bad_request, not_found
from app.core.playback_contract import DL2_DRIVE_TYPE_TO_KEY
from app.core.routing_v2_contracts import PlaybackDemand
from app.db.session import after_session_commit, session_scope
from app.services.runtime_config_cache import RuntimeConfigCache
from app.models import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as File
from app.models.routing_v2 import PlaybackTempShare, ReplicaOperationJob as Job
from app.models.media_replica import MediaReplica
from . import replica_state

_SUCCESS_STATES = ("completed", "verified", "ready")
_BLOCKABLE = {"seed_target_space_insufficient", "batch_filename_conflict"}
_TERMINAL_PREFLIGHT = {"seed_file_size_exceeds_limit", "seed_target_capacity_too_small"}


def _valid_job_error(key, value, now):
    if not key.isdecimal() or len(key) > 19 or not isinstance(value, dict):
        return None
    at = value.get("at")
    if type(at) in (float, int) and now - 7 * 86400 < at <= now and isinstance(value.get("detail"), str):
        entry = {"detail": scrub_sensitive_text(value["detail"], max_len=160), "at": at}
        if isinstance(value.get("reconcile_required"), bool):
            entry["reconcile_required"] = value["reconcile_required"]
        return entry


_JOB_LAST_ERRORS = RuntimeConfigCache("replica_job_errors_v1", 300, _valid_job_error)
_BLOCKED_REASON = "暂未找到可用播放子号或目标空间不足，已暂停自动重试；新增子号或调整策略后自动恢复"
_REVIEW_REASON = "远端写入结果多次核对未确认，已转人工复核"


def _record_job_error(job_id: int, reason: str, *, bind=None) -> None:
    entry = {"detail": scrub_sensitive_text(reason, max_len=160), "at": time.time()}
    _JOB_LAST_ERRORS.update({str(job_id): entry}, bind=bind)


def _clear_job_error(job_id: int, *, bind=None) -> None:
    _JOB_LAST_ERRORS.update({str(job_id): None}, bind=bind)


def _get_job_error(job_id: int, *, bind=None) -> str:
    return (_JOB_LAST_ERRORS.get(str(job_id), bind=bind) or {}).get("detail", "")


def _job_outcome(jid, state, result=None, *, bind):
    if state in _SUCCESS_STATES:
        if _get_job_error(jid, bind=bind):
            _clear_job_error(jid, bind=bind)
    elif result is not None and not result.ok and getattr(result, "reason", ""):
        reason = str(result.reason)
        if reason == "batch_filename_conflict":
            reason = "目标目录中有同名文件，暂时无法确认是否为同一版本"
        _record_job_error(jid, reason, bind=bind)
    return state


TRANSITIONS = {
    "discovered": {"planned", "blocked", "cancelled", "executing"},
    "queued": {"executing", "blocked", "cancelled"},
    "cancelled": {"queued"}, "completed": set(), "verified": set(),
    "planned": {"budget_reserved", "retry_wait", "blocked"},
    "budget_reserved": {"executing", "retry_wait"},
    "executing": {"blocked", "verifying", "uncertain", "failed", "queued", "completed", "verified"},
    "verifying": {"ready", "uncertain", "failed", "retry_wait"},
    "uncertain": {"reconciling"},
    "reconciling": {"verifying", "failed", "retry_wait", "blocked", "queued", "uncertain", "completed"},
    "blocked": {"queued", "uncertain", "cancelled"}, "retry_wait": {"planned"}, "failed": {"queued", "uncertain"}, "ready": set(),
}


def enqueue_playback_demand(db, demand=None, **kwargs):
    from app.services import pro_engine_bridge
    routing = pro_engine_bridge.module("routing")
    if not routing or not routing.can_materialize():
        return None
    from app.services import core_client
    core_client.require_inprocess()
    data = PlaybackDemand.model_validate(demand or kwargs)
    key = (f"{data.drive_type}:{data.source_account_id}:{data.source_fid}:{data.source_version}:"
           f"{data.target_account_id}:{data.job_type}")
    digest = hashlib.sha256(key.encode()).hexdigest()
    stmt = select(Job).where(Job.dedupe_hash == digest)
    job = db.scalar(stmt)
    if job is None:
        try:
            with db.begin_nested():
                job = Job(**data.model_dump(), dedupe_key=key, dedupe_hash=digest,
                          state="discovered", priority="P1", attempts=0)
                db.add(job)
                db.flush()
        except IntegrityError:
            job = db.scalars(stmt.with_for_update()).one()
    if any(getattr(job, k) != val for k, val in data.model_dump().items()
           if k != "target_account_id" or val != 0):
        raise ValueError("ambiguous demand identity")
    if job.state == "completed":
        source = replica_state.source_file(db, job.source_account_id, job.source_fid)
        active = db.scalars(select(MediaReplica).filter_by(origin_account_id=job.source_account_id,
            replica_account_id=job.target_account_id, source_fid=job.source_fid, state="active", replica_role="sub_player"))
        if not source or not any(r.replica_fid and replica_state.matches(r, source.size, **replica_state.identity(source)) for r in active):
            db.execute(update(Job).where(Job.id == job.id, Job.state == "completed").values(
                state="queued", retry_count=0, lease_until=None, next_retry_at=None))
            db.refresh(job)
    return job


def transition_job(db, job, state):
    if state not in TRANSITIONS[job.state]:
        raise ValueError(f"invalid transition {job.state} -> {state}")
    result = db.execute(update(Job).where(Job.id == job.id, Job.state == job.state).values(
        state=state, attempts=Job.attempts + int(state == "executing")))
    if result.rowcount != 1:
        raise ValueError("concurrent transition")
    db.refresh(job)
    return job


def recover_replica_jobs(db):
    now = datetime.now(timezone.utc)
    return db.execute(update(Job).where(Job.state.in_(("executing", "reconciling")),
        or_(Job.lease_until.is_(None), Job.lease_until <= now)).values(
        state="uncertain", lease_until=None, next_retry_at=None).execution_options(synchronize_session="fetch")).rowcount


GROUPS = {
    "pending": ("discovered", "queued"),
    "running": ("running", "executing", "verifying", "reconciling", "budget_reserved"),
    "completed": ("verified", "completed", "ready"),
    "failed": ("failed",),
    "blocked": ("blocked",),
    "cancelled": ("cancelled",),
}
PENDING = GROUPS["pending"]
logger = logging.getLogger(__name__)


def _utc(value):
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _job_error_detail(job, file, accounts, latest_share_err):
    if job.state in _SUCCESS_STATES:
        return ""
    detail = _get_job_error(job.id)
    if job.state == "blocked":
        return detail or _BLOCKED_REASON
    if detail:
        return detail
    target = accounts.get(job.target_account_id)
    if job.state in PENDING and file and target:
        ok, code, reason = _target_passes_preflight(accounts.get(job.source_account_id), target, file.size)
        if not ok:
            return reason or code
    error, created = latest_share_err.get((job.source_account_id, job.drive_type), ("", None))
    if not created or not job.updated_at:
        return ""
    share_dt = created if created.tzinfo else created.replace(tzinfo=timezone.utc)
    updated = job.updated_at if job.updated_at.tzinfo else job.updated_at.replace(tzinfo=timezone.utc)
    return scrub_sensitive_text(error) if abs((share_dt - updated).total_seconds()) <= 180 else ""


def _job_rows(db, jobs):
    if not jobs:
        return []
    _JOB_LAST_ERRORS.hydrate(db.get_bind())
    ids = {aid for j in jobs for aid in (j.source_account_id, j.target_account_id)}
    accounts = {a.id: a for a in db.scalars(select(DriveAccount).where(DriveAccount.id.in_(ids)))}
    names = {aid: a.name for aid, a in accounts.items()}
    keys = [(j.source_account_id, j.source_fid) for j in jobs]
    files = {(f.account_id, f.fid): f for f in db.execute(
        select(File.account_id, File.fid, File.name, File.full_path, File.size).where(
            File.is_dir.is_(False), tuple_(File.account_id, File.fid).in_(keys)).order_by(File.id))}
    share = PlaybackTempShare
    pairs = {(j.source_account_id, j.drive_type) for j in jobs if j.state not in _SUCCESS_STATES}
    latest_share_err = {}
    if pairs:
        latest = select(func.max(share.id)).where(
            tuple_(share.master_account_id, share.drive_type).in_(pairs)).group_by(share.master_account_id, share.drive_type)
        latest_share_err = {(aid, drive): (error, created) for aid, drive, error, created in db.execute(
            select(share.master_account_id, share.drive_type, share.last_error, share.created_at)
            .where(share.id.in_(latest), share.state == "failed"))}
    rows = []
    for j in jobs:
        file = files.get((j.source_account_id, j.source_fid))
        rows.append(dict(id=j.id, drive_type=j.drive_type, job_type=j.job_type, priority=j.priority,
            source_account_id=j.source_account_id, target_account_id=j.target_account_id, source_fid=j.source_fid,
            source_account_name=names.get(j.source_account_id, f"#{j.source_account_id}"),
            target_account_name=names.get(j.target_account_id, f"#{j.target_account_id}" if j.target_account_id else "待绑定"),
            file_name=file.name if file else "", rel_path=file.full_path if file else "",
            last_error=_job_error_detail(j, file, accounts, latest_share_err),
            state=j.state, attempts=j.attempts, retry_count=j.retry_count,
            next_retry_at=_utc(j.next_retry_at) if j.next_retry_at else None, created_at=_utc(j.created_at), updated_at=_utc(j.updated_at)))
    return rows


def list_replica_jobs(db, *, state=None, drive_type=None, priority=None, page=1, page_size=20):
    page, page_size = max(1, page), min(100, max(1, page_size))
    query = select(Job)
    if drive_type:
        query = query.where(Job.drive_type == drive_type)
    counts = db.execute(query.with_only_columns(Job.state, Job.priority, func.count()).group_by(Job.state, Job.priority))
    summary = dict.fromkeys([*GROUPS, "P1", "P2", "P3"], 0)
    for status, rank, n in counts:
        for group, states in GROUPS.items():
            if status in states:
                summary[group] += n
        if rank in ("P1", "P2", "P3"):
            summary[rank] += n
    if state:
        query = query.where(Job.state.in_(GROUPS.get(state, (state,))))
    if priority:
        query = query.where(Job.priority == priority)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    jobs = db.scalars(query.order_by(Job.id.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return dict(items=_job_rows(db, jobs), total=total, page=page, page_size=page_size, summary=summary)


def _change(db, job_id, allowed, target):
    if any(target not in TRANSITIONS[old] for old in allowed):
        raise ValueError("invalid job transition")
    result = db.execute(update(Job).where(Job.id == job_id, Job.state.in_(allowed)).values(
        state=target, next_retry_at=None, lease_until=None, retry_count=0))
    if not result.rowcount:
        if db.get(Job, job_id) is None:
            raise not_found("NOT_FOUND", "铺片任务不存在")
        raise bad_request("VALIDATION_ERROR", "任务状态已变化，请刷新列表")
    bind = db.get_bind()
    after_session_commit(db, lambda: _clear_job_error(job_id, bind=bind))
    return {"id": job_id, "state": target}


def reactivate_blocked_replica_jobs(db, *, drive_type: str | None = None) -> int:
    criteria = [Job.state == "blocked"]
    if drive_type:
        criteria.append(Job.drive_type == drive_type)
    ids = db.scalars(select(Job.id).where(*criteria).with_for_update()).all()
    if not ids:
        return 0
    count = db.execute(update(Job).where(*criteria).values(
        state="queued", retry_count=0, lease_until=None, next_retry_at=None)).rowcount
    bind = db.get_bind()
    after_session_commit(db, lambda: _JOB_LAST_ERRORS.update(dict.fromkeys(map(str, ids)), bind=bind))
    return count


def retry_replica_job(db, job_id):
    from app.services import core_client
    core_client.require_inprocess()
    job = db.get(Job, job_id)
    if job and job.state in ("failed", "blocked"):
        error = _JOB_LAST_ERRORS.read_current(db).get(str(job_id), {})
        # Legacy review rows lost their retry count and may have no retained error.
        # An unbound blocked job could not have written to a destination.
        attempted = job.state == "failed" or (
            job.target_account_id > 0 and bool(job.attempts or job.retry_count or error)
        )
        required = error.get("reconcile_required")
        if job.retry_count >= 8 or required is True or (attempted and required is not False):
            return _change(db, job_id, (job.state,), "uncertain")
        return _change(db, job_id, (job.state,), "queued")
    if job and job.state == "uncertain":
        # Expedite verification without bypassing it.
        job.next_retry_at = None
        return {"id": job_id, "state": "uncertain"}
    return _change(db, job_id, ("cancelled",), "queued")


def cancel_replica_job(db, job_id):
    return _change(db, job_id, (*PENDING, "blocked"), "cancelled")


def _target_passes_preflight(source, target, file_size) -> tuple[bool, str, str]:
    if not target or not file_size or file_size <= 0:
        return True, "", ""
    from app.extensions.runtime.adapter_registry import AdapterRegistry
    from app.services.seeding_guardrails import check_seeding_target_preflight, shares_family_fid

    cfg = AdapterRegistry.parse_config_json(target.drive_type, target.config_json, target.cookie)
    if target.drive_type == "cloud189" and source and source.drive_type == target.drive_type:
        master_cfg = AdapterRegistry.parse_config_json(source.drive_type, source.config_json, source.cookie)
        if shares_family_fid(target.drive_type, master_cfg, cfg):
            return True, "", ""
    return check_seeding_target_preflight(getattr(target, "profile_json", None), file_size, account_config=cfg)


def _bind_target(db, job, *, preferred=None):
    from .policy_store import compiled, latest
    from .ledger_service import frozen

    if job.target_account_id:
        return True
    row = latest(db)
    if not row:
        return False
    policy = compiled(db, row)
    now = int(time.time())
    source = db.get(DriveAccount, job.source_account_id) if job.drive_type == 'cloud189' else None
    src_file = replica_state.source_file(db, job.source_account_id, job.source_fid)
    src_size = int(getattr(src_file, "size", 0) or 0)
    for node in policy.account_topology:
        if ((preferred is None or node.account_id == preferred)
                and node.drive_type == job.drive_type and node.role == "playback" and not is_existing_only(node.offload_mode)
                and not frozen(db, policy, node.account_id, now)
                and job.source_account_id in node.sources and policy.effective_accounts[node.account_id].enabled):
            cand = db.get(DriveAccount, node.account_id)
            if not cand or not cand.enabled or cand.runtime_status in {"disabled", "invalid", "expired", "frozen"}:
                continue
            ok, _, _ = _target_passes_preflight(source, cand, src_size)
            if not ok:
                continue
            job.target_account_id = node.account_id
            return True
    return False


def _unbound_state(db, job):
    retries = job.retry_count or 0
    created = job.created_at
    if created and created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    if retries >= 4 or (retries >= 2 and created and time.time() - created.timestamp() >= 3600):
        jid, bind = job.id, db.get_bind()
        after_session_commit(db, lambda: _record_job_error(jid, _BLOCKED_REASON, bind=bind))
        return "blocked"
    return "queued"


def _prepare_job(db, job, *, reconcile=False, batch=False):
    from .content_equivalence import object_version, verified_candidates
    from .policy_store import compiled, latest

    source = db.get(DriveAccount, job.source_account_id)
    if not job.target_account_id and not _bind_target(db, job):
        return _unbound_state(db, job)
    target = db.get(DriveAccount, job.target_account_id)
    if not target or target.runtime_status in {"disabled", "invalid", "expired", "frozen"}:
        return "failed"
    if not source or not source.enabled or not target.enabled or source.id == target.id:
        return "failed"
    if source.drive_type != job.drive_type or source.runtime_status in {"disabled", "invalid", "expired", "frozen"}:
        return "failed"
    file = db.scalars(select(File).where(File.account_id == source.id, File.fid == job.source_fid,
                                         File.is_dir.is_(False))).one_or_none()
    if not file or not file.full_path or not job.source_version:
        return "failed"
    if job.source_version not in (f"{file.fid}:{file.size or 0}", object_version(file)):
        return "failed"
    key = DL2_DRIVE_TYPE_TO_KEY.get(source.drive_type)
    if target.drive_type != source.drive_type or job.priority == "P3" or job.job_type == "verify":
        matches = verified_candidates(db, key, file.full_path, [source.id]) if key else []
        return "verified" if any(acc.id == target.id for _, acc, *_ in matches) else "failed"
    if job.source_version != replica_state.identity(file)["source_version"]:
        return "failed"
    if job.drive_type == "guangya" or job.job_type not in {"mirror", "rapid", "family", "share"}:
        return "failed"
    # The batch materializer checks the common policy once in its source read transaction.
    row = None if batch else latest(db)
    if row:
        policy = compiled(db, row)
        if is_existing_only(policy.effective_drives[job.drive_type].seed_mode):
            return "failed"
        player = replica_state.player_for(policy, source.id, target.id)
        if not player or is_existing_only(player.offload_mode):
            return "failed"
    if not file.size or file.size <= 0:
        return "failed"
    if not reconcile:
        ok_pre, pre_code, pre_reason = _target_passes_preflight(source, target, file.size)
        if not ok_pre:
            _record_job_error(job.id, pre_reason or pre_code, bind=db.get_bind())
            if pre_code in _BLOCKABLE and job.retry_count >= 5:
                return "blocked"
            return "failed" if pre_code in _TERMINAL_PREFLIGHT else "queued"
    return dict(master_account_id=source.id, target_sub_account_id=target.id, master_fid=file.fid,
                source_version=replica_state.identity(file)["source_version"], content_hash=file.content_hash or "",
                origin_rel_path=file.full_path, file_size=file.size, session_bind=db.get_bind())


def _execute_job(job_id, cancel_event, reconcile=False, *, job_lease=None):
    from app.services import core_client

    with session_scope(auto_commit=False) as reader:
        bind = reader.get_bind()
        job = reader.get(Job, job_id)
        retries = job.retry_count
        plan = _prepare_job(reader, job, reconcile=reconcile)
    if isinstance(plan, str):
        # A disabled target or changed source does not prove a timed-out write failed.
        # Preserve the read-only reconciliation fence even through operator retries.
        return _job_outcome(job_id, "uncertain" if reconcile and plan != "verified" else plan, bind=bind)
    if cancel_event and cancel_event.is_set():
        return "uncertain" if reconcile else "queued"
    result = core_client.materialize_replica_job(**plan, background_copy=True, reconcile_only=reconcile, job_lease=job_lease)
    return _job_outcome(job_id, _result_state(plan, result, reconcile=reconcile, retries=retries), result, bind=bind)


def _result_state(plan, result, *, reconcile=False, retries=0):
    if result.ok and result.replica_fid and result.file_size == plan["file_size"]:
        with session_scope(auto_commit=False) as reader:
            file = replica_state.source_file(reader, plan["master_account_id"], plan["master_fid"])
            if not file or file.size != plan["file_size"] or replica_state.identity(file)["source_version"] != plan["source_version"]:
                return "failed"
            rows = reader.scalars(select(MediaReplica).filter_by(origin_account_id=file.account_id,
                replica_account_id=plan["target_sub_account_id"], state="active", replica_role="sub_player",
                replica_fid=result.replica_fid))
            for row in rows:
                if not replica_state.matches(row, file.size, **replica_state.identity(file)):
                    continue
                if row.replica_drive_type == "115" and not valid_115_fid(row.replica_fid):
                    return "failed"
                digest = getattr(result, "upload_digest", "")
                if digest and replica_state.replica_digest(row) != digest:
                    return "failed"
                return "completed"
        return "uncertain"
    reason = str(getattr(result, "reason", ""))
    outcome = getattr(result, "write_outcome", "")
    from app.core.drive_content import DESTINATION_CONFLICTS, uncertain_response
    if reason in DESTINATION_CONFLICTS:
        return "failed"
    if outcome == "write_uncertain" or uncertain_response(reason):
        return "uncertain"
    if outcome == "confirmed_failed" and reason.startswith("quark_save_rejected:"):
        return "failed"
    if reconcile and reason != "destination_missing":
        return "uncertain"
    if reason in _BLOCKABLE and retries >= 5:
        return "blocked"
    if reason in _TERMINAL_PREFLIGHT or "单文件上限" in reason or "size_limit" in reason:
        return "failed"
    if reason in {"invalid_account_binding", "seed_mode_existing_only", "drive_jit_unsupported",
                  "mirror_only", "115_post_ingest_mirror_only", "source_missing", "source_changed"}:
        return "failed"
    if reason in {"destination_missing", "jit_busy", "rapid_upload_miss", "seed_target_space_insufficient"} or "budget" in reason:
        return "queued"
    return "uncertain" if reconcile or "destination" in reason else "queued"


def _due(now):
    return or_(Job.next_retry_at.is_(None), Job.next_retry_at <= now)


def _candidates(db, now, limit):
    # One per target before any target gets a second turn. Order groups by
    # their latest grant so rotation also works with a one-item batch.
    account = case((Job.target_account_id == 0, -Job.source_account_id), else_=Job.target_account_id)
    grants = select(account.label("aid"), func.max(Job.updated_at).label("last")).where(
        Job.attempts > 0).group_by(account).subquery()
    ranked = select(Job.id, Job.priority, account.label("aid"), func.row_number().over(
        partition_by=account, order_by=(Job.priority, Job.updated_at, Job.id)).label("turn")).where(
        Job.state.in_((*PENDING, "uncertain")), _due(now)).subquery()
    return list(db.scalars(select(ranked.c.id).outerjoin(grants, ranked.c.aid == grants.c.aid).order_by(
        ranked.c.turn, grants.c.last, ranked.c.priority, ranked.c.id).limit(max(0, min(50, limit)))))


def _finish(db, job, state, attempt, lease_token=None, *, review=False):
    retry = state in ("uncertain", "queued")
    retries = job.retry_count + 1 if retry else (job.retry_count if review else 0)
    now = datetime.now(timezone.utc)
    delay = min(1800, 30 << min(6, job.retry_count))
    return db.execute(update(Job).where(Job.id == job.id, Job.state.in_(("executing", "reconciling")),
        Job.attempts == attempt, Job.lease_until > now,
        Job.lease_until == lease_token if lease_token else True).values(state=state, updated_at=now, lease_until=None,
        next_retry_at=now + timedelta(seconds=delay) if retry else None,
        retry_count=retries).execution_options(synchronize_session=False)).rowcount


# The shell cannot import the protected materializer. Keep the claim cap in sync with its transfer cap.
BATCH_115_MIRROR_CHUNK = 25


def _claim_siblings(db, first, now, seen):
    if (first.state != "executing" or first.drive_type != "115" or first.job_type != "mirror"
            or first.priority == "P3" or first.target_account_id <= 0):
        return {}
    file = replica_state.source_file(db, first.source_account_id, first.source_fid)
    if not file or not file.full_path or not (file.content_hash or "").strip():
        return {}
    path = PurePosixPath(file.full_path)
    names, fids = {path.name}, {first.source_fid}
    # Equality with the prefix plus basename excludes nested folders and treats LIKE metacharacters literally.
    prefix = file.full_path[:-len(path.name)]
    sid = first.target_account_id
    stmt = select(Job, File.full_path).join(File, (File.account_id == Job.source_account_id)
        & (File.fid == Job.source_fid)).where(
        Job.drive_type == "115", Job.job_type == "mirror", Job.priority != "P3",
        Job.source_account_id == first.source_account_id, Job.target_account_id.in_((0, sid)),
        Job.state.in_(PENDING), _due(now), Job.id.not_in(seen), File.is_dir.is_(False),
        func.trim(File.content_hash) != "", File.full_path == prefix + File.name, File.name != path.name
    ).order_by(Job.priority, Job.updated_at, Job.id).limit(BATCH_115_MIRROR_CHUNK - 1)
    siblings = {}
    for job, full_path in db.execute(stmt.with_for_update(skip_locked=True, of=Job)).all():
        candidate = PurePosixPath(full_path)
        if candidate.parent != path.parent or candidate.name in names or job.source_fid in fids:
            continue
        original = job.target_account_id
        if not original and not _bind_target(db, job, preferred=sid):
            continue
        # Persist a zero-target binding only if the same conditional lease update wins.
        with db.no_autoflush:
            claimed = db.execute(update(Job).where(Job.id == job.id, Job.state.in_(PENDING), _due(now),
                Job.target_account_id == original).values(target_account_id=sid, state="executing",
                attempts=Job.attempts + 1, updated_at=now, lease_until=first.lease_until)
                .execution_options(synchronize_session=False))
            db.refresh(job)
        if claimed.rowcount:
            siblings[job.id] = (job.id, job.attempts, job.lease_until)
            names.add(candidate.name)
            fids.add(job.source_fid)
    return siblings


def _execute_batch_115(leases, cancel_event):
    from app.services import core_client

    states, plans, retries = {}, {}, {}
    with session_scope(auto_commit=False) as reader:
        jobs = {job.id: job for job in reader.scalars(select(Job).where(Job.id.in_(leases), Job.state == "executing",
                Job.lease_until > datetime.now(timezone.utc)))}
        for jid, lease in leases.items():
            job = jobs.get(jid)
            if not job or (jid, job.attempts, job.lease_until) != lease:
                states[jid] = "uncertain"
                continue
            plan = _prepare_job(reader, job, batch=True)
            if isinstance(plan, str):
                states[jid] = _job_outcome(jid, plan, bind=reader.get_bind())
            else:
                plans[jid] = dict(plan, job_lease=lease)
                retries[jid] = job.retry_count
    if not plans:
        return states
    if cancel_event and cancel_event.is_set():
        return {**states, **dict.fromkeys(plans, "queued")}
    first = next(iter(plans.values()))
    keys = ("master_fid", "origin_rel_path", "file_size", "source_version", "content_hash", "job_lease")
    results = core_client.materialize_replica_batch_115(master_account_id=first["master_account_id"],
        target_sub_account_id=first["target_sub_account_id"], session_bind=first["session_bind"],
        items=[{key: plan[key] for key in keys} for plan in plans.values()])
    for jid, plan in plans.items():
        result = results.get(plan["master_fid"])
        if result is None:
            states[jid] = "uncertain"
            continue
        state = _result_state(plan, result, retries=retries[jid])
        states[jid] = _job_outcome(jid, state, result, bind=plan["session_bind"])
    return states


def run_replica_jobs_batch_once(limit=5, *, cancel_event=None):
    from app.services import core_client
    core_client.require_inprocess()
    from app.services import pro_engine_bridge
    routing = pro_engine_bridge.module("routing")
    if not routing or not routing.can_materialize():
        return {"processed": 0, "states": []}
    with session_scope() as db:
        recover_replica_jobs(db)
        ids = _candidates(db, datetime.now(timezone.utc), limit)
    results, seen = {}, set()
    for job_id in ids:
        if job_id in seen:
            continue
        if cancel_event and cancel_event.is_set():
            break
        with session_scope() as db:
            now = datetime.now(timezone.utc)
            claimed = db.execute(update(Job).where(Job.id == job_id, Job.state.in_((*PENDING, "uncertain")),
                _due(now)).values(state=case((Job.state == "uncertain", "reconciling"), else_="executing"),
                attempts=Job.attempts + 1, updated_at=now, lease_until=now + timedelta(minutes=15)))
            if not claimed.rowcount:
                continue
            job = db.get(Job, job_id)
            attempt, reconcile = job.attempts, job.state == "reconciling"
            token = job.lease_until
            if not _bind_target(db, job):
                state = _unbound_state(db, job)
                if _finish(db, job, state, attempt):
                    results[job_id] = state
                continue
            leases = {job_id: (job_id, attempt, token)}
            seen.add(job_id)
            leases.update(_claim_siblings(db, job, now, seen))
            seen.update(leases)
        try:
            if len(leases) > 1:
                states = _execute_batch_115(leases, cancel_event)
            else:
                states = {job_id: _execute_job(job_id, cancel_event, reconcile, job_lease=leases[job_id])}
        except Exception as exc:
            logger.warning("Replica job %d deferred: %s", job_id, type(exc).__name__)
            states = dict.fromkeys(leases, "uncertain")
        with session_scope() as db:
            for jid, attempt, token in leases.values():
                job = db.get(Job, jid)
                if not job:
                    continue
                review = job.state == "reconciling" and job.retry_count >= 8 and states[jid] == "uncertain"
                state = "failed" if review else states[jid]
                if _finish(db, job, state, attempt, token, review=review):
                    results[jid] = state
                    if review:
                        _JOB_LAST_ERRORS.update_in_session(db, {str(jid): {
                            "detail": _REVIEW_REASON, "at": time.time(), "reconcile_required": True}})
    return {"processed": len(results), "states": results}
