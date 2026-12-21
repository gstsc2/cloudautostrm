"""Admission journal. All mutations run inside a short caller-owned transaction."""
from datetime import datetime, timezone
import hashlib
import math
import time
from uuid import uuid4

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import OperationalError

from app.core.errors import ApiError, conflict
from app.db.session import is_lock_error, session_scope
from app.core.routing_v2_contracts import (
    AdmissionDecision, AdmissionPermit, LedgerAck, LedgerCommitRequest, LedgerRecoverRequest,
    LedgerRecoverResponse, RoutingPolicyV2,
)
from app.models.routing_v2 import AdmissionSecurityLedger as Entry, RoutingPolicyRevision
from .policy_store import LEDGER_COMMIT_SECONDS, effective_account_limits, ensure_policy_v2_initialized, latest, ledger_lock_budget
from .proxy_detection import normalize_ip
from app.core.routing_identity import physical_key


_FREEZE_EXEMPT_WRITE_OPS = frozenset({"cleanup", "revoke_share", "share_revoke", "replica_gc", "ephemeral_gc"})


class LedgerDenied(ApiError):
    def __init__(self, row, reason):
        super().__init__("VALIDATION_ERROR", reason, http_status=409)
        self.response = dict(ok=False, deterministic=True, denied_reason=reason,
                             authority_epoch=row.authority_epoch, ledger_revision=row.revision)


def _utc(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).replace(tzinfo=None)


def _cutoff(db, seconds):
    # Include historical SQLite CURRENT_TIMESTAMP values stored without fractions.
    value = _utc(seconds)
    return value.isoformat(" ") if db.get_bind().dialect.name == "sqlite" else value


def _authority(db, *, bump=0):
    from .policy_store import max_epoch
    row = latest(db, lock=True) or ensure_policy_v2_initialized(db)
    if bump:
        row.authority_epoch = max_epoch(db, row) + bump
        db.flush()
    return row


def _current_policy(db, row):
    from .policy_store import compiled
    return compiled(db, row, migration_warning=False, migrate=True)


def enabled_node(policy, aid, drive):
    node = next((n for n in policy.account_topology if n.account_id == aid), None)
    if node and node.drive_type == drive and policy.effective_accounts[aid].enabled:
        return node
    return None


def _identity(policy, aid, drive=""):
    node = next((n for n in policy.account_topology if n.account_id == aid), None)
    return physical_key(node, aid, node.drive_type if node else drive)


def _physical_ids(policy, account_id):
    key = _identity(policy, account_id)
    return sorted(n.account_id for n in policy.account_topology
                  if physical_key(n, n.account_id, n.drive_type) == key) or [account_id]


def _recovery_key(policy, aid, drive, uid):
    """Normalize legacy non-115 keys without assigning a reused ID's new identity."""
    from app.core.routing_identity import identity
    if not uid:
        return _identity(policy, aid, drive)
    if drive == "115":
        return identity(drive, aid, uid)
    return identity(drive, aid, "" if uid == f"acct:{drive}:{aid}" else uid)


def _scope(key, ids):
    drive, _, raw = key.partition(":")
    legacy = [f"acct:{drive}:{aid}" for aid in ids]
    if drive == "115":
        legacy.extend(("115:unknown", raw))
    elif raw.startswith("custom:"):
        legacy.extend((raw[7:], f"{drive}:{raw[7:]}", key))
    return and_(Entry.drive_type == drive, or_(Entry.physical_uid == key,
        and_(Entry.account_id.in_(ids), or_(Entry.physical_uid.is_(None), func.lower(Entry.physical_uid).in_(legacy)))))


def _blocked(db, scope, now, aid, token):
    active = select(Entry).where(scope, Entry.kind == "risk_freeze",
                                 Entry.state == "committed", Entry.expires_at_unix > now)
    if not token:
        return db.scalar(active.with_only_columns(Entry.id).limit(1)) is not None
    # A token can cover exactly one 50006 row. A concurrent 429 or an
    # unrelated physical alias must still veto the operation.
    rows = db.scalars(active.limit(2)).all()
    return not (len(rows) == 1 and rows[0].operation == "ephemeral_recovery"
                and rows[0].drive_type == "123pan" and rows[0].account_id == aid
                and rows[0].permit_id == token)


def frozen(db, policy, aid, now, token=""):
    return _blocked(db, _scope(_identity(policy, aid), _physical_ids(policy, aid)), now, aid, token)


