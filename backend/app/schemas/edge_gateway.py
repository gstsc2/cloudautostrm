from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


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


class EdgeNodeCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    scope: str = Field(default="redirect_only", max_length=32)
    invalidate_webhook_url: str | None = Field(default=None, max_length=512)
    allowed_cidrs: str | None = Field(default=None, max_length=512)
    group_name: str | None = Field(default=None, max_length=64)
    admin_url: str | None = Field(default=None, max_length=512)
    allowed_drives: str | None = Field(default=None, max_length=256)
    max_resolve_qps: int = Field(default=0, ge=0, le=10000)
    enabled: bool = True


class EdgeNodeUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    scope: str | None = Field(default=None, max_length=32)
    invalidate_webhook_url: str | None = Field(default=None, max_length=512)
    allowed_cidrs: str | None = Field(default=None, max_length=512)
    group_name: str | None = Field(default=None, max_length=64)
    admin_url: str | None = Field(default=None, max_length=512)
    allowed_drives: str | None = Field(default=None, max_length=256)
    max_resolve_qps: int | None = Field(default=None, ge=0, le=10000)
    enabled: bool | None = None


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


class EdgeResolveIn(BaseModel):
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
