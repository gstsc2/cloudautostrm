"""Local playback control request and outcome schemas."""
from pydantic import BaseModel, Field

from app.schemas.edge_gateway import EdgeOutcomeIn


class AnchorHintIn(BaseModel):
    fid: str | None = None
    pc: str = ""
    aid: int | None = None
    sz: int = 0
    sig: str | None = None
    trusted: bool = False


class ResolveSpecIn(BaseModel):
    ephemeral_recovery: str = Field("", pattern=r"^(?:[a-f0-9]{96})?$")
    decision_id: str = Field("", max_length=128)
    attempt_id: str = Field("", max_length=128)
    event_id: str = Field("", max_length=128)
    upstream_touched: bool = False
    policy_revision: int = 0
    effective_policy_digest: str = Field("", max_length=128)
    snapshot_version: int = 0
    boot_id: str = Field("", max_length=128)
    drive: str = Field(min_length=1, max_length=32)
    path: str = Field(min_length=1, max_length=2048)
    anchor: AnchorHintIn | None = None
    client_ip: str = ""
    egress_trust: str = "unknown"
    device_id: str = ""
    ua: str = ""
    ua_present: bool = True
    quality: str = ""
    mode: str = ""
    nocache: bool = False
    is_head: bool = False
    exclude_account_ids: list[int] = Field(default_factory=list)
    allow_self_refresh_fallback: bool = False
    prefer_ephemeral_replica: bool = False
    ephemeral_account_id: int = Field(0, ge=0)
    edge_node_id: str = ""
    edge_ticket: str = ""
    for_webdav: bool = False
    allow_proxy: bool | None = None


class PlaybackPinIn(BaseModel):
    account_id: int
    fid: str
    replica_id: int


class OutcomeItemIn(EdgeOutcomeIn):
    policy_revision: int = 0
    effective_policy_digest: str = Field("", max_length=128)
    upstream_touched: bool = False
    range_header: str = Field("", max_length=1024)
    decision_id: str = Field("", max_length=128)
    attempt_id: str = Field("", max_length=128)
    event_id: str = Field("", max_length=128)
    fid: str = Field("", max_length=2048)

    @property
    def session_id(self):
        return self.decision_id


class ReportOutcomeIn(BaseModel):
    items: list[OutcomeItemIn] = Field(default_factory=list)


class WebDAVVerifyIn(BaseModel):
    username: str = ""
    password: str = ""
    drive: str = ""
    clean_path: str = ""
    client_ip: str = ""


class WebDAVBatchSizeItemIn(BaseModel):
    key: str = ""
    drive: str = ""
    clean_path: str = ""


class WebDAVBatchSizesIn(BaseModel):
    items: list[WebDAVBatchSizeItemIn] = Field(default_factory=list)
