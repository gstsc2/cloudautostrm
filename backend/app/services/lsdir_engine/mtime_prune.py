"""v2.48.0: 主扫盘循环目录级 `mtime` / `lastOpTime` 增量剪枝引擎。

严格 Fail-Closed 设计：
1. 仅对已知父目录 `updated_at_remote` 可靠更新的网盘白名单生效（天翼 189 / 115 / 移动 139 / 阿里云盘）；
2. 必须在 `upsert_drive_account_lsdir_items` 覆盖 DB **之前**抓取旧目录快照与后代存在性；
3. 子目录全部满足 4 条件才允许剪枝跳过下钻：
   - 属于白名单网盘且本轮非强制全量重扫；
   - 新旧 `updated_at_remote` 均非空且精确相等（秒级 UTC epoch 归一，兼容 SQLite naive 与 MySQL aware）；
   - 本地缓存已有完整子树（`children_count == 0` 或 `DriveAccountLsdirCache` 中已存在以该目录为 `parent_path` 的后代行）；
   - 该子目录未命中活跃写锁（`find_overlapping_active_writes` 为空）。
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.account_write_coordinator import find_overlapping_active_writes

logger = logging.getLogger(__name__)
MTIME_PRUNE_DRIVE_TYPES: frozenset[str] = frozenset({"cloud189", "115", "cloud139", "aliyun"})


def normalize_remote_epoch(value: Any) -> int | None:
    """将 datetime / int / ISO 字符串归一为 UTC 秒级整数，无法解析则返回 None。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return int(dt.astimezone(timezone.utc).timestamp())
    if isinstance(value, (int, float)):
        v = int(value)
        if v <= 0:
            return None
        return v // 1000 if v > 10_000_000_000 else v
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        v = int(raw)
        if v <= 0:
            return None
        return v // 1000 if v > 10_000_000_000 else v
    try:
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.astimezone(timezone.utc).timestamp())
    except ValueError as exc:
        logger.debug("mtime_prune remote timestamp parse skipped raw=%r err=%s", raw, exc)
        return None


def supports_mtime_prune(drive_type: str) -> bool:
    return str(drive_type or "").strip().lower() in MTIME_PRUNE_DRIVE_TYPES


def snapshot_existing_child_dir_mtimes(
    db: Session,
    *,
    account_id: int,
    parent_fids: list[str],
) -> dict[str, tuple[int | None, bool]]:
    """在 `upsert_drive_account_lsdir_items` 覆盖 DB 前，借 `(account_id, parent_fid)` 索引批量读取子目录旧 `updated_at_remote` 与本地子树完整度。

    返回 `full_path -> (old_remote_epoch_sec, has_complete_local_subtree)`。
    """
    clean_pfids = [p for p in dict.fromkeys(str(x or "").strip() for x in parent_fids) if p]
    if not clean_pfids:
        return {}

    child_rows = db.execute(
        select(
            DriveAccountLsdirCache.fid,
            DriveAccountLsdirCache.full_path,
            DriveAccountLsdirCache.updated_at_remote,
            DriveAccountLsdirCache.children_count,
        ).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.parent_fid.in_(clean_pfids),
            DriveAccountLsdirCache.is_dir.is_(True),
        )
    ).all()
    if not child_rows:
        return {}

    child_fids: list[str] = []
    meta_by_path: dict[str, tuple[str, int | None, int | None]] = {}
    for cfid, fp, upd, ch_cnt in child_rows:
        fp_str = str(fp or "").strip()
        fid_str = str(cfid or "").strip()
        if not fp_str or fp_str == "/" or not fid_str:
            continue
        child_fids.append(fid_str)
        meta_by_path[fp_str] = (fid_str, normalize_remote_epoch(upd), ch_cnt)

    fids_with_descendants: set[str] = set()
    fids_with_subdirs: set[str] = set()
    for start in range(0, len(child_fids), 200):
        chunk = child_fids[start : start + 200]
        desc_rows = db.execute(
            select(DriveAccountLsdirCache.parent_fid, DriveAccountLsdirCache.is_dir)
            .where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.parent_fid.in_(chunk),
            )
            .distinct()
        ).all()
        for pfid_val, is_sub_dir in desc_rows:
            pf_s = str(pfid_val or "").strip()
            if not pf_s:
                continue
            fids_with_descendants.add(pf_s)
            if bool(is_sub_dir):
                fids_with_subdirs.add(pf_s)

    # v2.50.0 (B-09): POSIX 与网盘 mtime 均为非递归语义（修改 ShowA/Season 01/E02.mkv 不会改变 ShowA 的 mtime），
    # 严禁剪枝任何包含子目录的中间节点！仅当确认为无子目录的叶子目录（且有完整本地缓存）时才允许剪枝。
    snapshot: dict[str, tuple[int | None, bool]] = {}
    for fp_str, (fid_str, old_epoch, ch_cnt) in meta_by_path.items():
        has_subdirs = fid_str in fids_with_subdirs
        has_complete_leaf = (not has_subdirs) and (
            (ch_cnt is not None and int(ch_cnt) == 0) or (fid_str in fids_with_descendants)
        )
        snapshot[fp_str] = (old_epoch, has_complete_leaf)
    return snapshot


def select_prunable_child_paths(
    norm_items: list[dict[str, Any]],
    *,
    pre_snapshot: dict[str, tuple[int | None, bool]],
    acc_write_key: str = "",
) -> set[str]:
    """根据 upsert 前的旧快照与本轮父目录列出的远端时间戳，选出满足全部 4 条安全前提的可剪枝子目录。"""
    if not norm_items or not pre_snapshot:
        return set()
    prunable: set[str] = set()
    for item in norm_items:
        if not bool(item.get("is_dir")):
            continue
        child_path = str(item.get("full_path") or "").strip()
        if not child_path or child_path == "/":
            continue
        old_info = pre_snapshot.get(child_path)
        if old_info is None:
            continue
        old_epoch, has_complete = old_info
        if not has_complete or old_epoch is None:
            continue
        new_epoch = normalize_remote_epoch(item.get("updated_at_remote"))
        if new_epoch is None or new_epoch != old_epoch:
            continue
        if acc_write_key and find_overlapping_active_writes(acc_write_key, child_path):
            continue
        prunable.add(child_path)
    return prunable
