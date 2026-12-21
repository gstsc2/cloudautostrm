"""Bounded B1 dispatcher. A bounded drain processes local samples before write admission.

The owner supplies fresh DramaMigrationFlags snapshots and a separate HMAC key.
No settings lookup, logging, executor, I/O or business callback lives here.
"""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass
import hmac
from random import random
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING

from .contracts import ENGINE_VERSION, RecognitionContext, RecognitionRequest, RecognitionResult
from .kernel import recognize
from .projections import canonical_slot

if TYPE_CHECKING:
    from app.services.drama_migration_flags import DramaMigrationFlags

_ENTRIES = frozenset({"snapshot", "savepath_snapshot", "dedup", "preview", "index", "history",
                      "manifest", "share_title", "directory", "filename", "organize"})
_COMPARE = {
    "work_identity_diff": ("work_key",),
    "media_type_diff": ("media_type",),
    "season_diff": ("season",),
    "episode_diff": ("episode", "episode_end"),
    "period_diff": ("period_no", "variety_date"),
    "part_diff": ("part",),
    "content_role_diff": ("content_role",),
    "variant_diff": ("edition", "content_variant", "hdr_bucket"),
    "display_number_diff": ("display_season", "display_episode", "display_slot"),
    "dedup_key_diff": ("dedup_key",),
    "slot_hash_diff": ("slot_hash",),
    "needs_confirm_diff": ("needs_confirm",),
}
DIFF_CATEGORIES = (*_COMPARE, "permission_expansion")
_OLD_FIELDS = frozenset(k for group in _COMPARE.values() for k in group) | {"write_permission_grant"}


def classify(old: dict, new: dict) -> tuple[str, ...]:
    """Missing legacy fields are unobserved. Missing legacy authority is a denial."""
    diffs = [kind for kind, keys in _COMPARE.items()
             if any(k in old and old[k] != new.get(k) for k in keys)]
    if old.get("write_permission_grant") is not True and new.get("write_permission_grant") is True:
        diffs.append("permission_expansion")
    return tuple(diffs)


def _comparison(result: RecognitionResult) -> dict:
    s = result.slot_identity
    canonical = canonical_slot(result)
    digest = canonical.slot_hash if canonical else None
    return dict(
        work_key=result.work_key, media_type=s.media_type, season=s.season, episode=s.episode,
        episode_end=s.episode_end, period_no=s.period_no, variety_date=s.variety_date,
        part=s.part, edition=s.edition, hdr_bucket=s.hdr_bucket, content_role=result.content_role,
        content_variant=result.content_variant, display_season=result.display_season,
        display_episode=result.display_episode, display_slot=result.display_slot,
        dedup_key=digest, slot_hash=digest, needs_confirm=s.needs_confirm,
        write_permission_grant=result.write_permission_grant,
    )


def _public(row: dict) -> dict:
    # Never stringify untrusted values, even in nominally numeric fields.
    return {key: v if type(v := row.get(key)) is int and 0 <= v <= limit else None
            for key, limit in (("season", 999), ("episode", 99999999))}


def _family(result: RecognitionResult) -> str:
    if result.content_profile == "variety":
        if result.air_date:
            return "variety_date_part" if result.part else "variety_date"
        return "variety_period"
    return "episode_range" if result.episode_end else "ordinary"


def _small_scalar(value) -> bool:
    return type(value) in (int, bool, type(None)) or (type(value) is str and len(value) <= 4096)


@dataclass(frozen=True, slots=True, repr=False)
class _Sample:
    generation: int
    deadline: float
    entry: str
    request: RecognitionRequest
    context: RecognitionContext
    old: tuple


