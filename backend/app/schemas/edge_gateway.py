from __future__ import annotations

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
    enabled: bool = True


class EdgeNodeUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    scope: str | None = Field(default=None, max_length=32)
    invalidate_webhook_url: str | None = Field(default=None, max_length=512)
    allowed_cidrs: str | None = Field(default=None, max_length=512)
    enabled: bool | None = None


class EdgeNodeOut(BaseModel):
    id: int
    node_id: str
    name: str
    scope: str
    invalidate_webhook_url: str | None = None
    allowed_cidrs: str | None = None
    enabled: bool
    has_secret: bool
    secret_status: str
    last_seen_at: str | None = None
    last_ip: str | None = None
    created_at: str
    updated_at: str


class EdgeNodeCreatedOut(EdgeNodeOut):
    ok: bool = True
    node_secret: str


class EdgeNodeListOut(BaseModel):
    items: list[EdgeNodeOut]
    total: int


class EdgeRotateSecretOut(BaseModel):
    ok: bool = True
    node_id: str
    node_secret: str
    rotated_at: str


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
