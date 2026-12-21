"""Read-only admission windows shared by live and recovered workbench views."""
from collections import defaultdict
from datetime import datetime, timezone
from heapq import nsmallest
import time

from sqlalchemy import func, or_, select

from app.core.playback_contract import DL2_DRIVE_TYPE_TO_KEY
from app.db.session import sqlite_session_holds_write_lock
from app.models.routing_v2 import AdmissionSecurityLedger as Entry
from . import ledger_service, policy_store


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _windows(windows, now):
    active, history = {}, {}
    frozen = minute = hour = 0
    for entry in windows:
        kind, end = entry["kind"], entry["expires_at_unix"]
        if end <= now or entry["state"] in ("expired", "cancelled"):
            continue
        ip = entry.get("viewer_egress", "")
        if kind == "risk_freeze":
            frozen = max(frozen, end - now)
        elif kind == "write_budget":
            hour += entry["cost"]
            if end > now + 3540:
                minute += entry["cost"]
        elif kind == "ip_history" and ip:
            history[ip] = max(end, history.get(ip, 0))
        elif kind in ("reservation", "exposure") and ip and entry["state"] in ("reserved", "exposed", "uncertain"):
            if ip not in active or active[ip][0] < end:
                active[ip] = (end, "active" if kind == "exposure" else "reserved")
    return active, history, frozen, minute, hour


def drive_account_runtime(db, account_ids):
    """Batch account-list status without exposing viewer addresses or initializing policy."""
    from app.services.seeding_guardrails import account_share_restrictions, share_scopes
    from app.services.playback_sync import playback_account_fields

    scopes = share_scopes(db, account_ids)
    statuses = account_share_restrictions(db, account_ids, scopes=scopes)
    playback = playback_account_fields(db, account_ids)
    groups = defaultdict(list)
    now = int(time.time())
    if db is not None and account_ids:
        physical = {key for key in scopes.values() if key.startswith("115:")}
        stmt = select(Entry.account_id, Entry.physical_uid, Entry.kind, Entry.viewer_egress, Entry.state,
                      Entry.expires_at_unix).where(
            or_(Entry.account_id.in_(scopes), Entry.physical_uid.in_(physical)), Entry.expires_at_unix > now,
            Entry.kind.in_(("reservation", "exposure", "ip_history", "risk_freeze")),
            Entry.state.notin_(("cancelled", "expired")))
        for row in db.execute(stmt).mappings():
            scope = scopes.get(row["account_id"])
            if row["physical_uid"] and (scope is None or scope.startswith("115:")):
                scope = row["physical_uid"]
            groups[scope].append(row)
    for aid, status in statuses.items():
        status.update(playback[aid])
        active, history, frozen, _, _ = _windows(groups[scopes[aid]], now)
        status.update(active_strict_leases=len(active), cooldown_leases_count=len(history.keys() - active.keys()),
                      risk_frozen=frozen > 0, risk_freeze_remaining_sec=frozen)
    return statuses


def _project(windows, drive, now):
    active, history, frozen, minute, hour = _windows(windows, now)
    key = DL2_DRIVE_TYPE_TO_KEY.get(drive, drive)
    leases = [dict(client_ip=ip, viewer_key=ip, drive_key=key, state=state, lease_hold_until=_iso(end),
                   expires_in_sec=end - now) for ip, (end, state) in sorted(active.items())]
    from app.services.dl2_strict_lease import compute_ip_subnet_prefix
    cooling = [dict(client_ip=ip, drive_key=key, state="cooldown", cooldown_until=_iso(end),
                    subnet=compute_ip_subnet_prefix(ip, ipv4_prefix=24, ipv6_prefix=64),
                    cooldown_remaining_sec=end - now) for ip, end in sorted(history.items()) if ip not in active]
    return (dict(active_strict_leases=len(leases), active_leases=leases, cooldown_leases_count=len(cooling),
                 cooldown_leases=cooling, risk_frozen=frozen > 0, risk_freeze_remaining_sec=frozen,
                 ip_history_count=len(history), ip_history_remaining_sec=max(history.values(), default=now) - now),
            dict(last_minute_attempts=minute, last_hour_attempts=hour, write_attempts_total=hour,
                 replicas_created_total=None, rejected_total=None, by_source={}))


def _recent_viewers(db, now):
    # Committed requests remain observable independently of lease expiry and live Go windows.
    stmt = select(Entry.account_id, Entry.viewer_egress, func.count(), func.max(Entry.created_at)).where(
        Entry.created_at >= ledger_service._cutoff(db, now - 1800),
        Entry.kind.in_(("reservation", "exposure")),
        Entry.state.in_(("committed", "exposed", "reserved")),
        Entry.viewer_egress.is_not(None), Entry.viewer_egress != "",
    ).group_by(Entry.account_id, Entry.viewer_egress)
    by_account = defaultdict(list)
    for aid, ip, count, last in db.execute(stmt):
        by_account[aid].append((ip, count, last.replace(tzinfo=timezone.utc).timestamp()))
    return by_account


