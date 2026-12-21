"""Bounded cleanup history shared by the routing API and cleanup worker."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.net_safety import mask_url_credentials, scrub_sensitive_text
from app.db.session import session_scope
from app.services.system_config_store import ConfigCorruptedError, read_config_raw, write_config_raw

logger = logging.getLogger(__name__)

_KEY = "replica_cleanup_history_v1"
_WRITE_LOCK = threading.Lock()
_MAX_ITEMS = 80
_MAX_RUNS = 20
_MAX_BYTES = 32 * 1024
_COUNTERS = ("skipped_protected", "skipped_hot", "skipped_blocked",
             "disk_triggered_accounts", "trigger_pct", "hot_play_threshold")
_NUMERIC_FIELDS = frozenset((*_COUNTERS, "account_id", "file_size", "freed_bytes", "evicted_count",
                             "deleted_count", "failed_count", "skipped_count"))


def _text(value, size: int) -> str:
    return scrub_sensitive_text(str(value or ""), max_len=size)


def _safe_nonneg_int(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        logger.debug("清理历史中的整数字段无效，按 0 处理")
        return 0


def _item(raw: dict, run: dict) -> dict:
    path = str(raw.get("origin_rel_path") or raw.get("replica_path") or raw.get("path") or "")
    # A cut inside userinfo would hide the terminating @ from the scrubber.
    if len(path) > 4096 and "://" in path[:4096]:
        path = mask_url_credentials(path)
    path = _text(path[:4096], 4096)
    path = path.replace("\\", "/").split("?", 1)[0].rstrip("/")
    reason = _text(raw.get("reason") or "deleted", 40)
    size = _safe_nonneg_int(raw.get("freed_bytes", raw.get("file_size")))
    return {
        "ts": _text(raw.get("ts") or run["ts"], 40),
        "drive_type": _text(raw.get("drive_type"), 32).lower(),
        "account_id": _safe_nonneg_int(raw.get("account_id")),
        "account_name": _text(raw.get("account_name"), 64),
        "title": _text(path.rsplit("/", 1)[-1] or raw.get("title"), 120),
        "path": _text(path, 240),
        "freed_bytes": size if reason in {"deleted", "stale_deleted"} else 0,
        "reason": reason,
        "trigger_pct": _safe_nonneg_int(raw.get("trigger_pct", run["trigger_pct"])),
    }


def _by_account(items: list[dict]) -> list[dict]:
    groups = {}
    for item in items:
        key = str(item.get("drive_type") or "").lower(), _safe_nonneg_int(item.get("account_id"))
        row = groups.setdefault(key, {
            "drive_type": key[0], "account_id": key[1], "account_name": str(item.get("account_name") or ""),
            "evicted_count": 0, "freed_bytes": 0,
        })
        row["evicted_count"] += 1
        row["freed_bytes"] += _safe_nonneg_int(item.get("freed_bytes"))
    return list(groups.values())


def _clean_rows(rows) -> list[dict]:
    if not isinstance(rows, list):
        return []
    return [
        {key: _safe_nonneg_int(value) if key in _NUMERIC_FIELDS else value for key, value in row.items()}
        for row in rows if isinstance(row, dict)
    ]


def _load_ring(db: Session) -> dict:
    raw = read_config_raw(db, _KEY, strict=False)
    if not isinstance(raw, dict):
        return {"runs": [], "items": []}
    return {"runs": _clean_rows(raw.get("runs")), "items": _clean_rows(raw.get("items"))}


def append_replica_cleanup_entries(bind, *, items: list[dict], summary: dict) -> dict:
    """Return the entire sanitized run even when only its latest entries fit on disk."""
    run: dict = {key: _safe_nonneg_int(summary.get(key)) for key in _COUNTERS}
    run["ts"] = _text(summary.get("ts") or datetime.now(timezone.utc).isoformat(), 40)
    entries = [_item(item, run) for item in reversed(items)]
    run["evicted_count"] = _safe_nonneg_int(summary.get("evicted_count", len(entries)))
    run["freed_bytes"] = _safe_nonneg_int(summary.get("freed_bytes", sum(item["freed_bytes"] for item in entries)))
    result = {"items": entries, "by_account": _by_account(entries)}
    try:
        with _WRITE_LOCK, session_scope(bind=bind) as db:
            old = _load_ring(db)
            ring = {
                "runs": [run, *old["runs"]][:_MAX_RUNS],
                "items": [*entries[:_MAX_ITEMS], *old["items"]][:_MAX_ITEMS],
            }
            # Match the exact UTF-8 serialization used by write_config_raw.
            while len(json.dumps(ring, ensure_ascii=False).encode()) > _MAX_BYTES:
                (ring["items"] or ring["runs"]).pop()
            write_config_raw(db, _KEY, ring)
    except (ConfigCorruptedError, SQLAlchemyError) as exc:
        logger.warning("子号副本清理历史账本落库失败（不影响清理结果返回）: %s", scrub_sensitive_text(str(exc), max_len=240))
    return result


def list_replica_cleanup_history(
    db: Session, *, limit: int = 50, drive_type: str | None = None, account_id: int | None = None,
) -> dict:
    """Summaries cover all retained matches, independent of the displayed row limit."""
    ring = _load_ring(db)
    drive = (drive_type or "").strip().lower()
    matches = [
        item for item in ring["items"]
        if (not drive or str(item.get("drive_type") or "").lower() == drive)
        and (account_id is None or item.get("account_id") == account_id)
    ]
    runs = ring["runs"]
    if drive or account_id is not None:
        # Only count matching items. Global skip counters are not per-account.
        filtered = {}
        for item in matches:
            ts = str(item.get("ts") or "")
            row = filtered.setdefault(ts, {"ts": ts, "evicted_count": 0, "freed_bytes": 0})
            row["evicted_count"] += 1
            row["freed_bytes"] += item.get("freed_bytes", 0)
        runs = list(filtered.values())[:_MAX_RUNS]
    return {
        "items": matches[:max(1, min(_safe_nonneg_int(limit), _MAX_ITEMS))],
        "runs": runs,
        "by_account": _by_account(matches),
        "total_items": len(matches),
        "total_freed_bytes": sum(item.get("freed_bytes", 0) for item in matches),
    }
