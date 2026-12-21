from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from app.core.settings import settings

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _resolve_drive_account_lsdir_state_base_dir() -> str:
    database_url = str(getattr(settings, "database_url", "") or "").strip()
    if database_url.startswith("sqlite") and "///" in database_url:
        path = database_url.split("///", 1)[1]
        directory = os.path.dirname(path) or settings.resolved_app_data_dir
        return os.path.join(directory, "cache")
    return os.path.join(settings.resolved_app_data_dir, "cache")


def resolve_drive_account_lsdir_static_state_dir() -> str:
    return os.path.join(_resolve_drive_account_lsdir_state_base_dir(), "drive_account_lsdir_static")


def resolve_drive_account_lsdir_scan_state_dir() -> str:
    return os.path.join(_resolve_drive_account_lsdir_state_base_dir(), "drive_account_lsdir_scan")


def resolve_drive_account_lsdir_refresh_state_dir() -> str:
    """刷新状态（含手动刷新/定向刷新/CAS 输出目录刷新）的落盘目录。"""
    return os.path.join(_resolve_drive_account_lsdir_state_base_dir(), "drive_account_lsdir_refresh")


def ensure_drive_account_lsdir_static_state_dir() -> str:
    path = resolve_drive_account_lsdir_static_state_dir()
    os.makedirs(path, exist_ok=True)  # media-fs-perm: allowed-private-data
    return path


def ensure_drive_account_lsdir_scan_state_dir() -> str:
    path = resolve_drive_account_lsdir_scan_state_dir()
    os.makedirs(path, exist_ok=True)  # media-fs-perm: allowed-private-data
    return path


def build_drive_account_lsdir_static_state_path(account_id: int, drive_type: str) -> str:
    safe_drive_type = str(drive_type or "").strip().lower() or "unknown"
    filename = f"account_{int(account_id)}_{safe_drive_type}.json"
    return os.path.join(ensure_drive_account_lsdir_static_state_dir(), filename)


def build_drive_account_lsdir_scan_state_path(account_id: int, drive_type: str) -> str:
    safe_drive_type = str(drive_type or "").strip().lower() or "unknown"
    filename = f"account_{int(account_id)}_{safe_drive_type}.json"
    return os.path.join(ensure_drive_account_lsdir_scan_state_dir(), filename)


def _load_state(path: str) -> dict[str, Any] | None:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("load lsdir state skipped path=%s err=%s", path, exc)
        return None
    return payload if isinstance(payload, dict) else None


def load_static_scan_state(account_id: int, drive_type: str) -> dict[str, Any] | None:
    return load_scan_state_readonly(account_id, drive_type, static=True)


def load_lsdir_scan_state(account_id: int, drive_type: str) -> dict[str, Any] | None:
    return load_scan_state_readonly(account_id, drive_type)


def load_scan_state_readonly(account_id: int, drive_type: str, *, static: bool = False) -> dict[str, Any] | None:
    """Resolve only. The write-side path builders create the parent directory."""
    drive = str(drive_type or "").strip().lower() or "unknown"
    if not all(ch.isalnum() or ch in "-_" for ch in drive):
        return None
    root = resolve_drive_account_lsdir_static_state_dir if static else resolve_drive_account_lsdir_scan_state_dir
    return _load_state(os.path.join(root(), f"account_{int(account_id)}_{drive}.json"))


