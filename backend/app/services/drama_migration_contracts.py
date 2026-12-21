"""Shared beta.7 evidence types and read-only beta.8 handoffs."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import re
from typing import Literal, TypedDict

import sqlalchemy as sa
from sqlalchemy.dialects.mysql import BINARY
from sqlalchemy.orm import Session

from app.core.path_utils import normalize_parent_path
from app.models.drama_episode_progress_index import DramaEpisodeProgressIndex
from app.models.drama_episode_slot_v2 import DramaEpisodeProgressIndexV2
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.models.strm_manifest_entry import StrmManifestEntry as Entry
from app.services.dl302_strm_parts.manifest_paths import effective_manifest_rel_path, legacy_truncated
from app.services.drive_account_lsdir_static_state import (
    resolve_drive_account_lsdir_scan_state_dir,
    resolve_drive_account_lsdir_static_state_dir,
)

EpisodePair = tuple[int, int]
ReadRoute = Literal["legacy", "v2", "legacy_protected"]
CutoverPhase = Literal["idle", "draining", "frozen", "verifying", "active", "blocked"]


@dataclass(frozen=True, slots=True)
class CutoverVerificationSummary:
    """Only counts, rejection codes and a semantic digest may leave the verifier."""

    verified: bool = False
    v1_rows_seen: int = 0
    v2_rows_written: int = 0
    physical_files: int = 0
    logical_slots: int = 0
    covered_pairs: int = 0
    library_confirmed_pairs: int = 0
    unresolved_conflicts: int = 0
    unverified: int = 0
    unexplained_diff: int = 0
    blockers: tuple[str, ...] = ()
    digest: str | None = None


@dataclass(frozen=True, slots=True)
class SlotReadView:
    """None means unknown coverage. An empty tuple can represent completed_empty."""

    task_id: int
    route: ReadRoute
    route_epoch: int
    rows: tuple[DramaEpisodeProgressIndex | DramaEpisodeProgressIndexV2, ...] | None = None
    verification: CutoverVerificationSummary | None = None
    evidence_state: Literal["unknown", "partial", "verified_complete", "completed_empty", "conflict"] = "unknown"
    destructive_actions_allowed: bool = False


@dataclass(frozen=True, slots=True)
class ReplicaEvidence:
    pair: EpisodePair
    replica_hash: str


@dataclass(frozen=True, slots=True)
class ProgressEvidence:
    """Subtract retired replicas before projecting S/I/L to season-episode pairs."""

    A: frozenset[EpisodePair] = frozenset()  # Aired and in scope
    S: frozenset[ReplicaEvidence] = frozenset()  # Verified save-path snapshot
    I: frozenset[ReplicaEvidence] = frozenset()  # Effective index
    L: frozenset[ReplicaEvidence] = frozenset()  # Independently confirmed in library
    H: frozenset[EpisodePair] = frozenset()  # Protective history only
    R: frozenset[ReplicaEvidence] = frozenset()  # Retired, not yet restored
    Q: frozenset[EpisodePair] = frozenset()  # In flight
    aired_complete: bool = False
    scope_verified: bool = False
    evidence_available: bool = False


@dataclass(frozen=True, slots=True)
class AnchorDecision:
    state: Literal["none", "verified", "unresolved", "invalidated", "ambiguous"]
    anchor_fid_hash: str | None = None
    pair: EpisodePair | None = None
    binding_version: int | None = None
    reason: str | None = None


class _PreviewProbe(TypedDict):
    ok: bool
    preview_complete: bool


class PreviewOutcome(_PreviewProbe, total=False):
    """Optional batch extensions. Link success alone cannot authorize binding."""

    preview_state: Literal["complete", "incomplete", "confirmed_invalid", "unavailable", "content_defect"]
    failure_kind: str | None
    incomplete_reasons: list[str]
    archive_count: int
    latest_episode_pair: EpisodePair | None


@dataclass(frozen=True, slots=True)
class RecognitionNumbers:
    season: int | None
    episode: int | None


@dataclass(frozen=True, slots=True)
class RecognitionShadowRecord:
    """Redacted telemetry only. sample_ref is a purpose-specific HMAC."""

    sample_ref: str
    entry: str
    family: str
    old: RecognitionNumbers
    new: RecognitionNumbers
    diff: tuple[str, ...]
    needs_confirm: bool
    engine_version: str


class StrmManifestReader:
    @staticmethod
    def query_owned_paths(
        db: Session, *, root_key: str | None = None, mode: str | None = None,
        account_id: int | None = None, prefix: str | None = None, limit: int = 50000,
    ) -> list[str]:
        """Read literal, case-sensitive path prefixes in id order, including long paths."""
        if limit <= 0:
            return []
        with db.no_autoflush:
            columns = sa.inspect(db.connection()).get_columns(Entry.__tablename__)
            has_overflow = any(col["name"] == "rel_path_overflow" for col in columns)
            overflow = Entry.rel_path_overflow if has_overflow else sa.null().label("rel_path_overflow")
            path = effective_manifest_rel_path(Entry) if has_overflow else Entry.rel_path
            stmt = sa.select(
                Entry.id, Entry.root_key, Entry.mode, Entry.rel_path, Entry.rel_path_hash, overflow,
            ).order_by(Entry.id)
            for column, value in ((Entry.root_key, root_key), (Entry.mode, mode), (Entry.account_id, account_id)):
                if value is not None:
                    stmt = stmt.where(column == value)
            if prefix:
                stmt = stmt.where(path.startswith(prefix, autoescape=True))

            # SQL LIKE and MySQL equality can fold case. Recheck before consuming
            # the limit and never claim a legacy truncated prefix as an owned file.
            paths: list[str] = []
            cursor = None
            while len(paths) < limit:
                batch = min(2048, limit - len(paths))
                page = stmt if cursor is None else stmt.where(Entry.id > cursor)
                rows = db.execute(page.limit(batch)).all()
                for row in rows:
                    if root_key is not None and row.root_key != root_key:
                        continue
                    if mode is not None and row.mode != mode:
                        continue
                    rel = effective_manifest_rel_path(row)
                    if rel and (not prefix or rel.startswith(prefix)) and not legacy_truncated(row):
                        paths.append(rel)
                if len(rows) < batch:
                    break
                cursor = rows[-1].id
            return paths


@dataclass(frozen=True, slots=True)
class ScopeScanCompleteness:
    account_id: int
    scope_path: str
    complete: bool = False
    status: str = "unknown"
    reason: str | None = None
    completed_at: datetime | None = None
    signature: str | None = None


def _scope_cache_row(db: Session, account_id: int, scope: str):
    """An exact file or a file below the directory must exist in the same account."""
    prefix = scope.rstrip("/") + "/"
    path = Cache.full_path
    head = sa.func.substr(path, 1, len(prefix))
    if db.get_bind().dialect.name in ("mysql", "mariadb"):
        path, head = sa.cast(path, BINARY), sa.cast(head, BINARY)
    return db.execute(
        sa.select(Cache.drive_type, DriveAccount.drive_type, DriveAccount.enabled, DriveAccount.runtime_status)
        .outerjoin(DriveAccount, DriveAccount.id == Cache.account_id)
        .where(
            Cache.account_id == account_id, Cache.is_dir.is_(False),
            sa.or_(Cache.full_path == scope, Cache.full_path.startswith(prefix, autoescape=True)),
            sa.or_(path == scope, head == prefix),
        ).limit(1)
    ).first()


def _state_directories(data_dir: str | Path | None) -> tuple[Path, Path]:
    # The existing load/build helpers eagerly create their parent directories.
    if data_dir is None:
        return Path(resolve_drive_account_lsdir_scan_state_dir()), Path(resolve_drive_account_lsdir_static_state_dir())
    cache = Path(data_dir) / "cache"
    return cache / "drive_account_lsdir_scan", cache / "drive_account_lsdir_static"


def _scope_from_state(
    directory: Path, root_key: str, account_id: int, drive: str, scope: str,
) -> ScopeScanCompleteness:
    path = directory / f"account_{account_id}_{drive}.json"
    try:
        with path.open("r", encoding="utf-8") as stream:
            state = json.load(stream)
    except FileNotFoundError:
        return ScopeScanCompleteness(account_id, scope, reason="missing_state")
    if not isinstance(state, dict) or state.get("account_id") != account_id:
        raise ValueError("invalid scan account")
    if str(state.get("drive_type") or "").strip().lower() != drive:
        raise ValueError("invalid scan drive")
    base = state.get(root_key)
    if not isinstance(base, str) or not base.strip():
        raise ValueError("missing scan root")
    base = normalize_parent_path(base)
    covers = scope == base or scope.startswith(base.rstrip("/") + "/")
    overlaps = covers or base.startswith(scope.rstrip("/") + "/")
    status = state.get("status")
    if overlaps and (status != "completed" or state.get("last_error") or state.get("checkpoint") is not None):
        return ScopeScanCompleteness(account_id, scope, status=status or "unknown", reason="scan_incomplete")
    if not covers:
        return ScopeScanCompleteness(account_id, scope, reason="scope_mismatch")
    return ScopeScanCompleteness(
        account_id, scope, complete=True, status=status,
        completed_at=datetime.fromisoformat(state["completed_at"]), signature=state.get("signature"),
    )


def get_scope_scan_completeness(
    db: Session, *, account_id: int, scope_path: str | None = None, data_dir: str | Path | None = None,
) -> ScopeScanCompleteness:
    """Require both cached evidence and a completed scan covering the requested POSIX scope."""
    scope = normalize_parent_path(scope_path)

    def incomplete(reason: str, status: str = "unknown") -> ScopeScanCompleteness:
        return ScopeScanCompleteness(account_id, scope, status=status, reason=reason)

    try:
        with db.no_autoflush:
            row = _scope_cache_row(db, account_id, scope)
        if row is None:
            return incomplete("empty_cache")
        cached_drive, account_drive, enabled, runtime = row
        offline = {"offline", "error", "expired", "invalid", "reauth_required", "disabled"}
        if enabled is False or (runtime or "").strip().lower() in offline:
            return incomplete("account_unavailable")
        drive = (account_drive or cached_drive or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9_-]+", drive) or (cached_drive and cached_drive.lower() != drive):
            return incomplete("drive_mismatch")

        scan, static = _state_directories(data_dir)
        if drive == "115" and any(scan.glob(f"flat_115_{account_id}_*.json")):
            return incomplete("pending_checkpoint")
        # Either source may cover the scope. An overlapping unfinished scan vetoes both.
        result = incomplete("missing_state")
        for directory, key in ((scan, "base_path"), (static, "static_path")):
            evidence = _scope_from_state(directory, key, account_id, drive, scope)
            if evidence.reason == "scan_incomplete":
                return evidence
            if evidence.complete or result.reason == "missing_state":
                result = evidence
        return result
    except (OSError, ValueError, TypeError, KeyError, RecursionError, sa.exc.SQLAlchemyError):
        return incomplete("unreadable_evidence")