def bind_115_history(db, bindings):
    """Migrate legacy aliases once, including released reservations still billed for 24 h."""
    from app.core.cloud115_identity import extract_115_uid

    if not bindings:
        return
    by_id = {aid: key for aid, key, _ in bindings}
    aliases = {alias: key for _, key, old in bindings for alias in old
               if alias and alias != "115:unknown" and not extract_115_uid(config={"identity_key": alias})}
    now = int(time.time())
    relevant = and_(Entry.kind.notin_(("outcome_event", "redirect_session")),
                    or_(Entry.expires_at_unix > now, and_(_billable_reservation(),
                        Entry.created_at >= _cutoff(db, now - 86400))))
    rows = db.execute(select(Entry.account_id, Entry.physical_uid).distinct().where(
        Entry.drive_type == "115", relevant,
        or_(Entry.account_id.in_(by_id), Entry.physical_uid.in_(aliases)),
        or_(Entry.physical_uid.is_(None), Entry.physical_uid.not_in(set(by_id.values()) - {"115:unknown"}))))
    for aid, old in rows.all():
        # A reused account ID must never move another numeric UID's history.
        uid = extract_115_uid(config={"identity_key": old})
        key = f"115:{uid}" if uid else by_id.get(aid) or aliases.get(old) or "115:unknown"
        if key != old:
            db.execute(update(Entry).where(Entry.drive_type == "115", Entry.account_id == aid,
                Entry.physical_uid == old, relevant).values(physical_uid=key))


def bind_old_rows(db, node):
    if node.drive_type == "115":
        return  # import_topology pins these before credentials change
    db.execute(update(Entry).where(Entry.account_id == node.account_id, Entry.drive_type == node.drive_type,
                Entry.kind.notin_(("outcome_event", "redirect_session")), Entry.physical_uid.is_(None))
               .values(physical_uid=physical_key(node, node.account_id, node.drive_type)))


def _clear_windows(db, ids, key):
    # A released reservation still contributes its original weighted 24 h cost.
    count = db.execute(delete(Entry).where(
        _scope(key, ids), Entry.kind.in_(("exposure", "ip_history")))).rowcount
    return count + db.execute(update(Entry).where(
        _scope(key, ids), Entry.kind == "reservation", Entry.state.in_(("reserved", "uncertain"))
    ).values(state="cancelled", expires_at_unix=int(time.time()))).rowcount


def clear_account_ledger(db, account_id, *, expected_epoch=None):
    from app.services import dl2_strict_lease

    # The UDS owner also holds this RLock through commit and refcount publication.
    with dl2_strict_lease._RESERVE_LOCK:
        return _clear_locked(db, account_id, expected_epoch)


def _clear_locked(db, account_id, expected_epoch):
    from app.services import dl2_strict_lease
    row = _authority(db)
    if expected_epoch is not None and expected_epoch != row.authority_epoch:
        raise conflict("VALIDATION_ERROR", "Stale authority")
    policy = _current_policy(db, row)
    ids = _physical_ids(policy, account_id)
    from .policy_store import max_epoch
    row.authority_epoch = max_epoch(db, row) + 1
    db.flush()
    result = dict(ok=True, authority_epoch=row.authority_epoch, cleared_ledger=_clear_windows(db, ids, _identity(policy, account_id)),
                  cleared_active=0, cleared_cooldown=0, cleared_total=0)
    from app.services.playback_sync import clear_router_cooldown
    for aid in ids:
        clear_router_cooldown(db, aid)
        counts = dl2_strict_lease.clear_account_leases_and_cooldowns(db, account_id=aid)
        for key in ("cleared_active", "cleared_cooldown", "cleared_total"):
            result[key] += counts[key]
    result["cleared_legacy"] = result["cleared_total"]
    result["cleared_total"] += result["cleared_ledger"]
    return result


