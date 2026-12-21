"""Generational backup/restore state machine, bypass validation, monotonic security guards & MySQL 8.0 snapshot (Phase 4-3).

Implements dot §1.1 invariants with 0 DDL:
- Three independent status lights: `restore_succeeded`, `external_writes_enabled`, `playback_security_active`.
- First-write three-state boundary (cross-process locked, fail-closed on corruption, generation-bound):
  1. Before pointer commit (`STAGED_BEFORE_COMMIT`): old gen remains sole writer; staging preserved for diagnosis.
  2. After pointer commit, before first write (`SWITCHED_AWAITING_READY`): rollback to old anchor allowed; old CAS not GC'd.
  3. After first new write (`ACTIVE_WITH_NEW_WRITE`): automatic rollback to old pointer is HARD-FORBIDDEN;
     writes freeze (`external_writes_enabled=False`) and new-gen delta is preserved for manual intervention.
- Real production SQLAlchemy Session write hooks (`before_flush`, `do_orm_execute`, `after_commit`) to record first new write.
- Bypass decryptability check: signature-valid backup whose encrypted credentials cannot decrypt with its `secrets.json`
  is rejected before cutover.
- Monotonic non-regressing security floor: old backups cannot un-revoke licenses, regress key generations, regress rule
  pack version floors, weaken `always_proxy`, replay consumed single-use refresh tokens, or resurrect dispatched tasks.
- MySQL 8.0 real logical table snapshot export (with full scrubbing parity) and shadow/target restore.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import secrets as _secrets
import sqlite3
import threading
import time
from typing import Any, Iterator

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import event, inspect as sa_inspect, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import TextClause

from app.core.crypto import (
    ENC_PREFIX,
    _derive_fernet_key,
    decrypt_secret,
    is_encrypted,
    should_encrypt_drive_credentials,
)
from app.core.errors import ExternalWritesFrozenError
from app.core.net_safety import scrub_sensitive_text
from app.core.settings import settings

logger = logging.getLogger(__name__)

_STATE_LOCK = threading.Lock()
_STATE_FILENAME = "restore_generation_state.json"
_HOOK_SUPPRESS = threading.local()
_HOOKS_INSTALLED = False
_HOOKS_INSTALL_LOCK = threading.Lock()
_FAST_CACHE_LOCK = threading.Lock()
_FAST_STATE_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}

PHASE_IDLE = "IDLE"
PHASE_STAGED_BEFORE_COMMIT = "STAGED_BEFORE_COMMIT"
PHASE_SWITCHED_AWAITING_READY = "SWITCHED_AWAITING_READY"
PHASE_ACTIVE = "ACTIVE"
PHASE_ACTIVE_WITH_NEW_WRITE = "ACTIVE_WITH_NEW_WRITE"
PHASE_WRITE_FROZEN_DELTA_PRESERVED = "WRITE_FROZEN_DELTA_PRESERVED"

_VALID_PHASES: frozenset[str] = frozenset(
    {
        PHASE_IDLE,
        PHASE_STAGED_BEFORE_COMMIT,
        PHASE_SWITCHED_AWAITING_READY,
        PHASE_ACTIVE,
        PHASE_ACTIVE_WITH_NEW_WRITE,
        PHASE_WRITE_FROZEN_DELTA_PRESERVED,
    }
)

_ENCRYPTED_CHECK_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("drive_accounts", ("cookie", "config_json")),
    ("external_media_targets", ("token", "password", "secret", "api_key", "extra_config_json")),
    ("resource_search_sources", ("config_json",)),
    ("hdhive_accounts", ("app_secret", "access_token", "refresh_token")),
    ("subreq_channel_states", ("config_json",)),
    ("tmdb_settings", ("config_json",)),
    ("notification_settings", ("config_json",)),
    ("openlist_settings", ("token",)),
    ("plugin_configs", ("config_json",)),
    ("sync_plugin_configs", ("config_json",)),
    ("system_configs", ("config_json",)),
    ("edge_gateway_nodes", ("secret_encrypted", "prev_secret_encrypted")),
)

_SINGLE_USE_ROTATION_DRIVES: frozenset[str] = frozenset(
    {"aliyun", "115", "quark", "uc", "123pan", "xunlei", "cloud189", "cloud139", "guangya"}
)

_IN_FLIGHT_STANDARD_STATUSES: tuple[str, ...] = (
    "running",
    "dispatched",
    "pending_confirm",
    "in_progress",
    "queued",
    "pending",
    "prepared",
    "executing",
    "committing",
    "leased",
    "retrying",
    "downloading",
    "submitted",
)


class RollbackBlockedAfterFirstWriteError(RuntimeError):
    """Raised when automatic rollback is attempted after the first new write or when generation state is corrupted."""


_NON_BUSINESS_OPS_TABLES: frozenset[str] = frozenset(
    {
        "audit_logs",
        "operation_logs",
        "operation_log_entries",
    }
)


def _state_file(data_dir: Path | str | None = None) -> Path:
    base = Path(data_dir) if data_dir is not None else Path(settings.resolved_app_data_dir)
    base.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
    return base / _STATE_FILENAME


def _default_state() -> dict[str, Any]:
    return {
        "schema_version": 2,
        "phase": PHASE_IDLE,
        "active_generation": "gen-initial",
        "previous_generation": None,
        "anchor_backup": None,
        "target_backup": None,
        "staged_generation": None,
        "first_write_occurred": False,
        "first_write_generation": None,
        "first_write_at": None,
        "preserved_deltas": [],
        "archived_deltas": [],
        "old_cas_gc_blocked": False,
        "old_cas_backup_dir": None,
        "state_corrupted": False,
        "rollback_blocked_reason": "",
        "status_lights": {
            "restore_succeeded": False,
            "external_writes_enabled": True,
            "playback_security_active": True,
        },
        "updated_at": round(time.time(), 3),
    }


def _corrupted_frozen_state(reason: str) -> dict[str, Any]:
    safe_reason = scrub_sensitive_text(reason or "恢复代际状态文件损坏，已进入只读冻结态", max_len=240)
    return {
        "schema_version": 2,
        "phase": PHASE_WRITE_FROZEN_DELTA_PRESERVED,
        "active_generation": "gen-corrupted-unknown",
        "previous_generation": None,
        "anchor_backup": None,
        "target_backup": None,
        "staged_generation": None,
        "first_write_occurred": True,
        "first_write_generation": "gen-corrupted-unknown",
        "first_write_at": None,
        "preserved_deltas": [],
        "archived_deltas": [],
        "old_cas_gc_blocked": True,
        "old_cas_backup_dir": None,
        "state_corrupted": True,
        "rollback_blocked_reason": safe_reason,
        "status_lights": {
            "restore_succeeded": False,
            "external_writes_enabled": False,
            "playback_security_active": False,
        },
        "updated_at": round(time.time(), 3),
    }


@contextmanager
def _generation_state_lock(path: Path) -> Iterator[None]:
    """Cross-process + in-process exclusive lock guarding generation state read-modify-write."""
    lock_path = path.parent / ".restore_generation_state.lock"
    path.parent.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
    with _STATE_LOCK:
        fp = None
        locked_posix = False
        locked_win = False
        try:
            fp = open(lock_path, "a+b")  # media-fs-perm: allowed-private-data
            try:
                os.chmod(lock_path, 0o600)
            except OSError as chmod_exc:
                logger.debug("chmod genstate lock skipped: %s", chmod_exc)
            if os.name == "posix":
                import fcntl

                fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
                locked_posix = True
            else:
                import msvcrt

                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_LOCK, 1)
                locked_win = True
            yield
        finally:
            if fp is not None:
                try:
                    if locked_posix:
                        import fcntl

                        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
                    elif locked_win:
                        import msvcrt

                        fp.seek(0)
                        msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError as unlock_exc:
                    logger.debug("unlock genstate lock skipped: %s", unlock_exc)
                try:
                    fp.close()
                except OSError as close_exc:
                    logger.debug("close genstate lock skipped: %s", close_exc)


def _read_state_locked(path: Path) -> tuple[dict[str, Any], bool]:
    """Read state file fail-closed: missing file => default uninitialized; corrupted/invalid => frozen fail-closed."""
    if not path.exists():
        return _default_state(), False
    try:
        raw_text = path.read_text(encoding="utf-8")
        loaded = json.loads(raw_text)
        if not isinstance(loaded, dict):
            raise ValueError("restore_generation_state 顶层必须为 JSON 对象")
        phase = loaded.get("phase")
        if not isinstance(phase, str) or phase not in _VALID_PHASES:
            raise ValueError(f"restore_generation_state phase 非法: {phase!r}")
        lights = loaded.get("status_lights")
        if lights is not None and not isinstance(lights, dict):
            raise ValueError("restore_generation_state status_lights 必须为 JSON 对象")
        merged = _default_state()
        merged.update(loaded)
        merged["state_corrupted"] = False
        if isinstance(lights, dict):
            base_lights = dict(_default_state()["status_lights"])
            base_lights.update(lights)
            merged["status_lights"] = base_lights
        return merged, False
    except Exception as exc:
        logger.error("restore_generation_state 损坏或无法解析，已 Fail-Closed 进入冻结态 path=%s err=%s", path, exc)
        return _corrupted_frozen_state(f"恢复代际状态文件损坏（{type(exc).__name__}），已冻结外部写入并禁止自动回退，请人工核查"), True


def _write_state_atomic(path: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = round(time.time(), 3)
    raw = json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8")
    tmp = path.parent / f".genstate.tmp.{os.getpid()}.{threading.get_ident()}.{_secrets.token_hex(6)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)  # media-fs-perm: allowed-private-data
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(raw)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except OSError as exc:
                logger.debug("fsync genstate skipped: %s", exc)
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    with _FAST_CACHE_LOCK:
        _FAST_STATE_CACHE.pop(str(path), None)


def get_restore_generation_state(data_dir: Path | str | None = None) -> dict[str, Any]:
    path = _state_file(data_dir)
    if not path.exists():
        return _default_state()
    with _generation_state_lock(path):
        state, _ = _read_state_locked(path)
        return dict(state)


def is_external_writes_enabled(data_dir: Path | str | None = None) -> bool:
    """Fast production check for whether external writes are permitted by the generation state machine."""
    path = _state_file(data_dir)
    try:
        st = path.stat()
    except FileNotFoundError:
        return True
    except OSError as exc:
        logger.debug("is_external_writes_enabled stat failed path=%s: %s", path, exc)
        return False
    cache_key = str(path)
    with _FAST_CACHE_LOCK:
        cached = _FAST_STATE_CACHE.get(cache_key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            state = cached[2]
        else:
            state = None
    if state is None:
        state = get_restore_generation_state(data_dir)
        try:
            st2 = path.stat()
            with _FAST_CACHE_LOCK:
                _FAST_STATE_CACHE[cache_key] = (st2.st_mtime_ns, st2.st_size, state)
        except OSError as stat_exc:
            logger.debug("stat genstate cache update skipped: %s", stat_exc)
    if state.get("state_corrupted"):
        return False
    lights = state.get("status_lights") if isinstance(state.get("status_lights"), dict) else {}
    return bool(lights.get("external_writes_enabled", False))


def assert_external_writes_enabled(operation: str = "", data_dir: Path | str | None = None) -> None:
    if not is_external_writes_enabled(data_dir):
        label = f"（{operation}）" if operation else ""
        raise ExternalWritesFrozenError(
            f"系统正处于备份恢复切换或只读保护状态，已暂停外部写入{label}，请等待服务就绪或人工确认后再试"
        )


require_external_writes_enabled = assert_external_writes_enabled


def begin_generation_switch(
    *,
    anchor_backup: str,
    target_backup: str,
    target_generation_id: str | None = None,
    acknowledge_frozen: bool = False,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Boundary 1: Stage new generation before committing the generation pointer."""
    path = _state_file(data_dir)
    gen_id = target_generation_id or f"gen-{int(time.time())}-{_secrets.token_hex(4)}"
    with _generation_state_lock(path):
        cur, corrupted = _read_state_locked(path)
        if corrupted:
            raise RollbackBlockedAfterFirstWriteError(cur["rollback_blocked_reason"])
        if cur.get("phase") == PHASE_WRITE_FROZEN_DELTA_PRESERVED and not acknowledge_frozen:
            raise RollbackBlockedAfterFirstWriteError(
                "当前处于首写冻结态（已保留新代增量），必须人工显式确认 acknowledge_frozen=True 后才可发起新切换"
            )
        cur["phase"] = PHASE_STAGED_BEFORE_COMMIT
        cur["anchor_backup"] = anchor_backup
        cur["target_backup"] = target_backup
        cur["staged_generation"] = gen_id
        cur["old_cas_gc_blocked"] = True
        cur["rollback_blocked_reason"] = ""
        cur["status_lights"] = {
            "restore_succeeded": False,
            "external_writes_enabled": False,
            "playback_security_active": False,
        }
        _write_state_atomic(path, cur)
        return dict(cur)


