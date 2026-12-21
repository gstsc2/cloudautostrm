"""Immutable input snapshots and the four independent recognition axes."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from app.services.variety_engine.calendar import Calendar
from app.services.variety_engine.numbering import DisplayNumber
from app.services.variety_engine.variants import ContentRole

ENGINE_VERSION = "recog_v1"
EvidenceLevel = Literal["explicit", "mapped", "inferred", "none"]


def _plain_fields(*, text, numbers=(), optional=()):
    """Reject live objects at the boundary, including objects hidden in scalar fields."""
    if (any(type(v) is not str for v in text) or any(type(v) is not int for v in numbers)
            or any(v is not None and type(v) is not int for v in optional)):
        raise TypeError("Expected detached scalar recognition evidence")


@dataclass(frozen=True, slots=True)
class RecognitionRequest:
    origin_name: str
    source_kind: Literal["filename", "share_title", "directory", "history", "snapshot", "manifest"] = "filename"
    target_name: str = ""  # Generated output is never original episode evidence.
    parent_dir: str = ""
    grandparent_dir: str = ""
    explicit_season: int | None = None
    offset_applied: bool = False
    episode_seq: int | None = None
    episode_key: str = ""
    file_key: str = ""  # Optional stable file identity within a batch.

    def __post_init__(self):
        _plain_fields(text=(self.origin_name, self.source_kind, self.target_name, self.parent_dir,
                            self.grandparent_dir, self.episode_key, self.file_key),
                      optional=(self.explicit_season, self.episode_seq))
        if type(self.offset_applied) is not bool:
            raise TypeError("Expected a boolean offset marker")


@dataclass(frozen=True, slots=True)
class GroupMapping:
    """A verified source -> target entry in one work's selected episode group."""
    work_key: str
    group_id: str
    source_season: int
    source_episode: int
    season: int
    episode: int

    def __post_init__(self):
        _plain_fields(text=(self.work_key, self.group_id),
                      numbers=(self.source_season, self.source_episode, self.season, self.episode))


@dataclass(frozen=True, slots=True)
class RecognitionContext:
    task_uid: str = ""
    task_id: int | None = None
    work_key: str = ""
    media_type: str = ""
    content_profile: str = ""
    bound_season: int | None = None
    locked_season: int | None = None
    locked_episode: int | None = None
    order_mode: str = "aired"
    episode_group_id: str = ""
    group_mappings: tuple[GroupMapping, ...] = ()
    tmdb_snapshot: Calendar | None = None
    dir_summary: tuple[int, ...] = ()  # candidate seasons only, never episode evidence
    variety_mode: Literal["slot", "per_period", "per_file", "tmdb_season"] = "slot"
    extra_policy: Literal["same_season", "season00", "exclude"] = "same_season"
    rules_version: str = ENGINE_VERSION
    episode_offset: int = 0
    season_length: int | None = None

    def __post_init__(self):
        _plain_fields(text=(self.task_uid, self.work_key, self.media_type, self.content_profile, self.order_mode,
                            self.episode_group_id, self.variety_mode, self.extra_policy, self.rules_version),
                      numbers=(self.episode_offset,), optional=(self.task_id, self.bound_season,
                      self.locked_season, self.locked_episode, self.season_length))
        if self.tmdb_snapshot is not None and type(self.tmdb_snapshot) is not Calendar:
            raise TypeError("Supply a detached Calendar.from_details snapshot")
        if type(self.group_mappings) is not tuple or any(type(row) is not GroupMapping for row in self.group_mappings):
            raise TypeError("Expected an immutable tuple of verified mappings")
        if type(self.dir_summary) is not tuple or any(type(sn) is not int for sn in self.dir_summary):
            raise TypeError("Expected an immutable tuple of season hints")


@dataclass(frozen=True, slots=True)
class SlotIdentity:
    media_type: str
    season: int | None
    episode: int | None
    episode_end: int | None
    period_no: int | None
    variety_date: int | None
    part: str
    edition: str
    hdr_bucket: str
    evidence_level: EvidenceLevel
    needs_confirm: bool
    range_hint: int | None


@dataclass(frozen=True, slots=True)
class RecognitionResult:
    content_role: ContentRole
    slot_identity: SlotIdentity
    display_number: DisplayNumber
    # The shadow kernel has no authority, even for a perfect match.
    write_permission_grant: Literal[False] = field(default=False, init=False)
    work_key: str
    content_profile: str
    content_variant: str
    raw_token: str
    period_raw: str
    mapping_source: str
    confidence: float
    evidence_codes: tuple[str, ...]
    reject_reason: str | None
    offset_applied: bool
    rules_version: str
    engine_version: str = field(default=ENGINE_VERSION, init=False)

    # Flat read-only views for consumers of the section 3.3 contract.
    @property
    def media_type(self) -> str:
        return self.slot_identity.media_type

    @property
    def season(self) -> int | None:
        return self.slot_identity.season

    @property
    def episode_start(self) -> int | None:
        return self.slot_identity.episode

    @property
    def episode_end(self) -> int | None:
        return self.slot_identity.episode_end

    @property
    def period_no(self) -> int | None:
        return self.slot_identity.period_no

    @property
    def air_date(self) -> int | None:
        return self.slot_identity.variety_date

    @property
    def part(self) -> str:
        return self.slot_identity.part

    @property
    def edition(self) -> str:
        return self.slot_identity.edition

    @property
    def hdr_bucket(self) -> str:
        return self.slot_identity.hdr_bucket

    @property
    def display_season(self) -> int | None:
        return self.display_number.season

    @property
    def display_episode(self) -> int | None:
        return self.display_number.episode

    @property
    def display_slot(self) -> str | None:
        return self.display_number.slot

    @property
    def needs_confirm(self) -> bool:
        return self.slot_identity.needs_confirm