def _write_denial(db, scope, purpose, now, cap, cost=1, entry_key=None, aid=0, token=""):
    if token:
        if purpose != "ephemeral" or cost != 1 or entry_key != "ephemeral:" + token:
            return "risk_freeze"
        if db.scalar(select(Entry.id).where(Entry.entry_hash == hashlib.sha256(entry_key.encode()).hexdigest())):
            return "write_budget_exhausted"
    if str(purpose or "").strip().lower() not in _FREEZE_EXEMPT_WRITE_OPS and _blocked(db, scope, now, aid, token):
        return "risk_freeze"
    charges = select(func.sum(Entry.cost)).where(scope, Entry.kind == "write_budget", Entry.state == "committed")
    if entry_key:
        charges = charges.where(Entry.entry_hash != hashlib.sha256(entry_key.encode()).hexdigest())
    for seconds, limit in ((60, cap.write_per_min), (3600, cap.write_per_hour)):
        charged = db.scalar(charges.where(Entry.expires_at_unix > now + 3600 - seconds))
        if (charged or 0) + cost > limit:
            return "write_budget_exhausted"
    return ""


def local_write_permit(db, aid, drive, purpose):
    row = _authority(db)
    policy = _current_policy(db, row)
    node = next((a for a in policy.account_topology if a.account_id == aid), None)
    from app.core.routing_v2_contracts import DrivePack, is_existing_only
    pack = policy.drive_packs.get(drive, DrivePack())
    purpose = str(purpose or "").strip().lower()
    if not pack.enabled or not enabled_node(policy, aid, drive):
        return False, "account_disabled"
    cap = policy.effective_drives[drive]
    if purpose in ("replica_gc", "ephemeral_gc"):
        if not cap.remote_delete or not cap.auto_eviction or not node:
            return False, "remote_delete_disabled"
    elif purpose not in _FREEZE_EXEMPT_WRITE_OPS:
        if (is_existing_only(cap.seed_mode)
                or (node and is_existing_only(node.offload_mode))):
            return False, "seed_mode_existing_only"
    now = int(time.time())
    uid = _identity(policy, aid, drive)
    scope = _scope(uid, _physical_ids(policy, aid))
    from app.core import ephemeral_recovery
    token = ephemeral_recovery.scope(aid, drive) if purpose == "ephemeral" else ""
    key = "ephemeral:" + token if token else uuid4().hex
    denial = _write_denial(db, scope, purpose, now, cap, entry_key=key, aid=aid, token=token)
    if denial:
        return False, denial
    _store(db, AdmissionPermit(account_id=aid, physical_uid=uid, drive_type=drive, operation=purpose,
        authority_epoch=row.authority_epoch, policy_revision=row.revision, permit_id=key, entry_key=key,
        viewer_egress="", egress_trust="unknown", kind="write_budget", state="committed", expires_at_unix=now + 3600))
    return True, ""


def _freeze_key(db, policy, aid, drive):
    from app.models import DriveAccount
    from .policy_store import account_key
    account = db.get(DriveAccount, aid)
    if account and account.drive_type != drive:
        raise conflict("VALIDATION_ERROR", "physical_identity_mismatch")
    if any(n.account_id == aid and n.drive_type == drive for n in policy.account_topology):
        return _identity(policy, aid, drive)
    if not account:
        raise conflict("VALIDATION_ERROR", "physical_identity_mismatch")
    return account_key(account, aid, drive)


def freeze_local_account(db, account_id, drive_type, seconds, token=""):
    from .policy_store import RULES_PENDING
    row = _authority(db, bump=1)
    row.go_snapshot_error = RULES_PENDING
    key = token or uuid4().hex
    uid = _freeze_key(db, _current_policy(db, row), account_id, drive_type)
    deadline = int(time.time()) + seconds
    _store(db, AdmissionPermit(account_id=account_id, physical_uid=uid, drive_type=drive_type,
        operation="ephemeral_recovery" if token else "freeze",
        authority_epoch=row.authority_epoch, policy_revision=row.revision, permit_id=key, entry_key=key,
        viewer_egress="", egress_trust="unknown", kind="risk_freeze", state="committed",
        expires_at_unix=deadline))
    return deadline


def _extend_window(db, item, now, history_until):
    # Keep each grant's key and deadline. _denial counts distinct egresses,
    # so cancelling any member leaves exactly the longest surviving lease.
    owner = ()
    if item.kind == "exposure":
        # Legacy 115 leases have no separate exposure key. Only compact them
        # within the mandatory, non-releasable IP history window.
        if (item.operation == "proxy_stream" or item.drive_type != "115"
                or item.entry_key != item.permit_id or item.expires_at_unix > history_until):
            return False
        owner = (Entry.account_id == item.account_id, Entry.operation != "proxy_stream",
                 or_(Entry.entry_key == Entry.permit_id, Entry.permit_id == "shared"),
                 Entry.expires_at_unix <= history_until)
    window = db.scalar(select(Entry).where(
        _scope(item.physical_uid, [item.account_id]), Entry.kind == item.kind,
        *owner,
        Entry.viewer_egress == item.viewer_egress, Entry.expires_at_unix > now,
        Entry.state.notin_(("cancelled", "expired"))).limit(1).with_for_update())
    if window is None:
        return False
    if window.permit_id != item.permit_id and item.kind == "exposure":
        window.permit_id = "shared"
    window.physical_uid = item.physical_uid
    window.expires_at_unix = max(window.expires_at_unix, item.expires_at_unix)
    db.flush()
    return True


