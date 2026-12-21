"""Request-scoped correlation. No IPs, paths, credentials or raw error details."""
from contextvars import ContextVar
from functools import wraps
import hashlib
import json
import logging
import re
from uuid import uuid4

_current = ContextVar("routing_decision", default=None)
logger = logging.getLogger(__name__)


def opaque(value=""):
    if not value:
        return uuid4().hex
    if re.fullmatch(r"[0-9a-f]{32}", str(value)):
        return str(value)
    return hashlib.sha256(str(value).encode()).hexdigest()[:32]


def decision(fn):
    @wraps(fn)
    def run(*args, **kwargs):
        if _current.get() is not None:
            return fn(*args, **kwargs)
        request = args[0] if args else kwargs.get("payload")
        ctx = dict(decision_id=opaque(getattr(request, "decision_id", "")), attempt_id=opaque(getattr(request, "attempt_id", "")),
                   event_id=opaque(getattr(request, "event_id", "")), entry="uds" if hasattr(request, "decision_id") else "dl2",
                   config_account_ref="", physical_account_ref="", drive="", mode="", reason_code="",
                   credential_epoch=None, effective_policy_digest="", snapshot_version=None,
                   upstream_request_count=0, cache_layer="none", delivery_result="pending",
                   policy_revision=0, upstream_touched=False, cache_hit=False, quota_delta=0,
                   phase="selection", status_code=0, estimated_bytes=0, proxy_bytes=0, candidates={})
        if getattr(request, "snapshot_version", 0):
            ctx.update(snapshot_version=request.snapshot_version, policy_revision=request.policy_revision,
                       effective_policy_digest=opaque(request.effective_policy_digest))
        token = _current.set(ctx)
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                result.update({k: ctx[k] for k in ("decision_id", "attempt_id", "event_id", "upstream_touched",
                                                     "policy_revision", "effective_policy_digest")})
                ctx["mode"] = result.get("mode", "")
            elif isinstance(result, tuple):
                ctx.update(cache_hit=ctx["cache_hit"] or result[1] == "hit", mode=result[0].mode)
            if ctx["cache_hit"] and ctx["cache_layer"] == "none":
                ctx["cache_layer"] = "python"
            ctx.update(phase="cache_reuse" if ctx["cache_hit"] else "issued", status_code=200)
            return result
        except Exception as exc:
            from .playback_errors import classify
            cause = exc.__cause__ if getattr(exc.__cause__, "reason_code", "") else exc
            ctx.update(reason_code=classify(cause), status_code=getattr(exc, "http_status", 502),
                       delivery_result="not_issued")
            if getattr(cause, "code", "") == "DL2_ADMISSION_DENIED":
                from app.core.playback_privacy import diagnostic
                ctx["denied_reason"] = diagnostic(getattr(cause, "reason", "")) or "local_denied"
            raise
        finally:
            logger.info("routing_decision %s", json.dumps(ctx, sort_keys=True))
            _current.reset(token)
    return run


def observe(account, reason, revision=0):
    ctx = _current.get()
    if ctx is not None:
        ctx["candidates"][opaque(f"account:{account.id}")] = reason
        ctx["policy_revision"] = revision or ctx["policy_revision"]


def attempt(account, *, cache_hit=False):
    ctx = _current.get()
    if ctx is not None:
        ctx.update(attempt_id=opaque() if ctx["config_account_ref"] else ctx["attempt_id"], config_account_ref=opaque(f"account:{account.id}"),
                   physical_account_ref=opaque(getattr(account, "physical_uid", "") or f"account:{account.id}"),
                   cache_layer="python" if cache_hit else "none",
                   drive=account.drive_type, cache_hit=cache_hit, phase="admission")


def bind_policy(db, snapshot, account_id):
    ctx = _current.get()
    if ctx is None:
        return
    from app.models import DriveAccount
    from .policy_store import compute_effective_policy_digest, latest
    row = latest(db)
    if row:
        digest = compute_effective_policy_digest(row, snapshot)
        if ctx["effective_policy_digest"] and (ctx["effective_policy_digest"] != digest or
                                              ctx["policy_revision"] != snapshot.revision):
            from app.core.playback_contract import Dl2AdmissionDeniedError
            raise Dl2AdmissionDeniedError("stale_policy")
        ctx.update(policy_revision=snapshot.revision, snapshot_version=ctx["snapshot_version"] or row.authority_epoch,
                   effective_policy_digest=digest)
    account = db.get(DriveAccount, account_id)
    if account:
        ctx["credential_epoch"] = int(account.credential_epoch or 0)


def reuse(layer="python"):
    ctx = _current.get()
    if ctx is not None:
        ctx.update(cache_hit=True, cache_layer=layer)


def current_attempt():
    ctx = _current.get()
    return ctx["attempt_id"] if ctx is not None else None


def touch(*, retry=False):
    ctx = _current.get()
    if ctx is not None:
        ctx["upstream_request_count"] += 1
        ctx.update(upstream_touched=True, phase="resolve", quota_delta=ctx["quota_delta"] + int(not retry))
