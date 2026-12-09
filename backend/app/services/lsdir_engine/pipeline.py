"""v2.46.1: 分网盘扫盘并发拉取波次与单写者攒批落库管道。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
import logging
import threading
import time
from typing import Any, Callable

from app.db.session import SessionLocal
from app.extensions.runtime.drive_op import (
    PRIORITY_BACKGROUND,
    PriorityDrivePacer,
    ProtocolDriftError,
    account_health_gatekeeper,
    bypass_adapter_throttle,
    is_115_risk_dir_name,
)
from app.services.account_write_coordinator import (
    find_overlapping_active_writes,
    get_write_epoch,
)
from app.services.drive_account_lsdir_cache import (
    _delete_drive_account_lsdir_cache_descendants_by_path,
    delete_drive_account_lsdir_cache_by_path,
    normalize_lsdir_items,
    upsert_drive_account_lsdir_items,
)
from app.services.drive_accounts import utc_naive_now

logger = logging.getLogger(__name__)


@dataclass
class PendingDirPersist:
    parent_fid: str
    parent_path: str
    raw_items: list[dict[str, Any]]
    scanned_at: datetime
    spec: Any
    visited_key: tuple[str, bool]


@dataclass
class DirFetchOutcome:
    parent_fid: str
    spec: Any
    visited_key: tuple[str, bool]
    raw_items: list[dict[str, Any]] | None = None
    scanned_at: datetime | None = None
    aba_stale: bool = False
    paused: bool = False
    error: Exception | None = None
    risk_dir_names: tuple[str, ...] = ()


class DirBatchBuffer:
    """单账号唯一写者攒批缓冲区：将多个目录合并为单次 MySQL/SQLite 事务提交，降 15×~20× IOPS。"""

    def __init__(self, *, max_dirs: int = 16, max_items: int = 800) -> None:
        self.max_dirs = max(1, int(max_dirs))
        self.max_items = max(50, int(max_items))
        self._items: list[PendingDirPersist] = []
        self._total_rows = 0

    def add(self, entry: PendingDirPersist) -> None:
        self._items.append(entry)
        self._total_rows += len(entry.raw_items)

    def should_flush(self) -> bool:
        return len(self._items) >= self.max_dirs or self._total_rows >= self.max_items

    def __len__(self) -> int:
        return len(self._items)

    def pop_all(self) -> list[PendingDirPersist]:
        out = self._items
        self._items = []
        self._total_rows = 0
        return out


def persist_dir_batch_in_single_tx(
    *,
    account_id: int,
    drive_type: str,
    entries: list[PendingDirPersist],
    enable_mtime_prune: bool = False,
    acc_write_key: str = "",
    pruned_paths_out: set[str] | None = None,
    force_empty_overwrite: bool = False,
    cliff_frozen_out: list[tuple[PendingDirPersist, int]] | None = None,
) -> list[tuple[PendingDirPersist, list[dict[str, Any]]]]:
    """在单一短事务内批量落盘多个目录结果，失败整批回滚以保持断点强一致。

    v2.48.0: 当 `enable_mtime_prune=True` 且网盘属于可靠目录时间戳白名单时，
    先在 upsert 覆盖前批量抓取子目录旧 `updated_at_remote` 快照，再将未变动可剪枝子树写入 `pruned_paths_out`。
    v2.58.0: 对返回 0 条的目录执行非空大目录归零断崖保护（`cliff_guard`），命中时冻结不清空缓存并记入 `cliff_frozen_out`。
    """
    if not entries:
        return []
    from app.services.lsdir_engine.cliff_guard import has_valid_listing_item_keys, should_freeze_cliff_drop
    from app.services.lsdir_engine.mtime_prune import (
        select_prunable_child_paths,
        snapshot_existing_child_dir_mtimes,
        supports_mtime_prune,
    )

    do_prune = bool(enable_mtime_prune and pruned_paths_out is not None and supports_mtime_prune(drive_type))
    with SessionLocal() as db:
        try:
            pre_snapshot: dict[str, tuple[int | None, bool]] = {}
            if do_prune:
                pre_snapshot = snapshot_existing_child_dir_mtimes(
                    db,
                    account_id=int(account_id),
                    parent_fids=[str(e.parent_fid) for e in entries if e.spec.recursive],
                )
            out: list[tuple[PendingDirPersist, list[dict[str, Any]]]] = []
            # F-M07: 事务内暂存 local_frozen/local_pruned，仅在 db.commit() 成功后合并到调用方集合，避免锁重试重复追加
            local_frozen: list[tuple[PendingDirPersist, int]] = []
            local_pruned: set[str] = set()
            for entry in entries:
                # F-B03: 落盘前先归一化，拦截非空列表因字段改版归零（item_schema_drift）并按有效条目数判归零断崖
                normalized_items = normalize_lsdir_items(entry.parent_path, entry.raw_items)
                if entry.raw_items and (
                    not normalized_items
                    or not any(isinstance(it, dict) and has_valid_listing_item_keys(it) for it in entry.raw_items)
                ):
                    raise ProtocolDriftError(
                        f"ls_dir protocol_drift: all {len(entry.raw_items)} items dropped after normalization at {entry.parent_path}",
                        drive_type=str(drive_type or ""),
                        reason="item_schema_drift",
                    )
                if not normalized_items:
                    frozen, existing_cnt = should_freeze_cliff_drop(
                        db,
                        account_id=int(account_id),
                        parent_fid=str(entry.parent_fid),
                        parent_path=entry.parent_path,
                        incoming_count=len(normalized_items),
                        force_empty_overwrite=bool(force_empty_overwrite),
                    )
                    if frozen:
                        local_frozen.append((entry, existing_cnt))
                        logger.warning(
                            "lsdir cliff-drop guard froze empty overwrite account_id=%s drive_type=%s path=%s existing_cached=%s",
                            account_id,
                            drive_type,
                            entry.parent_path,
                            existing_cnt,
                        )
                        continue
                items_out = upsert_drive_account_lsdir_items(
                    db,
                    account_id=int(account_id),
                    drive_type=str(drive_type or ""),
                    parent_fid=str(entry.parent_fid),
                    parent_path=entry.parent_path,
                    items=entry.raw_items,
                    scanned_at=entry.scanned_at,
                )
                if entry.parent_path != "/" and not items_out:
                    _delete_drive_account_lsdir_cache_descendants_by_path(
                        db,
                        account_id=int(account_id),
                        full_path=entry.parent_path,
                    )
                    delete_drive_account_lsdir_cache_by_path(
                        db,
                        account_id=int(account_id),
                        full_path=entry.parent_path,
                    )
                if do_prune and entry.spec.recursive and pruned_paths_out is not None:
                    local_pruned.update(
                        select_prunable_child_paths(
                            items_out,
                            pre_snapshot=pre_snapshot,
                            acc_write_key=acc_write_key,
                        )
                    )
                out.append((entry, items_out))
            db.commit()
            if cliff_frozen_out is not None and local_frozen:
                cliff_frozen_out.extend(local_frozen)
            if pruned_paths_out is not None and local_pruned:
                pruned_paths_out.update(local_pruned)
            return out
        except Exception:
            db.rollback()
            raise


def _wait_cooldown_cancellable(
    health_key: str,
    *,
    is_paused: Callable[[], bool],
) -> bool:
    while True:
        if is_paused():
            return False
        rem = account_health_gatekeeper.get_cooldown_remaining(health_key)
        if rem <= 0:
            return True
        time.sleep(min(0.25, rem))


def fetch_dir_once(
    *,
    adapter: Any,
    drive_type: str,
    parent_fid: str,
    spec: Any,
    visited_key: tuple[str, bool],
    pacer: PriorityDrivePacer,
    health_key: str,
    acc_write_key: str,
    cancel_event: threading.Event | None,
    is_paused: Callable[[], bool],
    extract_items_fn: Callable[[str, Any], list[dict[str, Any]]],
    testing_fast: bool = False,
) -> DirFetchOutcome:
    """拉取单个目录并执行 ABA 与 115 `**` 风控目录检测（统一走单层非阻塞令牌桶，绝不叠睡）。"""
    if is_paused():
        return DirFetchOutcome(parent_fid=parent_fid, spec=spec, visited_key=visited_key, paused=True)
    if not testing_fast and not _wait_cooldown_cancellable(health_key, is_paused=is_paused):
        return DirFetchOutcome(parent_fid=parent_fid, spec=spec, visited_key=visited_key, paused=True)
    if not testing_fast:
        if not pacer.acquire(priority=PRIORITY_BACKGROUND, cancel_event=cancel_event):
            return DirFetchOutcome(parent_fid=parent_fid, spec=spec, visited_key=visited_key, paused=True)
        if is_paused():
            return DirFetchOutcome(parent_fid=parent_fid, spec=spec, visited_key=visited_key, paused=True)

    parent_path = str(spec.full_path)
    try:
        epoch_before = get_write_epoch(acc_write_key, parent_path) if acc_write_key else 0
        with bypass_adapter_throttle():
            listing = adapter.ls_dir(str(parent_fid), max_items=0) or {}
        try:
            from app.extensions.runtime.drive_op import infer_adapter_channel

            raw_items = extract_items_fn(
                "ls_dir",
                listing,
                drive_type=str(drive_type or ""),
                channel=infer_adapter_channel(adapter, None),
            )
        except TypeError:
            raw_items = extract_items_fn("ls_dir", listing)
        if acc_write_key and (
            get_write_epoch(acc_write_key, parent_path) != epoch_before
            or bool(find_overlapping_active_writes(acc_write_key, parent_path))
        ):
            return DirFetchOutcome(
                parent_fid=parent_fid,
                spec=spec,
                visited_key=visited_key,
                aba_stale=True,
            )

        # v2.46.1: 115 `**` 风控目录识别——自动剔除不入子队列，交上层硬锁禁删孤儿
        risk_names: list[str] = []
        if str(drive_type or "").strip().lower() == "115":
            filtered: list[dict[str, Any]] = []
            for raw in raw_items:
                is_dir_flag = bool(raw.get("dir") or raw.get("is_dir") or raw.get("isFolder"))
                raw_name = str(raw.get("file_name") or raw.get("name") or "").strip()
                if is_dir_flag and is_115_risk_dir_name(raw_name):
                    risk_names.append(raw_name)
                    continue
                filtered.append(raw)
            raw_items = filtered

        pacer.record_success()
        account_health_gatekeeper.record_success(health_key)
        return DirFetchOutcome(
            parent_fid=parent_fid,
            spec=spec,
            visited_key=visited_key,
            raw_items=raw_items,
            scanned_at=utc_naive_now(),
            risk_dir_names=tuple(risk_names),
        )
    except Exception as exc:
        return DirFetchOutcome(
            parent_fid=parent_fid,
            spec=spec,
            visited_key=visited_key,
            error=exc,
        )


def fetch_dir_wave(
    wave: list[tuple[str, Any, tuple[str, bool]]],
    *,
    concurrency: int,
    adapter: Any,
    drive_type: str,
    pacer: PriorityDrivePacer,
    health_key: str,
    acc_write_key: str,
    cancel_event: threading.Event | None,
    is_paused: Callable[[], bool],
    extract_items_fn: Callable[[str, Any], list[dict[str, Any]]],
    testing_fast: bool = False,
) -> list[DirFetchOutcome]:
    """按网盘专属并发度并行拉取一波目录（单并发盘零线程池开销，多并发盘共享令牌桶平滑并发）。"""
    if not wave:
        return []
    eff_conc = max(1, int(concurrency))
    if eff_conc == 1 or len(wave) == 1:
        return [
            fetch_dir_once(
                adapter=adapter,
                drive_type=drive_type,
                parent_fid=pfid,
                spec=sp,
                visited_key=vk,
                pacer=pacer,
                health_key=health_key,
                acc_write_key=acc_write_key,
                cancel_event=cancel_event,
                is_paused=is_paused,
                extract_items_fn=extract_items_fn,
                testing_fast=testing_fast,
            )
            for pfid, sp, vk in wave
        ]

    with ThreadPoolExecutor(max_workers=min(eff_conc, len(wave)), thread_name_prefix="lsdir-wave") as pool:
        futures = [
            pool.submit(
                fetch_dir_once,
                adapter=adapter,
                drive_type=drive_type,
                parent_fid=pfid,
                spec=sp,
                visited_key=vk,
                pacer=pacer,
                health_key=health_key,
                acc_write_key=acc_write_key,
                cancel_event=cancel_event,
                is_paused=is_paused,
                extract_items_fn=extract_items_fn,
                testing_fast=testing_fast,
            )
            for pfid, sp, vk in wave
        ]
        return [fut.result() for fut in futures]