def _store(db, item, now=None, *, history_until=0):
    now = int(time.time()) if now is None else now
    if not item.physical_uid:
        from app.models import DriveAccount
        from .policy_store import account_key
        item.physical_uid = account_key(db.get(DriveAccount, item.account_id), item.account_id, item.drive_type)
    if (item.kind in ("exposure", "ip_history") and item.state in ("history_only", "exposed")
            and _extend_window(db, item, now, history_until)):
        return
    digest = hashlib.sha256(item.entry_key.encode()).hexdigest()
    entry = db.scalar(select(Entry).where(Entry.entry_hash == digest).with_for_update())
    new_freeze = item.kind == "risk_freeze" and item.state == "committed" and (entry is None or entry.state != "committed")
    if item.state in ("cancelled", "expired"):
        if entry is None or (item.kind == "exposure" and entry.permit_id == "shared"):
            return  # An unmatched release must never create a reservation or a charge.
    if entry is None:
        db.add(Entry(**item.model_dump(), entry_hash=digest, created_at=_utc(now)))
    else:
        if item.kind == "exposure" and item.state == "cancelled" and entry.physical_uid:
            # The current policy authenticated the release. Match the exact
            # original grant without moving its history to a replacement UID.
            item.physical_uid = entry.physical_uid
        entry.physical_uid = entry.physical_uid or item.physical_uid
        for key in ("physical_uid", "account_id", "drive_type", "kind", "permit_id", "viewer_egress", "operation", "cost"):
            if getattr(entry, key) != getattr(item, key):
                raise conflict("VALIDATION_ERROR", "Ledger key collision")
        if item.kind != "ip_history":
            entry.state = item.state
            entry.authority_epoch = item.authority_epoch
        entry.expires_at_unix = max(entry.expires_at_unix, item.expires_at_unix)
    db.flush()
    if new_freeze:
        from app.db.session import after_session_commit
        from app.services.background_jobs import background_job_manager
        from app.services.workflow_engine import dispatch_workflow_event, in_workflow, is_event_subscribed
        ctx = {"account_id": item.account_id, "drive_type": item.drive_type, "issues_count": 1}

        def emit_freeze():
            if is_event_subscribed("risk_freeze") and not in_workflow():
                background_job_manager.submit_ephemeral(
                    lambda: dispatch_workflow_event("risk_freeze", ctx), name="wf-risk-freeze")

        after_session_commit(db, emit_freeze)


def _history(db, item, minutes, now):
    if minutes:
        _store(db, item.model_copy(update={
            "kind": "ip_history", "state": "history_only", "entry_key": f"history:{hashlib.sha256(item.entry_key.encode()).hexdigest()}",
            "expires_at_unix": now + minutes * 60}), now)


def import_lease(db, lease):
    if lease.drive_key != "115" or not lease.client_ip or lease.state == "reserved":
        return
    touched = int(lease.updated_at.replace(tzinfo=timezone.utc).timestamp())
    expiry = int(lease.lease_hold_until.replace(tzinfo=timezone.utc).timestamp())
    key = f"legacy:{lease.id}"
    item = AdmissionPermit(account_id=lease.account_id, drive_type="115", viewer_egress=normalize_ip(lease.client_ip),
        egress_trust="direct_verified", permit_id=key, entry_key=key, authority_epoch=1, policy_revision=1,
        kind="exposure", state="exposed", expires_at_unix=expiry)
    if lease.state == "active" and expiry > time.time():
        _store(db, item)
    minutes = effective_account_limits(RoutingPolicyV2(), lease.account_id, "115")[1]
    if touched + minutes * 60 > time.time():
        _history(db, item, minutes, touched)


