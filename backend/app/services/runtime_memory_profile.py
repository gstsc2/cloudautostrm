"""Persist the operator's choice without writing defaults during startup or GET."""
from __future__ import annotations

import json
from threading import Lock
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import memory_profile
from app.db.session import driver, release_db_and_python_memory, session_scope
from app.models.system_config import SystemConfig
from app.services import audit
from app.services.system_settings import get_or_create_system_config

CONFIG_KEY = "runtime_memory_profile"
_WRITE_LOCK = Lock()


class MemoryProfileIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["auto", "eco", "balanced", "performance"]


class MemoryProfileOut(MemoryProfileIn):
    resolved_tier: Literal["eco", "balanced", "performance"]
    pressure_clamped: bool
    effective_cache_kib_per_conn: int
    effective_mmap_mb: int
    pool_size: int
    max_overflow: int
    pool_recycle_sec: int
    memory_limit_bytes: int
    memory_limit_source: str
    memory_usage_pct: float
    process_rss_bytes: int
    db_driver: str


def validate_runtime_memory_profile(obj: object) -> dict:
    if not isinstance(obj, dict) or set(obj) != {"mode"} or obj["mode"] not in memory_profile.MODES:
        raise ValueError("runtime_memory_profile 仅支持 mode 为 auto、eco、balanced 或 performance")
    return {"mode": obj["mode"]}


def _read_mode(db: Session) -> str:
    raw = db.scalar(select(SystemConfig.config_json).where(SystemConfig.config_key == CONFIG_KEY))
    try:
        return validate_runtime_memory_profile(json.loads(raw))["mode"] if raw else "auto"
    except (ValueError, TypeError):
        return "auto"


def hydrate_runtime_memory_profile_on_startup(db: Session) -> None:
    memory_profile.set_memory_profile(_read_mode(db))


def _report(mode: str, *, force: bool = True) -> MemoryProfileOut:
    env = memory_profile.detect_memory_environment(force=force)
    pool = driver.engine_kwargs()
    return MemoryProfileOut(
        **memory_profile.resolve_memory_profile(mode, env),
        pool_size=pool.get("pool_size", 0),
        max_overflow=pool.get("max_overflow", 0),
        pool_recycle_sec=pool.get("pool_recycle", 0),
        memory_limit_bytes=env["effective_limit_bytes"],
        memory_limit_source=env["memory_limit_source"],
        memory_usage_pct=round(env["usage_pct"], 2),
        process_rss_bytes=env["process_rss_bytes"],
        db_driver=driver.name,
    )


def get_runtime_memory_profile(db: Session) -> MemoryProfileOut:
    return _report(_read_mode(db))


def apply_runtime_memory_profile(mode: str, *, bind) -> None:
    memory_profile.set_memory_profile(mode)
    release_db_and_python_memory(bind=bind)


def update_runtime_memory_profile(payload: MemoryProfileIn, *, actor_user_id: int, ip: str | None) -> MemoryProfileOut:
    with _WRITE_LOCK:
        with session_scope() as db:
            bind = db.get_bind()
            item = get_or_create_system_config(db, config_key=CONFIG_KEY)
            item.config_json = payload.model_dump_json()
            audit.write_audit_log(
                db, actor_user_id=actor_user_id, action="system_settings.memory_profile.update",
                target_type="system_config", target_id=CONFIG_KEY, ip=ip, detail=f"mode={payload.mode}",
            )
        apply_runtime_memory_profile(payload.mode, bind=bind)
        return _report(payload.mode)
