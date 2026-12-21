from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import threading
from typing import Any
import uuid

from app.services.drive_account_lsdir_cache import _normalize_parent_path
from app.services.drive_account_lsdir_static_state import ensure_drive_account_lsdir_scan_state_dir

logger = logging.getLogger(__name__)


def _flat_checkpoint_path(account_id: int, root_fid: str, norm_base: str) -> str:
    key = hashlib.sha1(f"{int(account_id)}:{root_fid}:{norm_base}".encode("utf-8", errors="replace")).hexdigest()[:12]
    return os.path.join(ensure_drive_account_lsdir_scan_state_dir(), f"flat_115_{int(account_id)}_{key}.json")


def load_115_flat_checkpoint(account_id: int, root_fid: str, base_path: str) -> dict[str, Any] | None:
    norm_base = _normalize_parent_path(base_path)
    path = _flat_checkpoint_path(account_id, str(root_fid or "0"), norm_base)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return None
        if str(data.get("root_fid") or "") != str(root_fid or "0") or str(data.get("base_path") or "") != norm_base:
            return None
        if int(data.get("next_offset") or 0) <= 0:
            return None
        return data
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.debug("load 115 flat checkpoint skipped path=%s err=%s", path, exc)
        return None


def _save_115_flat_checkpoint(
    account_id: int,
    root_fid: str,
    base_path: str,
    *,
    next_offset: int,
    pages_done: int,
    flat_files: int,
    total_count: int,
) -> None:
    norm_base = _normalize_parent_path(base_path)
    path = _flat_checkpoint_path(account_id, str(root_fid or "0"), norm_base)
    payload = {
        "account_id": int(account_id),
        "root_fid": str(root_fid or "0"),
        "base_path": norm_base,
        "next_offset": max(0, int(next_offset or 0)),
        "pages_done": max(0, int(pages_done or 0)),
        "flat_files": max(0, int(flat_files or 0)),
        "total_count": max(0, int(total_count or 0)),
        "saved_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:  # media-fs-perm: allowed-private-data
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as exc:
        logger.debug("save 115 flat checkpoint skipped path=%s err=%s", path, exc)
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError as rm_exc:
            logger.debug("cleanup 115 flat checkpoint tmp failed path=%s err=%s", tmp, rm_exc)


def clear_115_flat_checkpoint(account_id: int, root_fid: str, base_path: str) -> None:
    norm_base = _normalize_parent_path(base_path)
    path = _flat_checkpoint_path(account_id, str(root_fid or "0"), norm_base)
    try:
        if os.path.exists(path):
            os.unlink(path)
    except OSError as exc:
        logger.debug("clear 115 flat checkpoint skipped path=%s err=%s", path, exc)



def scan_115_flat_subtree(*args, **kwargs):
    from app.services import pro_engine_bridge
    return pro_engine_bridge.try_run_115_flat_scan(*args, **kwargs) or {"ok": False}