def _limits(policy, aid, drive):
    account = enabled_node(policy, aid, drive)
    if not account:
        raise conflict("VALIDATION_ERROR", "account_disabled")
    effective = policy.effective_accounts[aid]
    return account, effective.ip_history_min, effective.max_egress


def _billable_reservation():
    # A first cache hit can reserve an egress without signing another link.
    return and_(Entry.kind == "reservation", Entry.operation != "cache_hit")


def _charged(db, item, since, ids):
    # One row per reservation, including released grants. Keep weighted costs
    # and exclude only an idempotent retry, via a unique lookup by digest.
    digest = hashlib.sha256(item.entry_key.encode()).hexdigest()
    prior = select(Entry.id).where(Entry.entry_hash == digest).scalar_subquery()
    count, cost = db.execute(select(func.count(), func.sum(Entry.cost)).where(
        _scope(item.physical_uid, ids), _billable_reservation(),
        Entry.created_at >= _cutoff(db, since), Entry.id != func.coalesce(prior, -1))).one()
    return int(cost) if count else 0


def _denial(db, item, policy, now, token=""):
    if not enabled_node(policy, item.account_id, item.drive_type):
        return "account_disabled"
    account, minutes, limit = _limits(policy, item.account_id, item.drive_type)
    if frozen(db, policy, item.account_id, now, token):
        return "risk_freeze"
    if item.egress_trust in ("unknown", "ambiguous"):
        return "unverified_egress"
    if item.egress_trust == "home_egress_verified" and not (
        policy.deployment.environment == "home_nas" and policy.deployment.verified_home_egress
    ):
        return "unverified_home"
    ids = _physical_ids(policy, item.account_id)
    item.physical_uid = _identity(policy, item.account_id, item.drive_type)
    active = (_scope(item.physical_uid, ids), Entry.expires_at_unix > now,
              Entry.state.notin_(("cancelled", "expired")))
    if minutes and db.scalar(select(Entry.id).where(
            *active, Entry.kind == "ip_history", Entry.viewer_egress != item.viewer_egress).limit(1)):
        return "recent_ip_history"
    if limit and db.scalar(select(func.count(func.distinct(Entry.viewer_egress))).where(
            *active, Entry.kind.in_(("reservation", "exposure")), Entry.viewer_egress != item.viewer_egress)) >= limit:
        return "egress_capacity"
    if account and item.kind == "reservation" and item.operation != "cache_hit":
        if account.daily_redirect_limit and _charged(db, item, now - 86400, ids) + item.cost > account.daily_redirect_limit:
            return "daily_budget"
        if account.max_qps:
            # Both engines evaluate whole Unix seconds, with an open QPS lower bound.
            since = now - math.ceil(min(86401, max(1, 1 / account.max_qps))) + 1
            if _charged(db, item, since, ids) + item.cost > max(1, account.max_qps):
                return "resolve_budget"
    return ""


def _commit_head(db):
    try:
        return latest(db, lock=True)
    except OperationalError as exc:
        # Only a failed initial lock is safe to retry. Never echo the request's
        # epoch, which could hide a concurrent administrative clear.
        if db.is_active and (is_lock_error(exc) or exc.orig.args[:1] in ((1205,), (1213,))):
            current = latest(db, refresh=True)
            if current is not None:
                raise LedgerDenied(current, "ledger_busy") from exc
        raise


def commit_ledger_entries(db, request):
    data = LedgerCommitRequest.model_validate(request)
    with ledger_lock_budget(db):
        row = _commit_head(db)
    row = row or ensure_policy_v2_initialized(db)
    for item in data.entries:
        if item.authority_epoch != row.authority_epoch:
            raise conflict("VALIDATION_ERROR", "Stale authority")
        if item.policy_revision != row.revision:
            raise LedgerDenied(row, "stale_policy")
    item = data.entries[0]
    if (len(data.entries) == 1 and item.kind == "reservation" and item.state == "expired"
            and item.expires_at_unix <= int(time.time()) and data.evaluated_at):
        # An expired reservation cannot arrive late: the same head lock
        # serializes writers and _commit_batch rejects it past its deadline.
        # A missing receipt is the only proof that a tentative debit can go.
        digest = hashlib.sha256(item.entry_key.encode()).hexdigest()
        if db.scalar(select(Entry.id).where(Entry.entry_hash == digest)) is None:
            raise LedgerDenied(row, "reservation_not_recorded")
    policy = _current_policy(db, row)
    wall = int(time.time())
    # Keep the original debit timestamp through busy retries. Never extend
    # future clock skew or use this timestamp to validate reservation expiry.
    now = data.evaluated_at if data.evaluated_at and wall - LEDGER_COMMIT_SECONDS <= data.evaluated_at <= wall + 5 else wall
    with db.begin_nested():
        return _commit_batch(db, data, row, policy, wall, now)


