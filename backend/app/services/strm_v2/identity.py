"""Persistent main-DB identity (`database_instance_uuid`, `restore_generation_id`) for beta.8 STRM v2.

Prevents split-brain between the main SQLite/MySQL DB and Go's derived local STRM WAL/state
across backup restores and SQLite-to-MySQL migrations.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.models.system_config import SystemConfig
from .contracts import DatabaseIdentity

IDENTITY_CONFIG_KEY = "strm_v2_db_identity"


def _parse_identity_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        logging.getLogger(__name__).warning("STRM 数据库标识无法解析，将重新生成")
        return {}


def get_or_create_db_identity(db: Session, *, commit: bool = True) -> DatabaseIdentity:
    """Return the current `(database_instance_uuid, restore_generation_id)`, creating it once if absent."""
    row = db.query(SystemConfig).filter(SystemConfig.config_key == IDENTITY_CONFIG_KEY).first()
    data = _parse_identity_dict(row.config_json if row is not None else None)
    inst = str(data.get("database_instance_uuid") or "").strip()
    gen = str(data.get("restore_generation_id") or "").strip()
    if inst and gen:
        return DatabaseIdentity(database_instance_uuid=inst, restore_generation_id=gen)
    inst = inst or str(uuid.uuid4())
    gen = gen or f"gen-{uuid.uuid4().hex[:16]}"
    payload = json.dumps(
        {"database_instance_uuid": inst, "restore_generation_id": gen},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if row is None:
        row = SystemConfig(config_key=IDENTITY_CONFIG_KEY, config_json=payload)
        db.add(row)
    else:
        row.config_json = payload
    if commit:
        db.commit()
    else:
        db.flush()
    return DatabaseIdentity(database_instance_uuid=inst, restore_generation_id=gen)


def rotate_restore_generation(
    db: Session,
    *,
    rotate_instance: bool = False,
    reason: str = "restore",
    commit: bool = True,
) -> DatabaseIdentity:
    """Advance `restore_generation_id` (and optionally `database_instance_uuid` on DB engine switch).

    Forces the embedded Go STRM engine to freeze orphan quarantine and trigger a streaming resync
    on the next batch.
    """
    row = db.query(SystemConfig).filter(SystemConfig.config_key == IDENTITY_CONFIG_KEY).first()
    data = _parse_identity_dict(row.config_json if row is not None else None)
    inst = str(uuid.uuid4()) if rotate_instance else (str(data.get("database_instance_uuid") or "").strip() or str(uuid.uuid4()))
    gen = f"{reason[:16]}-{uuid.uuid4().hex[:16]}"
    payload = json.dumps(
        {"database_instance_uuid": inst, "restore_generation_id": gen},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if row is None:
        row = SystemConfig(config_key=IDENTITY_CONFIG_KEY, config_json=payload)
        db.add(row)
    else:
        row.config_json = payload
    if commit:
        db.commit()
    else:
        db.flush()
    return DatabaseIdentity(database_instance_uuid=inst, restore_generation_id=gen)
