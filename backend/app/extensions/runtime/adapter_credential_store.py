from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
import os
import secrets
import threading
import time
from typing import Any, Iterator

from sqlalchemy import select
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from app.db.session import SessionLocal
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.services.drive_token_lock import (
    acquire_token_lock_with_wait,
    release_token_lock,
    renew_token_lock,
    verify_token_lock_owner,
)
from app.services.token_refresh_guard import (
    ROTATED_CREDENTIAL_KEYS,
    clear_refresh_outcome_state,
    extract_primary_refresh_token,
    extract_token_fingerprint_map,
    is_refresh_blocked_by_unknown_outcome,
    lock_credential_account,
    mark_refresh_in_flight,
    mark_refresh_unknown_outcome,
    record_consumed_refresh_token,
    resolve_credential_family_members,
)

logger = logging.getLogger(__name__)

_account_mutex_guard = threading.Lock()
_account_mutexes: dict[str, threading.Lock] = {}
_persist_success_seq = 0
_thread_state = threading.local()
_EPHEMERAL_PREVIEW_GUARD: ContextVar[bool] = ContextVar("ephemeral_preview_credential_guard", default=False)
_CALLBACK_GENERATION: ContextVar[tuple[str, str, int, int | None] | None] = ContextVar("callback_generation", default=None)
_CALLBACK_CREDENTIALS: ContextVar[dict | None] = ContextVar("callback_credentials", default=None)
_PENDING_REFRESH: ContextVar[tuple[str, str, dict[str, Any]] | None] = ContextVar("pending_account_refresh", default=None)


@dataclass
class _HeldRefreshLease:
    account_id: int
    lock_account_id: int
    drive_type: str
    account_name: str
    owner: str
    fence: str
    expected_epoch: int
    family_member_ids: list[int]
    initial_fingerprints: dict[str, str] = field(default_factory=dict)
    refcount: int = 1
    persisted_in_lease: bool = False
    dispatched_refresh_token: str = ""
    renew_stop: threading.Event | None = None
    renew_thread: threading.Thread | None = None


def _get_account_mutex(key: str) -> threading.Lock:
    with _account_mutex_guard:
        mtx = _account_mutexes.get(key)
        if mtx is None:
            mtx = threading.Lock()
            _account_mutexes[key] = mtx
            if len(_account_mutexes) > 512:
                unlocked = [k for k, v in _account_mutexes.items() if not v.locked()]
                for stale_k in unlocked[:256]:
                    _account_mutexes.pop(stale_k, None)
        return mtx


def _held_leases_map() -> dict[int, _HeldRefreshLease]:
    leases = getattr(_thread_state, "held_leases", None)
    if leases is None:
        leases = {}
        _thread_state.held_leases = leases
    return leases


def _find_active_lease(
    *,
    account_id: int | None = None,
    lock_account_id: int | None = None,
    drive_type: str = "",
    account_name: str = "",
) -> _HeldRefreshLease | None:
    leases = _held_leases_map()
    if account_id is not None and int(account_id) in leases:
        return leases[int(account_id)]
    if lock_account_id is not None and int(lock_account_id) in leases:
        return leases[int(lock_account_id)]
    dt = str(drive_type or "").strip()
    nm = str(account_name or "").strip()
    if dt:
        for lease in leases.values():
            if lease.drive_type == dt and (not nm or lease.account_name == nm):
                return lease
    return None


def _held_refresh_account_ids() -> set[int]:
    return set(_held_leases_map().keys())


def callback_generation(drive_type, name):
    bound = _CALLBACK_GENERATION.get()
    return bound[2:] if bound and bound[:2] == (drive_type, name) else None


def cookie_generation(drive_type, name) -> tuple[int | None, int | None] | None:
    """Only standalone and preview requests may use None for local cookie updates."""
    bound = callback_generation(drive_type, name)
    if bound or not name or name.startswith("__preview_") or _EPHEMERAL_PREVIEW_GUARD.get():
        return bound
    try:
        with SessionLocal() as db:
            row, _ = _locate_account(db, drive_type, name)
            if row is not None:
                return row.id, row.credential_epoch
    except SQLAlchemyError as exc:
        logger.debug("Cookie generation lookup failed: %s", type(exc).__name__)
    # A missing row or failed lookup is an incomplete saved-account binding.
    return None, None


