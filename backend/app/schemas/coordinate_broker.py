"""Public read-only coordinate diagnostics. Never expose URLs, fids or tokens."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

CoordSpace = Literal["cloud", "strm", "media"]
AnchorStatus = Literal["verified", "missing", "invalid", "skipped_drive"]
Kind = Literal["emby", "jellyfin", "plex", "fnv"]
CoordPath = Annotated[str, Field(min_length=1, max_length=4096)]


class CoordTranslateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: CoordSpace
    path: CoordPath
    account_id: int | None = Field(None, ge=1)
    target_id: int | None = Field(None, ge=1)
    check_virtual_folders: StrictBool = False


class CloudCoordOut(BaseModel):
    account_id: int
    drive_type: str
    account_name: str
    full_path: str
    fid_present: bool
    state: Literal["exists", "confirmed_not_found", "transient_error", "unknown"]


class StrmCoordOut(BaseModel):
    rel_path: str
    exists: bool | None
    anchor: AnchorStatus


class MediaCoordOut(BaseModel):
    target_id: int
    kind: Kind
    path: str
    in_virtual_folder: bool | None


class CoordTranslateOut(BaseModel):
    ok: bool
    cloud: CloudCoordOut | None
    strm: StrmCoordOut | None
    media: list[MediaCoordOut]
    confidence: Literal["anchor", "unique_exact_path", "ambiguous", "unmapped"]
    reasons: list[str] = Field(max_length=10)


class CoordProbeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    strm_rel_paths: list[CoordPath] = Field(default_factory=list, max_length=20)
    sample_size: int = Field(5, ge=1, le=20)
    target_id: int | None = Field(None, ge=1)
    check_media_server: StrictBool = True
    check_reverse_proxy: StrictBool = True


class CoordProbeItem(BaseModel):
    strm_rel_path: str
    strm: StrmCoordOut
    cloud: CloudCoordOut | None
    reverse_proxy: dict[str, bool | None]
    media: dict[str, Any]
    verdict: Literal["ok", "warn", "fail"]
    hints: list[str]


class CoordProbeOut(BaseModel):
    ok: bool
    duration_ms: int
    budget_exhausted: bool
    summary: dict[str, int]
    items: list[CoordProbeItem]


class MappingRecommendationOut(BaseModel):
    target_id: int
    supported: bool
    fetched: bool
    locations: list[str] = Field(default_factory=list, max_length=50)
    current_path_prefix: str
    current_strm_path_map: list[dict[str, str]]
    recommended_path_prefix: str | None
    recommended_strm_path_map: list[dict[str, str]]
    hit_ratio: float
    samples: list[dict[str, Any]]
    reason: str


class TargetMapping(BaseModel):
    target_id: int
    name: str
    kind: Kind
    path_prefix: str
    strm_path_map: list[dict[str, str]]


class AccountMapping(BaseModel):
    account_id: int
    account_name: str
    drive_type: str
    strm_output_subdir: str
    scan_roots: list[str]
    cache_roots: list[str]


class CoordMappingsOut(BaseModel):
    strm_root_dir: str
    strm_prefix_url: str
    dl2_strm_drives: list[str]
    strm_mode: str
    strm_layout: str
    targets: list[TargetMapping]
    accounts: list[AccountMapping]
