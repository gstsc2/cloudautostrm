"""Frozen v2 wire format. model_json_schema() is normative. JSON uses drive types
(123pan/cloud139/cloud189), not legacy URL keys. Times are absolute UTC seconds.
POST /uds/v1/admission/ledger-commit LedgerCommitRequest -> LedgerAck.
POST /uds/v1/admission/ledger-recover {} -> LedgerRecoverResponse fences older writers.
POST /uds/v1/seeding/demand PlaybackDemand -> JobAck.
POST /go-admin/v1/admission/permit PermitRequest -> AdmissionDecision.
A reservation is valid for 25s. Commit exposure and history before disclosing a URL.
Snapshot policy_v2 is CompiledPolicySnapshot. ACK with applied_go_revision and checksum.
PATCH /api/dl302/routing-workbench PolicyPatch replaces the full policy at expected_revision.
"""
from ipaddress import ip_network
from .routing_identity import merge_limits, min_positive
from types import MappingProxyType
from typing import Literal

from pydantic import field_validator, model_validator, BaseModel, ConfigDict, Field, PositiveInt, StrictBool

Drive = Literal["115", "123pan", "cloud139", "cloud189", "guangya", "quark", "uc", "aliyun", "openlist", "xunlei", "baidu"]
RouteStrategy = Literal["priority", "weighted_rr", "smart", "sticky_ip", "least_used"]
Environment = Literal["home_nas", "cloud_vps", "cloud_vps_proxy"]
Role = Literal["storage", "playback", "storage_and_playback", "cas_backup"]
Trust = Literal["direct_verified", "trusted_proxy_verified", "home_egress_verified", "ambiguous", "unknown"]
EvidenceTier = Literal["tier_a1", "tier_a2", "tier_b", "tier_c", "conflict"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)


class ProviderCapabilities(Contract):
    model_config = ConfigDict(frozen=True)
    strict_egress: bool = False
    max_concurrent_egress_default: int = 0
    recent_ip_history_min: int = 0
    write_per_min: int = 5
    write_per_hour: int = 40
    batch_limit: int = 1
    seed_mode: str
    remote_delete: bool = True
    recycle_purge: bool = False
    auto_eviction: bool = True
    ua_bound: bool = False
    ip_bound: bool = False
    supports_rapid_quick_prep: bool = False
    supports_family_shared_fid: bool = False
    channels: tuple[str, ...] = ("web",)
    requires_header_compat: bool = False
    supports_same_drive_share_jit: bool = False
    v2_requires_referer: bool = False


PROVIDER_CAPABILITIES = MappingProxyType({
    "115": ProviderCapabilities(strict_egress=True, max_concurrent_egress_default=1,
        recent_ip_history_min=120, batch_limit=50, seed_mode="scheduled_mirror", ua_bound=True, ip_bound=True),
    "123pan": ProviderCapabilities(seed_mode="rapid_if_available", write_per_min=30,
        write_per_hour=240, supports_rapid_quick_prep=True, channels=("web", "openapi")),
    "cloud139": ProviderCapabilities(seed_mode="rapid_if_available", write_per_min=30,
        write_per_hour=240, supports_rapid_quick_prep=True),
    "cloud189": ProviderCapabilities(seed_mode="family_first", supports_family_shared_fid=True),
    "openlist": ProviderCapabilities(seed_mode="existing_only", remote_delete=False, auto_eviction=False),
    "guangya": ProviderCapabilities(seed_mode="existing_only", remote_delete=False, auto_eviction=False),
    **{key: ProviderCapabilities(seed_mode="existing_only", remote_delete=False, auto_eviction=False,
        ua_bound=True, channels=("web",)) for key in ("xunlei", "baidu")},
    **{key: ProviderCapabilities(seed_mode="background_share", channels=("tv", "web"),
        write_per_min=12, write_per_hour=100, requires_header_compat=True) for key in ("quark", "uc")},
    "aliyun": ProviderCapabilities(seed_mode="mirror_required", v2_requires_referer=True),
})


class Proxy(Contract):
    enabled_drives: list[Drive] = []
    max_mbps: int = Field(0, ge=0)
    max_streams: int = Field(0, ge=0)
    lan_bandwidth_exempt: StrictBool = True