@contextmanager
def credential_callback_generation(snapshot, *, expected_credentials=None):
    """Bind saver callbacks to the initiating operation without mutating a shared adapter."""
    if snapshot is None:
        yield
        return
    token = _CALLBACK_GENERATION.set((snapshot.drive_type, snapshot.name, snapshot.id, snapshot.credential_epoch))
    credentials = _CALLBACK_CREDENTIALS.set(expected_credentials)
    try:
        yield
    finally:
        _CALLBACK_CREDENTIALS.reset(credentials)
        _CALLBACK_GENERATION.reset(token)


@contextmanager
def collect_account_refresh(drive_type: str, name: str):
    """Record adapter saver callbacks while still persisting immediately under the active token lock."""
    changes: dict[str, Any] = {}
    token = _PENDING_REFRESH.set((str(drive_type or "").strip(), str(name or "").strip(), changes))
    try:
        yield changes
    finally:
        _PENDING_REFRESH.reset(token)


def get_persist_success_seq() -> int:
    """Return monotonic persist counter so non-Factory adapters know when to evict cached instances."""
    return _persist_success_seq


@contextmanager
def ephemeral_preview_credential_guard() -> Iterator[None]:
    """Block all DB credential writes and refresh lock reads inside unsaved draft previews."""
    token = _EPHEMERAL_PREVIEW_GUARD.set(True)
    try:
        yield
    finally:
        _EPHEMERAL_PREVIEW_GUARD.reset(token)


def _locate_account(db, drive_type: str, name: str, account_id: int | None = None) -> tuple[DriveAccount | None, int]:
    if account_id is not None:
        row = db.get(DriveAccount, int(account_id))
        if row is not None and str(row.drive_type or "").strip() == drive_type:
            return row, 1
    if name:
        row = db.execute(
            select(DriveAccount).where(DriveAccount.drive_type == drive_type, DriveAccount.name == name).limit(1)
        ).scalars().first()
        return row, (1 if row is not None else 0)
    rows = db.execute(select(DriveAccount).where(DriveAccount.drive_type == drive_type).limit(2)).scalars().all()
    if len(rows) == 1:
        return rows[0], 1
    return None, len(rows)


def _merge_runtime_values(
    drive_type: str,
    config_json: str | None,
    cookie: str | None,
    runtime_config: dict[str, Any] | None,
    *,
    credential_only: bool = True,
) -> dict[str, Any]:
    current = AdapterRegistry.parse_config_json(drive_type, config_json, cookie)
    merged = dict(current)
    for key, value in (runtime_config or {}).items():
        if credential_only and key not in ROTATED_CREDENTIAL_KEYS and key in current:
            # Never let a stale in-flight adapter overwrite admin-edited non-credential fields
            # (e.g. proxy_url, priority, account_role, default_transfer_dir).
            continue
        if value is None and key in merged:
            continue
        if isinstance(value, str) and not value.strip() and isinstance(merged.get(key), str) and str(merged.get(key) or "").strip():
            continue
        merged[key] = value
    return AdapterRegistry.normalize_config(drive_type, merged)


def _start_bounded_lease_renewer(
    lock_account_id: int,
    owner: str,
    ttl_seconds: float,
    max_total_seconds: float,
) -> tuple[threading.Event, threading.Thread]:
    stop_event = threading.Event()
    interval = max(1.0, float(ttl_seconds) * 0.45)
    deadline = time.monotonic() + max(float(ttl_seconds), float(max_total_seconds))

    def _loop() -> None:
        while not stop_event.wait(interval):
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return
            try:
                with SessionLocal() as rdb:
                    ok = renew_token_lock(
                        rdb,
                        account_id=lock_account_id,
                        owner=owner,
                        ttl_seconds=min(float(ttl_seconds), max(2.0, remaining)),
                    )
                    if ok:
                        rdb.commit()
                    else:
                        rdb.rollback()
                        return
            except Exception as exc:
                logger.debug("[credential_store] bounded lease renew failed lock_id=%s: %s", lock_account_id, exc)
                return

    t = threading.Thread(target=_loop, name=f"tok-renew-{lock_account_id}", daemon=True)
    t.start()
    return stop_event, t


