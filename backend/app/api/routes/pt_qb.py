"""Scoped PT endpoints. Searches return opaque IDs in place of tracker download links."""
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import Field, StrictBool

from app.core.deps import require_permissions_scoped
from app.core.errors import bad_request
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.services.pt_qb import config_store, feeds, orchestrator, require_enabled
from app.services.pt_qb.qb_client import QbClient
from app.services.pt_qb.schemas import Category, Identifier, Model

router = APIRouter()
READ = [Depends(require_permissions_scoped(TASK_READ))]
WRITE = [Depends(require_permissions_scoped(TASK_WRITE)), Depends(require_enabled)]
RUN = [Depends(require_permissions_scoped(TASK_RUN)), Depends(require_enabled)]


class Search(Model):
    query: str = Field("", max_length=160)
    source_id: Identifier | None = None
    accepted_only: StrictBool = False


class Push(Model):
    source_id: Identifier
    guid_hash: str = Field(pattern="^[a-f0-9]{64}$")
    query: str = Field("", max_length=160)
    category: Category | None = None


class Action(Model):
    infohash: str
    action: Literal["pause", "resume", "delete"]
    delete_files: StrictBool = False
    force_hr_confirm: StrictBool = False


class Retire(Model):
    dry_run: StrictBool = True


@router.get("/config", dependencies=READ)
def get_config():
    return config_store.masked_config()


@router.put("/config", dependencies=WRITE)
def save_config(payload: dict):
    config_store.draft(payload, save=True)
    return config_store.masked_config()


@router.post("/qb/test", dependencies=WRITE)
def test_qb(payload: dict | None = None):
    qb = config_store.draft({"qb": (payload or {}).get("qb", payload or {})}).qb
    client = QbClient(qb)
    return {"ok": True, "webapi_version": client.version(), **client.server_state()}


@router.post("/sources/test", dependencies=WRITE)
def test_source(payload: dict):
    if "source_id" in payload:
        source = next((s for s in config_store.load_config().sources if s.id == payload["source_id"]), None)
        if not source:
            raise bad_request("VALIDATION_ERROR", "未找到站点")
    else:
        source = config_store.draft({"sources": [payload.get("source", payload)]}).sources[0]
    return feeds.preview(source)


@router.post("/search", dependencies=[*READ, Depends(require_enabled)])
def search(payload: Search):
    return orchestrator.search(**payload.model_dump())


@router.post("/push", dependencies=RUN)
def push(payload: Push):
    return orchestrator.push(**payload.model_dump())


@router.post("/rss/poll", dependencies=RUN)
def poll_rss():
    return orchestrator.pt_qb_rss_poll()


@router.post("/subscriptions/poll", dependencies=RUN)
def poll_subscriptions():
    return orchestrator.pt_qb_rss_poll(subscriptions_only=True)


@router.get("/torrents", dependencies=[*READ, Depends(require_enabled)])
def torrents(scope: Literal["managed", "all"] = "managed"):
    return orchestrator.list_torrents(scope)


@router.post("/torrents/action", dependencies=RUN)
def act(payload: Action):
    return orchestrator.run_task(**payload.model_dump())


@router.post("/torrents/{infohash}/hardlink", dependencies=RUN)
def hardlink(infohash: str):
    return orchestrator.run_task("hardlink", infohash=infohash)


@router.post("/retire", dependencies=RUN)
def retire(payload: Retire = Retire()):
    return orchestrator.run_task("retire", dry_run=payload.dry_run)