class Deployment(Contract):
    environment: Environment = "cloud_vps"
    expected_viewers: PositiveInt = 1
    trusted_proxy_cidrs: list[str] = []
    lan_exempt_cidrs: list[str] = Field(default_factory=list)
    verified_home_egress: StrictBool = False
    proxy: Proxy = Proxy()

    @field_validator("lan_exempt_cidrs")
    @classmethod
    def _normalize_lan_exempt_cidrs(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for raw in value:
            item = raw.strip()
            if not item:
                continue
            net = ip_network(item, strict=False)
            if not net.prefixlen:
                raise ValueError("unbounded lan exempt cidr")
            cidr = str(net)
            if cidr not in normalized:
                normalized.append(cidr)
        return normalized

    @model_validator(mode="after")
    def _validate_deployment_proxy_bounds(self) -> "Deployment":
        if self.environment == "cloud_vps" and (
            self.proxy.enabled_drives or self.proxy.max_mbps or self.proxy.max_streams
        ):
            raise ValueError("media proxy forbidden")
        if self.proxy.enabled_drives and ((self.proxy.max_mbps == 0) != (self.proxy.max_streams == 0)):
            raise ValueError("both proxy budgets required")
        if self.environment != "home_nas" and self.proxy.lan_bandwidth_exempt:
            self.proxy = self.proxy.model_copy(update={"lan_bandwidth_exempt": False})
        return self


class DrivePack(Contract):
    route_strategy: RouteStrategy | None = None
    auto_proxy_on_direct_failure: StrictBool = False

    @field_validator("route_strategy", mode="before")
    @classmethod
    def inherit_if_blank(cls, value):
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("seed_mode", mode="before")
    @classmethod
    def normalize_seed(cls, value):
        return "existing_only" if is_existing_only(value) else value

    enabled: StrictBool = True
    remote_delete: StrictBool | None = None
    auto_eviction: StrictBool | None = None
    recycle_purge: StrictBool | None = None
    seed_mode: str | None = None
    write_per_min: PositiveInt | None = None
    write_per_hour: PositiveInt | None = None
    recent_ip_history_min: int | None = Field(None, ge=0)


def is_existing_only(mode):
    return str(mode or "").strip().lower() in {"existing_only", "mirror_only"}


class AccountTopology(Contract):
    @field_validator("offload_mode", mode="before")
    @classmethod
    def normalize_offload(cls, value):
        return "existing_only" if is_existing_only(value) else value

    account_id: PositiveInt
    drive_type: Drive
    role: Role
    enabled: StrictBool = True
    cold_miss_master_temp_allow: StrictBool = False
    master_playback_policy: Literal["master_active", "master_fallback_only", "master_storage_only"] = "master_fallback_only"
    offload_mode: Literal["auto", "existing_only", "mirror_only", "jit", "post_ingest_mirror"] = "auto"
    sources: list[PositiveInt] = []
    replica_limit_gib: int = Field(0, ge=0)
    max_qps: float = Field(0, ge=0)
    daily_redirect_limit: int = Field(0, ge=0)
    replica_cache_dir: str = "/_cloudautostrm_play_cache"
    custom_max_egress: int = Field(0, ge=0)
    custom_ip_history_min: int = Field(0, ge=0)
    always_proxy: StrictBool = False
    identity_key: str = ""
    uid: str = ""


class RoutingPolicyV2(Contract):
    schema_version: Literal[2] = 2
    revision: PositiveInt = 1
    deployment: Deployment = Deployment()
    drive_packs: dict[Drive, DrivePack] = {}
    account_topology: list[AccountTopology] = []


def resolve_effective_drive_route_strategy(drive_key: str, global_strategy: str,
                                           policy_snapshot: RoutingPolicyV2 | None) -> str:
    """Resolve URL aliases before applying the optional drive override."""
    from app.core.playback_contract import DL2_SUPPORTED
    key = str(drive_key or "").strip().lower()
    pack = policy_snapshot.drive_packs.get(DL2_SUPPORTED.get(key, key)) if policy_snapshot else None
    return (pack and pack.route_strategy) or global_strategy


class PolicyPatch(Contract):
    expected_routing_revision: str = Field(min_length=4, max_length=64)
    expected_revision: PositiveInt
    policy_v2: RoutingPolicyV2


class EffectiveAccount(Contract):
    enabled: bool
    proxy: bool
    always_proxy: bool = False
    max_egress: int
    ip_history_min: int


class AliasWarning(Contract):
    code: Literal["shared_115_budget"] = "shared_115_budget"
    account_ids: list[PositiveInt]


class CompiledPolicySnapshot(RoutingPolicyV2):
    effective_drives: dict[Drive, ProviderCapabilities]
    effective_accounts: dict[int, EffectiveAccount]
    warnings: list[str]
    warning_details: list[AliasWarning] = []


def effective_history_minutes(drive, default, custom=0):
    if drive == "115":
        return max(PROVIDER_CAPABILITIES[drive].recent_ip_history_min, default, custom)
    return max(0, custom or default)


def _compile_drive(key, pack):
    cap = PROVIDER_CAPABILITIES[key]
    if pack.seed_mode not in (None, cap.seed_mode, "existing_only"):
        raise ValueError(f"{key}: invalid seed mode")
    overrides = pack.model_dump(exclude_none=True, exclude={"enabled", "route_strategy", "auto_proxy_on_direct_failure"})
    for field, value in overrides.items():
        if field.startswith("write_"):
            overrides[field] = min(value, getattr(cap, field))
        elif field == "recent_ip_history_min":
            overrides[field] = effective_history_minutes(key, value)
        elif value is True and not getattr(cap, field):
            raise ValueError(f"{key}: {field} prohibited")
    if overrides.get("remote_delete") is False:
        overrides.update(auto_eviction=False, recycle_purge=False)
    return cap.model_copy(update=overrides)


def _validate_topology(accounts):
    graph = {a.account_id: set(a.sources) for a in accounts}
    if len(graph) != len(accounts):
        raise ValueError("duplicate account")
    for a in accounts:
        if a.role != "storage" and a.cold_miss_master_temp_allow:
            raise ValueError("cold miss requires storage role")
        if a.drive_type == "115":
            from .cloud115_identity import physical_115_fields
            fields = physical_115_fields("", a.model_dump())
            a.uid, a.identity_key = fields["uid"], fields["identity_key"]
    while graph:
        ready = {key for key, parents in graph.items() if not parents}
        if not ready:
            raise ValueError("cyclic or missing source")
        graph = {key: parents - ready for key, parents in graph.items() if key not in ready}


def compile_routing_policy_v2(policy: RoutingPolicyV2 | dict, *, account_auth: dict[int, bool] | None = None,
                              runtime_state: dict[int, bool] | None = None) -> CompiledPolicySnapshot:
    """Optional auth/runtime allowlists fail closed for missing IDs. Zero limit means unset."""
    p = RoutingPolicyV2.model_validate(policy.model_dump() if isinstance(policy, RoutingPolicyV2) else policy)
    dep = p.deployment
    proxy = dep.proxy
    for cidr in dep.trusted_proxy_cidrs:
        if not ip_network(cidr).prefixlen:
            raise ValueError("unbounded proxy trust")
    for cidr in dep.lan_exempt_cidrs:
        if not ip_network(cidr).prefixlen:
            raise ValueError("unbounded lan exempt cidr")
    if dep.environment != "home_nas" and dep.verified_home_egress:
        raise ValueError("home verification outside home")
    if dep.environment == "cloud_vps" and (proxy.enabled_drives or proxy.max_mbps or proxy.max_streams):
        raise ValueError("media proxy forbidden")
    if proxy.enabled_drives and ((proxy.max_mbps == 0) != (proxy.max_streams == 0)):
        raise ValueError("both proxy budgets required")
    drives = {k: _compile_drive(k, p.drive_packs.get(k, DrivePack())) for k in PROVIDER_CAPABILITIES}
    _validate_topology(p.account_topology)
    can_local_proxy = dep.environment in {"cloud_vps_proxy", "home_nas"} and proxy.max_streams > 0 and proxy.max_mbps > 0
    effective = {}
    for a in p.account_topology:
        key = a.drive_type
        cap = drives[key]
        enabled = a.enabled and p.drive_packs.get(key, DrivePack()).enabled and all(
            layer is None or layer.get(a.account_id, False) for layer in (account_auth, runtime_state))
        effective[a.account_id] = EffectiveAccount(
            enabled=enabled, proxy=enabled and can_local_proxy and key in proxy.enabled_drives,
            always_proxy=bool(a.always_proxy),
            max_egress=min_positive(cap.max_concurrent_egress_default, a.custom_max_egress),
            ip_history_min=effective_history_minutes(key, cap.recent_ip_history_min, a.custom_ip_history_min))
    merge_limits(p.account_topology, effective)
    types = {a.account_id: a.drive_type for a in p.account_topology}
    bound = {src for a in p.account_topology if effective[a.account_id].enabled and a.role == "playback"
             for src in a.sources if types.get(src) == a.drive_type}
    warnings = [f"storage {a.account_id}: no enabled player, verify Tier A coverage"
                for a in p.account_topology if a.role == "storage" and not a.cold_miss_master_temp_allow
                and a.account_id not in bound]
    from app.core.cloud115_identity import extract_115_uid
    owners = {}
    for a in p.account_topology:
        if a.drive_type != "115" or not effective[a.account_id].enabled:
            continue
        key = extract_115_uid(config=a.model_dump())
        if not key:
            warnings.append(f"115 账号 #{a.account_id} 无法确认物理身份，按账号独立隔离")
            continue
        elif key in owners:
            warnings.append(f"115 账号 #{owners[key][0]} 和 #{a.account_id} 物理身份重复，共用出口和写入限额")
        owners.setdefault(key, []).append(a.account_id)
    details = [AliasWarning(account_ids=ids) for ids in owners.values() if len(ids) > 1]
    return CompiledPolicySnapshot(**p.model_dump(), effective_drives=drives, effective_accounts=effective,
                                  warnings=warnings, warning_details=details)


class PermitRequest(Contract):
    account_id: PositiveInt
    drive_type: Drive
    viewer_egress: str = Field(max_length=64)
    egress_trust: Trust
    channel: str = Field("web", max_length=32)
    operation: str = Field("resolve", max_length=48)
    cost: PositiveInt = 1


class AdmissionPermit(PermitRequest):
    physical_uid: str = Field("", max_length=128)
    permit_id: str = Field(min_length=1, max_length=128)
    authority_epoch: PositiveInt
    policy_revision: PositiveInt
    entry_key: str = Field(min_length=1, max_length=128)
    kind: Literal["reservation", "exposure", "ip_history", "write_budget", "risk_freeze", "gc_intent"]
    state: Literal["reserved", "exposed", "history_only", "committed", "uncertain", "cancelled", "expired"]
    expires_at_unix: PositiveInt


class AdmissionDecision(Contract):
    allowed: bool
    reason: str = ""
    permit: AdmissionPermit | None = None


class PlaybackDemand(Contract):
    drive_type: Drive
    source_account_id: PositiveInt
    source_fid: str = Field(min_length=1, max_length=128)
    source_version: str = Field(min_length=1, max_length=128)
    target_account_id: int = Field(ge=0)
    job_type: Literal["mirror", "share", "rapid", "family"] = "mirror"


class LedgerCommitRequest(Contract):
    ephemeral_recovery: str = Field("", pattern=r"^(?:[a-f0-9]{96})?$")
    demand: PlaybackDemand | None = None
    evaluated_at: PositiveInt | None = None
    entries: list[AdmissionPermit] = Field(min_length=1, max_length=512)


class LedgerAck(Contract):
    demand_stored: bool = False
    authority_epoch: int
    accepted: int


class ResolveCharge(Contract):
    physical_uid: str = Field("", max_length=128)
    account_id: PositiveInt
    created_at_unix: int
    cost: PositiveInt


class LedgerRecoverRequest(Contract):
    after_id: int = Field(0, ge=0)
    limit: int = Field(2048, ge=1, le=4096)
    authority_epoch: PositiveInt | None = None


class LedgerRecoverResponse(Contract):
    has_more: bool = False
    next_after_id: int = 0
    resolve_charges: list[ResolveCharge] = []
    authority_epoch: int
    policy_revision: int
    entries: list[AdmissionPermit]


class AdminPermitRequest(PermitRequest):
    ephemeral_recovery: str = Field("", pattern=r"^(?:[a-f0-9]{96})?$")
    purpose: Literal["seeding", "ephemeral", "cas_rematerialize", "cleanup", "revoke_share", "share_revoke", "replica_gc", "ephemeral_gc"] | None = None
    permit_id: str = Field("", max_length=128)
    hold_sec: int = Field(0, ge=0)
    ready_replicas: int | None = Field(None, ge=0)
    tier_a_cross_drive: int | None = Field(None, ge=0)
    demand: PlaybackDemand | None = None


class JobAck(Contract):
    job_id: int
    state: str
    priority: str


class ContentEquivalence(Contract):
    source_account_id: PositiveInt
    source_fid: str
    source_version: str
    target_account_id: PositiveInt
    target_fid: str
    target_version: str
    tier: EvidenceTier
    file_size: PositiveInt
    content_hash: str = ""
    lineage_verified: bool = False
    completion_verified: bool = False


def is_auto_cross_drive_allowed(tier: EvidenceTier) -> bool:
    return tier in ("tier_a1", "tier_a2")


Outcome = Literal["request_received", "admission_allowed", "admission_denied", "link_resolved",
                  "redirect_issued", "playback_confirmed", "playback_failed", "playback_unknown",
                  "upstream_error", "client_aborted"]


class PlaybackOutcome(Contract):
    intent: Literal["playback", "probe", "prewarm", "download"]
    outcome: Outcome