def _write_state(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:  # media-fs-perm: allowed-private-data
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError as rm_exc:
            logger.debug("cleanup state tmp file skipped path=%s err=%s", tmp_path, rm_exc)
        raise
    return payload


def _write_static_scan_state(account_id: int, drive_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    return _write_state(build_drive_account_lsdir_static_state_path(account_id, drive_type), payload)


def _write_lsdir_scan_state(account_id: int, drive_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    return _write_state(build_drive_account_lsdir_scan_state_path(account_id, drive_type), payload)


def mark_static_scan_running(account_id: int, drive_type: str, *, static_path: str, signature: str | None) -> dict[str, Any]:
    existing = load_static_scan_state(account_id, drive_type) or {}
    now = _now().isoformat()
    payload = {
        "account_id": int(account_id),
        "drive_type": str(drive_type or ""),
        "static_path": str(static_path or ""),
        "signature": signature,
        "status": "running",
        "started_at": now,
        "completed_at": existing.get("completed_at"),
        "last_error": None,
    }
    return _write_static_scan_state(account_id, drive_type, payload)


def mark_static_scan_completed(account_id: int, drive_type: str, *, static_path: str, signature: str | None) -> dict[str, Any]:
    existing = load_static_scan_state(account_id, drive_type) or {}
    payload = {
        "account_id": int(account_id),
        "drive_type": str(drive_type or ""),
        "static_path": str(static_path or ""),
        "signature": signature,
        "status": "completed",
        "started_at": existing.get("started_at"),
        "completed_at": _now().isoformat(),
        "last_error": None,
    }
    return _write_static_scan_state(account_id, drive_type, payload)


def mark_static_scan_failed(
    account_id: int,
    drive_type: str,
    *,
    static_path: str,
    signature: str | None,
    error: str,
) -> dict[str, Any]:
    existing = load_static_scan_state(account_id, drive_type) or {}
    payload = {
        "account_id": int(account_id),
        "drive_type": str(drive_type or ""),
        "static_path": str(static_path or ""),
        "signature": signature,
        "status": "failed",
        "started_at": existing.get("started_at") or _now().isoformat(),
        "completed_at": None,
        "last_error": str(error or "").strip() or None,
    }
    return _write_static_scan_state(account_id, drive_type, payload)


def clear_static_scan_state(account_id: int, drive_type: str) -> bool:
    path = build_drive_account_lsdir_static_state_path(account_id, drive_type)
    if not os.path.exists(path):
        return False
    try:
        os.remove(path)
        return True
    except OSError as exc:
        import logging as _logging

        _logging.getLogger(__name__).debug("clear lsdir scan state failed path=%s err=%s", path, exc)
        return False


def should_rescan_static_path(
    account_id: int,
    drive_type: str,
    *,
    static_path: str | None,
    signature: str | None,
) -> bool:
    target_path = str(static_path or "").strip()
    if not target_path:
        return False
    state = load_static_scan_state(account_id, drive_type)
    if not state:
        return True
    if str(state.get("static_path") or "").strip() != target_path:
        return True
    if str(state.get("signature") or "").strip() != str(signature or "").strip():
        return True
    return str(state.get("status") or "").strip().lower() != "completed"


def mark_lsdir_scan_running(account_id: int, drive_type: str, *, base_path: str, signature: str | None) -> dict[str, Any]:
    existing = load_lsdir_scan_state(account_id, drive_type) or {}
    now = _now().isoformat()
    # 仅当目标路径与签名一致时保留既有 checkpoint，支持中断后断点续扫
    keep_checkpoint = (
        str(existing.get("base_path") or "").strip() == str(base_path or "").strip()
        and str(existing.get("signature") or "").strip() == str(signature or "").strip()
        and isinstance(existing.get("checkpoint"), dict)
    )
    payload = {
        "account_id": int(account_id),
        "drive_type": str(drive_type or ""),
        "base_path": str(base_path or ""),
        "signature": signature,
        "status": "running",
        "started_at": existing.get("started_at") if keep_checkpoint else now,
        "updated_at": now,
        "completed_at": existing.get("completed_at"),
        "last_error": None,
        "checkpoint": existing.get("checkpoint") if keep_checkpoint else None,
    }
    return _write_lsdir_scan_state(account_id, drive_type, payload)


def _build_visited_shard_prefix(account_id: int, drive_type: str) -> str:
    safe_drive_type = str(drive_type or "").strip().lower() or "unknown"
    return f"account_{int(account_id)}_{safe_drive_type}_visited_"


def _cleanup_visited_shards(account_id: int, drive_type: str, *, keep_names: set[str] | None = None) -> None:
    state_dir = resolve_drive_account_lsdir_scan_state_dir()
    if not os.path.isdir(state_dir):
        return
    prefix = _build_visited_shard_prefix(account_id, drive_type)
    keep = keep_names or set()
    try:
        for fname in os.listdir(state_dir):
            if fname.startswith(prefix) and fname.endswith(".json") and fname not in keep:
                fpath = os.path.join(state_dir, fname)
                try:
                    os.remove(fpath)
                except OSError as exc:
                    import logging as _logging

                    _logging.getLogger(__name__).debug("remove old visited shard failed path=%s err=%s", fpath, exc)
    except OSError as exc:
        import logging as _logging

        _logging.getLogger(__name__).debug("list scan state dir failed dir=%s err=%s", state_dir, exc)


def _cleanup_flat_115_checkpoints(account_id: int) -> None:
    """M-18: 清理 115 扁平流式扫描页级断点文件（flat_115_{account_id}_*.json），防止清状态后残留旧偏移量。"""
    state_dir = resolve_drive_account_lsdir_scan_state_dir()
    if not os.path.isdir(state_dir):
        return
    prefix = f"flat_115_{int(account_id)}_"
    try:
        for fname in os.listdir(state_dir):
            if fname.startswith(prefix) and fname.endswith(".json"):
                fpath = os.path.join(state_dir, fname)
                try:
                    os.remove(fpath)
                except OSError as exc:
                    logger.debug("remove flat_115 checkpoint failed path=%s err=%s", fpath, exc)
    except OSError as exc:
        logger.debug("list scan state dir for flat_115 cleanup failed dir=%s err=%s", state_dir, exc)


def mark_lsdir_scan_completed(account_id: int, drive_type: str, *, base_path: str, signature: str | None) -> dict[str, Any]:
    existing = load_lsdir_scan_state(account_id, drive_type) or {}
    now = _now().isoformat()
    _cleanup_visited_shards(account_id, drive_type)
    _cleanup_queue_shards(account_id, drive_type)
    _cleanup_flat_115_checkpoints(account_id)
    payload = {
        "account_id": int(account_id),
        "drive_type": str(drive_type or ""),
        "base_path": str(base_path or ""),
        "signature": signature,
        "status": "completed",
        "started_at": existing.get("started_at"),
        "updated_at": now,
        "completed_at": now,
        "last_error": None,
        "checkpoint": None,
    }
    return _write_lsdir_scan_state(account_id, drive_type, payload)


def mark_lsdir_scan_failed(
    account_id: int,
    drive_type: str,
    *,
    base_path: str,
    signature: str | None,
    error: str,
    checkpoint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    existing = load_lsdir_scan_state(account_id, drive_type) or {}
    now = _now().isoformat()
    preserved_cp = checkpoint if isinstance(checkpoint, dict) else existing.get("checkpoint")
    payload = {
        "account_id": int(account_id),
        "drive_type": str(drive_type or ""),
        "base_path": str(base_path or ""),
        "signature": signature,
        "status": "failed",
        "started_at": existing.get("started_at") or now,
        "updated_at": now,
        "completed_at": None,
        "last_error": str(error or "").strip() or None,
        "checkpoint": preserved_cp if isinstance(preserved_cp, dict) else None,
    }
    return _write_lsdir_scan_state(account_id, drive_type, payload)


def mark_lsdir_scan_paused(
    account_id: int,
    drive_type: str,
    *,
    base_path: str,
    signature: str | None,
    checkpoint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """手动安全暂停扫盘：落盘 status=paused 并保留完整 checkpoint，供下次断点续扫。"""
    existing = load_lsdir_scan_state(account_id, drive_type) or {}
    now = _now().isoformat()
    preserved_cp = checkpoint if isinstance(checkpoint, dict) else existing.get("checkpoint")
    payload = {
        "account_id": int(account_id),
        "drive_type": str(drive_type or ""),
        "base_path": str(base_path or ""),
        "signature": signature,
        "status": "paused",
        "started_at": existing.get("started_at") or now,
        "updated_at": now,
        "completed_at": None,
        "last_error": None,
        "checkpoint": preserved_cp if isinstance(preserved_cp, dict) else None,
    }
    return _write_lsdir_scan_state(account_id, drive_type, payload)


def list_115_flat_checkpoints(account_id: int) -> list[dict[str, Any]]:
    """B-09: 检测 115 流式扁平扫盘遗留的页级断点文件（flat_115_{account_id}_*.json）。"""
    state_dir = resolve_drive_account_lsdir_scan_state_dir()
    if not os.path.isdir(state_dir):
        return []
    prefix = f"flat_115_{int(account_id)}_"
    found: list[dict[str, Any]] = []
    try:
        names = sorted(os.listdir(state_dir))
    except OSError as exc:
        logger.debug("list 115 flat checkpoints failed dir=%s err=%s", state_dir, exc)
        return []
    for name in names:
        if not (name.startswith(prefix) and name.endswith(".json")):
            continue
        fpath = os.path.join(state_dir, name)
        try:
            with open(fpath, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and int(data.get("next_offset") or 0) > 0:
                found.append(data)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.debug("read 115 flat checkpoint failed path=%s err=%s", fpath, exc)
    return found


def get_lsdir_checkpoint_summary(account_id: int, drive_type: str) -> dict[str, Any] | None:
    """轻量读取账号未完成断点摘要（不展开 visited/queue 分片，兼容 PB 级 queue_shards 与 115 扁平断点）。"""
    state = load_lsdir_scan_state(account_id, drive_type)
    status = str((state or {}).get("status") or "").strip().lower() if isinstance(state, dict) else ""
    if isinstance(state, dict) and status != "completed":
        cp = state.get("checkpoint")
        if isinstance(cp, dict):
            pending = cp.get("pending_queue")
            inline_count = len(pending) if isinstance(pending, list) else 0
            queue_shards = cp.get("queue_shards")
            has_queue_shards = isinstance(queue_shards, list) and len(queue_shards) > 0
            queue_total = int(cp.get("queue_total") or 0)
            pending_dirs = inline_count if inline_count > 0 else queue_total
            if pending_dirs > 0 or has_queue_shards:
                return {
                    "account_id": int(account_id),
                    "drive_type": str(drive_type or ""),
                    "status": status or "paused",
                    "base_path": str(state.get("base_path") or ""),
                    "saved_at": str(cp.get("saved_at") or state.get("updated_at") or "") or None,
                    "scanned_dirs": int(cp.get("scanned_dirs") or 0),
                    "pending_dirs": max(pending_dirs, len(queue_shards) if has_queue_shards else 0),
                    "cached_items": int(cp.get("cached_items") or 0),
                    "failed_dirs": int(cp.get("failed_dirs") or 0),
                    "last_error": str(state.get("last_error") or "").strip() or None,
                }
    if str(drive_type or "").strip().lower() == "115":
        flat_cps = list_115_flat_checkpoints(int(account_id))
        if flat_cps:
            latest = max(flat_cps, key=lambda x: str(x.get("saved_at") or ""))
            total_cnt = int(latest.get("total_count") or 0)
            next_off = int(latest.get("next_offset") or 0)
            return {
                "account_id": int(account_id),
                "drive_type": "115",
                "status": status if status in ("paused", "failed", "running") else "paused",
                "base_path": str(latest.get("base_path") or (state.get("base_path") if isinstance(state, dict) else "") or "/"),
                "saved_at": str(latest.get("saved_at") or (state.get("updated_at") if isinstance(state, dict) else "") or "") or None,
                "scanned_dirs": 0,
                "pending_dirs": max(1, total_cnt - next_off) if total_cnt > next_off else 1,
                "cached_items": int(latest.get("flat_files") or 0),
                "failed_dirs": 0,
                "last_error": str((state or {}).get("last_error") or "").strip() or None,
                "flat_checkpoint": True,
                "next_offset": next_off,
            }
    return None


_CHECKPOINT_VISITED_SHARD_SIZE = 10000
_MAX_CHECKPOINT_VISITED_SHARDS = 200
_CHECKPOINT_QUEUE_SHARD_SIZE = 10000
_MAX_CHECKPOINT_QUEUE_SHARDS = 200


def _build_queue_shard_prefix(account_id: int, drive_type: str) -> str:
    safe_drive = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(drive_type or "drive"))
    return f"lsdir_scan_queue_{safe_drive}_{int(account_id)}_shard_"


def _cleanup_queue_shards(account_id: int, drive_type: str, keep_names: set[str] | None = None) -> None:
    state_dir = resolve_drive_account_lsdir_scan_state_dir()
    if not os.path.isdir(state_dir):
        return
    prefix = _build_queue_shard_prefix(account_id, drive_type)
    keep = keep_names or set()
    try:
        for name in os.listdir(state_dir):
            if name.startswith(prefix) and name.endswith(".json") and name not in keep:
                target = os.path.join(state_dir, name)
                try:
                    os.remove(target)
                except OSError as exc:
                    logger.debug("cleanup queue shard skipped path=%s err=%s", target, exc)
    except OSError as exc:
        logger.debug("list state_dir for queue shard cleanup failed dir=%s err=%s", state_dir, exc)


def save_lsdir_scan_checkpoint(
    account_id: int,
    drive_type: str,
    *,
    base_path: str,
    signature: str | None,
    pending_queue: list[dict[str, Any]],
    visited_keys: list[list[Any]],
    scanned_dirs: int,
    cached_items: int,
    failed_dirs: int = 0,
    resume_partial: bool | None = None,
) -> dict[str, Any]:
    """D-26: 原子落盘扫盘断点；超过 10,000 条 visited_keys 自动分片存储并记录 visited_total 与 truncated 标记。"""
    existing = load_lsdir_scan_state(account_id, drive_type) or {}
    now = _now().isoformat()
    visited_total = len(visited_keys)
    max_total = _CHECKPOINT_VISITED_SHARD_SIZE * _MAX_CHECKPOINT_VISITED_SHARDS
    truncated = visited_total > max_total
    effective_visited = visited_keys[-max_total:] if truncated else visited_keys

    same_scan = (
        isinstance(existing, dict)
        and str(existing.get("status") or "").strip().lower() != "completed"
        and str(existing.get("base_path") or "").strip() == str(base_path or "").strip()
        and str(existing.get("signature") or "").strip() == str(signature or "").strip()
    )
    prev_cp = existing.get("checkpoint") if (same_scan and isinstance(existing.get("checkpoint"), dict)) else {}
    # Older callers can save directly after a failed wave without passing ScanStats.
    if resume_partial is None and prev_cp:
        restored = load_lsdir_scan_checkpoint(account_id, drive_type, base_path=base_path, signature=signature)
        resume_partial = bool(restored and restored.get("resume_partial"))
    prev_visited_shards = set(prev_cp.get("visited_shards") or []) if isinstance(prev_cp.get("visited_shards"), list) else set()
    prev_shard_hashes = (
        prev_cp.get("visited_shard_hashes")
        if isinstance(prev_cp.get("visited_shard_hashes"), dict)
        else {}
    )

    shard_names: list[str] = []
    shard_hashes: dict[str, str] = {}
    inline_visited: list[list[Any]] = []
    if len(effective_visited) <= _CHECKPOINT_VISITED_SHARD_SIZE:
        inline_visited = list(effective_visited)
        _cleanup_visited_shards(account_id, drive_type)
    else:
        state_dir = ensure_drive_account_lsdir_scan_state_dir()
        prefix = _build_visited_shard_prefix(account_id, drive_type)
        # P1-R1: 增量写优化仅在同次未完成扫描且分片内容 sha256 完全一致且文件存在时跳过重写，
        # 彻底杜绝顺序变化、局部 pop 或跨签名/跨 base_path 复用旧分片导致丢目录
        for idx in range(0, len(effective_visited), _CHECKPOINT_VISITED_SHARD_SIZE):
            shard_idx = idx // _CHECKPOINT_VISITED_SHARD_SIZE
            fname = f"{prefix}{shard_idx}.json"
            shard_path = os.path.join(state_dir, fname)
            chunk = list(effective_visited[idx : idx + _CHECKPOINT_VISITED_SHARD_SIZE])
            chunk_json = json.dumps(chunk, ensure_ascii=False)
            chunk_hash = hashlib.sha256(chunk_json.encode("utf-8")).hexdigest()
            shard_hashes[fname] = chunk_hash
            if (
                same_scan
                and fname in prev_visited_shards
                and prev_shard_hashes.get(fname) == chunk_hash
                and os.path.exists(shard_path)
            ):
                shard_names.append(fname)
                continue
            tmp_shard = f"{shard_path}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
            with open(tmp_shard, "w", encoding="utf-8") as sfh:  # media-fs-perm: allowed-private-data
                sfh.write(chunk_json)
            os.replace(tmp_shard, shard_path)
            shard_names.append(fname)
        _cleanup_visited_shards(account_id, drive_type, keep_names=set(shard_names))

    # PB 级 pending_queue 同步分片落盘（最高 200 片 = 200 万待扫目录，彻底消除 10,000 条截断丢目录）
    queue_total = len(pending_queue)
    max_queue_total = _CHECKPOINT_QUEUE_SHARD_SIZE * _MAX_CHECKPOINT_QUEUE_SHARDS
    queue_truncated = queue_total > max_queue_total
    effective_queue = pending_queue[:max_queue_total] if queue_truncated else pending_queue
    queue_shard_names: list[str] = []
    inline_queue: list[dict[str, Any]] = []
    if len(effective_queue) <= _CHECKPOINT_QUEUE_SHARD_SIZE:
        inline_queue = list(effective_queue)
        _cleanup_queue_shards(account_id, drive_type)
    else:
        state_dir = ensure_drive_account_lsdir_scan_state_dir()
        q_prefix = _build_queue_shard_prefix(account_id, drive_type)
        for idx in range(0, len(effective_queue), _CHECKPOINT_QUEUE_SHARD_SIZE):
            shard_idx = idx // _CHECKPOINT_QUEUE_SHARD_SIZE
            q_fname = f"{q_prefix}{shard_idx}.json"
            q_path = os.path.join(state_dir, q_fname)
            q_chunk = list(effective_queue[idx : idx + _CHECKPOINT_QUEUE_SHARD_SIZE])
            tmp_q = f"{q_path}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
            with open(tmp_q, "w", encoding="utf-8") as qfh:  # media-fs-perm: allowed-private-data
                json.dump(q_chunk, qfh, ensure_ascii=False)
            os.replace(tmp_q, q_path)
            queue_shard_names.append(q_fname)
        _cleanup_queue_shards(account_id, drive_type, keep_names=set(queue_shard_names))

    checkpoint = {
        "saved_at": now,
        "scanned_dirs": int(scanned_dirs or 0),
        "cached_items": int(cached_items or 0),
        "failed_dirs": int(failed_dirs or 0),
        "visited_total": visited_total,
        "queue_total": queue_total,
        "truncated": bool(truncated or queue_truncated or prev_cp.get("truncated")),
        "resume_partial": bool(resume_partial or prev_cp.get("resume_partial") or prev_cp.get("truncated")),
        "visited_shards": shard_names,
        "visited_shard_hashes": shard_hashes,
        "queue_shards": queue_shard_names,
        "pending_queue": inline_queue,
        "visited_keys": inline_visited,
    }
    payload = {
        "account_id": int(account_id),
        "drive_type": str(drive_type or ""),
        "base_path": str(base_path or ""),
        "signature": signature,
        "status": str(existing.get("status") or "running") if same_scan else "running",
        "started_at": (existing.get("started_at") or now) if same_scan else now,
        "updated_at": now,
        "completed_at": None,
        "last_error": existing.get("last_error") if same_scan else None,
        "checkpoint": checkpoint,
    }
    return _write_lsdir_scan_state(account_id, drive_type, payload)


def load_lsdir_scan_checkpoint(
    account_id: int,
    drive_type: str,
    *,
    base_path: str | None,
    signature: str | None,
) -> dict[str, Any] | None:
    """加载可续扫的断点（自动合并全部 visited 分片并校验完整性，绝不静默吞掉截断）。"""
    target_path = str(base_path or "").strip()
    if not target_path:
        return None
    state = load_lsdir_scan_state(account_id, drive_type)
    if not state:
        return None
    if str(state.get("status") or "").strip().lower() == "completed":
        return None
    if str(state.get("base_path") or "").strip() != target_path:
        return None
    if str(state.get("signature") or "").strip() != str(signature or "").strip():
        return None
    cp_raw = state.get("checkpoint")
    if not isinstance(cp_raw, dict):
        return None
    pending_inline = cp_raw.get("pending_queue")
    queue_shards = cp_raw.get("queue_shards")
    merged_pending: list[Any] = list(pending_inline) if isinstance(pending_inline, list) else []
    queue_shard_missing = False
    if isinstance(queue_shards, list) and queue_shards:
        state_dir = resolve_drive_account_lsdir_scan_state_dir()
        for q_fname in queue_shards:
            safe_q = os.path.basename(str(q_fname or "").strip())
            if not safe_q:
                continue
            q_path = os.path.join(state_dir, safe_q)
            try:
                with open(q_path, "r", encoding="utf-8") as qfh:
                    q_chunk = json.load(qfh)
                if isinstance(q_chunk, list):
                    merged_pending.extend(q_chunk)
                else:
                    queue_shard_missing = True
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("load queue shard failed path=%s err=%s", q_path, exc)
                queue_shard_missing = True
    if not merged_pending:
        return None

    cp = dict(cp_raw)
    cp["pending_queue"] = merged_pending
    shards = cp.get("visited_shards")
    merged_visited: list[Any] = list(cp.get("visited_keys") or [])
    shard_missing = queue_shard_missing
    if isinstance(shards, list) and shards:
        state_dir = resolve_drive_account_lsdir_scan_state_dir()
        for fname in shards:
            safe_name = os.path.basename(str(fname or "").strip())
            if not safe_name:
                continue
            spath = os.path.join(state_dir, safe_name)
            try:
                with open(spath, "r", encoding="utf-8") as sfh:
                    chunk = json.load(sfh)
                if isinstance(chunk, list):
                    merged_visited.extend(chunk)
                else:
                    shard_missing = True
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("load visited shard failed path=%s err=%s", spath, exc)
                shard_missing = True
    cp["visited_keys"] = merged_visited
    visited_total = int(cp.get("visited_total") or len(merged_visited))
    cp["visited_total"] = visited_total
    queue_total = int(cp.get("queue_total") or len(merged_pending))
    cp["queue_total"] = queue_total
    if shard_missing or len(merged_visited) < visited_total or len(merged_pending) < queue_total:
        cp["truncated"] = True
        cp["missing_visited_count"] = max(0, visited_total - len(merged_visited))
    else:
        cp["truncated"] = bool(cp.get("truncated", False))
        cp["missing_visited_count"] = 0
    cp["resume_partial"] = bool(cp.get("resume_partial") or cp["truncated"])
    return cp


def clear_lsdir_scan_state(account_id: int, drive_type: str) -> bool:
    _cleanup_visited_shards(account_id, drive_type)
    _cleanup_queue_shards(account_id, drive_type)
    _cleanup_flat_115_checkpoints(account_id)
    path = build_drive_account_lsdir_scan_state_path(account_id, drive_type)
    if not os.path.exists(path):
        return False
    try:
        os.remove(path)
        return True
    except OSError as exc:
        import logging as _logging

        _logging.getLogger(__name__).debug("clear lsdir scan state failed path=%s err=%s", path, exc)
        return False


def should_rescan_lsdir_path(
    account_id: int,
    drive_type: str,
    *,
    base_path: str | None,
    signature: str | None,
) -> bool:
    target_path = str(base_path or "").strip()
    if not target_path:
        return False
    state = load_lsdir_scan_state(account_id, drive_type)
    if not state:
        return True
    if str(state.get("base_path") or "").strip() != target_path:
        return True
    if str(state.get("signature") or "").strip() != str(signature or "").strip():
        return True
    return str(state.get("status") or "").strip().lower() != "completed"