def _evict_adapter_factory_cache(drive_type: str, names: set[str]) -> None:
    try:
        from app.extensions.adapters.adapter_factory import AdapterFactory

        for acc_name in names:
            clean = str(acc_name or "").strip()
            if clean:
                AdapterFactory.clear_cache(drive_type=drive_type, account_name=clean)
    except Exception as exc:
        logger.debug("[credential_store] AdapterFactory.clear_cache skipped: %s", exc)


def record_refresh_dispatch(
    drive_type: str,
    account_name: str | None,
    refresh_token: str | None,
) -> bool:
    """Persist `in_flight` marker right before dispatching an upstream single-use refresh request."""
    if _EPHEMERAL_PREVIEW_GUARD.get():
        return False
    tok = str(refresh_token or "").strip()
    if not tok:
        return False
    dt = str(drive_type or "").strip()
    nm = str(account_name or "").strip()
    lease = _find_active_lease(drive_type=dt, account_name=nm)
    try:
        with SessionLocal() as db:
            account, _ = _locate_account(db, dt, nm, account_id=(lease.account_id if lease else None))
            if account is None:
                return lease is None
            fence = lease.fence if lease is not None else secrets.token_hex(6)
            epoch = lease.expected_epoch if lease is not None else int(account.credential_epoch or 0)
            generation = _CALLBACK_GENERATION.get()
            if generation and (dt, nm) == generation[:2] and (account.id, epoch) != generation[2:]:
                return False
            if not mark_refresh_in_flight(
                db,
                account_id=int(account.id),
                drive_type=dt,
                old_refresh_token=tok,
                fence=fence,
                credential_epoch=epoch,
            ):
                return False
            db.commit()
            if lease is not None:
                lease.dispatched_refresh_token = tok
            return True
    except Exception as exc:
        logger.warning("[credential_store] record_refresh_dispatch failed drive=%s err=%s", dt, exc)
        return False


def record_refresh_unknown_outcome(
    drive_type: str,
    account_name: str | None,
    refresh_token: str | None,
    *,
    reason: str = "",
) -> bool:
    """Hard-stop successor replays when a single-use refresh request timed out or lost its receipt."""
    if _EPHEMERAL_PREVIEW_GUARD.get():
        return False
    tok = str(refresh_token or "").strip()
    dt = str(drive_type or "").strip()
    nm = str(account_name or "").strip()
    lease = _find_active_lease(drive_type=dt, account_name=nm)
    if not tok and lease is not None:
        tok = lease.dispatched_refresh_token
    if not tok:
        return False
    try:
        with SessionLocal() as db:
            account, _ = _locate_account(db, dt, nm, account_id=(lease.account_id if lease else None))
            if account is None:
                return False
            fence = lease.fence if lease is not None else "unknown"
            epoch = lease.expected_epoch if lease is not None else int(account.credential_epoch or 0)
            mark_refresh_unknown_outcome(
                db,
                account_id=int(account.id),
                drive_type=dt,
                old_refresh_token=tok,
                fence=fence,
                credential_epoch=epoch,
                reason=reason,
            )
            db.commit()
            return True
    except Exception as exc:
        logger.warning("[credential_store] record_refresh_unknown_outcome failed drive=%s err=%s", dt, exc)
        return False


def _tokens_diverged_externally(
    current_cfg: dict[str, Any],
    initial_fps: dict[str, str],
) -> bool:
    if not initial_fps:
        return False
    current_fps = extract_token_fingerprint_map(current_cfg)
    for key in ("refresh_token", "refreshToken", "open_refresh_token", "tv_refresh_token"):
        old_fp = initial_fps.get(key)
        cur_fp = current_fps.get(key)
        if old_fp and cur_fp and cur_fp != old_fp:
            return True
    return False


