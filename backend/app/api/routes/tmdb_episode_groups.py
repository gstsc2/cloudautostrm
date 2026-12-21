"""TMDB group discovery and order-aware manual organization."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from fastapi import APIRouter, Depends, Path as FastAPIPath, Request
import requests

from app.api.routes.tmdb_cache import router as tmdb_router

from app.api.routes import organize_hub
from app.core.deps import CurrentUser, get_current_user_scoped, require_permissions_scoped
from app.core.net_safety import scrub_sensitive_text
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import session_scope
from app.services.monitor_organize.episode_groups import (
    validate_order, parse_work_groups, GroupSource, fetch_tv_episode_group_seasons,
    _read_tmdb_key_and_lang,
    _resolve_engine_id,
    fetch_tv_episode_groups_with_key,
)

router = APIRouter()


def _fetch_episode_groups_scoped(tmdb_id: int) -> dict[str, Any]:
    with session_scope() as db:
        configured, api_key, language = _read_tmdb_key_and_lang(db)
        engine_id, bind = _resolve_engine_id(db), db.get_bind()
    try:
        groups = fetch_tv_episode_groups_with_key(
            engine_id=engine_id, bind=bind,
            tmdb_id=int(tmdb_id),
            api_key=api_key if configured else "",
            language=language,
        )
    except (requests.RequestException, RuntimeError, OSError) as exc:
        if not configured:
            return {"tmdb_id": int(tmdb_id), "configured": False, "groups": []}
        return {
            "tmdb_id": int(tmdb_id),
            "configured": configured,
            "groups": [],
            "error": scrub_sensitive_text(str(exc), max_len=160) or "TMDB 剧集组查询失败",
        }
    return {"tmdb_id": int(tmdb_id), "configured": configured, "groups": groups}


@tmdb_router.get("/tv/{tmdb_id}/episode-groups", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
@router.get(
    "/tmdb/tv/{tmdb_id}/episode-groups",
    dependencies=[Depends(require_permissions_scoped(TASK_READ))],
)
async def get_tmdb_tv_episode_groups(
    tmdb_id: int = FastAPIPath(..., ge=1),
) -> dict[str, Any]:
    return await asyncio.to_thread(_fetch_episode_groups_scoped, int(tmdb_id))


def _group_preview(group_id: str, tmdb_id: int = 0) -> dict[str, Any]:
    with session_scope() as db:
        configured, key, lang = _read_tmdb_key_and_lang(db)
        source = GroupSource(db.get_bind(), _resolve_engine_id(db), key if configured else "", lang)
    result = {"configured": configured, "group_id": group_id, "seasons": [], "episode_count": 0}
    try:
        seasons = fetch_tv_episode_group_seasons(group_id=group_id, tmdb_id=tmdb_id, source=source)
    except (ValueError, RuntimeError, OSError):
        return {**result, "error": "upstream_unavailable"}
    rows = [{k: s[k] for k in ("season_number", "name", "episode_count")} for s in seasons]
    return {**result, "seasons": rows, "group_count": len(rows),
            "episode_count": sum(s["episode_count"] for s in rows),
            "distribution": " · ".join(f"S{s['season_number']:02d}({s['episode_count']}集)" for s in rows)}


@tmdb_router.get("/episode-groups/{group_id}", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
@router.get("/tmdb/episode-groups/{group_id}", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
async def get_tmdb_episode_group(
    group_id: str = FastAPIPath(..., pattern=r"^[A-Za-z0-9_-]{1,64}$"), tmdb_id: int = 0,
) -> dict[str, Any]:
    return await asyncio.to_thread(_group_preview, group_id, tmdb_id)


class EpisodeFields(BaseModel):
    episode_order_mode: Literal["aired", "dvd", "absolute", "episode_group"] = "aired"
    tmdb_episode_group_id: str | None = Field(None, max_length=64)

    @model_validator(mode="after")
    def valid_order(self):
        if self.tmdb_episode_group_id and "episode_order_mode" not in self.model_fields_set:
            self.episode_order_mode = "episode_group"
        validate_order(self.episode_order_mode, self.tmdb_episode_group_id)
        if self.episode_order_mode != "episode_group" and self.tmdb_episode_group_id:
            raise ValueError("Select episode_group to specify a TMDB group")
        return self


class MonitorEpisodeFields(EpisodeFields):
    work_episode_groups_json: str | None = None

    @field_validator("work_episode_groups_json", mode="before")
    @classmethod
    def validate_works(cls, raw):
        if raw is None or raw == "":
            return None
        return json.dumps(parse_work_groups(raw), ensure_ascii=False, separators=(",", ":"))


class OverrideFields(BaseModel):
    episode_order_mode: Literal["aired", "dvd", "absolute", "episode_group"] | None = None
    episode_group_id: str | None = Field(None, max_length=64)

    @model_validator(mode="before")
    @classmethod
    def normalize_group_key(cls, data):
        if isinstance(data, dict) and "tmdb_episode_group_id" in data:
            return {**data, "episode_group_id": data.get("episode_group_id", data["tmdb_episode_group_id"])}
        return data

    @model_validator(mode="after")
    def validate_override(self):
        if self.episode_group_id and not self.episode_order_mode:
            self.episode_order_mode = "episode_group"
        if self.episode_group_id and self.episode_order_mode != "episode_group":
            raise ValueError("Conflicting episode order and group ID")
        validate_order(self.episode_order_mode or "aired", self.episode_group_id)
        return self


class ManualOrderIn(OverrideFields, organize_hub.ManualOrganizeIn):
    pass


def preview_manual_order(body: ManualOrderIn):
    with session_scope() as db:
        return organize_hub.api_preview_manual_organize(body, db, None)


def apply_manual_order(request: Request, body: ManualOrderIn, user: CurrentUser = Depends(get_current_user_scoped)):
    return organize_hub.api_apply_manual_organize(request, body, user, None)


def _register_manual_orders():
    """Install extended bodies on the two existing URLs before FastAPI includes the hub."""
    hub = organize_hub.router
    replacements = {
        organize_hub.api_preview_manual_organize: (preview_manual_order, TASK_READ),
        organize_hub.api_apply_manual_organize: (apply_manual_order, TASK_WRITE),
    }
    for route in list(hub.routes):
        if route.endpoint in replacements:
            handler, permission = replacements[route.endpoint]
            hub.add_api_route(route.path, handler, name=route.name, methods=["POST"],
                              dependencies=[Depends(require_permissions_scoped(permission))])
            hub.routes.remove(route)


_register_manual_orders()
