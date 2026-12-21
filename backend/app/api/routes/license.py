from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from pydantic import BaseModel, Field

from app.core.deps import CurrentUser, get_current_user_scoped, require_permissions_scoped
from app.core.net_safety import get_client_ip
from app.core.permissions import AUDIT_READ, USER_WRITE
from app.services import license_runtime

router = APIRouter()


class LicenseHeartbeatIn(BaseModel):
    server_url: str | None = Field(default=None, max_length=512)


class LicenseActivateIn(LicenseHeartbeatIn):
    license_key: str = Field(default="", max_length=128)
    offline_cert_json: str | None = Field(default=None, max_length=16384)
    device_label: str | None = Field(default=None, max_length=96)


class LicenseDeactivateIn(LicenseHeartbeatIn):
    license_key: str | None = Field(default=None, max_length=128)


class RulesBundleRefreshIn(LicenseHeartbeatIn):
    rules_url: str | None = Field(default=None, max_length=2048)
    force: bool = False
    signed_envelope: str | None = None
    signed_package: dict[str, Any] | None = None


class RulesBundleShadowDryRunIn(BaseModel):
    signed_package: dict[str, Any]
    sample_inputs: list[str] = Field(default_factory=list, max_length=64)


class RulesManualOverrideIn(BaseModel):
    id: str = Field(min_length=1, max_length=128)
    alias: str | None = Field(default=None, max_length=256)
    canonical_title: str | None = Field(default=None, max_length=256)
    category: str | None = Field(default=None, max_length=128)
    suggestion: str | None = Field(default=None, max_length=256)
    target_season: int | None = Field(default=None, ge=0, le=99)
    episode_offset: int | None = Field(default=None, ge=-9999, le=99999)


class LicenseDevicesIn(LicenseHeartbeatIn):
    license_key: str = Field(min_length=1, max_length=128)


class LicenseSelfUnbindIn(LicenseDevicesIn):
    target_device_id: str = Field(pattern="^[a-f0-9]{64}$")
    swap_tx_id: str | None = Field(default=None, min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")


class LicenseSwapIn(LicenseDevicesIn):
    target_device_id: str = Field(pattern="^[a-f0-9]{64}$")
    swap_tx_id: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    device_label: str | None = Field(default=None, max_length=96)


class LicenseTakeoverIn(LicenseDevicesIn):
    confirm_takeover: bool = False
    recovery_tx_id: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    from_cert_id: str | None = Field(default=None, max_length=128)
    expected_seat_epoch: int | None = Field(default=None, ge=1)
    device_label: str | None = Field(default=None, max_length=96)


@router.get("/status", dependencies=[Depends(require_permissions_scoped(AUDIT_READ))])
def get_license_status() -> dict[str, Any]:
    return license_runtime.get_license_and_rules_status_short_session()


def _actor(request, current):
    return dict(actor_user_id=current.user.id, client_ip=get_client_ip(request),
                user_agent=request.headers.get("user-agent", ""))


@router.post("/activate", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_license_activate(
    request: Request,
    payload: LicenseActivateIn = Body(...),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    body = payload
    return license_runtime.activate_license_key(**body.model_dump(), **_actor(request, current))


@router.post("/deactivate", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_license_deactivate(
    request: Request,
    payload: LicenseDeactivateIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    body = payload or LicenseDeactivateIn()
    return license_runtime.deactivate_current_device(**body.model_dump(), **_actor(request, current))


@router.get("/rules-bundle", dependencies=[Depends(get_current_user_scoped)])
def get_license_rules_bundle() -> dict[str, Any]:
    return license_runtime.get_rules_bundle_status()


@router.post("/rules-bundle/refresh", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_license_rules_bundle_refresh(
    request: Request,
    payload: RulesBundleRefreshIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    body = payload or RulesBundleRefreshIn()
    return license_runtime.refresh_rules_bundle(**body.model_dump(), **_actor(request, current))


@router.get("/rules-bundle/tuf-status", dependencies=[Depends(get_current_user_scoped)])
def get_license_rules_bundle_tuf_status() -> dict[str, Any]:
    return license_runtime.get_tuf_rules_status()


@router.post("/rules-bundle/shadow-dry-run", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_license_rules_bundle_shadow_dry_run(
    payload: RulesBundleShadowDryRunIn = Body(...),
) -> dict[str, Any]:
    return license_runtime.shadow_dry_run_rules_bundle(
        signed_package=payload.signed_package, sample_inputs=payload.sample_inputs
    )


@router.post("/rules-bundle/rollback", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_license_rules_bundle_rollback(
    request: Request,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    return license_runtime.rollback_rules_bundle(**_actor(request, current))


@router.post("/rules-bundle/manual-rules", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_license_rules_bundle_manual_rule(
    request: Request,
    payload: RulesManualOverrideIn = Body(...),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    return license_runtime.save_manual_rules_override(
        payload.model_dump(exclude_none=True), **_actor(request, current)
    )


@router.post("/devices", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_license_devices(
    request: Request,
    payload: LicenseDevicesIn = Body(...),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    body = payload
    return license_runtime.list_devices(**body.model_dump(), **_actor(request, current))


@router.post("/self-unbind", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_license_self_unbind(
    request: Request,
    payload: LicenseSelfUnbindIn = Body(...),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    body = payload
    return license_runtime.self_unbind(**body.model_dump(), **_actor(request, current))


@router.post("/swap", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_license_swap(
    request: Request,
    payload: LicenseSwapIn = Body(...),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    body = payload
    return license_runtime.swap_device(**body.model_dump(), **_actor(request, current))


@router.post("/takeover", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_license_takeover(
    request: Request,
    payload: LicenseTakeoverIn = Body(...),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    body = payload
    return license_runtime.recover_takeover(**body.model_dump(), **_actor(request, current))


@router.post("/heartbeat", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_license_heartbeat(
    request: Request,
    payload: LicenseHeartbeatIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    body = payload or LicenseHeartbeatIn()
    return license_runtime.heartbeat(**body.model_dump(), **_actor(request, current))