def _commit_account_credentials_locked(
    db,
    dt: str,
    account: DriveAccount,
    family_members: list[DriveAccount],
    payload: dict[str, Any],
    lease: _HeldRefreshLease | None,
    expected_epoch: int | None,
    evict_names: set[str],
    expected_credentials: dict[str, Any] | None,
) -> bool:
    db.expire_all()
    fresh = lock_credential_account(db, account.id)
    if fresh is None:
        return False
    eff_expected_epoch = (
        int(expected_epoch)
        if expected_epoch is not None
        else (lease.expected_epoch if lease is not None else None)
    )
    if eff_expected_epoch is not None and int(fresh.credential_epoch or 0) != eff_expected_epoch:
        logger.warning(
            "[credential_store] epoch mismatch inside txn, rejecting writeback account=%s expected=%s actual=%s",
            fresh.name,
            eff_expected_epoch,
            fresh.credential_epoch,
        )
        return False
    current_parsed = AdapterRegistry.parse_config_json(dt, fresh.config_json, fresh.cookie)
    if (expected_credentials is not None
            and extract_token_fingerprint_map(current_parsed) != extract_token_fingerprint_map(expected_credentials)):
        logger.info("[credential_store] skipping obsolete credential callback account=%s", fresh.name)
        return False
    if lease is not None and not lease.persisted_in_lease and _tokens_diverged_externally(current_parsed, lease.initial_fingerprints):
        logger.warning("[credential_store] token CAS rejected stale overwrite account=%s", fresh.name)
        return False

    merged = _merge_runtime_values(dt, fresh.config_json, fresh.cookie, payload, credential_only=True)
    old_rt_val = extract_primary_refresh_token(current_parsed)
    new_rt_val = extract_primary_refresh_token(merged)
    fresh.config_json = json.dumps(merged, ensure_ascii=False)
    fresh.cookie = AdapterRegistry.serialize_config(dt, merged)
    evict_names.add(str(fresh.name or ""))
    updated_ids = [int(fresh.id)]

    rotated_only = {k: merged[k] for k in ROTATED_CREDENTIAL_KEYS if k in payload and merged.get(k)}
    if rotated_only and len(family_members) > 1:
        old_primary_fp = extract_token_fingerprint_map(current_parsed)
        for sib in family_members:
            if int(sib.id) == int(fresh.id):
                continue
            sib_row = lock_credential_account(db, sib.id)
            if sib_row is None:
                continue
            sib_cfg = AdapterRegistry.parse_config_json(dt, sib_row.config_json, sib_row.cookie)
            if (expected_credentials is not None
                    and extract_token_fingerprint_map(sib_cfg) != old_primary_fp):
                continue
            if not _tokens_diverged_externally(sib_cfg, old_primary_fp):
                sib_merged = _merge_runtime_values(dt, sib_row.config_json, sib_row.cookie, rotated_only, credential_only=True)
                sib_row.config_json = json.dumps(sib_merged, ensure_ascii=False)
                sib_row.cookie = AdapterRegistry.serialize_config(dt, sib_merged)
                evict_names.add(str(sib_row.name or ""))
                updated_ids.append(int(sib_row.id))

    if old_rt_val and new_rt_val and old_rt_val != new_rt_val:
        record_consumed_refresh_token(db, drive_type=dt, old_refresh_token=old_rt_val)
    cookie_only = payload.keys() == {"cookie"}
    if not cookie_only:
        clear_refresh_outcome_state(db, updated_ids)
    db.commit()

    # Advance only this operation's CAS baseline, from the exact committed values.
    # A subsequent DB read could accidentally adopt another worker's rotation.
    baseline = _CALLBACK_CREDENTIALS.get()
    if baseline is not None and baseline is expected_credentials:
        baseline.clear()
        baseline.update(merged)

    if lease is not None and not cookie_only:
        lease.persisted_in_lease = True
        lease.dispatched_refresh_token = ""
        lease.initial_fingerprints = extract_token_fingerprint_map(merged)

    pending = _PENDING_REFRESH.get()
    if pending is not None and (dt, fresh.name) == pending[:2]:
        pending[2].update(rotated_only or payload)

    global _persist_success_seq
    _persist_success_seq += 1
    logger.info("[credential_store] 凭证已落库 drive_type=%s account=%s", dt, fresh.name)
    return True


