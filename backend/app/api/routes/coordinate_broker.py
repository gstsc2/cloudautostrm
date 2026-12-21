"""Coordinate diagnostics, mounted by the API router under /coordinate-broker."""

from fastapi import APIRouter, Depends

from app.core.deps import CurrentUser, get_current_user_scoped, require_permissions_scoped
from app.core.permissions import DRIVE_ACCOUNT_READ, PLAYBACK_READ
from app.schemas.coordinate_broker import (
    CoordMappingsOut, CoordProbeIn, CoordProbeOut, CoordTranslateIn, CoordTranslateOut, MappingRecommendationOut,
)
from app.services import coordinate_broker_probe as service

router = APIRouter()


@router.get("/mappings", dependencies=[Depends(require_permissions_scoped(DRIVE_ACCOUNT_READ))])
def mappings(current: CurrentUser = Depends(get_current_user_scoped)) -> CoordMappingsOut:
    return service.mappings()


@router.post("/translate", dependencies=[Depends(require_permissions_scoped(DRIVE_ACCOUNT_READ))])
def translate(payload: CoordTranslateIn, current: CurrentUser = Depends(get_current_user_scoped)) -> CoordTranslateOut:
    return service.translate(payload)


@router.post("/probe", dependencies=[Depends(require_permissions_scoped(PLAYBACK_READ))])
def probe(payload: CoordProbeIn, current: CurrentUser = Depends(get_current_user_scoped)) -> CoordProbeOut:
    return service.probe(payload)


@router.get(
    "/media-targets/{target_id}/virtual-folders/recommendation",
    dependencies=[Depends(require_permissions_scoped(DRIVE_ACCOUNT_READ))],
)
def recommendation(
    target_id: int, current: CurrentUser = Depends(get_current_user_scoped),
) -> MappingRecommendationOut:
    return service.recommendation(target_id)
