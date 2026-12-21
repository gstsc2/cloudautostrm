"""Short-lived, fail-closed rollout settings for drama migration."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import logging
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from weakref import WeakKeyDictionary

from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, SessionTransaction
from sqlalchemy.pool import SingletonThreadPool, StaticPool

from app.models.system_config import SystemConfig
from app.services.system_config_store import ConfigCorruptedError, TypedConfigStore, read_config_raw

logger = logging.getLogger(__name__)
DRAMA_MIGRATION_CONFIG_KEY = "drama_migration_v1"
_CACHE_TTL = 2.0

EngineMode = Literal["legacy", "shadow", "canary", "active"]
TaskKey = Annotated[int, Field(strict=True, gt=0)] | Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")]


class DramaMigrationFlags(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    slot_v2_cutover_enabled: StrictBool = False
    slot_v2_force_legacy_read: StrictBool = False
    slot_v2_auto_publish_legacy: StrictBool = False
    recognition_shadow_enabled: StrictBool = False
    recognition_kernel_mode: EngineMode = "legacy"
    variety_engine_mode: EngineMode = "legacy"
    recognition_write_enabled: StrictBool = False
    progress_reducer_enabled: StrictBool = False
    preview_pipeline_enabled: StrictBool = False
    drama_high_risk_freeze: StrictBool = False
    task_denylist: frozenset[TaskKey] = frozenset()
    task_allowlist: frozenset[TaskKey] = frozenset()
    canary_percent: int = Field(default=0, strict=True, ge=0, le=100)


_store = TypedConfigStore(DRAMA_MIGRATION_CONFIG_KEY, DramaMigrationFlags)
_frozen = DramaMigrationFlags(drama_high_risk_freeze=True)
_lock = Lock()
_cache: WeakKeyDictionary[Engine | SessionTransaction, tuple[float, DramaMigrationFlags]] = WeakKeyDictionary()


def invalidate_drama_migration_flags_cache() -> None:
    global _cache
    with _lock:
        # In-flight readers must not repopulate the new cache with an old snapshot.
        _cache = WeakKeyDictionary()


def save_drama_migration_flags(
    db: Session, value: DramaMigrationFlags | dict, *, commit: bool = False,
) -> DramaMigrationFlags:
    """Replace the config. The caller normally owns the transaction."""
    flags = _store.save(db, value, commit=commit)
    invalidate_drama_migration_flags_cache()
    if not commit:
        from app.db.session import after_session_commit

        after_session_commit(db, invalidate_drama_migration_flags_cache)
    return flags


def _load(db: Session) -> DramaMigrationFlags:
    with db.no_autoflush:
        payload = read_config_raw(db, DRAMA_MIGRATION_CONFIG_KEY, strict=True)
        if payload is None:
            # The store conflates a missing key with blank, undecryptable or JSON null.
            exists = select(SystemConfig.id).where(SystemConfig.config_key == DRAMA_MIGRATION_CONFIG_KEY)
            if db.scalar(exists) is not None:
                raise ConfigCorruptedError(DRAMA_MIGRATION_CONFIG_KEY, "empty configuration")
            return DramaMigrationFlags()
        return DramaMigrationFlags.model_validate(payload)


def get_drama_migration_flags(db: Session) -> DramaMigrationFlags:
    """Read committed settings outside any long-lived MySQL repeatable-read snapshot."""
    try:
        bind = db.get_bind()
        # Shared connections cannot use an independent reader. Their snapshots
        # may include pending writes, so never reuse them beyond the transaction.
        independent = isinstance(bind, Engine) and not isinstance(bind.pool, (SingletonThreadPool, StaticPool))
        key = bind if independent else db.get_nested_transaction() or db.get_transaction()
        with _lock:
            cache = _cache
            now = monotonic()
            hit = cache.get(key) if key is not None else None
            if hit is not None and now < hit[0]:
                return hit[1]
        if independent:
            with Session(bind) as reader:
                flags = _load(reader)
        else:
            flags = _load(db)
            key = db.get_nested_transaction() or db.get_transaction()
        with _lock:
            if key is None or cache is not _cache or monotonic() >= now + _CACHE_TTL:
                return _frozen
            newer = cache.get(key)
            if newer is not None and newer[0] > now + _CACHE_TTL:
                return newer[1]
            cache[key] = (now + _CACHE_TTL, flags)
        return flags
    except Exception as exc:
        logger.warning("Drama migration frozen: cannot read %s (%s)", DRAMA_MIGRATION_CONFIG_KEY, type(exc).__name__)
        return _frozen


@dataclass(frozen=True, slots=True)
class TaskFlagDecision:
    """Selection is a cohort gate. Each consumer must also check its feature switch."""

    reason: Literal[
        "drama_high_risk_freeze", "slot_v2_force_legacy_read", "task_denylist",
        "task_allowlist", "stable_hash_canary", "default_legacy",
    ]
    selected: bool = False
    cutover_enabled: bool = False


def resolve_task_flag_decision(
    flags: DramaMigrationFlags, *, task_id: int | None = None, task_uid: str | None = None,
) -> TaskFlagDecision:
    """Evaluate an explicit task id or stable uid before applying deterministic sampling."""
    if flags.drama_high_risk_freeze:
        return TaskFlagDecision("drama_high_risk_freeze")
    if flags.slot_v2_force_legacy_read:
        return TaskFlagDecision("slot_v2_force_legacy_read")
    if task_uid in flags.task_denylist or task_id in flags.task_denylist:
        return TaskFlagDecision("task_denylist")
    if task_uid in flags.task_allowlist or task_id in flags.task_allowlist:
        return TaskFlagDecision("task_allowlist", selected=True, cutover_enabled=flags.slot_v2_cutover_enabled)
    identity = task_uid or (str(task_id) if task_id and task_id > 0 else "")
    if identity and flags.canary_percent:
        bucket = int.from_bytes(sha256(identity.encode("utf-8")).digest()[:8], "big") % 100
        if bucket < flags.canary_percent:
            return TaskFlagDecision("stable_hash_canary", selected=True, cutover_enabled=flags.slot_v2_cutover_enabled)
    return TaskFlagDecision("default_legacy")