def persist_adapter_runtime_config(
    drive_type: str,
    account_name: str | None,
    runtime_config: dict[str, Any] | str | None,
    *,
    expected_epoch: int | None = None,
    account_id: int | None = None,
    expected_credentials: dict[str, Any] | None = None,
) -> bool:
    if _EPHEMERAL_PREVIEW_GUARD.get():
        return False
    dt = str(drive_type or "").strip()
    if not dt:
        return False
    payload = AdapterRegistry.deserialize_cookie(dt, runtime_config) if isinstance(runtime_config, str) else (dict(runtime_config) if isinstance(runtime_config, dict) else {})
    if not payload:
        return False
    name = str(account_name or "").strip()
    if name.startswith("__preview_"):
        return False
    generation = _CALLBACK_GENERATION.get()
    if generation and (dt, name) == generation[:2]:
        if account_id is not None and account_id != generation[2]:
            return False
        if expected_epoch is not None and expected_epoch != generation[3]:
            return False
        account_id, expected_epoch = generation[2:]
        baseline = _CALLBACK_CREDENTIALS.get()
        if baseline is not None:
            if (expected_credentials is not None and
                    extract_token_fingerprint_map(expected_credentials) != extract_token_fingerprint_map(baseline)):
                return False
            expected_credentials = baseline

    active_lease = _find_active_lease(account_id=account_id, drive_type=dt, account_name=name)
    mutex_key = f"lock:{active_lease.lock_account_id}" if active_lease is not None else f"{dt}:{account_id or name or '*'}"
    owner = f"cred:{os.getpid()}:{threading.get_ident()}:{secrets.token_hex(6)}"
    evict_names: set[str] = {name} if name else set()

    try:
        with _get_account_mutex(mutex_key), SessionLocal() as db:
            target_id = account_id if account_id is not None else (active_lease.account_id if active_lease else None)
            account, cand_count = _locate_account(db, dt, name, account_id=target_id)
            if account is None or (target_id is not None and account.id != target_id):
                logger.warning("[credential_store] 未定位到账号，跳过凭证落库 drive_type=%s account=%s candidates=%s", dt, name or "<空>", cand_count)
                return False

            lock_account_id, family_members, _ = resolve_credential_family_members(db, account)
            lease = _find_active_lease(account_id=int(account.id), lock_account_id=lock_account_id)
            lock_acquired = False
            refresh_tok = str(payload.get("refresh_token") or payload.get("open_refresh_token") or payload.get("token") or "")[:255] or None

            if lease is not None:
                if not verify_token_lock_owner(db, account_id=lease.lock_account_id, owner=lease.owner):
                    logger.warning("[credential_store] fencing rejected stale writeback (lock expired/stolen/released) drive=%s account=%s owner=%s", dt, account.name, lease.owner)
                    if lease.dispatched_refresh_token:
                        mark_refresh_unknown_outcome(
                            db,
                            account_id=int(account.id),
                            drive_type=dt,
                            old_refresh_token=lease.dispatched_refresh_token,
                            fence=lease.fence,
                            credential_epoch=lease.expected_epoch,
                            reason="上游单次刷新已返回但本地锁已超时被抢占，无法安全落库，已停止自动重放，请重新授权",
                        )
                        db.commit()
                    return False
                if int(account.credential_epoch or 0) != lease.expected_epoch:
                    logger.warning("[credential_store] epoch fencing rejected stale writeback drive=%s account=%s expected=%s actual=%s", dt, account.name, lease.expected_epoch, account.credential_epoch)
                    return False
            else:
                try:
                    lock_acquired = acquire_token_lock_with_wait(db, account_id=lock_account_id, owner=owner, refresh_token=refresh_tok, ttl_seconds=20.0, wait_seconds=2.0)
                    if lock_acquired:
                        db.commit()
                except (OperationalError, SQLAlchemyError) as lock_exc:
                    db.rollback()
                    logger.warning("[credential_store] fail-closed: token lock table error on persist drive=%s account=%s err=%s", dt, account.name, type(lock_exc).__name__)
                    return False
                if not lock_acquired:
                    logger.warning("[credential_store] 账号令牌锁竞争超时，放弃本次覆盖落库 drive_type=%s account=%s", dt, account.name)
                    return False

            try:
                ok = _commit_account_credentials_locked(
                    db, dt, account, family_members, payload, lease, expected_epoch, evict_names, expected_credentials,
                )
            finally:
                if lock_acquired and lease is None:
                    try:
                        release_token_lock(db, account_id=lock_account_id, owner=owner)
                        db.commit()
                    except Exception as rel_exc:
                        db.rollback()
                        logger.debug("[credential_store] release persist lock failed: %s", rel_exc)
        if ok:
            _evict_adapter_factory_cache(dt, evict_names)
        return ok
    except Exception as exc:
        logger.warning("[credential_store] 凭证落库失败 drive_type=%s account=%s err=%s", dt, name or "<空>", str(exc).strip() or type(exc).__name__)
        return False


def make_config_saver(drive_type: str):
    def saver(value: dict[str, Any] | str, account_name: str | None = None) -> bool:
        return persist_adapter_runtime_config(drive_type, account_name, value)

    return saver


