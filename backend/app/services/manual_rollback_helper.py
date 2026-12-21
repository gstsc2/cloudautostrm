"""v3.3.1 (WP-C.3 / ROI-3): 云盘手动整理单条回滚辅助器（防同名覆盖、路径型 fid 重解析与 CAS/副本联动）。"""

from __future__ import annotations

import logging
import posixpath
from typing import Any

from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.services import core_client
from app.services.lsdir_engine.profiles import get_drive_scan_profile
from app.services.monitor_organize import applier

logger = logging.getLogger(__name__)


def _extract_new_fid(resp: Any) -> str:
    if not isinstance(resp, dict):
        return ""
    data = resp.get("data")
    if isinstance(data, dict):
        for k in ("fid", "file_id", "fs_id", "path"):
            v = str(data.get(k) or "").strip()
            if v:
                return v
        moved = data.get("list") or data.get("files") or data.get("items")
        if isinstance(moved, list) and moved and isinstance(moved[0], dict):
            for k in ("fid", "file_id", "fs_id", "path", "to"):
                v = str(moved[0].get(k) or "").strip()
                if v:
                    return v
    return ""


def rollback_single_cloud_move(
    adapter: Any,
    *,
    mv: dict[str, Any],
    origin_path: str,
    target_path: str,
    origin_name: str,
    target_name: str,
    drive_type: str,
    dir_cache: dict[str, str],
) -> None:
    """回滚单条云盘整理项：查 origin_dir 碰撞防覆盖 → 移动并重解析新 fid（兼容百度路径型）→ 重命名。"""
    prof = get_drive_scan_profile(drive_type or getattr(adapter, "DRIVE_TYPE", ""))
    is_path_mode = prof.dir_id_mode == "path"
    fid = str(mv.get("fid") or "").strip()
    if is_path_mode or not fid:
        fid = applier.resolve_fid_with_fallback(adapter, target_path) or fid
    if not fid:
        raise ValueError(f"云盘未找到待回滚文件：{target_path}")

    origin_dir = posixpath.dirname(origin_path) or "/"
    target_dir = posixpath.dirname(target_path) or "/"
    need_move = target_dir != origin_dir
    need_rename = bool(origin_name and target_name != origin_name)

    orig_dir_fid = ""
    if need_move or need_rename:
        orig_dir_fid = applier.ensure_dir_path(adapter, origin_dir, dir_cache)
        if not orig_dir_fid:
            raise ValueError(f"云盘还原目录失败：{origin_dir}")
        # 防同名覆盖保护：检查原目录是否已存在同名文件
        existing_names = applier.list_dir_names(adapter, orig_dir_fid, only_files=True)
        check_name = origin_name or target_name
        if check_name and check_name in existing_names:
            raise ValueError(f"原目录已存在同名文件，拒绝覆盖：{posixpath.join(origin_dir, check_name)}")

    eff_fid = fid
    if need_move:
        if getattr(adapter, "supports_move", True) is False:
            raise ValueError("该网盘不支持移动，无法回滚目录迁移")
        mresp = adapter.move_files([eff_fid], orig_dir_fid)
        if isinstance(mresp, dict) and mresp.get("code") not in (None, 0, "0"):
            raise ValueError(f"云盘回滚移动失败：code={mresp.get('code')} {mresp.get('message') or ''}")
        returned_fid = _extract_new_fid(mresp)
        if returned_fid:
            eff_fid = returned_fid
        elif is_path_mode:
            moved_path = posixpath.join(origin_dir, target_name) if origin_dir != "/" else f"/{target_name}"
            eff_fid = applier.resolve_fid_with_fallback(adapter, moved_path) or moved_path

    if need_rename:
        rresp = adapter.rename(eff_fid, origin_name)
        if isinstance(rresp, dict) and rresp.get("code") not in (None, 0, "0"):
            raise ValueError(f"云盘回滚重命名失败：code={rresp.get('code')} {rresp.get('message') or ''}")


def capture_rollback(db, aid, moves):
    from app.services.storage_mutation_bus import capture_moves
    pending = [m for m in moves if isinstance(m, dict) and not m.get("rolled_back")]
    return pending, capture_moves(db, aid, pending, key="target_path")


def post_cloud_rollback_sync(db: Session, *, account_id: int, touched_paths: list[str], captured=None) -> None:
    """回滚后联动清 lsdir_cache、标孤儿副本、发刷新通知并通知 CAS 源生命周期变更（全 POSIX 路径）。"""
    if not account_id or not touched_paths:
        return
    from app.services import organize_records
    from app.services.storage_mutation_bus import retire_moves, emit_simple_mutation

    pending, original = captured or ([], {})
    completed = [move for move in pending if move.get("rolled_back")]
    metadata = retire_moves(db, account_id, completed, original, key="target_path")
    organize_records.invalidate_lsdir_cache_for_paths(db, account_id=int(account_id), paths=touched_paths)
    acc_obj = db.get(DriveAccount, int(account_id))
    paths_copy = list(touched_paths)
    if acc_obj is not None:
        name, drive = acc_obj.name, acc_obj.drive_type
        parents = sorted({posixpath.dirname(str(p).replace("\\", "/")) or "/" for p in paths_copy if p})
        metadata["cache_invalidation_dirs"] = parents
        core_client.run_after_commit(db, lambda: emit_simple_mutation(
            account_id=account_id, account_name=name, drive_type=drive, ops=["move", "rename"],
            paths=parents, metadata=metadata, source="manual_organize:rollback", rebuild_strm=False, refresh_media=False))
    core_client.run_after_commit(
        db,
        lambda aid=int(account_id), pcopy=paths_copy: core_client.notify_cas_source_lifecycle_change(
            event="move", account_id=aid, rel_paths=pcopy
        ),
    )