class ShadowDispatcher:
    """One bounded queue, one callable worker. Call update_flags on config refresh."""

    def __init__(self, key: bytes, flags: DramaMigrationFlags | None = None, *,
                 capacity: int = 1024, sample_rate: float = 0.05, timeout: float = 1.0):
        if type(key) is not bytes or len(key) < 16:
            raise ValueError("Independent shadow HMAC key required")
        if not 1 <= capacity <= 1024 or not 0 <= sample_rate <= 1 or not 0 < timeout:
            raise ValueError("Invalid shadow limits")
        self._key = key
        self._rate = sample_rate
        self._timeout = timeout
        self._pending = deque(maxlen=capacity)
        self._worker = Lock()
        self._guard = Lock()
        self._generation = 0
        self._flags = None
        self.metrics = Counter()
        self.update_flags(flags)

    def update_flags(self, flags: DramaMigrationFlags | None) -> None:
        """Owner passes the existing validated flags. Never read config through a session."""
        enabled = (flags is not None and flags.recognition_shadow_enabled is True and
                   flags.drama_high_risk_freeze is False and flags.slot_v2_force_legacy_read is False)
        with self._guard:
            if not enabled or self._flags and self._flags.task_denylist != flags.task_denylist:
                self._generation += 1
                self.metrics["discarded"] += len(self._pending)
                self._pending.clear()
            self._flags = flags if enabled else None

    def submit(self, entry: str, request: RecognitionRequest, context: RecognitionContext,
               old: dict) -> bool:
        """Non-waiting offer. No parsing and no arbitrary caller code on this path."""
        if self._flags is None:
            return False
        if not self._guard.acquire(blocking=False):
            self.metrics["busy"] += 1
            return False
        try:
            if self._flags is None or random() >= self._rate:
                return False
            if len(self._pending) >= self._pending.maxlen:
                self.metrics["dropped"] += 1
                return False
            if (type(request) is not RecognitionRequest or type(context) is not RecognitionContext or
                    type(old) is not dict or any(len(v) > 4096 for v in (
                        request.origin_name, request.target_name, request.parent_dir, request.grandparent_dir,
                        request.episode_key, request.file_key, context.work_key,
                    ))):
                self.metrics["invalid"] += 1
                return False
            if context.task_uid in self._flags.task_denylist or context.task_id in self._flags.task_denylist:
                return False
            snapshot = tuple((k, v) for k in _OLD_FIELDS if k in old and _small_scalar(v := old[k]))
            label = entry if type(entry) is str and entry in _ENTRIES else "other"
            self._pending.append(_Sample(self._generation, monotonic() + self._timeout,
                                         label, request, context, snapshot))
            self.metrics["queued"] += 1
            return True
        except Exception:
            self.metrics["errors"] += 1
            return False
        finally:
            self._guard.release()

    def drain(self, *, limit: int = 4) -> int:
        """Keep each tick finite even if another producer refills the queue."""
        processed = 0
        for _ in range(max(0, min(16, limit))):
            with self._guard:
                if not self._pending or self._flags is None:
                    break
            processed += self.run_one() is not None
        return processed

    def run_one(self) -> dict | None:
        """Worker tick. Expired work is skipped and late results are discarded."""
        if not self._worker.acquire(blocking=False):
            return None
        try:
            with self._guard:
                if not self._pending or self._flags is None:
                    return None
                sample = self._pending.popleft()
            if monotonic() >= sample.deadline:
                self.metrics["timeouts"] += 1
                return None
            result = recognize(sample.request, sample.context)
            old, new = dict(sample.old), _comparison(result)
            diffs = classify(old, new)
            msg = (sample.context.work_key + "\0" + sample.request.origin_name).encode("utf-8")
            ref = hmac.digest(self._key, msg, "sha256").hex()
            with self._guard:
                if sample.generation != self._generation or self._flags is None:
                    self.metrics["discarded"] += 1
                    return None
                if monotonic() >= sample.deadline:
                    self.metrics["timeouts"] += 1
                    return None
                if "permission_expansion" in diffs:
                    self.metrics["blocked"] += 1
                    return None
                self.metrics.update(diffs)
                self.metrics["processed"] += 1
                self.metrics["family:" + _family(result)] += 1
                return dict(sample_ref="hmac:" + ref, entry=sample.entry, family=_family(result),
                            old=_public(old), new=_public(new), diff=list(diffs),
                            needs_confirm=result.needs_confirm is True, engine_version=ENGINE_VERSION)
        except Exception:
            self.metrics["errors"] += 1
            return None
        finally:
            self._worker.release()