def _acquire_outer_refresh_lease(
    dt: str,
    account_id: int,
    real_name: str,
    lock_account_id: int,
    family_member_ids: list[int],
    *,
    ttl_seconds: float,
    wait_seconds: float,
    auto_renew: bool | None,
    max_lease_seconds: float,
) -> tuple[_HeldRefreshLease | None, dict[str, Any] | None]:
    fence = secrets.token_hex(6)
    owner = f"refresh:{os.getpid()}:{threading.get_ident()}:{fence}"
    lock_acquired = False
    latest_cfg: dict[str, Any] | None = None
    expected_epoch = 0
    try:
        with SessionLocal() as db:
            try:
                lock_acquired = acquire_token_lock_with_wait(db, account_id=lock_account_id, owner=owner, ttl_seconds=ttl_seconds, wait_seconds=wait_seconds)
                if lock_acquired:
                    db.commit()
            except (OperationalError, SQLAlchemyError) as lock_exc:
                db.rollback()
                logger.warning("[credential_store] fail-closed: acquire_token_lock OperationalError drive=%s account=%s err=%s", dt, real_name, type(lock_exc).__name__)
                return None, {"__lock_timeout__": True, "__lock_error__": True}

            db.rollback()
            db.expire_all()
            fresh = db.get(DriveAccount, account_id)
            if fresh is not None:
                expected_epoch = int(fresh.credential_epoch or 0)
                latest_cfg = AdapterRegistry.parse_config_json(dt, fresh.config_json, fresh.cookie)

            if not lock_acquired:
                logger.warning("[credential_store] 前置刷新锁竞争超时，禁止并发发起上游刷新 drive_type=%s account=%s", dt, real_name)
                return None, {"__lock_timeout__": True, **(latest_cfg or {})}

            blocked, reason = is_refresh_blocked_by_unknown_outcome(
                db,
                account_id=account_id,
                credential_epoch=expected_epoch,
                current_cfg=latest_cfg,
                current_fence=fence,
                family_member_ids=family_member_ids,
            )
            if blocked:
                db.commit()
                release_token_lock(db, account_id=lock_account_id, owner=owner)
                db.commit()
                logger.warning("[credential_store] hard-stop unknown-outcome refresh drive=%s account=%s", dt, real_name)
                return None, {"__lock_timeout__": True, "__refresh_unknown_outcome__": True, "__reauth_required__": True, "__reauth_reason__": reason, **(latest_cfg or {})}
    except (OperationalError, SQLAlchemyError) as exc:
        logger.warning("[credential_store] fail-closed: refresh lock DB error drive=%s err=%s", dt, type(exc).__name__)
        if lock_acquired:
            try:
                with SessionLocal() as rel_db:
                    release_token_lock(rel_db, account_id=lock_account_id, owner=owner)
                    rel_db.commit()
            except Exception as rel_exc:
                logger.debug("[credential_store] cleanup release after DB error failed: %s", rel_exc)
        return None, {"__lock_timeout__": True, "__lock_error__": True}

    lease = _HeldRefreshLease(
        account_id=account_id,
        lock_account_id=lock_account_id,
        drive_type=dt,
        account_name=real_name,
        owner=owner,
        fence=fence,
        expected_epoch=expected_epoch,
        family_member_ids=family_member_ids,
        initial_fingerprints=extract_token_fingerprint_map(latest_cfg),
        refcount=1,
    )
    should_renew = auto_renew if auto_renew is not None else (float(ttl_seconds) >= 5.0)
    if should_renew:
        lease.renew_stop, lease.renew_thread = _start_bounded_lease_renewer(
            lock_account_id=lock_account_id, owner=owner, ttl_seconds=ttl_seconds, max_total_seconds=max_lease_seconds,
        )
    return lease, latest_cfg


