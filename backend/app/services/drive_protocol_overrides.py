"""Short transactions for the protocol settings owned by lsdir_engine.profiles."""

import hashlib
import json
import threading
from typing import Any

from sqlalchemy import select

from app.core.errors import bad_request, conflict
from app.core.net_safety import scrub_sensitive_text
from app.core.version import APP_VERSION
from app.db.config_store import read_config_raw, write_config_raw
from app.db.session import session_scope
from app.models.system_config import SystemConfig
from app.schemas.drive_protocol_overrides import DriveKey, DriveProtocolOverridesPutIn
from app.services import audit
from app.services.lsdir_engine import profiles

_KEY = profiles.DRIVE_PROTOCOL_OVERRIDES_CONFIG_KEY
# Keep runtime publication in commit order within this worker.
_WRITE_LOCK = threading.Lock()


def _revision(entries: dict) -> str:
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def snapshot_with_staleness(entries: dict | None = None) -> dict[str, dict[str, Any]]:
    if entries is None:
        entries = profiles.snapshot_active_protocol_overrides()
    return {
        drive: {**entry, "stale": entry.get("target_version") != APP_VERSION}
        for drive, entry in entries.items()
    }


def _view(entries: dict, *, persisted: dict | None = None) -> dict:
    return {
        "overrides": snapshot_with_staleness(entries),
        "allowed_fields": sorted(profiles._ALLOWED_OVERRIDE_FIELDS - {"target_version", "updated_at"}),
        "official_domain_suffixes": {k: list(v) for k, v in profiles.OFFICIAL_DRIVE_DOMAIN_SUFFIXES.items()},
        "app_version": APP_VERSION,
        # Hash the stored normalized JSON. Older rows may lack updated_at, which
        # the profile normalizer generates anew on each read.
        "revision": _revision(entries if persisted is None else persisted),
    }


def _read() -> dict:
    with session_scope(auto_commit=False) as db:
        return read_config_raw(db, _KEY, strict=True) or {}


def get_overrides_view() -> dict:
    previous = _read()
    return _view(profiles.normalize_drive_protocol_overrides(previous, strict=False), persisted=previous)


def _normalize(raw: dict) -> dict:
    try:
        return profiles.normalize_drive_protocol_overrides(raw, strict=True)
    except ValueError as exc:
        raise bad_request("DRIVE_PROTOCOL_OVERRIDE_INVALID", "网盘协议参数覆写校验未通过") from exc


def _commit(previous: dict, entries: dict, *, actor, deleted: DriveKey | None = None) -> dict:
    # profiles.save_drive_protocol_overrides performs DNS twice and publishes before commit.
    # Split the same primitives so neither validation nor cache refresh holds a session.
    with _WRITE_LOCK:
        with session_scope() as db:
            if db.get_bind().dialect.name == "sqlite":
                conn = db.connection()
                if not conn.connection.driver_connection.in_transaction:
                    conn.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                db.scalar(select(SystemConfig.id).where(SystemConfig.config_key == _KEY).with_for_update())
            if (read_config_raw(db, _KEY, strict=True) or {}) != previous:
                raise conflict("DRIVE_PROTOCOL_OVERRIDE_CONFLICT", "配置已更新，请刷新后重试")
            write_config_raw(db, _KEY, entries)
            audit.audit_log(
                db, actor=actor, action="drive_protocol_overrides.delete" if deleted else "drive_protocol_overrides.replace",
                summary="移除单盘协议覆写" if deleted else "更新网盘协议覆写", target_type=_KEY,
                detail=scrub_sensitive_text(deleted or f"配置网盘数 {len(entries)}"),
            )
        profiles.set_runtime_drive_protocol_overrides(entries)
    return _view(entries)


def save_overrides(payload: DriveProtocolOverridesPutIn, *, actor) -> dict:
    previous = _read()
    if _revision(previous) != payload.expected_revision:
        raise conflict("DRIVE_PROTOCOL_OVERRIDE_CONFLICT", "配置已更新，请刷新后重试")
    entries = _normalize(payload.model_dump(exclude_none=True)["overrides"])
    return _commit(previous, entries, actor=actor)


def delete_override(drive_type: DriveKey, *, actor) -> dict:
    previous = _read()
    remaining = {k: v for k, v in previous.items() if profiles.normalize_drive_type_key(k) != drive_type}
    return _commit(previous, _normalize(remaining), actor=actor, deleted=drive_type)
