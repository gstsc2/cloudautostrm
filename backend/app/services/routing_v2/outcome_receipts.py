"""Database-backed replay protection and 123 delivery accounting."""
from hashlib import sha256
import json
import re
from urllib.parse import unquote

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.playback_contract import DL2_SUPPORTED
from app.models.routing_v2 import AdmissionSecurityLedger as Entry
from .proxy_detection import normalize_ip
from .ledger_service import _identity


def _claim(db, item, row, kind, key, now, ttl):
    token = kind + ":" + sha256(key.encode()).hexdigest()
    digest = sha256(token.encode()).hexdigest()
    previous = db.scalar(select(Entry).where(Entry.entry_hash == digest).with_for_update())
    if previous:
        # Supplied event IDs are durable even after a quota-day change or delayed retries.
        live = previous.expires_at_unix == 0 or previous.expires_at_unix > now
        if kind == "redirect_session" or not live:
            previous.expires_at_unix = now + ttl
        return not live
    entry = Entry(entry_hash=digest, entry_key=token, permit_id=item.attempt_id,
                 account_id=item.account_id, drive_type=(item.resolved_drive_key or item.drive)[:32],
                 authority_epoch=getattr(row, "authority_epoch", 1), policy_revision=getattr(row, "revision", 1),
                 kind=kind, state="committed", operation="delivery", viewer_egress="", egress_trust="unknown",
                 channel="uds", cost=0, expires_at_unix=now + ttl)
    try:
        with db.begin_nested():
            db.add(entry)
            db.flush()
    except IntegrityError:
        # With no policy revision, two MySQL writers can both see an empty key.
        winner = db.scalar(select(Entry).where(Entry.entry_hash == digest).with_for_update())
        if winner is None:
            raise
        return False
    return True


def claim_event(db, item, row, source, raw_id, now):
    drive = (item.resolved_drive_key or item.drive).strip().casefold()
    key = json.dumps([source, DL2_SUPPORTED.get(drive, drive), int(item.account_id), raw_id or item.event_id])
    return _claim(db, item, row, "outcome_event", key, now, 14 * 86400 if raw_id else 25 * 3600)


def traffic(db, item, row, now, day, policy):
    if ((item.resolved_drive_key or item.drive).strip().lower() not in {"123", "123pan"} or item.account_id <= 0
            or item.is_head or item.method.upper() == "HEAD" or item.outcome == "admission_denied"):
        return 0, 0
    if item.status_code == 206 and item.outcome == "client_aborted":
        return 0, max(0, item.bytes_sent)
    if not item.ok or item.outcome in {"client_aborted", "upstream_error", "playback_failed"}:
        return 0, 0
    if 200 <= item.status_code < 300:
        return 0, max(0, item.bytes_sent)
    if item.status_code not in (302, 307) or re.fullmatch(r"bytes\s*=\s*0-1", item.range_header.strip(), re.I):
        return 0, 0
    path = re.sub("/+", "/", unquote(item.path.split("?", 1)[0])).lstrip("/")
    target = ("path", path) if path else ("fid", item.fid.strip())
    try:
        ip = normalize_ip(item.client_ip)
    except ValueError:
        ip = ""
    if not target[1]:
        return max(0, item.bytes_sent or item.file_size), 0
    key = json.dumps([day, _identity(policy(), item.account_id, "123pan"), target, ip])
    if item.file_size > 0 and _claim(db, item, row, "redirect_session", key, now, 300):
        return item.file_size, 0
    return 0, 0