@contextmanager
def token_refresh_lock_context(
    drive_type: str,
    account_name: str | None = None,
    *,
    ttl_seconds: float = 30.0,
    wait_seconds: float = 5.0,
    auto_renew: bool | None = None,
    max_lease_seconds: float = 90.0,
) -> Iterator[dict[str, Any] | None]:
    """Cross-process single-writer refresh lock with refcounted reentrancy, fencing, and unknown-outcome guard."""
    if _EPHEMERAL_PREVIEW_GUARD.get():
        yield None
        return
    dt, name = str(drive_type or "").strip(), str(account_name or "").strip()
    if not dt or name.startswith("__preview_"):
        yield None
        return

    try:
        with SessionLocal() as db:
            account, _ = _locate_account(db, dt, name)
            if account is None:
                yield None
                return
            account_id, real_name = int(account.id), str(account.name or "")
            lock_account_id, family_members, _ = resolve_credential_family_members(db, account)
            family_member_ids = [int(m.id) for m in family_members]
    except Exception as exc:
        logger.warning("[credential_store] fail-closed: account/lock lookup error drive=%s err=%s", dt, type(exc).__name__)
        yield {"__lock_timeout__": True, "__lock_error__": True}
        return

    leases = _held_leases_map()
    existing_lease = leases.get(lock_account_id) or leases.get(account_id)
    if existing_lease is not None:
        existing_lease.refcount += 1
        latest_cfg: dict[str, Any] | None = None
        try:
            with SessionLocal() as db:
                fresh = db.get(DriveAccount, account_id)
                if fresh is not None:
                    latest_cfg = AdapterRegistry.parse_config_json(dt, fresh.config_json, fresh.cookie)
                    blocked, reason = is_refresh_blocked_by_unknown_outcome(
                        db, account_id=account_id, credential_epoch=int(fresh.credential_epoch or 0),
                        current_cfg=latest_cfg, current_fence=existing_lease.fence, family_member_ids=family_member_ids,
                    )
                    if blocked:
                        db.commit()
                        latest_cfg = {"__lock_timeout__": True, "__refresh_unknown_outcome__": True, "__reauth_required__": True, "__reauth_reason__": reason, **(latest_cfg or {})}
        except (OperationalError, SQLAlchemyError) as exc:
            logger.warning("[credential_store] fail-closed on nested lock refresh read: %s", type(exc).__name__)
            latest_cfg = {"__lock_timeout__": True, "__lock_error__": True}
        try:
            yield latest_cfg
        finally:
            existing_lease.refcount = max(1, existing_lease.refcount - 1)
        return

    lease, latest_cfg = _acquire_outer_refresh_lease(
        dt, account_id, real_name, lock_account_id, family_member_ids,
        ttl_seconds=ttl_seconds, wait_seconds=wait_seconds, auto_renew=auto_renew, max_lease_seconds=max_lease_seconds,
    )
    if lease is None:
        yield latest_cfg
        return

    leases[account_id] = lease
    leases[lock_account_id] = lease
    try:
        yield latest_cfg
    except BaseException as exc:
        if lease.dispatched_refresh_token and not lease.persisted_in_lease:
            record_refresh_unknown_outcome(dt, real_name, lease.dispatched_refresh_token, reason=f"刷新请求发出后异常中断（{type(exc).__name__}），结果未知，请重新授权")
        raise
    finally:
        if lease.renew_stop is not None:
            lease.renew_stop.set()
        if lease.renew_thread is not None and lease.renew_thread.is_alive():
            lease.renew_thread.join(timeout=1.0)
        lease.refcount -= 1
        if lease.refcount <= 0:
            if leases.get(account_id) is lease:
                leases.pop(account_id, None)
            if leases.get(lock_account_id) is lease:
                leases.pop(lock_account_id, None)
            try:
                with SessionLocal() as rel_db:
                    release_token_lock(rel_db, account_id=lock_account_id, owner=lease.owner)
                    rel_db.commit()
            except Exception as rel_exc:
                logger.debug("[credential_store] 释放前置刷新锁异常 account_id=%s err=%s", lock_account_id, rel_exc)


def install_adapter_config_savers() -> None:
    from app.extensions.adapters import (
        aliyun_adapter,
        cloud139_adapter,
        cloud189_adapter,
        guangya_adapter,
        pan123_adapter,
        xunlei_adapter,
    )

    xunlei_adapter.set_config_saver(make_config_saver("xunlei"))
    aliyun_adapter.set_config_saver(make_config_saver("aliyun"))
    cloud189_adapter.set_config_saver(make_config_saver("cloud189"))
    pan123_adapter.set_config_saver(make_config_saver("123pan"))
    guangya_adapter.set_config_saver(make_config_saver("guangya"))
    cloud139_adapter.set_config_saver(make_config_saver("cloud139"))
    logger.info("[credential_store] 已接入 token 落库回调: xunlei/aliyun/cloud189/123pan/guangya/cloud139")
