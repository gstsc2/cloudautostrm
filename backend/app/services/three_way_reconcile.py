"""v2.9.0 / F-070: 「网盘文件缓存(A) ↔ 网盘实时清单(D) ↔ 本地 STRM(B) ↔ 外部媒体库目标(C)」三方差集对账与导出。"""

from __future__ import annotations

from collections import OrderedDict, deque
import csv
from datetime import datetime, timezone
import io
import logging
from pathlib import Path, PurePosixPath
import threading
import time
from typing import Any, Callable
import unicodedata
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ApiError
from app.core.net_safety import scrub_sensitive_text
from app.core.settings import settings
from app.db.session import SessionLocal, session_scope
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_post import MediaRefreshLog
from app.services import dl302_strm, operation_logs, task_heartbeat
from app.services._parts_b7_fix3 import budgets
from app.services.drive_account_lsdir_cache import (
    _bool_is_dir,
    _join_full_path,
    _normalize_parent_path,
    _pick_fid,
    _pick_name,
    _pick_size,
)
from app.services.drive_account_lsdir_scan import _resolve_dir_fid, _wait_for_account_rate_limit
from app.services.lsdir_engine.cliff_guard import extract_listing_items_strict
from app.services.media_post import refresh as media_refresh

logger = logging.getLogger(__name__)

_JOB_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_JOB_ORDER: deque[str] = deque(maxlen=20)
_LATEST_DRIVE_SCAN_REPORT: dict[str, Any] | None = None

# F-M12: 外部未纳管 .strm 归属校验有界 LRU 缓存，按 (root, rel_posix, prefix_url, mtime_ns, size) 缓存避免每次对账重读 3w+ 外部文件
_OWNED_EXT_CACHE_LOCK = threading.Lock()
_OWNED_EXT_CACHE: OrderedDict[tuple[str, str, str, int, int], bool] = OrderedDict()
_OWNED_EXT_CACHE_MAX = budgets.MAX_ROWS


def clear_external_strm_ownership_cache() -> None:
    """清空外部 .strm 归属校验进程内缓存（供测试或配置变更后重置）。"""
    with _OWNED_EXT_CACHE_LOCK:
        _OWNED_EXT_CACHE.clear()


def _is_owned_unmanaged_strm_cached(
    root: Path,
    rel_posix: str,
    *,
    prefix_url: str,
    mtime_ns: int,
    size: int,
) -> bool:
    key = (str(root), rel_posix, str(prefix_url or ""), int(mtime_ns), int(size))
    with _OWNED_EXT_CACHE_LOCK:
        cached = _OWNED_EXT_CACHE.get(key)
        if cached is not None:
            _OWNED_EXT_CACHE.move_to_end(key)
            return cached
    owned = bool(dl302_strm._is_owned_unmanaged_strm_file(root, rel_posix, prefix_url=prefix_url))
    with _OWNED_EXT_CACHE_LOCK:
        _OWNED_EXT_CACHE[key] = owned
        _OWNED_EXT_CACHE.move_to_end(key)
        while len(_OWNED_EXT_CACHE) > _OWNED_EXT_CACHE_MAX:
            _OWNED_EXT_CACHE.popitem(last=False)
    return owned


def _norm_rel(raw: str) -> str:
    clean = unicodedata.normalize("NFC", str(raw).replace("\\", "/"))
    parts = [p for p in PurePosixPath(clean).parts if p not in ("", "/", ".", "..")]
    return str(PurePosixPath(*parts)) if parts else ""


def _to_utc_ts(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).timestamp()
    return dt.astimezone(timezone.utc).timestamp()


def _empty_drive_scan() -> dict[str, Any]:
    return {
        "enabled": False,
        "account_count": 0,
        "scanned_dirs": 0,
        "scanned_files": 0,
        "duration_ms": 0,
        "skipped_accounts": [],
    }


