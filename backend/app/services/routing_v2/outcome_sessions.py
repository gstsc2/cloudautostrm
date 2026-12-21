"""Count a burst of range requests once, retaining the strongest observation."""
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
import logging
import time

from app.core.playback_privacy import diagnostic, public_field
from app.db.session import session_scope
from .outcome_receipts import claim_event, traffic
from .decision_trace import opaque
from .policy_store import latest, read_only_compiled


def normalize(item):
    """Canonicalize before any alert, charge, counter, or playback record."""
    item.error_detail = diagnostic(item.error_detail, f"HTTP {item.status_code}")
    item.risk_reason = diagnostic(item.risk_reason)
    for key in ("path", "user_agent", "fid", "range_header", "drive", "resolved_drive_key",
                "intent", "event_type", "mode", "method", "outcome_status", "effective_policy_digest"):
        setattr(item, key, public_field(getattr(item, key, "")))
    signal = (item.error_detail or "").strip().lower()
    if not item.risk_reason and signal in {"50006", "replicarecoveryfailed", "range_not_satisfiable", "client_aborted"}:
        item.risk_reason = signal
    if item.outcome_status in {"client_aborted", "upstream_error", "admission_denied", "redirect_issued", "playback_failed"}:
        item.outcome = item.outcome_status
        item.ok = item.ok and item.outcome == "redirect_issued"
    elif item.outcome_status == "stream_completed":
        item.outcome = ("playback_confirmed" if item.ok and item.bytes_sent > 0
                        and 200 <= item.status_code < 300 else "playback_unknown")
    if item.status_code in (302, 307) and item.ok and item.outcome not in {
            "admission_denied", "client_aborted", "upstream_error", "playback_failed"}:
        item.outcome = "redirect_issued"
    item.decision_id = opaque(item.decision_id)
    item.attempt_id = opaque(item.attempt_id)
    item.event_id = opaque(item.event_id)


def accept_batch(items, bind, router, *, source_scope="uds", edge_drives=None, notify=None):
    """One atomic commit for event receipts, sliding sessions, bytes and playback rows."""
    from app.services.playback_records import persist_dataplane_outcomes

    accepted, deltas, totals, evidence = [], {}, {}, []
    with session_scope(bind=bind) as writer:
        row = latest(writer, lock=True)
        now = int(time.time())
        day = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).date().isoformat()
        freezes = {}

        @lru_cache(maxsize=1)
        def policy():
            return read_only_compiled(writer)

        for original in items:
            item = original.model_copy()
            raw_id = item.event_id = str(item.event_id or "").strip()
            normalize(item)
            if not claim_event(writer, item, row, source_scope, raw_id, now):
                continue
            aid = item.account_id
            if edge_drives and aid in edge_drives and item.risk_freeze_sec > freezes.get(aid, (0,))[0]:
                freezes[aid] = (item.risk_freeze_sec, item.risk_reason)
            estimate, actual = traffic(writer, item, row, now, day, policy)
            # Account for the original viewer before removing local network identifiers.
            item.client_ip = public_field(item.client_ip)
            accepted.append(item)
            if estimate or actual:
                key = str(item.account_id)
                deltas[key] = deltas.get(key, 0) + estimate + actual
            evidence.append(dict(event_id=item.event_id, decision_id=item.decision_id, attempt_id=item.attempt_id,
                                 policy_revision=item.policy_revision, effective_policy_digest=item.effective_policy_digest,
                                 upstream_touched=item.upstream_touched,
                                 estimated_bytes=estimate, proxy_bytes=actual, delivery_result=item.outcome))

        from .ledger_service import freeze_local_account
        from app.db.session import after_session_commit
        for aid, (seconds, reason) in freezes.items():
            drive = edge_drives[aid]
            deadline = freeze_local_account(writer, aid, drive, seconds)
            if notify:
                after_session_commit(writer, lambda args=(aid, drive, seconds, reason, deadline): notify(*args))
        if deltas:
            def add(previous, delta):
                key, amount = delta
                value = dict(previous or {})
                base = value.get("daily_streamed_bytes", 0) if value.get("daily_day_key") == day else 0
                totals[int(key)] = min(2**63 - 1, base + amount)
                if value.get("daily_day_key") != day:
                    value.pop("daily_redirects", None)
                return dict(value, daily_streamed_bytes=totals[int(key)], daily_day_key=day)

            router._COOLDOWNS.update_in_session(writer, {k: (k, v) for k, v in deltas.items()}, merge=add)
        persisted = persist_dataplane_outcomes(accepted, session_bind=bind, writer=writer) if accepted else 0
    if totals:
        router.dl2_account_router.sync_committed_traffic(bind, totals, day)
    for event in evidence:
        logging.getLogger(__name__).info("routing_outcome %s", json.dumps(event))
    return accepted, persisted, evidence


def _evidence(row):
    if 200 <= row.status_code < 300 and (row.resolve_reason == "playback_confirmed" or
            (row.resolve_ok and row.stream_ms and row.resolve_reason in (None, "", "stream_completed"))):
        return 3
    return 2 if row.status_code >= 400 or row.resolve_reason == "playback_failed" else 1


def sessions(records):
    grouped = {}
    for row in records:
        if row.method == "HEAD":
            continue
        path = row.file_path or row.route
        if not path or not row.client_ip or not row.created_at:
            yield row
            continue
        stamp = row.created_at
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        drive = row.seed_source_drive or "/".join(row.route.split("/")[:3])
        key = (row.client_ip, drive, path, int(stamp.timestamp()) // 300)
        if key not in grouped or _evidence(row) > _evidence(grouped[key]):
            grouped[key] = row
    yield from grouped.values()
