from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.routing_v2_contracts import Outcome


class EdgePairIn(BaseModel):
    origin_url: str | None = Field(default=None, max_length=512)
    scope: str = Field(default="redirect_only", max_length=32)


class EdgePairOut(BaseModel):
    ok: bool = True
    protocol: str = "edge-v1"
    pair_code: str
    origin_url: str
    scope: str
    pairing_token: str
    expires_in: int = 600
    expires_at: str


class EdgeRegisterIn(BaseModel):
    # 安全红线：忽略请求体中任何多余字段（如企图自提权传 scope），scope 严格取自配对记录
    model_config = ConfigDict(extra="ignore")

    pair_code: str = Field(min_length=1, max_length=128)
    node_name: str = Field(min_length=1, max_length=128)
    invalidate_webhook_url: str | None = Field(default=None, max_length=512)
    allowed_cidrs: str | None = Field(default=None, max_length=512)
    admin_url: str | None = Field(default=None, max_length=512)
    group_name: str | None = Field(default=None, max_length=64)


class EdgeRegisterOut(BaseModel):
    ok: bool = True
    protocol: str = "edge-v1"
    node_id: str
    node_secret: str
    name: str
    scope: str
    enabled: bool = True
    created_at: str


def _reject_bool_quota(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("配额数值必须为整数，不能传入布尔值")
    return value


def _validate_node_proxy_quota_pair(mbps: int | None, streams: int | None) -> None:
    if (mbps is None) != (streams is None):
        raise ValueError("节点独立中转带宽与并发路数须同时填写或同时留空继承")
    if mbps is not None and ((mbps == 0) != (streams == 0)):
        raise ValueError("开启节点中转时带宽与并发路数均须大于 0；关闭该节点中转请将两项同时设为 0")


class EdgeNodeCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    scope: str = Field(default="redirect_only", max_length=32)
    invalidate_webhook_url: str | None = Field(default=None, max_length=512)
    allowed_cidrs: str | None = Field(default=None, max_length=512)
    group_name: str | None = Field(default=None, max_length=64)
    admin_url: str | None = Field(default=None, max_length=512)
    allowed_drives: str | None = Field(default=None, max_length=256)
    max_resolve_qps: int = Field(default=0, ge=0, le=10000)
    max_proxy_mbps: int | None = Field(default=None, ge=0, le=10000)
    max_proxy_streams: int | None = Field(default=None, ge=0, le=64)
    enabled: bool = True

    @field_validator("max_proxy_mbps", "max_proxy_streams", mode="before")
    @classmethod
    def _check_strict_int_or_none(cls, value: Any) -> Any:
        return _reject_bool_quota(value)

    @model_validator(mode="after")
    def _check_quota_pair(self) -> EdgeNodeCreateIn:
        _validate_node_proxy_quota_pair(self.max_proxy_mbps, self.max_proxy_streams)
        return self


class EdgeNodeUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    scope: str | None = Field(default=None, max_length=32)
    invalidate_webhook_url: str | None = Field(default=None, max_length=512)
    allowed_cidrs: str | None = Field(default=None, max_length=512)
    group_name: str | None = Field(default=None, max_length=64)
    admin_url: str | None = Field(default=None, max_length=512)
    allowed_drives: str | None = Field(default=None, max_length=256)
    max_resolve_qps: int | None = Field(default=None, ge=0, le=10000)
    max_proxy_mbps: int | None = Field(default=None, ge=0, le=10000)
    max_proxy_streams: int | None = Field(default=None, ge=0, le=64)
    enabled: bool | None = None

    @field_validator("max_proxy_mbps", "max_proxy_streams", mode="before")
    @classmethod
    def _check_strict_int_or_none(cls, value: Any) -> Any:
        return _reject_bool_quota(value)

    @model_validator(mode="after")
    def _check_quota_pair(self) -> EdgeNodeUpdateIn:
        if "max_proxy_mbps" in self.model_fields_set or "max_proxy_streams" in self.model_fields_set:
            if {"max_proxy_mbps", "max_proxy_streams"} != (
                self.model_fields_set & {"max_proxy_mbps", "max_proxy_streams"}
            ):
                raise ValueError("修改节点独立中转配额时，带宽与并发路数须同时提交")
            _validate_node_proxy_quota_pair(self.max_proxy_mbps, self.max_proxy_streams)
        return self


class EdgeNodeOut(BaseModel):
    id: int
    node_id: str
    name: str
    scope: str
    invalidate_webhook_url: str | None = None
    allowed_cidrs: str | None = None
    group_name: str | None = None
    admin_url: str | None = None
    allowed_drives: str | None = None
    max_resolve_qps: int = 0
    max_proxy_mbps: int | None = None
    max_proxy_streams: int | None = None
    proxy_policy_revision: int = 0
    effective_max_proxy_mbps: int = 0
    effective_max_proxy_streams: int = 0
    quota_source: Literal["custom", "inherited", "disabled"] = "disabled"
    enabled: bool
    has_secret: bool
    secret_status: str
    online_status: str = "never_connected"
    last_seen_at: str | None = None
    last_ip: str | None = None
    last_heartbeat_at: str | None = None
    heartbeat_meta: dict[str, Any] | None = None
    last_webhook_at: str | None = None
    last_webhook_status: str | None = None
    last_webhook_latency_ms: int | None = None
    last_webhook_error: str | None = None
    consecutive_webhook_failures: int = 0
    key_rotation_grace_active: bool = False
    prev_secret_expires_at: str | None = None
    created_at: str
    updated_at: str


class EdgeNodeCreatedOut(EdgeNodeOut):
    ok: bool = True
    node_secret: str


class EdgeNodeListOut(BaseModel):
    items: list[EdgeNodeOut]
    total: int


class EdgeRotateSecretIn(BaseModel):
    grace_seconds: int = Field(default=0, ge=0, le=3600)


class EdgeRotateSecretOut(BaseModel):
    ok: bool = True
    node_id: str
    node_secret: str
    rotated_at: str
    grace_seconds: int = 0
    prev_secret_expires_at: str | None = None


class EdgeBatchToggleIn(BaseModel):
    node_ids: list[str] = Field(min_length=1, max_length=200)
    enabled: bool


class EdgeBatchToggleOut(BaseModel):
    ok: bool = True
    updated: int
    enabled: bool


class EdgeNodeDeleteOut(BaseModel):
    ok: bool = True
    node_id: str


class EdgeAnchorIn(BaseModel):
    fid: str | None = Field(default=None, max_length=128)
    aid: int | None = None
    pc: str | None = Field(default=None, max_length=128)
    sz: int | None = None
    sig: str | None = Field(default=None, max_length=128)


class EdgeOutcomeIn(BaseModel):
    outcome: Outcome | None = None
    intent: str = "playback"
    event_type: str = "playback"
    outcome_status: str = ""
    drive: str = ""
    resolved_drive_key: str = ""
    path: str = ""
    account_id: int = 0
    status_code: int = 200
    ok: bool = True
    latency_ms: float = 0.0
    resolve_ms: float = 0.0
    ttfb_ms: float = 0.0
    stream_ms: float = 0.0
    is_streaming_link: bool = False
    bytes_sent: int = 0
    file_size: int = 0
    client_ip: str = ""
    user_agent: str = ""
    mode: str = ""
    method: str = "GET"
    is_head: bool = False
    cache_hit: bool = False
    error_detail: str = ""
    timestamp: int = 0
    risk_freeze_sec: int = Field(default=0, ge=0, le=86400, strict=True)
    risk_reason: str = Field(default="", max_length=128)


class EdgeResolveIn(BaseModel):
    is_head: bool = False
    egress_trust: str = Field(default="unknown", max_length=32)
    allow_self_refresh_fallback: bool = Field(default=False, strict=True)
    ua_present: bool = Field(default=False, strict=True)
    requested_mode: str = Field(default="", pattern="^(proxy|redirect|302)?$")
    device_id: str = Field(default="", max_length=256)
    prefer_ephemeral_replica: bool = Field(default=False, strict=True)
    target_account_id: int = Field(default=0, ge=0)
    drive: str = Field(min_length=1, max_length=32)
    path: str = Field(min_length=1, max_length=2048)
    user_agent: str = Field(default="", max_length=512)
    client_ip: str = Field(default="", max_length=64)
    nocache: bool = False
    want_stream_headers: bool = False
    quality: str = Field(default="", max_length=32)
    exclude_account_ids: list[int] = Field(default_factory=list, max_length=32)
    anchor: EdgeAnchorIn | None = None


class EdgeHeartbeatIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    protocol: str = Field(default="edge-v1.1", max_length=32)
    runtime: str = Field(default="", max_length=64)
    allocated_max_streams: int = Field(default=0, ge=0)
    allocated_max_mbps: int = Field(default=0, ge=0)
    resolve_p50_ms: float = Field(default=0, ge=0, allow_inf_nan=False)
    resolve_p95_ms: float = Field(default=0, ge=0, allow_inf_nan=False)
    origin_fallback_total: int = Field(default=0, ge=0)
    delivery_confirmed_total: int = Field(default=0, ge=0)
    delivery_abandoned_total: int = Field(default=0, ge=0)
    risk_freezes_reported_total: int = Field(default=0, ge=0)
    applied_policy_revision: int = Field(default=0, ge=0)
    agent_version: str | None = Field(default=None, max_length=64)
    active_sessions: int = Field(default=0, ge=0, le=1_000_000)
    active_302_sessions: int = Field(default=0, ge=0, le=1_000_000)
    active_proxy_sessions: int = Field(default=0, ge=0, le=1_000_000)
    proxy_mbps: float = Field(default=0.0, ge=0.0, le=1_000_000.0)
    redirect_estimated_mbps: float = Field(default=0.0, ge=0.0, le=1_000_000.0)
    l1_hit_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    l2_hit_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    failovers_total: int = Field(default=0, ge=0)
    uptime_sec: int = Field(default=0, ge=0)


class EdgeHeartbeatOut(BaseModel):
    ok: bool = True
    protocol: str = "edge-v1.1"
    node_id: str
    server_ts: int
    node_enabled: bool = True
    scope: str
    key_rotation_grace_active: bool = False
    heartbeat_interval_sec: int = 45
    master_license_proof: dict[str, dict[str, Any] | None] | None = None
    expected_policy_revision: int = 0
    allocated_max_streams: int = 0
    allocated_max_mbps: int = 0


class EdgeWebhookTestOut(BaseModel):
    ok: bool
    node_id: str
    webhook_url: str
    http_status: int | None = None
    latency_ms: int
    pong: bool = False
    evicted: int = 0
    error: str | None = None


class EdgeInvalidateAllIn(BaseModel):
    group_name: str | None = Field(default=None, max_length=64)
    node_ids: list[str] = Field(default_factory=list, max_length=200)
    drive: str = Field(default="", max_length=32)
    clear_all: bool = True


class EdgeInvalidateNodeResult(BaseModel):
    node_id: str
    name: str
    ok: bool
    http_status: int | None = None
    latency_ms: int = 0
    evicted: int = 0
    error: str | None = None


class EdgeInvalidateAllOut(BaseModel):
    ok: bool = True
    sent: int
    failed: int
    skipped: int = 0
    results: list[EdgeInvalidateNodeResult] = Field(default_factory=list)