def _resolve_account_exclusive_subdir(
    all_accounts: list[DriveAccount],
    target_account_id: int,
    config: dict[str, Any],
    *,
    mode: str,
) -> str | None:
    """判定指定账号是否独占某个顶层 STRM 子目录（避免共享/平铺布局误把其他账号的 .strm 当成孤儿）。"""
    from app.services.dl302_strm_parts.streaming_writer import _snapshot_account_plans

    eff_mode = "independent" if str(mode or "").strip().lower() == "independent" else "auto"
    layout = str(config.get("strm_layout") or "account").strip().lower()
    if layout not in {"account", "flat"}:
        layout = "account"
    plans = _snapshot_account_plans(all_accounts, config, mode=eff_mode, include_staging=False)
    owners_by_top: dict[str, set[int]] = {}
    target_top: str | None = None
    for plan in plans:
        raw_dir = plan.account_dir if (eff_mode == "independent" and layout != "flat") else plan.output_subdir
        parts = [p for p in PurePosixPath(str(raw_dir or "").replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
        top = parts[0] if parts else ""
        if top:
            owners_by_top.setdefault(top, set()).add(int(plan.account_id))
            if int(plan.account_id) == int(target_account_id):
                target_top = top
    if target_top and owners_by_top.get(target_top) == {int(target_account_id)}:
        return target_top
    return None


def _load_scoped_manifest_files(db: Session, root_dir: str, mode: str, subdir: str) -> set[str]:
    from app.core.path_utils import escape_like
    from app.models.strm_manifest_entry import StrmManifestEntry
    from app.services.dl302_strm_parts.manifest_store import compute_strm_root_key

    root_key = compute_strm_root_key(root_dir)
    prefix_like = f"{escape_like(subdir)}/%"
    rows = db.scalars(
        select(StrmManifestEntry.rel_path)
        .where(
            StrmManifestEntry.root_key == root_key,
            StrmManifestEntry.mode == mode,
            StrmManifestEntry.rel_path.like(prefix_like, escape="\\"),
        )
        .limit(budgets.MAX_ROWS + 1)
    ).all()
    budgets.check_rows(len(rows))
    return {unicodedata.normalize("NFC", str(p)) for p in rows if p}


def _snapshot_reconcile_db_inputs(db: Session, *, account_id: int | None = None) -> dict[str, Any]:
    """短会话一次性读取配置、流式预期路径键（零 URL/HMAC 构造）与媒体库目标水位，随后立即释放 DB 连接。"""
    from app.db import memory_profile
    from app.services.dl302_strm_parts.manifest_store import load_effective_manifest_rel_paths
    from app.services.dl302_strm_parts.streaming_writer import collect_strm_safe_keys

    config = dl302_strm.load_effective_strm_config(db)
    strm_enabled = bool(config.get("strm_enabled"))
    root_dir = str(config.get("strm_root_dir") or "/strm")
    all_accounts = dl302_strm.list_strm_source_accounts(db)
    effective_mode = str(config.get("strm_mode") or "auto")
    raw_prefix_url = str(config.get("strm_prefix_url") or "").strip()
    mode = dl302_strm._normalize_strm_mode(effective_mode)

    exclusive_subdir: str | None = None
    scoped_account_name: str | None = None
    if account_id is not None:
        if memory_profile._current()[1]["resolved_tier"] == "eco":
            budgets.refuse("当前使用 eco 低内存档")
        if db.scalar(
            select(DriveAccountLsdirCache.id)
            .where(DriveAccountLsdirCache.account_id == int(account_id), DriveAccountLsdirCache.is_dir.is_(False))
            .offset(budgets.MAX_ROWS)
            .limit(1)
        ) is not None:
            budgets.refuse(f"该账号文件缓存超过 {budgets.MAX_ROWS:,} 条")
        accounts = [a for a in all_accounts if int(a.id) == int(account_id)]
        if accounts:
            scoped_account_name = str(accounts[0].name or f"account-{account_id}")
        exclusive_subdir = _resolve_account_exclusive_subdir(all_accounts, int(account_id), config, mode=mode)
        manifest_files = _load_scoped_manifest_files(db, root_dir, mode, exclusive_subdir) if exclusive_subdir else set()
    else:
        if reason := budgets.strm_guard(db, config):
            budgets.refuse(reason)
        accounts = all_accounts
        _, manifest = load_effective_manifest_rel_paths(root_dir, mode, db=db)
        budgets.check_rows(len(manifest))
        manifest_files = {unicodedata.normalize("NFC", p) for p in manifest}

    expected_set = set()
    if strm_enabled and raw_prefix_url and (account_id is None or accounts):
        keys = collect_strm_safe_keys(db, accounts, config, mode=mode, include_staging=False, check_count=budgets.check_rows)
        budgets.check_rows(len(keys))
        expected_set = {unicodedata.normalize("NFC", k) for k in keys if k}

    targets = list(media_refresh.iter_enabled_targets(db))
    target_snapshots: list[dict[str, Any]] = []
    for t in targets:
        last_ok_log = (
            db.execute(
                select(MediaRefreshLog)
                .where(MediaRefreshLog.target_id == t.id, MediaRefreshLog.success.is_(True))
                .order_by(MediaRefreshLog.id.desc())
                .limit(1)
            )
            .scalars()
            .first()
        )
        last_refreshed_at = getattr(last_ok_log, "created_at", None) or getattr(t, "last_refreshed_at", None)
        target_snapshots.append(
            {
                "id": int(t.id),
                "name": str(t.name or ""),
                "kind": str(t.kind or ""),
                "last_refreshed_at_iso": last_refreshed_at.isoformat() if last_refreshed_at else None,
                "last_ts": _to_utc_ts(last_refreshed_at),
                "last_error": getattr(t, "last_error", None),
            }
        )

    return {
        "strm_enabled": strm_enabled,
        "root_dir": root_dir,
        "effective_mode": effective_mode,
        "prefix_url": raw_prefix_url,
        "expected_set": expected_set,
        "manifest_files": manifest_files,
        "source_accounts_count": len(accounts),
        "target_snapshots": target_snapshots,
        "scoped_account_id": int(account_id) if account_id is not None else None,
        "scoped_account_name": scoped_account_name,
        "exclusive_subdir": exclusive_subdir,
    }


def _scan_scoped_account_disk(
    root: Path,
    *,
    expected_set: set[str],
    manifest_files: set[str],
    prefix_url: str,
    exclusive_subdir: str | None,
) -> tuple[dict[str, float], int, bool]:
    """按单账号范围检查磁盘实有 .strm：独占子目录走有界子树扫描（含孤儿判定），共享布局仅直接 stat 预期文件（零误判跨账号孤儿）。"""
    from app.core.net_safety import is_path_within

    disk_map: dict[str, float] = {}
    skipped_unmanaged_external = 0
    if not (root.exists() and root.is_dir()):
        return disk_map, skipped_unmanaged_external, bool(exclusive_subdir)

    if exclusive_subdir:
        sub_root = (root / exclusive_subdir).resolve()
        if sub_root.exists() and sub_root.is_dir() and is_path_within(sub_root, root, strict_child=True):
            for count, (abs_path, sub_rel) in enumerate(budgets.iter_strm_files(sub_root), 1):
                budgets.check_rows(count)
                rel_posix = f"{exclusive_subdir}/{sub_rel}"
                norm_rel = _norm_rel(rel_posix)
                rel_nfc = unicodedata.normalize("NFC", rel_posix)
                try:
                    st_info = abs_path.stat()
                    mtime, mtime_ns, fsize = st_info.st_mtime, st_info.st_mtime_ns, st_info.st_size
                except OSError:
                    mtime, mtime_ns, fsize = 0.0, 0, -1
                if norm_rel not in expected_set and rel_nfc not in manifest_files:
                    if not _is_owned_unmanaged_strm_cached(
                        root, rel_posix, prefix_url=prefix_url, mtime_ns=mtime_ns, size=fsize
                    ):
                        skipped_unmanaged_external += 1
                        continue
                disk_map[norm_rel] = mtime
        return disk_map, skipped_unmanaged_external, True

    for rel in expected_set:
        candidate = root / rel
        try:
            if candidate.is_symlink():
                continue
            resolved = candidate.resolve()
            if not is_path_within(resolved, root, strict_child=True):
                continue
            st_info = resolved.stat()
            if resolved.is_file():
                disk_map[rel] = st_info.st_mtime
        except OSError as exc:
            logger.debug("scoped reconcile stat skipped rel=%s err=%s", rel, exc)
            continue
    return disk_map, skipped_unmanaged_external, False


def build_three_way_reconcile(
    db: Session | None = None,
    *,
    sample_limit: int = 80,
    account_id: int | None = None,
) -> dict[str, Any]:
    """只读三方差集对账（默认同步快速模式，零长 DB 会话、跳过冗余 URL/HMAC 签名、缓存外部文件归属判定）：
    - A 侧：当前网盘目录缓存（drive_account_lsdir_cache）推导出的应有 .strm 集合；
    - B 侧：本地 STRM 根目录实际存在的 .strm 文件集合（排除 .trash/）；
    - C 侧：已启用外部媒体库目标（Emby/Plex/飞牛）最近一次成功刷新时间 vs B 侧文件修改时间。
    """
    lim = max(10, min(5000, int(sample_limit or 80)))

    # --- Phase A & C (DB 短会话快照，磁盘遍历前释放连接) ---
    if db is not None:
        snap = _snapshot_reconcile_db_inputs(db, account_id=account_id)
    else:
        with session_scope(auto_commit=False) as rdb:
            snap = _snapshot_reconcile_db_inputs(rdb, account_id=account_id)

    strm_enabled: bool = bool(snap["strm_enabled"])
    root_dir: str = str(snap["root_dir"])
    root = Path(root_dir).resolve()
    prefix_url: str = str(snap["prefix_url"])
    expected_set: set[str] = snap["expected_set"]
    source_accounts_count: int = int(snap["source_accounts_count"])
    target_snapshots: list[dict[str, Any]] = snap["target_snapshots"]
    scoped_account_id: int | None = snap["scoped_account_id"]
    scoped_account_name: str | None = snap["scoped_account_name"]
    exclusive_subdir: str | None = snap["exclusive_subdir"]

    # --- B 侧：本地磁盘实有 STRM（含 mtime，并对齐 STAGING-B2 排除外部非 /dl2/ 归属文件 + 按 mtime_ns/size 缓存） ---
    manifest_files = snap["manifest_files"]

    disk_map: dict[str, float] = {}
    skipped_unmanaged_external = 0
    can_detect_orphans = True
    if scoped_account_id is not None:
        disk_map, skipped_unmanaged_external, can_detect_orphans = _scan_scoped_account_disk(
            root,
            expected_set=expected_set,
            manifest_files=manifest_files,
            prefix_url=prefix_url,
            exclusive_subdir=exclusive_subdir,
        )
    elif root.exists() and root.is_dir():
        for count, (abs_path, rel_posix) in enumerate(budgets.iter_strm_files(root), 1):
            budgets.check_rows(count)
            norm_rel = _norm_rel(rel_posix)
            rel_nfc = unicodedata.normalize("NFC", rel_posix)
            try:
                st_info = abs_path.stat()
                mtime = st_info.st_mtime
                mtime_ns = st_info.st_mtime_ns
                fsize = st_info.st_size
            except OSError:
                mtime = 0.0
                mtime_ns = 0
                fsize = -1
            if norm_rel not in expected_set and rel_nfc not in manifest_files:
                if not _is_owned_unmanaged_strm_cached(
                    root,
                    rel_posix,
                    prefix_url=prefix_url,
                    mtime_ns=mtime_ns,
                    size=fsize,
                ):
                    skipped_unmanaged_external += 1
                    continue
            disk_map[norm_rel] = mtime

    disk_set = set(disk_map.keys())
    synced_set = expected_set & disk_set
    missing_strm = sorted(expected_set - disk_set)
    orphan_strm = sorted(disk_set - expected_set) if (strm_enabled and prefix_url and can_detect_orphans) else []

    # --- C 侧：纯内存比对外部媒体库目标刷新滞后（无需持 DB 会话） ---
    target_rows: list[dict[str, Any]] = []
    pending_refresh_paths: set[str] = set()

    for t in target_snapshots:
        last_ts = t["last_ts"]
        if last_ts is None:
            newer_files = sorted(disk_set)
        else:
            newer_files = sorted([p for p, mt in disk_map.items() if mt > last_ts + 1.0])
        for p in newer_files:
            pending_refresh_paths.add(p)
        target_rows.append(
            {
                "id": int(t["id"]),
                "name": str(t["name"] or ""),
                "kind": str(t["kind"] or ""),
                "last_refreshed_at": t["last_refreshed_at_iso"],
                "last_error": t["last_error"],
                "pending_count": len(newer_files),
                "pending_samples": newer_files[:20],
            }
        )

    pending_sorted = sorted(pending_refresh_paths)
    return {
        "ok": True,
        "strm_enabled": strm_enabled,
        "strm_root_dir": str(root),
        "scoped_account_id": scoped_account_id,
        "scoped_account_name": scoped_account_name,
        "scoped_orphan_checked": bool(can_detect_orphans),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "drive_scan": _empty_drive_scan(),
        "drive_missing": [],
        "drive_extra": [],
        "size_mismatch": [],
        "summary": {
            "drive_cache_count": len(expected_set),
            "strm_disk_count": len(disk_set),
            "synced_count": len(synced_set),
            "missing_strm_count": len(missing_strm),
            "orphan_strm_count": len(orphan_strm),
            "skipped_unmanaged_external": skipped_unmanaged_external,
            "enabled_targets_count": len(target_rows),
            "pending_media_refresh_count": len(pending_sorted),
            "source_accounts_count": source_accounts_count,
            "drive_missing_count": 0,
            "drive_extra_count": 0,
            "size_mismatch_count": 0,
        },
        "missing_strm": missing_strm[:lim],
        "orphan_strm": orphan_strm[:lim],
        "pending_media_refresh": pending_sorted[:lim],
        "targets": target_rows,
    }


def _collect_scan_inputs(db: Session) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """短只读事务内收集需要实时巡检的账号元数据与对应目录缓存快照。"""
    eligible_specs: list[dict[str, Any]] = []
    skipped_accounts: list[dict[str, Any]] = []

    if reason := budgets.strm_guard(db):
        budgets.refuse(reason)
    all_enabled = db.scalars(select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.id))
    cached_count = 0
    active_ids = {int(a.id) for a in dl302_strm.list_strm_source_accounts(db)}

    for acc in all_enabled:
        acc_id = int(acc.id)
        acc_name = str(acc.name or f"account-{acc_id}")
        if str(getattr(acc, "runtime_status", "") or "") != "active":
            skipped_accounts.append({"account_name": acc_name, "reason": f"inactive:{acc.runtime_status or 'unknown'}"})
            continue
        if acc_id not in active_ids:
            supported, reason = dl302_strm.account_supports_strm_302(acc)
            skipped_accounts.append({"account_name": acc_name, "reason": "inactive_source" if supported else reason or "token_missing"})
            continue
        base_paths = dl302_strm.extract_account_media_base_paths(acc)
        if not base_paths:
            skipped_accounts.append({"account_name": acc_name, "reason": "no_media_base_path"})
            continue
        runtime_config = AdapterRegistry.parse_config_json(acc.drive_type, acc.config_json, acc.cookie)
        runtime_cookie = AdapterRegistry.serialize_config(acc.drive_type, runtime_config)

        # P2-2 (M-25): 5,000 行主键游标 + 列投影读取该账号非目录缓存记录，防 PB 级全表 .all() OOM
        db_files: dict[str, int | None] = {}
        norm_bases = [_normalize_parent_path(bp) for bp in base_paths]
        last_id = 0
        batch_size = 5000
        while True:
            batch = db.execute(
                select(DriveAccountLsdirCache.id, DriveAccountLsdirCache.full_path, DriveAccountLsdirCache.size)
                .where(
                    DriveAccountLsdirCache.account_id == acc_id,
                    DriveAccountLsdirCache.is_dir.is_(False),
                    DriveAccountLsdirCache.id > last_id,
                )
                .order_by(DriveAccountLsdirCache.id.asc())
                .limit(batch_size)
            ).all()
            if not batch:
                break
            for _rid, raw_fp, raw_sz in batch:
                fp = _normalize_parent_path(str(raw_fp or ""))
                if any(bp == "/" or fp == bp or fp.startswith(f"{bp}/") for bp in norm_bases):
                    cached_count += 1
                    budgets.check_rows(cached_count)
                    db_files[fp] = int(raw_sz) if raw_sz is not None else None
            last_id = int(batch[-1][0])
            if len(batch) < batch_size:
                break

        eligible_specs.append(
            {
                "account_id": acc_id,
                "account_name": acc_name,
                "drive_type": str(acc.drive_type or ""),
                "runtime_config": runtime_config,
                "runtime_cookie": runtime_cookie,
                "base_paths": norm_bases,
                "db_files": db_files,
            }
        )
    return eligible_specs, skipped_accounts


class ScanCancelled(Exception):
    """Cooperative stop between remote requests."""


def _check_cancel(event):
    if event is not None and event.is_set():
        raise ScanCancelled()


def _scan_account_live_readonly(
    spec: dict[str, Any],
    *,
    cancel_event: threading.Event | None = None,
    adapter_factory: Callable[[str, str, str], Any] | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> tuple[dict[str, int | None], int, int]:
    """纯只读递归列举单个网盘账号的媒体根目录，绝不写缓存、绝不改网盘文件。"""
    acc_id = int(spec["account_id"])
    acc_name = str(spec["account_name"])
    drive_type = str(spec["drive_type"])
    runtime_cookie = str(spec["runtime_cookie"] or "")
    base_paths: list[str] = list(spec.get("base_paths") or [])
    rate_limit = float(getattr(settings, "drive_account_lsdir_scan_rate_limit_per_second", 1.0) or 1.0)

    if adapter_factory is not None:
        adapter = adapter_factory(drive_type, runtime_cookie, acc_name)
    else:
        adapter = AdapterFactory.create_adapter(
            drive_type, runtime_cookie, config=spec.get("runtime_config"), account_name=acc_name)
    if adapter is None:
        raise RuntimeError("adapter_create_failed")
    if not getattr(adapter, "is_active", False):
        ok = adapter.init()
        if not ok:
            raise RuntimeError("adapter_init_failed")

    live_files: dict[str, int | None] = {}
    scanned_dirs = scanned_files = 0
    visited: set[tuple[str, str]] = set()
    queue: deque[tuple[str, str]] = deque()

    def list_children(parent, retained=0):
        _check_cancel(cancel_event)
        _wait_for_account_rate_limit(acc_id, rate_limit)
        _check_cancel(cancel_event)
        cap = budgets.MAX_ROWS + 1
        listing = adapter.ls_dir(parent, max_items=cap) or {}
        data = listing.get("data") if isinstance(listing, dict) else None
        if isinstance(data, dict) and isinstance(data.get("list"), list):
            budgets.check_rows(retained + len(data["list"]))
            if listing.get("max_items") == cap and (listing.get("metadata") or {}).get("_total") == len(data["list"]):
                listing = {k: v for k, v in listing.items() if k != "max_items"}
        return extract_listing_items_strict("ls_dir", listing, drive_type=drive_type)

    for bp in base_paths:
        _check_cancel(cancel_event)
        fid = _resolve_dir_fid(adapter, bp, list_children=list_children, drive_type=drive_type)
        if not fid:
            raise RuntimeError(f"unresolved_scan_root:{bp}")
        queue.append((str(fid), bp))

    while queue:
        dir_fid, dir_path = queue.popleft()
        visit_key = (dir_fid, dir_path)
        if visit_key in visited:
            continue
        visited.add(visit_key)
        raw_items = list_children(dir_fid, len(queue) + len(visited) + len(live_files))
        scanned_dirs += 1
        for item in raw_items:
            name = _pick_name(item)
            if not name:
                continue
            full_path = _join_full_path(dir_path, name)
            if _bool_is_dir(item):
                child_fid = _pick_fid(item)
                if child_fid:
                    queue.append((child_fid, full_path))
            else:
                scanned_files += 1
                live_files[full_path] = _pick_size(item)
        if progress_cb is not None:
            progress_cb(scanned_dirs, scanned_files, dir_path)

    return live_files, scanned_dirs, scanned_files


def run_three_way_drive_scan_sync(
    db: Session | None = None,
    *,
    limit: int = 500,
    job_id: str | None = None,
    hb: Any = None,
    cancel_event: threading.Event | None = None,
    adapter_factory: Callable[[str, str, str], Any] | None = None,
) -> dict[str, Any]:
    """执行含网盘实时扫描的完整三方差集对账（事务外做网络 I/O，只读不删）。"""
    global _LATEST_DRIVE_SCAN_REPORT
    started = time.monotonic()
    lim = max(10, min(5000, int(limit or 500)))

    # 阶段 1：短只读事务读取账号配置与 DB 缓存快照，随后立刻释放会话
    if db is not None:
        eligible_specs, skipped_accounts = _collect_scan_inputs(db)
    else:
        with SessionLocal() as rdb:
            eligible_specs, skipped_accounts = _collect_scan_inputs(rdb)

    # 阶段 2：事务外执行网盘实时列举
    total_dirs = 0
    total_files = 0
    scanned_accounts = 0
    drive_missing: list[dict[str, Any]] = []
    drive_extra: list[dict[str, Any]] = []
    size_mismatch: list[dict[str, Any]] = []

    for idx, spec in enumerate(eligible_specs, start=1):
        acc_name = str(spec["account_name"])
        if hb is not None:
            hb.beat(f"scan:{acc_name}", progress=f"{idx}/{len(eligible_specs)} 账号 · {total_dirs} 目录 / {total_files} 文件")
        try:
            def _on_prog(d_cnt: int, f_cnt: int, _p: str) -> None:
                if hb is not None and (d_cnt % 5 == 0):
                    hb.beat(
                        f"scan:{acc_name}",
                        progress=f"{idx}/{len(eligible_specs)} 账号 · {total_dirs + d_cnt} 目录 / {total_files + f_cnt} 文件",
                    )

            live_files, d_cnt, f_cnt = _scan_account_live_readonly(
                spec, adapter_factory=adapter_factory, progress_cb=_on_prog, cancel_event=cancel_event)
            scanned_accounts += 1
            total_dirs += d_cnt
            total_files += f_cnt
            budgets.check_rows(total_files)
        except (ScanCancelled, ApiError):
            raise
        except Exception as exc:
            logger.warning("F-070 网盘实时扫描跳过账号 account=%s err=%s", acc_name, scrub_sensitive_text(str(exc)))
            skipped_accounts.append({"account_name": acc_name, "reason": scrub_sensitive_text(str(exc))[:160]})
            continue

        db_files: dict[str, int | None] = spec["db_files"]
        db_paths = set(db_files.keys())
        live_paths = set(live_files.keys())

        for p in sorted(db_paths - live_paths):
            drive_missing.append({"account_name": acc_name, "path": p, "size": db_files.get(p)})
        for p in sorted(live_paths - db_paths):
            drive_extra.append({"account_name": acc_name, "path": p, "size": live_files.get(p)})
        for p in sorted(db_paths & live_paths):
            s_db = db_files.get(p)
            s_drv = live_files.get(p)
            if s_db is not None and s_drv is not None and int(s_db) != int(s_drv):
                size_mismatch.append(
                    {
                        "account_name": acc_name,
                        "path": p,
                        "db_size": int(s_db),
                        "drive_size": int(s_drv),
                        "delta": int(s_drv) - int(s_db),
                    }
                )

    duration_ms = int(round((time.monotonic() - started) * 1000))

    # 阶段 3：短只读事务合并现有 A↔B↔C 报告，并写入运行日志
    if hb is not None:
        hb.beat("merge_report", progress=f"汇总差异：缺 {len(drive_missing)} / 多 {len(drive_extra)}")

    _check_cancel(cancel_event)

    def _finalize_with_session(sess: Session) -> dict[str, Any]:
        base_report = build_three_way_reconcile(sess, sample_limit=lim)
        base_report["drive_scan"] = {
            "enabled": True,
            "account_count": scanned_accounts,
            "scanned_dirs": total_dirs,
            "scanned_files": total_files,
            "duration_ms": duration_ms,
            "skipped_accounts": skipped_accounts,
        }
        base_report["drive_missing"] = drive_missing[:lim]
        base_report["drive_extra"] = drive_extra[:lim]
        base_report["size_mismatch"] = size_mismatch[:lim]
        base_report["summary"]["drive_missing_count"] = len(drive_missing)
        base_report["summary"]["drive_extra_count"] = len(drive_extra)
        base_report["summary"]["size_mismatch_count"] = len(size_mismatch)
        warnings: list[str] = list(base_report.get("warnings") or [])
        op_status = "success"
        # F-089 防假绿：开启网盘实时扫描后，未覆盖任何账号或存在账号被跳过时，不得伪报 ok=true
        if scanned_accounts == 0:
            base_report["ok"] = False
            op_status = "failed"
            warnings.append("网盘实时扫描未覆盖任何账号，第三边差集不可信")
        elif skipped_accounts:
            base_report["ok"] = False
            op_status = "partial"
            skipped_names = "、".join(str(x.get("account_name") or "") for x in skipped_accounts[:5] if x.get("account_name"))
            warnings.append(f"网盘实时扫描跳过 {len(skipped_accounts)} 个账号（{skipped_names}），第三边差集不完整")
        base_report["op_status"] = op_status
        base_report["warnings"] = warnings
        # 完整明细供导出使用（不在 API 截断）
        full_copy = dict(base_report)
        full_copy["drive_missing"] = drive_missing
        full_copy["drive_extra"] = drive_extra
        full_copy["size_mismatch"] = size_mismatch
        operation_logs.write_operation_log(
            sess,
            module="reconcile",
            action="three_way_scan",
            status=op_status,
            trigger="manual",
            target_type="reconcile",
            target_id=str(job_id or "sync"),
            target_name="三方对账（含网盘实时扫描）",
            summary=(
                f"三方对账完成（{scanned_accounts} 账号 / {total_dirs} 目录 / {total_files} 文件）："
                f"网盘缺失 {len(drive_missing)}、网盘新增 {len(drive_extra)}、大小不一致 {len(size_mismatch)}、"
                f"缺 STRM {base_report['summary']['missing_strm_count']}、孤儿 STRM {base_report['summary']['orphan_strm_count']}"
                + (f"；告警：{'；'.join(warnings)}" if warnings else "")
            ),
            detail={
                "drive_scan": base_report["drive_scan"],
                "summary": base_report["summary"],
                "warnings": warnings,
            },
            error_message=("；".join(warnings) if op_status == "failed" else None),
            duration_ms=duration_ms,
        )
        sess.flush()
        # F-042: 三方对账存在跳过账号或未覆盖任何账号时，按 reconcile_partial 模板异步发告警
        if op_status in ("partial", "failed") and warnings:
            try:
                from app.services.notifications.sender import send_runtime_async as _send_reconcile_notify_async

                warn_body = "；".join(warnings)
                _send_reconcile_notify_async(
                    "三方对账异常告警",
                    warn_body,
                    event_key="reconcile_partial",
                    ctx={
                        "task_name": "三方对账（含网盘实时扫描）",
                        "count": len(skipped_accounts),
                        "status": op_status,
                        "reason": warn_body,
                    },
                    bind=sess.get_bind(),
                    job_name="三方对账告警",
                )
            except Exception:
                logger.debug("发送 reconcile_partial 通知失败", exc_info=True)
        return base_report, full_copy

    if db is not None:
        report, full_report = _finalize_with_session(db)
    else:
        with SessionLocal() as wdb:
            report, full_report = _finalize_with_session(wdb)
            wdb.commit()

    with _JOB_LOCK:
        _LATEST_DRIVE_SCAN_REPORT = full_report
    return report


def _update_job(job_id: str, **patch: Any) -> None:
    with _JOB_LOCK:
        cur = _JOBS.get(job_id)
        if cur is not None:
            cur.update(patch)


def _drive_scan_worker(job_id: str, limit: int, cancel_event=None) -> None:
    _update_job(job_id, status="running", started_at=datetime.now(timezone.utc).isoformat())
    try:
        with task_heartbeat.start_task(
            f"reconcile:{job_id}",
            kind="reconcile",
            module="reconcile",
            action="three_way_scan",
            name="三方对账（含网盘实时扫描）",
            stage="init",
            progress="准备扫描账号",
            timeout_seconds=1800.0,
        ) as hb:
            report = run_three_way_drive_scan_sync(None, limit=limit, job_id=job_id, hb=hb, cancel_event=cancel_event)
        ds = report.get("drive_scan") if isinstance(report, dict) else {}
        ds_acc_cnt = int((ds or {}).get("account_count") or 0)
        ds_skipped = list((ds or {}).get("skipped_accounts") or [])
        ds_warnings = list(report.get("warnings") or []) if isinstance(report, dict) else []
        # P2-2 (M-25): 零扫描绝不可标 completed 伪绿；部分跳过标 partial
        if ds_acc_cnt <= 0:
            job_status = "failed"
            job_error = "；".join(ds_warnings) or "网盘实时扫描未覆盖任何账号"
        elif ds_skipped:
            job_status = "partial"
            job_error = "；".join(ds_warnings) or f"跳过 {len(ds_skipped)} 个账号"
        else:
            job_status = "completed"
            job_error = None
        _update_job(
            job_id,
            status=job_status,
            finished_at=datetime.now(timezone.utc).isoformat(),
            report=report,
            error=job_error,
        )
    except ScanCancelled:
        _update_job(job_id, status="cancelled", finished_at=datetime.now(timezone.utc).isoformat())
    except Exception as exc:
        logger.warning("F-070 后台三方对账任务失败 job_id=%s err=%s", job_id, scrub_sensitive_text(str(exc)))
        try:
            with SessionLocal() as edb:
                operation_logs.write_operation_log(
                    edb,
                    module="reconcile",
                    action="three_way_scan",
                    status="failed",
                    trigger="manual",
                    target_type="reconcile",
                    target_id=job_id,
                    target_name="三方对账（含网盘实时扫描）",
                    summary=f"三方对账失败：{scrub_sensitive_text(str(exc))}",
                    error_message=scrub_sensitive_text(str(exc)),
                )
                edb.commit()
        except Exception as _exc:
            logger.warning("handled exception at services/three_way_reconcile.py:533: %s", _exc)
        _update_job(
            job_id,
            status="failed",
            finished_at=datetime.now(timezone.utc).isoformat(),
            error=scrub_sensitive_text(str(exc)),
        )


def start_three_way_drive_scan_job(*, limit: int = 500) -> dict[str, Any]:
    """启动异步三方对账（含网盘实时扫描），供路由立即 202 返回。"""
    job_id = uuid.uuid4().hex[:16]
    lim = max(10, min(5000, int(limit or 500)))
    job_info: dict[str, Any] = {
        "ok": True,
        "job_id": job_id,
        "status": "queued",
        "limit": lim,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "started_at": None,
        "finished_at": None,
        "error": None,
        "report": None,
    }
    with _JOB_LOCK:
        if len(_JOB_ORDER) == _JOB_ORDER.maxlen:
            old_id = _JOB_ORDER.popleft()
            _JOBS.pop(old_id, None)
        _JOB_ORDER.append(job_id)
        _JOBS[job_id] = job_info

    from app.services.background_jobs import background_job_manager

    stop = threading.Event()

    def cancel():
        stop.set()
        _update_job(job_id, status="cancelled", finished_at=datetime.now(timezone.utc).isoformat())

    background_job_manager.submit(
        "three_way_reconcile",
        lambda _ctx: _drive_scan_worker(job_id, lim, stop),
        cancel_event=stop, on_cancel=cancel,
        name=f"三方对账网盘扫描(limit={lim})",
        max_concurrency=1,
        job_id=job_id,
    )
    return {
        "ok": True,
        "job_id": job_id,
        "status": "queued",
        "message": "已启动后台三方对账（含网盘实时扫描），请通过 job_id 轮询进度",
    }


def get_three_way_reconcile_job(job_id: str) -> dict[str, Any] | None:
    with _JOB_LOCK:
        row = _JOBS.get(str(job_id or "").strip())
        return dict(row) if row is not None else None


def get_latest_drive_scan_report() -> dict[str, Any] | None:
    with _JOB_LOCK:
        return dict(_LATEST_DRIVE_SCAN_REPORT) if _LATEST_DRIVE_SCAN_REPORT is not None else None


def export_three_way_reconcile_csv(report: dict[str, Any]) -> str:
    """导出三方对账 CSV（UTF-8 BOM，表头：category,path,size_db,size_drive,detail）。"""
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(["category", "path", "size_db", "size_drive", "detail"])

    for item in report.get("drive_missing") or []:
        if isinstance(item, dict):
            writer.writerow([
                "drive_missing",
                str(item.get("path") or ""),
                "" if item.get("size") is None else str(item.get("size")),
                "",
                f"account={item.get('account_name') or ''};缓存存在但网盘缺失",
            ])
    for item in report.get("drive_extra") or []:
        if isinstance(item, dict):
            writer.writerow([
                "drive_extra",
                str(item.get("path") or ""),
                "",
                "" if item.get("size") is None else str(item.get("size")),
                f"account={item.get('account_name') or ''};网盘存在但未入缓存",
            ])
    for item in report.get("size_mismatch") or []:
        if isinstance(item, dict):
            writer.writerow([
                "size_mismatch",
                str(item.get("path") or ""),
                "" if item.get("db_size") is None else str(item.get("db_size")),
                "" if item.get("drive_size") is None else str(item.get("drive_size")),
                f"account={item.get('account_name') or ''};delta={item.get('delta', 0)}",
            ])
    for p in report.get("missing_strm") or []:
        writer.writerow(["missing_strm", str(p), "", "", "缓存应有但本地缺 .strm"])
    for p in report.get("orphan_strm") or []:
        writer.writerow(["orphan_strm", str(p), "", "", "本地多余孤儿 .strm"])

    return buf.getvalue()


def repair_three_way_reconcile(
    db: Session,
    *,
    action: str,
) -> dict[str, Any]:
    """一键修复三方差集：
    - generate_missing_strm: 增量补生成缺失 .strm（绝不删除已有文件）
    - trash_orphans: 将孤儿 .strm 安全移入 .trash/ 回收区
    - refresh_targets: 触发全部启用外部媒体库目标刷新
    """
    act = str(action or "").strip().lower()

    with task_heartbeat.start_task(
        f"reconcile_repair:{act}",
        kind="reconcile",
        module="dl302_strm",
        action=f"reconcile:{act}",
        name=f"三方差集修复（{act}）",
        stage=act,
        timeout_seconds=600.0,
    ):
        if act == "generate_missing_strm":
            res = dl302_strm.run_strm_sync(db, mode="incremental", refresh_first=False, trigger="three_way_repair")
            return {"ok": bool(res.get("ok", True)), "action": act, "message": res.get("message") or "已补生成缺失 STRM", "detail": res}
        if act == "trash_orphans":
            res = dl302_strm.reconcile_orphan_strm_files(db, dry_run=False, trigger="three_way_repair")
            return {"ok": bool(res.get("ok", True)), "action": act, "message": res.get("message") or "孤儿 STRM 已移入 .trash/", "detail": res}
        if act == "refresh_targets":
            from app.db.session import session_from_db
            with session_from_db(db, auto_commit=False) as read:
                targets = list(media_refresh.iter_enabled_targets(read))
            if not targets:
                return {"ok": False, "action": act, "message": "当前未配置已启用的外部媒体库目标（Emby / Plex / 飞牛）", "detail": {"success": 0, "failed": 0}}
            res = media_refresh.refresh_all_enabled(db, paths=None, trigger="manual")
            msg = f"外部媒体库刷新完成：成功 {res.get('success', 0)} / 失败 {res.get('failed', 0)}"
            return {"ok": bool(res.get("ok")), "action": act, "message": msg, "detail": res}
        raise ValueError(f"不支持的修复动作: {action}")
