"""Scoped management endpoints for drive protocol overrides."""

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from app.core.deps import CurrentUser, get_current_user_scoped, require_permissions_scoped
from app.core.errors import bad_request
from app.core.permissions import DRIVE_ACCOUNT_READ, DRIVE_ACCOUNT_WRITE
from app.schemas.drive_protocol_overrides import DriveKey, DriveProtocolOverridesOut, DriveProtocolOverridesPutIn
from app.services import drive_protocol_overrides as service


class _OverrideRoute(APIRoute):
    """Map schema errors to the API-5 contract without echoing submitted values."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def dispatch(request: Request):
            try:
                return await handle(request)
            except RequestValidationError as exc:
                raise bad_request("DRIVE_PROTOCOL_OVERRIDE_INVALID", "网盘协议参数覆写校验未通过") from exc

        return dispatch


router = APIRouter(route_class=_OverrideRoute)


@router.get("", response_model=DriveProtocolOverridesOut, dependencies=[Depends(require_permissions_scoped(DRIVE_ACCOUNT_READ))])
def get_overrides(current: CurrentUser = Depends(get_current_user_scoped)) -> dict:
    return service.get_overrides_view()


@router.put("", response_model=DriveProtocolOverridesOut, dependencies=[Depends(require_permissions_scoped(DRIVE_ACCOUNT_WRITE))])
def put_overrides(
    payload: DriveProtocolOverridesPutIn,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict:
    return service.save_overrides(payload, actor=current.user)


@router.delete("/{drive_type}", response_model=DriveProtocolOverridesOut, dependencies=[Depends(require_permissions_scoped(DRIVE_ACCOUNT_WRITE))])
def delete_override(
    drive_type: DriveKey,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict:
    return service.delete_override(drive_type, actor=current.user)
