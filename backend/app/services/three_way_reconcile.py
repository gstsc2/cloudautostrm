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

from app.core.settings import settings
from app.db.session import SessionLocal, session_scope
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_post import MediaRefreshLog
from app.services import dl302_strm, operation_logs, task_heartbeat
from app.services.drive_account_lsdir_cache import (
    _bool_is_dir,
    _join_full_path,
    _normalize_parent_path,
    _pick_fid,
    _pick_name,
    _pick_size,
)
from app.services.drive_account_lsdir_scan import (
    _extract_listing_items,
    _resolve_dir_fid,
    _wait_for_account_rate_limit,
)
from app.services.media_post import refresh as media_refresh

logger = logging.getLogger(__name__)

_JOB_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_JOB_ORDER: deque[str] = deque(maxlen=20)
_LATEST_DRIVE_SCAN_REPORT: dict[str, Any] | None = None

# F-M12: 外部未纳管 .strm 归属校验有界 LRU 缓存，按 (root, rel_posix, prefix_url, mtime_ns, size) 缓存避免每次对账重读 3w+ 外部文件
_OWNED_EXT_CACHE_LOCK = threading.Lock()
_OWNED_EXT_CACHE: OrderedDict[tuple[str, str, str, int, int], bool] = OrderedDict()
_OWNED_EXT_CACHE_MAX = 100_000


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


def _snapshot_reconcile_db_inputs(db: Session) -> dict[str, Any]:
    """短会话一次性读取配置、流式预期路径键（零 URL/HMAC 构造）与媒体库目标水位，随后立即释放 DB 连接。"""
    from app.services.dl302_strm_parts.streaming_writer import collect_strm_safe_keys

    config = dl302_strm.load_effective_strm_config(db)
    strm_enabled = bool(config.get("strm_enabled"))
    root_dir = str(config.get("strm_root_dir") or "/strm")
    accounts = dl302_strm.list_strm_source_accounts(db)
    effective_mode = str(config.get("strm_mode") or "auto")
    raw_prefix_url = str(config.get("strm_prefix_url") or "").strip()

    expected_set: set[str] = set()
    if strm_enabled and raw_prefix_url:
        raw_keys = collect_strm_safe_keys(
            db,
            accounts,
            config,
            mode=effective_mode,
            include_staging=False,
        )
        expected_set = {unicodedata.normalize("NFC", k) for k in raw_keys if k}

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
        "source_accounts_count": len(accounts),
        "target_snapshots": target_snapshots,
    }


def build_three_way_reconcile(db: Session | None = None, *, sample_limit: int = 80) -> dict[str, Any]:
    """只读三方差集对账（默认同步快速模式，零长 DB 会话、跳过冗余 URL/HMAC 签名、缓存外部文件归属判定）：
    - A 侧：当前网盘目录缓存（drive_account_lsdir_cache）推导出的应有 .strm 集合；
    - B 侧：本地 STRM 根目录实际存在的 .strm 文件集合（排除 .trash/）；
    - C 侧：已启用外部媒体库目标（Emby/Plex/飞牛）最近一次成功刷新时间 vs B 侧文件修改时间。
    """
    lim = max(10, min(5000, int(sample_limit or 80)))

    # --- Phase A & C (DB 短会话快照，磁盘遍历前释放连接) ---
    if db is not None:
        snap = _snapshot_reconcile_db_inputs(db)
    else:
        with session_scope(auto_commit=False) as rdb:
            snap = _snapshot_reconcile_db_inputs(rdb)

    strm_enabled: bool = bool(snap["strm_enabled"])
    root_dir: str = str(snap["root_dir"])
    root = Path(root_dir).resolve()
    effective_mode: str = str(snap["effective_mode"])
    prefix_url: str = str(snap["prefix_url"])
    expected_set: set[str] = snap["expected_set"]
    source_accounts_count: int = int(snap["source_accounts_count"])
    target_snapshots: list[dict[str, Any]] = snap["target_snapshots"]

    # --- B 侧：本地磁盘实有 STRM（含 mtime，并对齐 STAGING-B2 排除外部非 /dl2/ 归属文件 + 按 mtime_ns/size 缓存） ---
    norm_mode = dl302_strm._normalize_strm_mode(effective_mode)
    manifest_path = root / f"{dl302_strm._MANIFEST_PREFIX}{norm_mode}.json"
    _has_manifest, loaded_manifest = dl302_strm._load_manifest_with_state(manifest_path)
    manifest_files = {unicodedata.normalize("NFC", p) for p in loaded_manifest}

    disk_map: dict[str, float] = {}
    skipped_unmanaged_external = 0
    if root.exists() and root.is_dir():
        for abs_path, rel_posix in dl302_strm._iter_safe_strm_files(root):
            if rel_posix.startswith(".trash/") or "/.trash/" in rel_posix:
                continue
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
    orphan_strm = sorted(disk_set - expected_set)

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

    all_enabled = list(
        db.scalars(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.id.asc())
        ).all()
    )
    active_ids = {int(a.id) for a in dl302_strm.list_strm_source_accounts(db)}

    for acc in all_enabled:
        acc_id = int(acc.id)
        acc_name = str(acc.name or f"account-{acc_id}")
        if str(getattr(acc, "runtime_status", "") or "") != "active":
            skipped_accounts.append({"account_name": acc_name, "reason": f"inactive:{acc.runtime_status or 'unknown'}"})
            continue
        if acc_id not in active_ids:
            supported, reason = dl302_strm.account_supports_strm_302(acc)
            if not supported:
                skipped_accounts.append({"account_name": acc_name, "reason": reason or "token_missing"})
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
                select(
                    DriveAccountLsdirCache.id,
                    DriveAccountLsdirCache.full_path,
                    DriveAccountLsdirCache.size,
                )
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


