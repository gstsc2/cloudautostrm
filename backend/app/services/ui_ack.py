"""F-074: 异常运行日志「已读水位」服务（只前进不后退，幂等安全，不受旧日志清理影响）。"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.operation_log import OperationLog
from app.models.ui_ack_state import UiAckState

logger = logging.getLogger(__name__)

ACK_OPLOGS_FAILED = "oplogs_failed"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.isoformat()


def max_failed_log_id(db: Session) -> int:
    """只统计 status=='failed' 的最大 operation_log.id（不把 partial/skipped/success 混入）。"""
    val = db.execute(
        select(func.max(OperationLog.id)).where(OperationLog.status == "failed")
    ).scalar()
    return int(val or 0)


def get_ack_state(db: Session, key: str = ACK_OPLOGS_FAILED) -> dict[str, Any]:
    clean_key = str(key or ACK_OPLOGS_FAILED).strip()[:64]
    try:
        row = db.scalars(select(UiAckState).where(UiAckState.key == clean_key)).first()
    except Exception as exc:
        logger.debug("ui_ack_state read fallback key=%s err=%s", clean_key, exc)
        return {"key": clean_key, "until_id": 0, "until_at": None}
    if row is None:
        return {"key": clean_key, "until_id": 0, "until_at": None}
    return {
        "key": row.key,
        "until_id": int(row.until_id or 0),
        "until_at": _iso(row.until_at),
    }


def get_ack_until_id(db: Session, key: str = ACK_OPLOGS_FAILED) -> int:
    return int(get_ack_state(db, key=key).get("until_id") or 0)


def ack_until(db: Session, key: str = ACK_OPLOGS_FAILED, until_id: int | None = None) -> dict[str, Any]:
    """推进已读水位：只前进（until_id = max(old, new)），重复调用幂等。"""
    clean_key = str(key or ACK_OPLOGS_FAILED).strip()[:64]
    target_id = max_failed_log_id(db) if until_id is None else max(0, int(until_id))
    now = _now_utc()

    row = db.scalars(select(UiAckState).where(UiAckState.key == clean_key)).first()
    if row is None:
        row = UiAckState(
            key=clean_key,
            until_id=target_id,
            until_at=now,
            updated_at=now,
        )
        db.add(row)
    else:
        old_id = int(row.until_id or 0)
        row.until_id = max(old_id, target_id)
        row.until_at = now
        row.updated_at = now
    db.flush()
    return {
        "ok": True,
        "key": row.key,
        "until_id": int(row.until_id or 0),
        "until_at": _iso(row.until_at),
    }