def commit_generation_pointer(
    generation_id: str, *,
    old_cas_backup_dir: str | None = None,
    database_proof: dict[str, Any] | None = None,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Boundary 2: Commit generation pointer once; writes remain frozen until Python & Go readiness pass."""
    path = _state_file(data_dir)
    with _generation_state_lock(path):
        cur, corrupted = _read_state_locked(path)
        if corrupted:
            raise RollbackBlockedAfterFirstWriteError(cur["rollback_blocked_reason"])
        if cur.get("phase") != PHASE_STAGED_BEFORE_COMMIT:
            raise ValueError(
                f"仅允许从 {PHASE_STAGED_BEFORE_COMMIT} 提交代际指针，当前阶段为 {cur.get('phase')}"
            )
        staged = cur.get("staged_generation")
        if staged and staged != generation_id:
            raise ValueError(f"待提交代际不匹配：期望 {staged}，收到 {generation_id}")
        # Preserve prior generation deltas in archive rather than silently wiping them
        prior_deltas = list(cur.get("preserved_deltas") or [])
        if prior_deltas:
            archived = list(cur.get("archived_deltas") or [])
            archived.append(
                {
                    "generation": cur.get("active_generation"),
                    "archived_at": datetime.now(timezone.utc).isoformat(),
                    "deltas": prior_deltas[-50:],
                }
            )
            cur["archived_deltas"] = archived[-20:]
        cur["previous_generation"] = cur.get("active_generation")
        cur["active_generation"] = generation_id
        cur["staged_generation"] = None
        cur["phase"] = PHASE_SWITCHED_AWAITING_READY
        cur["first_write_occurred"] = False
        cur["first_write_generation"] = None
        cur["first_write_at"] = None
        cur["preserved_deltas"] = []
        cur["old_cas_gc_blocked"] = True
        cur["database_proof"] = database_proof
        cur["old_cas_backup_dir"] = str(old_cas_backup_dir) if old_cas_backup_dir is not None else None
        cur["status_lights"] = {
            "restore_succeeded": True,
            "external_writes_enabled": False,
            "playback_security_active": False,
        }
        _write_state_atomic(path, cur)
        return dict(cur)


def complete_generation_readiness(
    generation_id: str,
    *,
    python_ok: bool,
    go_ok: bool,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Verify both Python and Go readiness before enabling external writes & playback security light."""
    path = _state_file(data_dir)
    with _generation_state_lock(path):
        cur, corrupted = _read_state_locked(path)
        if corrupted:
            raise RollbackBlockedAfterFirstWriteError(cur["rollback_blocked_reason"])
        if cur.get("active_generation") != generation_id:
            raise ValueError(f"代际不匹配：期望 {cur.get('active_generation')}，收到 {generation_id}")
        lights = dict(cur.get("status_lights") or {})
        lights["restore_succeeded"] = True
        lights["playback_security_active"] = bool(python_ok and go_ok)
        if python_ok and go_ok:
            lights["external_writes_enabled"] = True
            if cur.get("phase") not in {PHASE_ACTIVE_WITH_NEW_WRITE, PHASE_WRITE_FROZEN_DELTA_PRESERVED}:
                cur["phase"] = PHASE_ACTIVE
            # Keep old_cas_gc_blocked=True until first write on new gen establishes Boundary 3!
        else:
            lights["external_writes_enabled"] = False
            cur["phase"] = PHASE_SWITCHED_AWAITING_READY
            cur["old_cas_gc_blocked"] = True
        cur["status_lights"] = lights
        _write_state_atomic(path, cur)
        return dict(cur)


def record_first_new_write_on_generation(
    description: str,
    *,
    delta_ref: dict[str, Any] | None = None,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Boundary 3: Record the first new write on the active generation; automatic rollback is now hard-forbidden."""
    path = _state_file(data_dir)
    with _generation_state_lock(path):
        cur, corrupted = _read_state_locked(path)
        if corrupted:
            raise RollbackBlockedAfterFirstWriteError(cur["rollback_blocked_reason"])
        active_gen = cur.get("active_generation")
        already_recorded_for_active = (
            bool(cur.get("first_write_occurred"))
            and cur.get("first_write_generation") == active_gen
        )
        if not already_recorded_for_active:
            cur["first_write_occurred"] = True
            cur["first_write_generation"] = active_gen
            cur["first_write_at"] = datetime.now(timezone.utc).isoformat()
        if cur.get("phase") not in {PHASE_STAGED_BEFORE_COMMIT, PHASE_WRITE_FROZEN_DELTA_PRESERVED}:
            cur["phase"] = PHASE_ACTIVE_WITH_NEW_WRITE
        # Once Boundary 3 is reached and playback security is active, old CAS rollback is no longer possible
        lights = cur.get("status_lights") if isinstance(cur.get("status_lights"), dict) else {}
        if lights.get("playback_security_active"):
            cur["old_cas_gc_blocked"] = False
        deltas = list(cur.get("preserved_deltas") or [])
        deltas.append(
            {
                "at": datetime.now(timezone.utc).isoformat(),
                "generation": active_gen,
                "description": scrub_sensitive_text(description, max_len=240),
                "delta_ref": delta_ref or {},
            }
        )
        cur["preserved_deltas"] = deltas[-100:]
        _write_state_atomic(path, cur)
        return dict(cur)


def attempt_rollback_to_previous_generation(
    *,
    reason: str = "",
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Enforce dot §1.1 three-state boundary on rollback attempts."""
    path = _state_file(data_dir)
    safe_reason = scrub_sensitive_text(reason or "readiness_failed", max_len=240)
    with _generation_state_lock(path):
        if not path.exists():
            raise RollbackBlockedAfterFirstWriteError(
                "恢复代际状态文件缺失，无法确认首写状态，已拒绝自动回退"
            )
        cur, corrupted = _read_state_locked(path)
        if corrupted:
            raise RollbackBlockedAfterFirstWriteError(cur["rollback_blocked_reason"])
        phase = str(cur.get("phase") or PHASE_IDLE)
        active_gen = cur.get("active_generation")

        # 1) Boundary 1 FIRST: pointer was never committed -> old generation remains sole writer
        if phase == PHASE_STAGED_BEFORE_COMMIT:
            old_had_write = (
                bool(cur.get("first_write_occurred"))
                and cur.get("first_write_generation") == active_gen
            )
            cur["phase"] = PHASE_ACTIVE_WITH_NEW_WRITE if old_had_write else PHASE_IDLE
            cur["staged_generation"] = None
            cur["anchor_backup"] = None
            cur["target_backup"] = None
            cur["old_cas_gc_blocked"] = False
            cur["status_lights"] = {
                "restore_succeeded": False,
                "external_writes_enabled": True,
                "playback_security_active": True,
            }
            _write_state_atomic(path, cur)
            return {
                "rolled_back": True,
                "boundary": 1,
                "active_generation": active_gen,
                "state": dict(cur),
            }

        # 2) Boundary 3 HARD STOP: first write occurred on active generation OR already frozen
        first_write_gen = cur.get("first_write_generation")
        has_first_write_on_active = bool(cur.get("first_write_occurred")) and (
            first_write_gen is None or first_write_gen == active_gen
        )
        if has_first_write_on_active or phase in {PHASE_ACTIVE_WITH_NEW_WRITE, PHASE_WRITE_FROZEN_DELTA_PRESERVED}:
            cur["phase"] = PHASE_WRITE_FROZEN_DELTA_PRESERVED
            cur["rollback_blocked_reason"] = (
                f"新代（{active_gen}）已发生第一次新写（{cur.get('first_write_at')}），严禁自动回退旧指针；"
                f"已停写并保留新代增量等待人工决定（触发原因：{safe_reason}）"
            )
            cur["old_cas_gc_blocked"] = True
            lights = dict(cur.get("status_lights") or {})
            lights["external_writes_enabled"] = False
            lights["playback_security_active"] = False
            cur["status_lights"] = lights
            _write_state_atomic(path, cur)
            raise RollbackBlockedAfterFirstWriteError(cur["rollback_blocked_reason"])

        # 3) Boundary 2: pointer was committed, zero new writes occurred -> revert pointer safely & preserve old CAS
        prev_gen = cur.get("previous_generation")
        if not prev_gen and phase == PHASE_IDLE:
            raise RollbackBlockedAfterFirstWriteError("当前未处于可回退的已切换代际，拒绝自动回退")
        prev_gen = prev_gen or "gen-initial"
        cur["active_generation"] = prev_gen
        cur["previous_generation"] = None
        cur["phase"] = PHASE_IDLE
        cur["first_write_occurred"] = False
        cur["first_write_generation"] = None
        cur["first_write_at"] = None
        cur["old_cas_gc_blocked"] = True
        cur["status_lights"] = {
            "restore_succeeded": False,
            "external_writes_enabled": False,
            "playback_security_active": False,
        }
        _write_state_atomic(path, cur)
        return {
            "rolled_back": True,
            "boundary": 2,
            "active_generation": prev_gen,
            "anchor_backup": cur.get("anchor_backup"),
            "old_cas_preserved": True,
            "old_cas_backup_dir": cur.get("old_cas_backup_dir"),
            "state": dict(cur),
        }


# ---------------------------------------------------------------- Production SQLAlchemy First-Write Hook


@contextmanager
def suppress_generation_first_write_hook() -> Iterator[None]:
    """Suppress first-write tracking for internal restore, logging and synchronization writes."""
    depth = int(getattr(_HOOK_SUPPRESS, "depth", 0) or 0)
    _HOOK_SUPPRESS.depth = depth + 1
    try:
        yield
    finally:
        _HOOK_SUPPRESS.depth = max(0, int(getattr(_HOOK_SUPPRESS, "depth", 1) or 1) - 1)


def is_generation_first_write_hook_suppressed() -> bool:
    return int(getattr(_HOOK_SUPPRESS, "depth", 0) or 0) > 0


def _maybe_record_generation_write_from_session(description: str, tables: set[str] | None = None) -> None:
    if is_generation_first_write_hook_suppressed():
        return
    try:
        path = _state_file()
        if not path.exists():
            return
        st = path.stat()
    except OSError as exc:
        logger.debug("_maybe_record_generation_write_from_session stat skipped: %s", exc)
        return
    cache_key = str(path)
    state: dict[str, Any] | None = None
    with _FAST_CACHE_LOCK:
        cached = _FAST_STATE_CACHE.get(cache_key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            state = cached[2]
    if state is None:
        state = get_restore_generation_state()
        try:
            st2 = path.stat()
            with _FAST_CACHE_LOCK:
                _FAST_STATE_CACHE[cache_key] = (st2.st_mtime_ns, st2.st_size, state)
        except OSError as stat_exc:
            logger.debug("stat genstate cache update skipped: %s", stat_exc)
    if state.get("state_corrupted"):
        return
    phase = str(state.get("phase") or PHASE_IDLE)
    if phase not in {PHASE_ACTIVE, PHASE_SWITCHED_AWAITING_READY}:
        return
    # Only audit and operation logs are exempt by table during cutover.
    if phase == PHASE_SWITCHED_AWAITING_READY and tables and tables.issubset(_NON_BUSINESS_OPS_TABLES):
        return
    active_gen = state.get("active_generation")
    if bool(state.get("first_write_occurred")) and state.get("first_write_generation") == active_gen:
        return
    try:
        record_first_new_write_on_generation(description, delta_ref={"source": "sqlalchemy_commit"})
    except Exception as exc:
        logger.warning("record_first_new_write_on_generation hook error: %s", exc)


def _sa_before_flush(session: Session, flush_context: Any, instances: Any) -> None:
    _ = (flush_context, instances)
    if is_generation_first_write_hook_suppressed() or session.info.get("_skip_generation_write_hook"):
        return
    if session.new or session.dirty or session.deleted:
        tables: set[str] = set()
        for obj in (*session.new, *session.dirty, *session.deleted):
            tname = getattr(obj, "__tablename__", None) or type(obj).__name__
            tables.add(str(tname))
        if tables:
            pending_tables = session.info.setdefault("_gen_pending_tables", set())
            pending_tables.update(tables)
            session.info["_gen_pending_write"] = f"db_write:{','.join(sorted(pending_tables)[:5])}"


def _sa_do_orm_execute(orm_execute_state: Any) -> None:
    session = orm_execute_state.session
    if is_generation_first_write_hook_suppressed() or session.info.get("_skip_generation_write_hook"):
        return
    is_dml = bool(
        getattr(orm_execute_state, "is_insert", False)
        or getattr(orm_execute_state, "is_update", False)
        or getattr(orm_execute_state, "is_delete", False)
    )
    stmt = getattr(orm_execute_state, "statement", None)
    if not is_dml and isinstance(stmt, TextClause):
        sql_head = str(getattr(stmt, "text", "") or "").lstrip().split(None, 1)
        if sql_head and sql_head[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            is_dml = True
    if is_dml:
        tbl_obj = getattr(stmt, "table", None)
        tname = str(getattr(tbl_obj, "name", "") or "")
        pending_tables = session.info.setdefault("_gen_pending_tables", set())
        if tname:
            pending_tables.add(tname)
            session.info.setdefault("_gen_pending_write", f"db_dml_write:{tname}")
        else:
            pending_tables.add("__unknown_dml__")
            session.info.setdefault("_gen_pending_write", "db_dml_write")


def _sa_after_commit(session: Session) -> None:
    desc = session.info.pop("_gen_pending_write", None)
    tables = session.info.pop("_gen_pending_tables", None)
    if desc:
        _maybe_record_generation_write_from_session(str(desc), tables if isinstance(tables, set) else None)


def _sa_after_rollback(session: Session) -> None:
    session.info.pop("_gen_pending_write", None)
    session.info.pop("_gen_pending_tables", None)


def install_generation_write_hooks() -> None:
    """Install production SQLAlchemy Session listeners once (idempotent) to track real first writes."""
    global _HOOKS_INSTALLED
    if _HOOKS_INSTALLED:
        return
    with _HOOKS_INSTALL_LOCK:
        if _HOOKS_INSTALLED:
            return
        event.listen(Session, "before_flush", _sa_before_flush)
        event.listen(Session, "do_orm_execute", _sa_do_orm_execute)
        event.listen(Session, "after_commit", _sa_after_commit)
        event.listen(Session, "after_rollback", _sa_after_rollback)
        _HOOKS_INSTALLED = True


# ---------------------------------------------------------------- Secrets & Decryptability Bypass Check


def parse_and_validate_secrets_bytes(secrets_bytes: bytes | None) -> dict[str, str]:
    if not secrets_bytes:
        raise ValueError("整库恢复包缺少有效的 secrets.json，拒绝启动")
    try:
        parsed = json.loads(secrets_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"备份包内 secrets.json 解析失败：{exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("备份包内 secrets.json 顶层必须为 JSON 对象")
    out: dict[str, str] = {}
    for k, v in parsed.items():
        if isinstance(k, str) and isinstance(v, (str, int, float)) and not isinstance(v, bool):
            out[k] = str(v)
    required = ("jwt_secret_key", "refresh_token_pepper", "internal_runtime_notify_token", "credential_encryption_key")
    missing = [k for k in required if not str(out.get(k) or "").strip()]
    if missing:
        raise ValueError(f"备份包内 secrets.json 缺少必需密钥：{', '.join(missing)}")
    return out


def _build_fernet_for_secrets_dict(sec: dict[str, str]) -> Fernet | MultiFernet:
    primary = Fernet(_derive_fernet_key(sec["credential_encryption_key"]))
    prev = str(sec.get("credential_encryption_key_prev") or "").strip()
    if prev:
        return MultiFernet([primary, Fernet(_derive_fernet_key(prev))])
    return primary


def _encrypt_with_secrets_dict(plain: str, sec: dict[str, str]) -> str:
    primary = Fernet(_derive_fernet_key(sec["credential_encryption_key"]))
    return f"{ENC_PREFIX}{primary.encrypt(plain.encode('utf-8')).decode('ascii')}"


def _decrypt_with_secrets_dict(raw: str | None, sec: dict[str, str]) -> str:
    if raw is None:
        return ""
    s = str(raw)
    if not s.startswith(ENC_PREFIX):
        return s
    fernet = _build_fernet_for_secrets_dict(sec)
    return fernet.decrypt(s[len(ENC_PREFIX) :].encode("ascii")).decode("utf-8")


def validate_staged_sqlite_decryptability(sqlite_file: Path, secrets_dict: dict[str, str]) -> dict[str, int]:
    """Bypass validation: verify EVERY encrypted credential in staged SQLite decrypts with backup's secrets.json."""
    fernet = _build_fernet_for_secrets_dict(secrets_dict)
    conn = sqlite3.connect(str(sqlite_file))
    checked = 0
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for tbl, cols in _ENCRYPTED_CHECK_SPECS:
            if tbl not in tables:
                continue
            existing_cols = {str(r[1]) for r in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()}
            use_cols = [c for c in cols if c in existing_cols]
            if not use_cols:
                continue
            rows = conn.execute(f'SELECT {", ".join(use_cols)} FROM "{tbl}"').fetchall()
            for row in rows:
                for col_idx, val in enumerate(row):
                    if not isinstance(val, str) or not val.startswith(ENC_PREFIX):
                        continue
                    checked += 1
                    token = val[len(ENC_PREFIX) :]
                    try:
                        fernet.decrypt(token.encode("ascii"))
                    except (InvalidToken, ValueError, UnicodeError) as exc:
                        raise ValueError(
                            f"旁路校验失败：备份签名正确但凭据密文无法使用包内密钥解密（{tbl}.{use_cols[col_idx]}），已拒绝切换启动"
                        ) from exc
    finally:
        conn.close()
    return {"checked_encrypted_cells": checked}


# ---------------------------------------------------------------- Monotonic Non-Regressing Security Floor


def _extract_license_doc_meta(raw: bytes | None) -> dict[str, Any]:
    meta: dict[str, Any] = {"revoked": False, "seat_epoch": 0, "anchor_ts": "", "license_id": ""}
    if not raw:
        return meta
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return meta
    if not isinstance(obj, dict):
        return meta
    if "payload_b64" in obj:
        from app.services import license_runtime
        obj = license_runtime._verify(raw, obj.get("domain")) or {}
    candidates = [obj, obj["payload"]] if isinstance(obj.get("payload"), dict) else [obj]
    for cand in candidates:
        if cand.get("revoked") is True or str(cand.get("status") or "").lower() == "revoked":
            meta["revoked"] = True
        try:
            meta["seat_epoch"] = max(meta["seat_epoch"], int(cand.get("seat_epoch") or 0))
        except (TypeError, ValueError) as se_exc:
            logger.debug("parse license seat_epoch skipped: %s", se_exc)
        if cand.get("license_id") and not meta["license_id"]:
            meta["license_id"] = str(cand["license_id"])
        for tk in ("max_seen_utc", "last_seen_utc", "anchor_utc", "updated_at", "issued_at"):
            tv = str(cand.get(tk) or "").strip()
            if tv and tv > meta["anchor_ts"]:
                meta["anchor_ts"] = tv
    return meta


def merge_monotonic_license_payloads(
    backup_payloads: dict[str, bytes],
    floor: dict[str, Any] | None,
) -> dict[str, bytes]:
    """Keep revocations and seat epochs. The local ledger judges a restored lease_seq."""
    merged = dict(backup_payloads or {})
    merged.pop("license_state_ledger.json", None)
    live_files: dict[str, bytes] = dict((floor or {}).get("live_license_files") or {})
    if not live_files:
        return merged

    for fname in ("license_lease.json", "license.json"):
        live_raw = live_files.get(fname)
        if not live_raw:
            continue
        live_meta = _extract_license_doc_meta(live_raw)
        bak_raw = merged.get(fname)
        bak_meta = _extract_license_doc_meta(bak_raw)
        if (live_meta["revoked"] and not bak_meta["revoked"]) or live_meta["seat_epoch"] > bak_meta["seat_epoch"]:
            merged[fname] = live_raw

    live_anchor = live_files.get("license_time_anchor.json")
    if live_anchor:
        live_am = _extract_license_doc_meta(live_anchor)
        bak_am = _extract_license_doc_meta(merged.get("license_time_anchor.json"))
        if not merged.get("license_time_anchor.json") or (
            live_am["anchor_ts"] and live_am["anchor_ts"] > bak_am["anchor_ts"]
        ):
            merged["license_time_anchor.json"] = live_anchor
    return merged


def _version_tuple(ver: str) -> tuple[Any, ...]:
    import re

    parts = re.findall(r"\d+|[A-Za-z]+", str(ver or ""))
    return tuple((0, int(p)) if p.isdigit() else (1, p.lower()) for p in parts)


def _max_version_str(a: str, b: str) -> str:
    sa, sb = str(a or "").strip(), str(b or "").strip()
    if not sa:
        return sb
    if not sb:
        return sa
    return sa if _version_tuple(sa) >= _version_tuple(sb) else sb


def _extract_single_use_rt_hash(drive_type: str, cfg: dict[str, Any] | None) -> str:
    from app.services.token_refresh_guard import extract_primary_refresh_token, hash_token_digest

    if str(drive_type or "").strip().lower() not in _SINGLE_USE_ROTATION_DRIVES:
        return ""
    return hash_token_digest(extract_primary_refresh_token(cfg))


def capture_live_security_floor(db: Session, *, secrets_path: Path | None = None) -> dict[str, Any]:
    """Capture monotonic non-regressing security floor from the live instance (properly decrypting EncryptedText)."""
    from app.services import license_runtime

    floor: dict[str, Any] = {
        "secrets_generation": 1,
        "strm_signing_key_generation": int(getattr(settings, "strm_signing_key_generation", 1) or 1),
        "jwt_secret_key_generation": int(getattr(settings, "jwt_secret_key_generation", 1) or 1),
        "always_proxy_account_ids": [],
        "always_proxy_global": False,
        "rules_min_version": "",
        "rules_state_key": "community_rules_state",
        "revoked_license_ids": [],
        "license_seat_epochs": {},
        "account_epochs": {},
        "account_live_rt_hashes": {},
        "unknown_refresh_states": {},
        "token_refresh_guard_rows": {},
        "token_refresh_tombstone_rows": {},
        "consumed_rt_hashes": [],
        "live_license_rows": {},
        "live_license_files": {},
    }
    sp = secrets_path or (Path(settings.resolved_app_data_dir) / "secrets.json")
    if sp.exists():
        try:
            raw_sec = json.loads(sp.read_text(encoding="utf-8"))
            if isinstance(raw_sec, dict):
                for gk in ("secrets_generation", "strm_signing_key_generation", "jwt_secret_key_generation"):
                    try:
                        floor[gk] = max(int(floor.get(gk, 1)), int(float(raw_sec.get(gk) or 1)))
                    except (TypeError, ValueError) as exc:
                        logger.debug("parse secret generation floor skipped key=%s: %s", gk, exc)
        except Exception as exc:
            logger.debug("capture_live_security_floor secrets read skipped: %s", exc)

    # Capture real disk license files (license_lease.json, license_time_anchor.json, license.json, etc.)
    try:
        live_lic = license_runtime.backup_files()
        floor["live_license_files"] = dict(live_lic)
        for fname in ("license_lease.json", "license.json"):
            if fname in live_lic:
                lm = _extract_license_doc_meta(live_lic[fname])
                if lm["revoked"] and lm["license_id"]:
                    floor["revoked_license_ids"].append(lm["license_id"])
                if lm["seat_epoch"] > 0:
                    floor["license_seat_epochs"][lm["license_id"] or fname] = lm["seat_epoch"]
    except Exception as exc:
        logger.debug("capture_live_security_floor license files skipped: %s", exc)

    try:
        existing_tables = set(sa_inspect(db.connection()).get_table_names())
    except Exception as exc:
        logger.debug("capture_live_security_floor inspect skipped: %s", exc)
        return floor

    if "drive_accounts" in existing_tables:
        from app.extensions.runtime.adapter_registry import AdapterRegistry
        from app.models.drive_account import DriveAccount

        for acc in db.query(DriveAccount).all():
            aid = int(acc.id)
            floor["account_epochs"][aid] = int(getattr(acc, "credential_epoch", 0) or 0)
            try:
                cfg = AdapterRegistry.parse_config_json(str(acc.drive_type or ""), acc.config_json, acc.cookie)
                if cfg.get("always_proxy") is True:
                    floor["always_proxy_account_ids"].append(aid)
                rt_hash = _extract_single_use_rt_hash(str(acc.drive_type or ""), cfg)
                if rt_hash:
                    floor["account_live_rt_hashes"][aid] = {
                        "drive_type": str(acc.drive_type or "").strip(),
                        "rt_hash": rt_hash,
                    }
            except Exception as exc:
                logger.warning("capture floor account parse failed id=%s: %s", acc.id, exc)

    if "routing_policy_revisions" in existing_tables:
        row = db.execute(
            text("SELECT policy_json FROM routing_policy_revisions ORDER BY revision DESC LIMIT 1")
        ).fetchone()
        if row and row[0]:
            try:
                pol = json.loads(_decode_text_cell(row[0]))
            except (TypeError, ValueError, UnicodeDecodeError) as exc:
                logger.warning("capture floor routing_policy_revisions corrupt policy_json: %s", exc)
                raise ValueError("现网分流策略记录损坏，无法确认始终走服务器中转安全基线，已中止恢复") from exc
            if not isinstance(pol, dict):
                raise ValueError("现网分流策略记录格式异常，无法确认始终走服务器中转安全基线，已中止恢复")
            topo = pol.get("account_topology")
            if isinstance(topo, list):
                for node in topo:
                    if isinstance(node, dict) and node.get("always_proxy") is True:
                        aid_p = _safe_positive_int(node.get("account_id"))
                        if aid_p is not None and aid_p not in floor["always_proxy_account_ids"]:
                            floor["always_proxy_account_ids"].append(aid_p)

    if "system_configs" in existing_tables:
        from app.models.system_config import SystemConfig

        consumed_set: set[str] = set()
        for row in db.execute(select(SystemConfig)).scalars().all():
            ck = str(row.config_key or "")
            cv = row.config_json
            if not cv:
                continue
            plain_cv = decrypt_secret(cv) if is_encrypted(cv) else str(cv)
            if not plain_cv:
                continue
            key_l = ck.lower()
            if key_l == "token_refresh_unknown_states":
                try:
                    parsed = json.loads(plain_cv)
                    if isinstance(parsed, dict):
                        floor["unknown_refresh_states"].update(parsed)
                except ValueError as exc:
                    logger.debug("parse unknown_refresh_states floor skipped: %s", exc)
            elif key_l.startswith("token_refresh_guard:"):
                floor["token_refresh_guard_rows"][ck] = plain_cv
                try:
                    parsed = json.loads(plain_cv)
                    if isinstance(parsed, dict):
                        aid_s = ck.split(":", 1)[1]
                        floor["unknown_refresh_states"][aid_s] = parsed
                        if parsed.get("token_hash"):
                            consumed_set.add(str(parsed["token_hash"]))
                except ValueError as exc:
                    logger.debug("parse token_refresh_guard floor skipped key=%s: %s", ck, exc)
            elif key_l.startswith("token_refresh_tombstone:"):
                floor["token_refresh_tombstone_rows"][ck] = plain_cv
                th = ck.split(":", 1)[1]
                if th:
                    consumed_set.add(th)
            elif key_l == "token_refresh_consumed_rts":
                try:
                    parsed = json.loads(plain_cv)
                    if isinstance(parsed, list):
                        consumed_set.update(str(x) for x in parsed if x)
                    elif isinstance(parsed, dict):
                        consumed_set.update(str(k) for k in parsed.keys() if k)
                except ValueError as exc:
                    logger.debug("parse token_refresh_consumed_rts floor skipped: %s", exc)
            elif key_l.startswith("license_"):
                floor["live_license_rows"][ck] = plain_cv
            elif key_l in {"community_rules_state", "rules_pack_state", "rules_bundle_meta"}:
                try:
                    parsed = json.loads(plain_cv)
                    if isinstance(parsed, dict):
                        for vk in ("max_accepted_version", "active_version", "version"):
                            if parsed.get(vk):
                                floor["rules_min_version"] = _max_version_str(
                                    floor["rules_min_version"], str(parsed[vk])
                                )
                                if key_l == "community_rules_state":
                                    floor["rules_state_key"] = ck
                except ValueError as exc:
                    logger.debug("parse rules_min_version floor skipped: %s", exc)
        floor["consumed_rt_hashes"] = sorted(consumed_set)
    return floor


def _abort_offline_tasks_json(raw_json: str | None) -> tuple[str | None, int]:
    if not raw_json:
        return raw_json, 0
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError):
        return raw_json, 0
    aborted = 0
    if isinstance(parsed, dict):
        st_obj = parsed.get("offline_state")
        if isinstance(st_obj, dict) and str(st_obj.get("status") or "").lower() in _IN_FLIGHT_STANDARD_STATUSES:
            st_obj["status"] = "aborted_on_restore"
            st_obj["error"] = "整库恢复前未完成的离线任务已安全中止"
            aborted += 1
        elif isinstance(parsed.get("tasks"), list):
            for item in parsed["tasks"]:
                if isinstance(item, dict) and str(item.get("status") or "").lower() in _IN_FLIGHT_STANDARD_STATUSES:
                    item["status"] = "aborted_on_restore"
                    aborted += 1
        gf_state = parsed.get("gap_fill_v1")
        if isinstance(gf_state, dict) and isinstance(gf_state.get("slots"), dict):
            for slot_val in gf_state["slots"].values():
                if not isinstance(slot_val, dict):
                    continue
                if str(slot_val.get("state") or "") == "dispatched_pending_verify":
                    rstat = str(slot_val.get("receipt_status") or "").strip().lower()
                    if rstat in ("", "pending"):
                        slot_val["receipt_status"] = "unknown"
                        slot_val["substate"] = "restore_reconcile_required"
                        slot_val["last_reason"] = "整库恢复前处于已派发未收回执状态，已禁止盲目重派，需先经网盘对账核验"
                        aborted += 1
    elif isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict) and str(item.get("status") or "").lower() in _IN_FLIGHT_STANDARD_STATUSES:
                item["status"] = "aborted_on_restore"
                aborted += 1
    if aborted > 0:
        return json.dumps(parsed, ensure_ascii=False), aborted
    return raw_json, 0


def _clear_monitor_organize_pending_post_actions(stats_json: str | None) -> tuple[str | None, bool]:
    if not stats_json or "post_actions_pending" not in str(stats_json):
        return stats_json, False
    try:
        obj = json.loads(str(stats_json))
    except (TypeError, ValueError):
        return stats_json, False
    if isinstance(obj, dict) and obj.get("post_actions_pending"):
        obj["post_actions_pending"] = False
        return json.dumps(obj, ensure_ascii=False), True
    return stats_json, False


def _safe_positive_int(val: Any) -> int | None:
    """Strictly parse a positive integer account_id without collapsing bool/float or raising on malformed values."""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    if isinstance(val, str):
        s = val.strip()
        if s.isdigit():
            parsed = int(s)
            return parsed if parsed > 0 else None
    return None


def _decode_text_cell(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8")
    return str(raw)


def _apply_sqlite_drive_account_guards(
    staged_conn: sqlite3.Connection,
    floor: dict[str, Any],
    restored_secrets: dict[str, str],
    summary: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    new_tombstones: dict[str, dict[str, Any]] = {}
    always_proxy_ids = {int(x) for x in (floor.get("always_proxy_account_ids") or [])}
    unknown_states = floor.get("unknown_refresh_states") or {}
    live_epochs = floor.get("account_epochs") or {}
    live_rt_map = floor.get("account_live_rt_hashes") or {}
    consumed_rt_set = set(str(x) for x in (floor.get("consumed_rt_hashes") or []))
    cols = {str(r[1]) for r in staged_conn.execute('PRAGMA table_info("drive_accounts")').fetchall()}
    sel_cols = ["id", "drive_type", "config_json"]
    if "cookie" in cols:
        sel_cols.append("cookie")
    for row_vals in staged_conn.execute(f"SELECT {', '.join(sel_cols)} FROM drive_accounts").fetchall():
        aid_i = int(row_vals[0])
        dtype = str(row_vals[1] or "")
        raw_cfg = row_vals[2]
        needs_always_proxy = aid_i in always_proxy_ids
        has_unknown = str(aid_i) in unknown_states
        parsed_cfg: dict[str, Any] = {}
        raw_cfg_str = _decode_text_cell(raw_cfg) if raw_cfg is not None else ""
        is_empty_cfg = not raw_cfg_str.strip()
        cfg_ok = is_empty_cfg
        was_enc = raw_cfg_str.startswith(ENC_PREFIX)
        if not is_empty_cfg:
            try:
                plain = _decrypt_with_secrets_dict(raw_cfg_str, restored_secrets)
                obj = json.loads(plain)
                if isinstance(obj, dict):
                    parsed_cfg = obj
                    cfg_ok = True
            except Exception as exc:
                logger.warning("monotonic parse drive_accounts.config_json failed aid=%s: %s", aid_i, exc)
                if needs_always_proxy:
                    raise ValueError(
                        f"备份中始终走服务器中转账号 {aid_i} 的配置无法解密或已损坏，为防止安全降级已中止恢复"
                    ) from exc
        if needs_always_proxy and not cfg_ok:
            raise ValueError(
                f"备份中始终走服务器中转账号 {aid_i} 的配置格式异常，为防止安全降级已中止恢复"
            )
        if needs_always_proxy and cfg_ok and parsed_cfg.get("always_proxy") is not True:
            parsed_cfg["always_proxy"] = True
            new_plain = json.dumps(parsed_cfg, ensure_ascii=False)
            should_enc = (
                was_enc
                or should_encrypt_drive_credentials(dtype)
                or bool(str(restored_secrets.get("credential_encryption_key") or "").strip())
            )
            new_val = _encrypt_with_secrets_dict(new_plain, restored_secrets) if should_enc else new_plain
            staged_conn.execute("UPDATE drive_accounts SET config_json = ? WHERE id = ?", (new_val, aid_i))
            summary["always_proxy_preserved"] += 1

        bak_rt_hash = _extract_single_use_rt_hash(dtype, parsed_cfg)
        live_rt_info = live_rt_map.get(aid_i) or live_rt_map.get(str(aid_i)) or {}
        live_rt_hash = str(live_rt_info.get("rt_hash") or "")
        is_consumed_rt = bool(
            bak_rt_hash and (bak_rt_hash in consumed_rt_set or (live_rt_hash and live_rt_hash != bak_rt_hash))
        )
        if (has_unknown or is_consumed_rt) and "runtime_status" in cols:
            reason = (
                "恢复的备份包含已消费/已旋转的旧刷新令牌，已强制设为待重新授权以防重放踢号"
                if is_consumed_rt
                else "恢复前该账号存在未确认的单次令牌刷新记录，已设为待重新授权以防重放旧令牌"
            )
            staged_conn.execute(
                "UPDATE drive_accounts SET runtime_status = ?, last_error = ? WHERE id = ?",
                ("reauth_required", reason, aid_i),
            )
            summary["consumed_tokens_fenced"] += 1
            if bak_rt_hash:
                new_tombstones[f"token_refresh_tombstone:{bak_rt_hash}"] = {
                    "state": "unknown_outcome",
                    "drive_type": dtype,
                    "token_hash": bak_rt_hash,
                    "reason": reason,
                    "updated_at": round(time.time(), 3),
                }
        if aid_i in live_epochs and "credential_epoch" in cols:
            staged_conn.execute(
                "UPDATE drive_accounts SET credential_epoch = max(coalesce(credential_epoch, 0), ?) WHERE id = ?",
                (int(live_epochs[aid_i]), aid_i),
            )
    return new_tombstones


def _apply_sqlite_sysconfig_guards(
    staged_conn: sqlite3.Connection,
    floor: dict[str, Any],
    restored_secrets: dict[str, str],
    new_tombstones: dict[str, dict[str, Any]],
    summary: dict[str, Any],
) -> None:
    cols = {str(r[1]) for r in staged_conn.execute('PRAGMA table_info("system_configs")').fetchall()}
    vcol = "config_json" if "config_json" in cols else ("config_value" if "config_value" in cols else "")
    if not vcol:
        return

    def _upsert_sys_encrypted(k: str, plain_v: str) -> None:
        enc_v = _encrypt_with_secrets_dict(plain_v, restored_secrets)
        row = staged_conn.execute("SELECT id FROM system_configs WHERE config_key = ? LIMIT 1", (k,)).fetchone()
        if row is not None:
            staged_conn.execute(f"UPDATE system_configs SET {vcol} = ? WHERE id = ?", (enc_v, row[0]))
        else:
            staged_conn.execute(f"INSERT INTO system_configs (config_key, {vcol}) VALUES (?, ?)", (k, enc_v))

    off_row = staged_conn.execute(
        f"SELECT id, {vcol} FROM system_configs WHERE config_key = 'offline_download_tasks' LIMIT 1"
    ).fetchone()
    if off_row is not None and off_row[1]:
        try:
            plain_off = _decrypt_with_secrets_dict(off_row[1], restored_secrets)
            new_off, n_off = _abort_offline_tasks_json(plain_off)
            if n_off > 0 and new_off is not None:
                _upsert_sys_encrypted("offline_download_tasks", new_off)
                summary["dispatched_tasks_aborted"] += n_off
        except Exception as exc:
            logger.debug("abort offline_download_tasks config skipped: %s", exc)

    for lk, lv in (floor.get("live_license_rows") or {}).items():
        if "revok" in lk.lower() or "seat_epoch" in lk.lower() or "floor" in lk.lower():
            _upsert_sys_encrypted(lk, lv)
            summary["license_rows_preserved"] += 1
    for gk, gv in (floor.get("token_refresh_guard_rows") or {}).items():
        _upsert_sys_encrypted(gk, gv)
    for tk, tv in (floor.get("token_refresh_tombstone_rows") or {}).items():
        _upsert_sys_encrypted(tk, tv)
    for tk, tv_obj in new_tombstones.items():
        _upsert_sys_encrypted(tk, json.dumps(tv_obj, ensure_ascii=False))
    if floor.get("unknown_refresh_states"):
        _upsert_sys_encrypted(
            "token_refresh_unknown_states",
            json.dumps(floor["unknown_refresh_states"], ensure_ascii=False),
        )
    if floor.get("consumed_rt_hashes"):
        _upsert_sys_encrypted(
            "token_refresh_consumed_rts",
            json.dumps(floor["consumed_rt_hashes"], ensure_ascii=False),
        )
    if floor.get("rules_min_version"):
        live_rules_ver = str(floor["rules_min_version"])
        target_rules_key = str(floor.get("rules_state_key") or "community_rules_state")
        cur_row = staged_conn.execute(
            f"SELECT {vcol} FROM system_configs WHERE config_key = ? LIMIT 1",
            (target_rules_key,),
        ).fetchone()
        existing_obj: dict[str, Any] = {}
        if cur_row and cur_row[0]:
            try:
                parsed = json.loads(_decrypt_with_secrets_dict(cur_row[0], restored_secrets))
                if isinstance(parsed, dict):
                    existing_obj = parsed
            except Exception as rules_exc:
                logger.debug("parse existing community_rules_state skipped: %s", rules_exc)
                existing_obj = {}
        existing_obj["max_accepted_version"] = _max_version_str(
            str(existing_obj.get("max_accepted_version") or ""), live_rules_ver
        )
        if "active_version" in existing_obj:
            existing_obj["active_version"] = _max_version_str(
                str(existing_obj.get("active_version") or ""), live_rules_ver
            )
        _upsert_sys_encrypted(target_rules_key, json.dumps(existing_obj, ensure_ascii=False))
        summary["rules_floor_preserved"] = True


def apply_monotonic_security_guards_sqlite(
    staged_conn: sqlite3.Connection,
    floor: dict[str, Any],
    restored_secrets: dict[str, str],
) -> dict[str, Any]:
    """Enforce dot §1.1 monotonic guards on staged SQLite DB and secrets BEFORE swap."""
    summary: dict[str, Any] = {
        "dispatched_tasks_aborted": 0,
        "always_proxy_preserved": 0,
        "consumed_tokens_fenced": 0,
        "license_rows_preserved": 0,
        "rules_floor_preserved": False,
    }
    tables = {r[0] for r in staged_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

    for gk in ("secrets_generation", "strm_signing_key_generation", "jwt_secret_key_generation"):
        live_val = int(floor.get(gk, 1) or 1)
        try:
            restored_val = int(float(restored_secrets.get(gk) or 1))
        except (TypeError, ValueError):
            restored_val = 1
        restored_secrets[gk] = str(max(live_val, restored_val))

    in_flight_placeholders = ", ".join("?" for _ in _IN_FLIGHT_STANDARD_STATUSES)
    for task_tbl, status_col, abort_val in (
        ("task_executions", "status", "aborted_on_restore"),
        ("sync_executions", "status", "aborted_on_restore"),
        ("workflow_runs", "status", "aborted_on_restore"),
        ("monitor_organize_runs", "status", "cancelled"),
        ("storage_mutation_envelopes", "state", "aborted_on_restore"),
        ("replica_operation_jobs", "state", "aborted_on_restore"),
        ("dl302_cas_tasks", "status", "aborted_on_restore"),
        ("dl302_cas_task_items", "status", "aborted_on_restore"),
        ("offline_download_tasks", "status", "aborted_on_restore"),
        ("offline_downloads", "status", "aborted_on_restore"),
    ):
        if task_tbl not in tables:
            continue
        cols = {str(r[1]) for r in staged_conn.execute(f'PRAGMA table_info("{task_tbl}")').fetchall()}
        if status_col not in cols:
            continue
        cur = staged_conn.execute(
            f'UPDATE "{task_tbl}" SET "{status_col}" = ? WHERE lower("{status_col}") IN ({in_flight_placeholders})',
            (abort_val, *_IN_FLIGHT_STANDARD_STATUSES),
        )
        summary["dispatched_tasks_aborted"] += int(cur.rowcount or 0)

    if "monitor_organize_runs" in tables:
        mor_cols = {str(r[1]) for r in staged_conn.execute('PRAGMA table_info("monitor_organize_runs")').fetchall()}
        if "stats_json" in mor_cols:
            for mid, raw_stats in staged_conn.execute("SELECT id, stats_json FROM monitor_organize_runs WHERE stats_json IS NOT NULL").fetchall():
                new_stats, changed = _clear_monitor_organize_pending_post_actions(raw_stats)
                if changed:
                    staged_conn.execute("UPDATE monitor_organize_runs SET stats_json = ? WHERE id = ?", (new_stats, mid))
                    summary["dispatched_tasks_aborted"] += 1

    if "tasks" in tables:
        t_cols = {str(r[1]) for r in staged_conn.execute('PRAGMA table_info("tasks")').fetchall()}
        if "extra_json" in t_cols:
            for tid, raw_extra in staged_conn.execute("SELECT id, extra_json FROM tasks WHERE extra_json IS NOT NULL AND extra_json != ''").fetchall():
                new_extra, n_aborted = _abort_offline_tasks_json(raw_extra)
                if n_aborted > 0:
                    staged_conn.execute("UPDATE tasks SET extra_json = ? WHERE id = ?", (new_extra, tid))
                    summary["dispatched_tasks_aborted"] += n_aborted

    for lock_tbl in ("drive_account_token_locks", "sync_task_locks", "monitor_organize_task_locks"):
        if lock_tbl in tables:
            staged_conn.execute(f'DELETE FROM "{lock_tbl}"')

    new_tombstones = (
        _apply_sqlite_drive_account_guards(staged_conn, floor, restored_secrets, summary)
        if "drive_accounts" in tables
        else {}
    )
    if "system_configs" in tables:
        _apply_sqlite_sysconfig_guards(staged_conn, floor, restored_secrets, new_tombstones, summary)
    if "routing_policy_revisions" in tables and floor.get("always_proxy_account_ids"):
        _apply_sqlite_routing_policy_always_proxy_guard(staged_conn, floor, summary)

    staged_conn.commit()
    return summary


def _apply_sqlite_routing_policy_always_proxy_guard(
    staged_conn: sqlite3.Connection,
    floor: dict[str, Any],
    summary: dict[str, Any],
) -> None:
    import hashlib as _hashlib

    always_proxy_ids = {
        aid for aid in (_safe_positive_int(x) for x in (floor.get("always_proxy_account_ids") or [])) if aid is not None
    }
    if not always_proxy_ids:
        return
    cols = {str(r[1]) for r in staged_conn.execute('PRAGMA table_info("routing_policy_revisions")').fetchall()}
    has_checksum = "checksum" in cols
    has_applied = "applied_go_revision" in cols
    rows = staged_conn.execute(
        "SELECT revision, policy_json FROM routing_policy_revisions ORDER BY revision ASC"
    ).fetchall()
    patched_ids: set[int] = set()
    for rev_val, raw_pol in rows:
        if not raw_pol:
            raise ValueError(
                f"备份中的分流策略版本 {rev_val} 为空，无法保证始终走服务器中转单调护栏，已中止恢复"
            )
        try:
            pol = json.loads(_decode_text_cell(raw_pol))
        except (TypeError, ValueError, UnicodeDecodeError) as exc:
            raise ValueError(
                f"备份中的分流策略版本 {rev_val} 已损坏，无法保证始终走服务器中转单调护栏，已中止恢复"
            ) from exc
        if not isinstance(pol, dict) or not isinstance(pol.get("account_topology"), list):
            raise ValueError(
                f"备份中的分流策略版本 {rev_val} 结构异常，无法保证始终走服务器中转单调护栏，已中止恢复"
            )
        changed = False
        for node in pol["account_topology"]:
            if not isinstance(node, dict):
                continue
            aid_n = _safe_positive_int(node.get("account_id"))
            if aid_n is not None and aid_n in always_proxy_ids:
                if node.get("always_proxy") is not True:
                    node["always_proxy"] = True
                    changed = True
                    patched_ids.add(aid_n)
        if changed:
            body = json.dumps(pol, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            checksum = _hashlib.sha256(body.encode("utf-8")).hexdigest()
            set_clauses = ["policy_json = ?"]
            params: list[Any] = [body]
            if has_checksum:
                set_clauses.append("checksum = ?")
                params.append(checksum)
            if has_applied:
                set_clauses.append("applied_go_revision = 0")
            params.append(int(rev_val))
            staged_conn.execute(
                f"UPDATE routing_policy_revisions SET {', '.join(set_clauses)} WHERE revision = ?",
                tuple(params),
            )
    if patched_ids:
        summary["always_proxy_preserved"] = max(summary["always_proxy_preserved"], len(patched_ids))


# Re-export MySQL 8.0 logical snapshot & shadow restore helpers from sibling module (0 caller drift)
from app.services.backup_restore_parts.mysql_logical_snapshot import (  # noqa: E402,F401
    _decode_cell,
    _encode_cell,
    export_mysql_logical_snapshot,
    restore_mysql_logical_snapshot,
    rollback_mysql_logical_snapshot,
    validate_logical_snapshot_decryptability,
    verify_live_engine_decryptability,
)
