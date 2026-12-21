"""Pure progress decisions. No SQL, clocks, filename parsing or mutations."""
from __future__ import annotations

from dataclasses import dataclass

from app.services.drama_migration_contracts import AnchorDecision, EpisodePair, ProgressEvidence
from app.services.drama_start_anchor import episode_floor

Pairs = frozenset[EpisodePair]


@dataclass(frozen=True, slots=True)
class ProgressDecision:
    state: str
    landed: Pairs
    library_saved: Pairs
    missing_cloud: Pairs
    pending_import: Pairs
    dispatchable: Pairs
    library_confirmed: bool
    auto_delete_allowed: bool
    watermark: EpisodePair | None = None
    reason: str | None = None

    @property
    def display_saved(self):
        return self.landed

    @property
    def transfer_candidates(self):
        return sorted(self.dispatchable)

    def summary(self, season: int | None) -> dict:
        def numbers(pairs):
            return sorted(ep for sn, ep in pairs if sn == season)

        saved = numbers(self.landed)
        gaps = numbers(self.missing_cloud)
        trusted = self.state in {"partial", "library_lag", "caught_up", "complete"}
        latest = max(saved, default=None)
        if not trusted and self.watermark and (not season or self.watermark[0] == season):
            latest = max(latest or 0, self.watermark[1])
        return dict(
            state=self.state, reason=self.reason, saved_episode=latest,
            saved_season=season if season else (self.watermark or (None,))[0],
            behind_episodes=len(gaps) if trusted else None,
            is_latest=not self.missing_cloud if trusted else None,
            missing_episodes=gaps if trusted else [], pending_import=numbers(self.pending_import),
            library_confirmed=self.library_confirmed, auto_delete_allowed=self.auto_delete_allowed,
            transfer_candidates=self.transfer_candidates, missing_cloud=sorted(self.missing_cloud),
            pending_import_pairs=sorted(self.pending_import),
        )


def reduce_progress(
    evidence: ProgressEvidence, *, anchor: AnchorDecision = AnchorDecision("none"),
    extra: dict | None = None, ended: bool = False, confirmed_new: bool = False,
    completed_empty: bool = False, last_replica_retired: bool = False,
    snapshot_epoch: int = 0, retire_epoch: int = 0, conflict: bool = False,
    degraded: bool = False, watermark: EpisodePair | None = None,
) -> ProgressDecision:
    """Retirement applies to a replica before any projection to logical episode pairs."""
    cfg = extra or {}

    def included(pair):
        floor = episode_floor(cfg, pair[0], anchor)
        return floor is not None and pair[1] >= floor

    def project(replicas):
        return frozenset(r.pair for r in replicas - evidence.R if included(r.pair))

    aired = frozenset(p for p in evidence.A if included(p))
    library = project(evidence.L)
    snapshot = evidence.S
    uncertain = False
    if evidence.R or (completed_empty and last_replica_retired):
        # A legacy snapshot without FIDs cannot prove replacement. Distinct, verified
        # replicas survive a late event for another FID, even at the very same path.
        if last_replica_retired and not evidence.R:
            if not retire_epoch or (snapshot and (not snapshot_epoch or snapshot_epoch == retire_epoch)):
                uncertain = True
            elif snapshot_epoch < retire_epoch:
                snapshot = frozenset()
        elif evidence.R:
            retired_pairs = {r.pair for r in evidence.R}
            unidentified = {r for r in snapshot if r.replica_hash.startswith("snapshot:") and
                            (last_replica_retired or r.pair in retired_pairs)}
            if unidentified:
                if not retire_epoch or snapshot_epoch >= retire_epoch:
                    uncertain = True
                snapshot = snapshot - unidentified

    landed = project(snapshot | evidence.I) | library
    pending = landed - library
    missing = aired - landed
    confirmed = bool(aired and evidence.aired_complete and evidence.scope_verified
                     and evidence.evidence_available and aired <= library)
    dispatchable = frozenset()
    reason = None
    protected = evidence.H - {r.pair for r in evidence.R}
    if conflict:
        state = "conflict"
    elif anchor.state not in {"none", "verified"} or (anchor.state == "verified" and not anchor.pair):
        state, reason = "anchor_pending", anchor.reason or "ANCHOR_UNRESOLVED"
    elif uncertain or degraded:
        state = "unknown"
    elif not landed and completed_empty and (last_replica_retired or evidence.R):
        state, watermark = "retired_empty", None
    elif not (evidence.scope_verified and evidence.aired_complete and evidence.evidence_available and aired):
        state = "unknown"
    elif not landed and (watermark or protected or (completed_empty and not anchor.pair)
                         or not (confirmed_new or anchor.pair)):
        state = "unknown"
    elif missing:
        state = "partial" if landed or anchor.pair else "new"
        dispatchable = missing - evidence.Q - protected
    elif not confirmed:
        state = "library_lag"
    elif ended and not evidence.Q and not completed_empty:
        state = "complete"
    else:
        state = "caught_up"
    return ProgressDecision(state, landed, library, missing, pending, dispatchable, confirmed,
                            state == "complete", watermark, reason)