def _commit_batch(db, data, row, policy, wall, now):
    for item in data.entries:
        aid, drive = item.account_id, item.drive_type
        history_until = 0
        release = item.state in ("cancelled", "expired")
        if not release and item.kind != "risk_freeze" and not enabled_node(policy, aid, drive):
            raise LedgerDenied(row, "account_disabled")
        key = _identity(policy, aid, drive)
        if item.kind == "risk_freeze" and not release:
            key = _freeze_key(db, policy, aid, drive)
        legacy = {f"acct:{drive}:{aid}"}
        if key == f"115:unknown:{aid}":
            legacy.add("115:unknown")
        if item.physical_uid and item.physical_uid != key and item.physical_uid not in legacy:
            raise LedgerDenied(row, "physical_identity_mismatch")
        item.physical_uid = key
        if item.kind == "write_budget" and item.state == "committed":
            scope = _scope(item.physical_uid, _physical_ids(policy, item.account_id))
            reason = _write_denial(db, scope, item.operation, wall, policy.effective_drives[drive], item.cost, item.entry_key, aid, data.ephemeral_recovery)
            if reason:
                raise LedgerDenied(row, reason)
            item.expires_at_unix = max(item.expires_at_unix, now + 3600)
        if item.kind == "ip_history" and item.state != "history_only":
            raise conflict("VALIDATION_ERROR", "IP history is immutable")
        if item.kind in ("reservation", "exposure", "ip_history"):
            item.viewer_egress = normalize_ip(item.viewer_egress)
            if item.kind == "reservation" and item.state in ("reserved", "uncertain"):
                item.expires_at_unix = min(now + 25, item.expires_at_unix)
                if item.expires_at_unix <= wall:
                    raise LedgerDenied(row, "reservation_expired")
            if item.state in ("reserved", "exposed", "committed", "uncertain"):
                try:
                    reason = _denial(db, item, policy, now, data.ephemeral_recovery)
                except ApiError as exc:
                    raise LedgerDenied(row, exc.message) from exc
                if reason:
                    raise LedgerDenied(row, reason)
            if item.kind == "exposure" and item.state == "exposed":
                minutes = _limits(policy, aid, drive)[1]
                _history(db, item, minutes, now)
                history_until = now + minutes * 60
        _store(db, item, now, history_until=history_until)
    stored = False
    if data.demand:
        from .replica_jobs import enqueue_playback_demand
        entry = data.entries[0]
        if (entry.kind != "reservation" or entry.state not in ("reserved", "committed")
                or entry.account_id != data.demand.source_account_id
                or entry.drive_type != data.demand.drive_type):
            raise LedgerDenied(row, "invalid_demand")
        stored = enqueue_playback_demand(db, data.demand) is not None
    return LedgerAck(authority_epoch=row.authority_epoch, accepted=len(data.entries), demand_stored=stored)


def _recovery_entries(entries, policy):
    # Compact redirects only in the recovery response, never discard the
    # durable keys that a later delivery cancellation must address.
    redirects = {}
    for entry in entries:
        permit = AdmissionPermit(**{c.name: getattr(entry, c.name) for c in Entry.__table__.columns
            if c.name in AdmissionPermit.model_fields and c.name != "physical_uid"},
            physical_uid=_recovery_key(policy, entry.account_id, entry.drive_type, entry.physical_uid))
        if permit.kind != "exposure" or permit.operation == "proxy_stream":
            yield permit
            continue
        key = permit.account_id, permit.physical_uid, permit.drive_type, permit.viewer_egress
        window = redirects.setdefault(key, permit)
        if window.permit_id != permit.permit_id:
            window.permit_id = "shared"
        window.expires_at_unix = max(window.expires_at_unix, permit.expires_at_unix)
    yield from redirects.values()