def _scan_account_live_readonly(
    spec: dict[str, Any],
    *,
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
            drive_type,
            runtime_cookie,
            config=spec.get("runtime_config"),
            account_name=acc_name,
        )
    if adapter is None:
        raise RuntimeError("adapter_create_failed")
    if not getattr(adapter, "is_active", False):
        ok = adapter.init()
        if not ok:
            raise RuntimeError("adapter_init_failed")

    live_files: dict[str, int | None] = {}
    scanned_dirs = 0
    scanned_files = 0
    visited: set[tuple[str, str]] = set()
    queue: deque[tuple[str, str]] = deque()

    for bp in base_paths:
        fid = _resolve_dir_fid(adapter, bp)
        if not fid:
            continue
        queue.append((str(fid), bp))

    while queue:
        dir_fid, dir_path = queue.popleft()
        visit_key = (dir_fid, dir_path)
        if visit_key in visited:
            continue
        visited.add(visit_key)
        _wait_for_account_rate_limit(acc_id, rate_limit)
        listing = adapter.ls_dir(dir_fid, max_items=0) or {}
        raw_items = _extract_listing_items("ls_dir", listing)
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
    adapter_factory: Callable[[str, str, str], Any] | None = None,
) -> dict[str, Any]:
    """执行含网盘实时扫描的完整三方差集对账（事务外做网络 I/O，只读不删）。"""
    global _LATEST_DRIVE_SCAN_REPORT
    started = time.monotonic()
    lim = max(10, min(5000, int(limit or 500)))

    # 阶段 1：短只读事务读取账号配置与 DB 缓存快照，随后立刻释放会话
    if db is not None:
        eligible_specs, skipped_accounts = _collect_scan_inputs(db)
        try:
            db.commit()
        except Exception as _exc:
            logger.warning("handled exception at services/three_way_reconcile.py:328: %s", _exc)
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
                spec,
                adapter_factory=adapter_factory,
                progress_cb=_on_prog,
            )
            scanned_accounts += 1
            total_dirs += d_cnt
            total_files += f_cnt
        except Exception as exc:
            logger.warning("F-070 网盘实时扫描跳过账号 account=%s err=%s", acc_name, exc)
            skipped_accounts.append({"account_name": acc_name, "reason": str(exc)[:160]})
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
        sess.commit()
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

    with _JOB_LOCK:
        _LATEST_DRIVE_SCAN_REPORT = full_report
    return report


def _update_job(job_id: str, **patch: Any) -> None:
    with _JOB_LOCK:
        cur = _JOBS.get(job_id)
        if cur is not None:
            cur.update(patch)


def _drive_scan_worker(job_id: str, limit: int) -> None:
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
            report = run_three_way_drive_scan_sync(None, limit=limit, job_id=job_id, hb=hb)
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
    except Exception as exc:
        logger.warning("F-070 后台三方对账任务失败 job_id=%s err=%s", job_id, exc, exc_info=True)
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
                    summary=f"三方对账失败：{exc}",
                    error_message=str(exc),
                )
                edb.commit()
        except Exception as _exc:
            logger.warning("handled exception at services/three_way_reconcile.py:533: %s", _exc)
        _update_job(
            job_id,
            status="failed",
            finished_at=datetime.now(timezone.utc).isoformat(),
            error=str(exc),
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

    background_job_manager.submit(
        "three_way_reconcile",
        lambda _ctx: _drive_scan_worker(job_id, lim),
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
            targets = list(media_refresh.iter_enabled_targets(db))
            if not targets:
                return {"ok": False, "action": act, "message": "当前未配置已启用的外部媒体库目标（Emby / Plex / 飞牛）", "detail": {"success": 0, "failed": 0}}
            res = media_refresh.refresh_all_enabled(db, paths=None, trigger="manual")
            db.commit()
            msg = f"外部媒体库刷新完成：成功 {res.get('success', 0)} / 失败 {res.get('failed', 0)}"
            return {"ok": bool(res.get("ok")), "action": act, "message": msg, "detail": res}
        raise ValueError(f"不支持的修复动作: {action}")