def _viewer_details(by_account, ids, now):
    viewers = {}
    for aid in ids:
        for ip, count, last in by_account.get(aid, ()):
            previous, seen = viewers.get(ip, (0, 0))
            viewers[ip] = previous + count, max(seen, last)
    latest = nsmallest(20, viewers.items(), key=lambda pair: (-pair[1][1], pair[0]))
    return [dict(client_ip=ip, request_count=count, last_seen_at=_iso(last), seconds_ago=max(0, int(now - last)))
            for ip, (count, last) in latest]


def read_runtime(db, accounts, global_policy, reconcile_sync):
    from app.services import core_client
    live, status = {}, {}
    if not sqlite_session_holds_write_lock(db) and not (db.dirty or db.new or db.deleted):
        live, status = core_client.read_admission_authority(reconcile_sync=reconcile_sync)
    row = policy_store.ensure_policy_v2_initialized(db)
    rules = policy_store.rules_inputs()
    policy = policy_store.compiled(db, row, hints=rules[1])
    expected = policy_store.compute_effective_policy_digest(row, policy, rules=rules)
    if status or live:
        report = status or live
        digest = report.get("effective_policy_digest") if report.get("ok", True) else ""
        policy_store.observe_digest(db.get_bind(), digest)
        if (digest == expected and report.get("policy_revision", row.revision) == row.revision
                and report.get("checksum", row.checksum) == row.checksum
                and (row.applied_go_revision != row.revision or row.go_snapshot_error)):
            ack = dict(report, policy_revision=row.revision, checksum=row.checksum, applied_go_revision=row.revision)
            if policy_store.acknowledge(db, ack, ack):
                db.commit()
    ready = live.get("ready") is True and isinstance(live.get("accounts"), dict)
    now = int(time.time())
    groups = defaultdict(list)
    # Normalize legacy logical IDs before grouping so each physical window is projected once.
    scopes = {str(a.id): ledger_service._identity(policy, a.id, a.drive_type) for a in accounts}
    if ready:
        seen = set()
        for aid, entries in live["accounts"].items():
            for entry in entries:
                key = entry.get("physical_uid") or scopes.get(str(aid), str(aid))
                identity = entry.get("entry_key")
                if identity and (key, identity) in seen:
                    continue
                if identity:
                    seen.add((key, identity))
                groups[key].append(entry)
    else:
        for entry in db.execute(select(Entry.account_id, Entry.physical_uid, Entry.kind, Entry.viewer_egress, Entry.state,
                Entry.expires_at_unix, Entry.cost).where(Entry.expires_at_unix > now,
                Entry.kind.notin_(("outcome_event", "redirect_session")),
                Entry.state.notin_(("cancelled", "expired")))).mappings():
            aid = str(entry["account_id"])
            groups[entry["physical_uid"] or scopes.get(aid, aid)].append(entry)
    source = "go_authority" if ready else "ledger_db"
    from app.services.account_write_coordinator import snapshot_playback_write_budget
    from app.models import MediaReplica
    recent = _recent_viewers(db, now)
    counters = snapshot_playback_write_budget()["accounts"]
    replicas = dict(db.execute(select(MediaReplica.replica_account_id, func.count())
                               .group_by(MediaReplica.replica_account_id)).all())
    projected, budgets, viewers_by_ids = {}, {}, {}
    total = 0
    for acc in accounts:
        ids = tuple(ledger_service._physical_ids(policy, acc.id))
        details, budget = _project(groups[scopes[str(acc.id)]], acc.drive_type, now)
        stats = [counters[str(aid)] for aid in ids if str(aid) in counters]
        recorded = sum(replicas.get(aid, 0) for aid in ids)
        if recorded or stats:
            budget["replicas_created_total"] = max(recorded, sum(s["replicas_created_total"] for s in stats))
        if stats:
            budget["rejected_total"] = sum(s["rejected_total"] for s in stats)
        if ids not in viewers_by_ids:
            viewers_by_ids[ids] = _viewer_details(recent, ids, now)
            total += details["active_strict_leases"]
        viewers = viewers_by_ids[ids]
        projected[acc.id] = dict(details, runtime_source=source, recent_viewer_ips=viewers,
                                 recent_viewer_ip_count=len(viewers))
        cap = policy.effective_drives.get(acc.drive_type)
        if cap:
            budget.update(max_per_minute=cap.write_per_min, max_per_hour=cap.write_per_hour)
        budget.update(account_name=str(acc.name or f"#{acc.id}"), drive_type=str(acc.drive_type or ""))
        budgets[str(acc.id)] = budget
    return projected, dict(authority_source=source, authority_ready=ready,
        authority_epoch=int(live.get("authority_epoch") or row.authority_epoch), strict_lease_total=total,
        write_budget_snapshot=dict(accounts=budgets, max_per_minute=global_policy["playback_write_max_per_min"],
                                   max_per_hour=global_policy["playback_write_max_per_hour"]))