def recover_ledger_state(db, request=None):
    page = LedgerRecoverRequest.model_validate(request or {})
    now = int(time.time())
    if page.after_id:
        row = latest(db, lock=True)
        if not row or page.authority_epoch != row.authority_epoch:
            raise conflict("VALIDATION_ERROR", "Stale recovery cursor")
    else:
        row = _authority(db, bump=1)
        db.execute(update(Entry).where(Entry.expires_at_unix > now, Entry.state == "reserved")
                   .values(state="uncertain"))
    policy = _current_policy(db, row)
    active = and_(Entry.kind.notin_(("outcome_event", "redirect_session")), Entry.expires_at_unix > now, Entry.state.notin_(("cancelled", "expired")))
    recent = and_(_billable_reservation(), Entry.created_at >= _cutoff(db, now - 86400))
    # Page by source id, then coalesce charges to exact per-account seconds.
    # Never materialize expired permits or omit currently unlimited accounts.
    rows = db.execute(select(Entry.id, Entry.account_id, Entry.physical_uid, Entry.drive_type, Entry.cost, Entry.created_at, active, recent)
        .where(Entry.id > page.after_id, or_(active, recent)).order_by(Entry.id).limit(page.limit + 1)).all()
    charges = {}
    ids = []
    cursor = page.after_id
    for cursor, aid, uid, drive, cost, created, live, billable in rows[:page.limit]:
        if live:
            ids.append(cursor)
        if billable:
            key = aid, _recovery_key(policy, aid, drive, uid), int(created.replace(tzinfo=timezone.utc).timestamp())
            charges[key] = charges.get(key, 0) + cost
    entries = db.scalars(select(Entry).where(Entry.id.in_(ids)).order_by(Entry.id)) if ids else ()
    return LedgerRecoverResponse(authority_epoch=row.authority_epoch, policy_revision=row.revision,
        has_more=len(rows) > page.limit, next_after_id=cursor,
        resolve_charges=[dict(account_id=aid, physical_uid=uid, created_at_unix=ts, cost=cost)
                         for (aid, uid, ts), cost in charges.items()],
        entries=list(_recovery_entries(entries, policy)))


def purge_expired_ledger_rows(*, bind=None, now=None, batch_size=1000, max_batches=8):
    now = int(time.time()) if now is None else now
    expired = (Entry.expires_at_unix <= now, or_(Entry.kind != "outcome_event", Entry.expires_at_unix != 0,
               Entry.created_at < _utc(now - 14 * 86400)),
               or_(~_billable_reservation(), Entry.created_at < _utc(now - 25 * 3600)))
    size = max(1, min(batch_size, 2000))
    total = 0
    cursor = 0
    for _ in range(max_batches):
        with session_scope(bind=bind, auto_commit=True) as db:
            ids = db.scalars(select(Entry.id).where(*expired, Entry.id > cursor)
                             .order_by(Entry.id).limit(size)).all()
            if not ids:
                break
            cursor = ids[-1]
            total += db.execute(delete(Entry).where(Entry.id.in_(ids), *expired)
                                .execution_options(synchronize_session=False)).rowcount
        if len(ids) < size:
            break
    return total


def local_permit(db, request):
    row = _authority(db)
    from .decision_trace import current_attempt
    key = current_attempt() or uuid4().hex
    now = int(time.time())
    item = AdmissionPermit(**request.model_dump(), authority_epoch=row.authority_epoch, policy_revision=row.revision,
        permit_id=key, entry_key=key, kind="reservation", state="reserved", expires_at_unix=now + 25)
    item.viewer_egress = ("127.0.0.1" if item.egress_trust == "home_egress_verified"
                          else normalize_ip(item.viewer_egress))
    from app.core.ephemeral_recovery import scope
    reason = _denial(db, item, _current_policy(db, row), now, scope(item.account_id, item.drive_type))
    if not reason:
        _store(db, item, now)
    return AdmissionDecision(allowed=not reason, reason=reason, permit=None if reason else item)


def finish_permit(db, permit, *, expose, hold=1800):
    items = [permit.model_copy(update={"state": "cancelled"})]
    if expose:
        if permit.expires_at_unix <= time.time():
            raise conflict("VALIDATION_ERROR", "Reservation expired")
        items.append(permit.model_copy(update={"entry_key": "exposure:" + permit.permit_id,
            "kind": "exposure", "state": "exposed", "expires_at_unix": int(time.time()) + hold}))
    from app.core.ephemeral_recovery import scope
    commit_ledger_entries(db, LedgerCommitRequest(entries=items, ephemeral_recovery=scope(permit.account_id, permit.drive_type)))

