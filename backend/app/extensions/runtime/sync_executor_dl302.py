from __future__ import annotations

import json
import logging
import os
import posixpath
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session
from treelib import Tree

from app.core.errors import ApiError, bad_request
from app.core.settings import settings
from app.db.session import SessionLocal, is_lock_error
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.plugin_hooks import PluginHookRunner
from app.extensions.runtime.sync_executor_post_delete import NativeSyncBatch, after_target_refresh
from app.extensions.runtime.sync_openlist_delete_guard import check_netdisk_roots, netdisk_paths_overlap, same_netdisk_account
from app.extensions.runtime.sync_plugin_loader import sync_sync_plugin_definitions
from app.extensions.runtime.sync_plugin_registry import SyncPluginRegistry
from app.services.sync_plugin_legacy_migration import disabled_media_kinds, sync_task_addition
from app.models.sync_execution import SyncExecution
from app.models.sync_execution_file import SyncExecutionFile
from app.models.sync_task import SyncTask
from app.models.sync_task_lock import SyncTaskLock
from app.services.account_write_coordinator import (
    acquire_account_write,
    mark_account_write_epoch,
    normalize_account_key,
)
from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths, scan_is_complete
from app.services.notifications.sync_notify import send_sync_execution_notification
from app.services.media_parser.types import VIDEO_EXTS as _VIDEO_EXTS_SYNC
from app.services.sync_tasks import (
    get_netdisk_sync_base_path,
    is_path_within_base,
    local_sync_root,
    validate_netdisk_sync_account,
)

logger = logging.getLogger(__name__)
_NATIVE_SYNC_DST_DRIVES = ("cloud189", "115", "cloud139")


def _normalize_fake_ext(raw: str | None) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    if not s.startswith("."):
        s = "." + s
    if len(s) > 12 or "/" in s or "\\" in s or ".." in s:
        return ""
    return s


def _is_video_filename(name: str) -> bool:
    _, ext = posixpath.splitext(str(name or "").lower())
    return ext in _VIDEO_EXTS_SYNC


def apply_fake_ext(name: str, fake_ext: str) -> str:
    ext = _normalize_fake_ext(fake_ext)
    if not ext or not _is_video_filename(name):
        return name
    if name.lower().endswith(ext):
        return name
    return f"{name}{ext}"


def _wrap_wash_stream(chunks, pad_bytes: bytes):
    """在视频流尾部追加无害随机填充字节，彻底改写 MD5/SHA1 绕开网盘秒传哈希屏蔽。"""
    for chunk in chunks:
        if chunk:
            yield chunk
    if pad_bytes:
        yield pad_bytes


def match_only_paths(rel: str, full_dst: str, only_paths: tuple[str, ...]) -> bool:
    if not only_paths:
        return True
    norm_rel = str(rel or "").strip("/")
    norm_dst = str(full_dst or "").strip("/")
    for target in only_paths:
        cand = str(target or "").strip("/")
        if not cand:
            continue
        if cand == norm_rel or cand == norm_dst or norm_dst.endswith("/" + cand) or cand.endswith("/" + norm_rel):
            return True
    return False


# 兼容旧私有符号别名
_apply_fake_ext = apply_fake_ext
_match_only_paths = match_only_paths


@dataclass(frozen=True, slots=True)
class Dl302Endpoint:
    type: str
    path: str
    drive_type: str
    account_name: str
    account_id: int | None = None
    base_path: str | None = None


@dataclass(frozen=True, slots=True)
class Dl302Strategy:
    overwrite: bool
    force_refresh: bool
    concurrency: int
    auto_wash: bool = True
    delete_source_after_sync: bool = False
    fake_ext: str = ""
    force_wash_md5: bool = False
    only_paths: tuple[str, ...] = ()


from app.services.transfer_pipeline_common import (
    SyncCancelChecker as _CancelChecker,
    SyncCancelled,
    lock_retry_sleep_seconds,
    read_with_short_session,
    write_sync_logs_v2_safe,
    write_with_short_session,
)


class Dl302SyncExecutor:
    _sync_file_rows_chunk_size = 100
    _sqlite_write_attempts = 6
    _sqlite_write_backoff_seconds = 0.05
    _sqlite_write_max_backoff_seconds = 0.5

    def __init__(self, db: Session | None):
        self.db = db

    @staticmethod
    def _read_with_session(loader):
        return read_with_short_session(loader)

    @classmethod
    def _lock_retry_sleep_seconds(cls, attempt: int) -> float:
        return lock_retry_sleep_seconds(
            attempt,
            base_backoff_s=float(cls._sqlite_write_backoff_seconds or 0.0),
            max_backoff_s=float(cls._sqlite_write_max_backoff_seconds or 0.0),
        )

    @classmethod
    def _write_with_session(cls, writer):
        return write_with_short_session(
            writer,
            attempts=int(cls._sqlite_write_attempts or 1),
            base_backoff_s=float(cls._sqlite_write_backoff_seconds or 0.0),
            max_backoff_s=float(cls._sqlite_write_max_backoff_seconds or 0.0),
        )

    def run_sync_task(
        self,
        task: SyncTask,
        *,
        log: ExecutionLog | None = None,
        strategy_override: dict[str, Any] | None = None,
    ) -> SyncExecution:
        # P2-2 (M-24): 入口即快照全部 task 标量属性，彻底杜绝后续跨短事务触发 DetachedInstanceError
        from types import SimpleNamespace

        task_snap = SimpleNamespace(
            id=int(getattr(task, "id", 0) or 0),
            uid=str(getattr(task, "uid", "") or ""),
            name=str(getattr(task, "name", "") or ""),
            enabled=bool(getattr(task, "enabled", True)),
            mode=str(getattr(task, "mode", "one_way") or "one_way"),
            source_type=str(getattr(task, "source_type", "") or ""),
            source_path=str(getattr(task, "source_path", "") or ""),
            source_account_id=getattr(task, "source_account_id", None),
            target_type=str(getattr(task, "target_type", "") or ""),
            target_path=str(getattr(task, "target_path", "") or ""),
            target_account_id=getattr(task, "target_account_id", None),
            strategy_json=getattr(task, "strategy_json", None),
            addition_json=getattr(task, "addition_json", None),
        )
        task = task_snap
        if not bool(task.enabled):
            raise bad_request("SYNC_TASK_DISABLED", "同步任务已禁用")
        from app.services.backup_restore_parts.generational_state import assert_external_writes_enabled

        assert_external_writes_enabled("跨盘同步")

        log = log or ExecutionLog()
        log.set_stage("start")
        if not log.lines:
            log.section("同步开始")
            log.line(f"执行时间: {log.started_at.strftime('%Y-%m-%d %H:%M:%S')}")
            log.line(f"任务名称: {str(getattr(task, 'name', '') or '')}")
            log.line("")

        source = self._build_endpoint(task, side="source")
        target = self._build_endpoint(task, side="target")
        check_netdisk_roots(source, target)
        if "openlist" in {source.type, target.type}:
            raise bad_request("SYNC_ENDPOINT_COMBO_INVALID", "暂不支持网盘与 OpenList 混合同步")

        strategy = self._load_strategy(task, override=strategy_override)
        conflict_policy = "overwrite" if strategy.overwrite else "skip"

        task_id = int(getattr(task, "id", 0) or 0)
        lock_owner = f"{os.getpid()}:{threading.get_ident()}"
        try:
            lock_now = datetime.now(timezone.utc).replace(tzinfo=None)
            self._write_with_session(lambda db: db.add(SyncTaskLock(sync_task_id=task_id, locked_at=lock_now, owner=lock_owner)))
        except IntegrityError:
            raise ApiError(code="SYNC_TASK_RUNNING", message="同步任务正在执行", http_status=409, detail=str(task_id))

        def _release_lock() -> None:
            try:
                self._write_with_session(lambda db: db.execute(delete(SyncTaskLock).where(SyncTaskLock.sync_task_id == task_id)))
            except Exception as lock_exc:
                logger.debug("release SyncTaskLock ignored task_id=%s err=%s", task_id, lock_exc)

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        initial_stats: dict[str, Any] = {
            "execution_id": 0,
            "total_files": 0,
            "done_files": 0,
            "copied_files": 0,
            "deleted_files": 0,
            "skipped_files": 0,
            "failed_files": 0,
            "total_bytes": 0,
            "done_bytes": 0,
            "dl302_task_id": None,
            "recent_events": [],
            "log_version": 0,
        }
        execution = SyncExecution(
            sync_task_id=task_id,
            status="running",
            stage=log.stage,
            started_at=now,
            created_at=now,
            heartbeat_at=now,
            stats_json=json.dumps(initial_stats, ensure_ascii=False),
        )
        try:
            def _create_execution(db: Session) -> None:
                db.add(execution)
                db.flush()
                db.expunge(execution)

            self._write_with_session(_create_execution)
        except Exception:
            _release_lock()
            raise

        initial_stats["execution_id"] = int(execution.id)
        log.max_lines = max(0, int(getattr(settings, "sync_run_log_db_max_lines", 2000) or 0))
        log.head_keep = max(0, int(getattr(settings, "sync_run_log_db_head_lines", 200) or 0))
        cancel_checker = _CancelChecker(int(execution.id))
        last_stats: dict[str, Any] = dict(initial_stats)
        cached_items: list[Any] = []
        last_persisted_log_version = -1

        def _run_log_if_changed() -> str | None:
            nonlocal last_persisted_log_version
            if int(log.version) == last_persisted_log_version:
                return None
            last_persisted_log_version = int(log.version)
            return log.render()

        def persist_execution_state(*, stats_payload: dict[str, Any] | None = None, message: str | None = None) -> None:
            nonlocal last_stats
            values: dict[str, Any] = {
                "stage": log.stage,
                "heartbeat_at": datetime.now(timezone.utc).replace(tzinfo=None),
            }
            rendered = _run_log_if_changed()
            if rendered is not None:
                values["run_log"] = rendered
            if stats_payload is not None:
                stats_payload = dict(stats_payload)
                stats_payload["log_version"] = int(log.version)
                last_stats = dict(stats_payload)
                values["stats_json"] = json.dumps(stats_payload, ensure_ascii=False)
            if message is not None:
                values["message"] = str(message)
            self._write_with_session(
                lambda db: db.execute(update(SyncExecution).where(SyncExecution.id == int(execution.id)).values(**values))
            )

        try:
            persist_execution_state(stats_payload=initial_stats)
            self._emit_progress(log, initial_stats)
            cancel_checker.raise_if_cancelled()
            self._refresh_netdisk_endpoints_if_needed(
                source=source,
                target=target,
                strategy=strategy,
                log=log,
                cancel_checker=cancel_checker,
                persist_state=lambda: persist_execution_state(stats_payload=last_stats),
                overwrite=strategy.overwrite,
            )
            # D-37 / D-38 / v2.41.0: 网盘到网盘同步走纯 Python 原生跨盘引擎（支持目标 cloud189 / 115 / cloud139）；
            # 不支持的目标盘或旧版遗留 local ↔ netdisk 任务明确抛出 SYNC_BACKEND_UNAVAILABLE (400)，
            # 彻底消除内置 Go dl302 移除后的 500 RuntimeError。
            if source.type == "netdisk" and target.type == "netdisk":
                if target.drive_type not in _NATIVE_SYNC_DST_DRIVES:
                    raise ApiError(
                        code="SYNC_BACKEND_UNAVAILABLE",
                        http_status=400,
                        message=(
                            f"纯 Python 原生跨盘同步当前支持目标为天翼云盘（cloud189）、115 网盘（115）与移动 139（cloud139），"
                            f"暂不支持原生直写 {target.drive_type or '未知'}；如需写入夸克/UC 等其他网盘，请将两端改选为 OpenList"
                        ),
                    )
                batch = NativeSyncBatch(task_id, source, target, strategy.fake_ext,
                                        skip_media_kinds=disabled_media_kinds(sync_task_addition(task.addition_json)))
                try:
                    native_stats, cached_items = self._run_native_netdisk_sync(
                        execution_id=int(execution.id), source=source, target=target, strategy=strategy,
                        task_mode=task.mode, log=log, cancel_checker=cancel_checker, initial_stats=initial_stats,
                        persist_execution_state=persist_execution_state, records=cached_items,
                    )
                finally:
                    batch.finish(self, cached_items, log)
                batch.report(native_stats, log)
                native_stats["active_files"] = {}
                last_stats = dict(native_stats)
                log.set_stage("done")
                log.section("同步完成")
                log.line(
                    f"完成(native): items={int(native_stats.get('done_files', 0))}/{int(native_stats.get('total_files', 0))} "
                    f"copied={int(native_stats.get('copied_files', 0))} skipped={int(native_stats.get('skipped_files', 0))} "
                    f"failed={int(native_stats.get('failed_files', 0))}"
                )
                execution.status = "success" if int(native_stats.get("failed_files", 0)) == 0 else "failed"
                execution.message = "success" if execution.status == "success" else f"部分文件同步失败（failed={native_stats.get('failed_files', 0)}）"
                if execution.status == "success":
                    try:
                        self._run_sync_plugins(
                            task=task,
                            source=source,
                            target=target,
                            strategy=strategy,
                            execution_id=int(execution.id),
                            stats=native_stats,
                            log=log,
                        )
                    finally:
                        log.set_stage("done")
                execution.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
                execution.stage = log.stage
                native_stats["log_version"] = int(log.version)
                execution.stats_json = json.dumps(native_stats, ensure_ascii=False)
                execution.run_log = log.render()
                execution.heartbeat_at = datetime.now(timezone.utc).replace(tzinfo=None)
                self._write_with_session(lambda db: db.merge(execution))
                self._write_sync_logs_v2_safe(int(execution.id), execution.run_log)
                _release_lock()
                with SessionLocal() as ndb:
                    send_sync_execution_notification(ndb, ndb.get(SyncTask, task_id), ndb.get(SyncExecution, int(execution.id)))
                return execution

            if "local" in (source.type, target.type) and "netdisk" in (source.type, target.type):
                raise ApiError(
                    code="SYNC_BACKEND_UNAVAILABLE",
                    http_status=400,
                    message=(
                        "当前纯 Python 同步引擎暂不支持「本地 ↔ 原生网盘」直连同步（旧版内置 Go dl302 已移除）；"
                        "如需本地与网盘互传，请将网盘端改选为「OpenList」并在跨盘同步页右上角配置 OpenList 地址"
                    ),
                )

            raise ApiError(
                code="SYNC_BACKEND_UNAVAILABLE",
                http_status=400,
                message=(
                    f"当前纯 Python 同步引擎仅支持网盘间原生跨盘同步（source={source.type}, target={target.type}），"
                    "旧版内置 Go dl302 已移除"
                ),
            )
        except SyncCancelled as exc:
            message = str(getattr(exc, "message", None) or str(exc) or "cancelled").strip() or "cancelled"
            self._mark_inflight_rows_aborted(int(execution.id))
            log.set_stage("aborted")
            log.section("已停止")
            log.line(message)
            try:
                aborted_items = list(cached_items)
                self._sync_file_rows(int(execution.id), aborted_items, active_only=False)
                self._mark_inflight_rows_aborted(int(execution.id))
            except Exception as abort_refresh_exc:
                logger.debug("aborted sync file rows skipped err=%s", abort_refresh_exc)
            final_abort_stats = dict(last_stats)
            final_abort_stats["active_files"] = {}
            final_abort_stats["log_version"] = int(log.version)
            self._emit_progress(log, final_abort_stats)
            execution.status = "aborted"
            execution.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            execution.stage = log.stage
            execution.stats_json = json.dumps(final_abort_stats, ensure_ascii=False)
            execution.run_log = log.render()
            execution.message = f"aborted: {message}"
            execution.heartbeat_at = datetime.now(timezone.utc).replace(tzinfo=None)
            self._write_with_session(lambda db: db.merge(execution))
            self._write_sync_logs_v2_safe(int(execution.id), execution.run_log)
            _release_lock()
            return execution
        except Exception as exc:
            message = str(getattr(exc, "message", None) or str(exc) or type(exc).__name__).strip()
            log.set_stage("error")
            log.section("异常")
            log.line(message)
            # 收敛残留 pending/syncing 行（尽力而为）
            try:
                err_items = list(cached_items)
                self._sync_file_rows(int(execution.id), err_items, active_only=False)
                self._mark_inflight_rows_failed(int(execution.id), message)
            except Exception as err_refresh_exc:
                logger.debug("failed sync file rows skipped err=%s", err_refresh_exc)
            final_err_stats = dict(last_stats)
            final_err_stats["active_files"] = {}
            final_err_stats["log_version"] = int(log.version)
            self._emit_progress(log, final_err_stats)
            execution.status = "failed"
            execution.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            execution.stage = log.stage
            execution.stats_json = json.dumps(final_err_stats, ensure_ascii=False)
            execution.run_log = log.render()
            execution.message = message
            execution.heartbeat_at = datetime.now(timezone.utc).replace(tzinfo=None)
            self._write_with_session(lambda db: db.merge(execution))
            self._write_sync_logs_v2_safe(int(execution.id), execution.run_log)
            _release_lock()
            with SessionLocal() as ndb:
                send_sync_execution_notification(ndb, ndb.get(SyncTask, task_id), ndb.get(SyncExecution, int(execution.id)))
            raise exc

    def _run_native_netdisk_sync(
        self,
        *,
        execution_id: int,
        source: Dl302Endpoint,
        target: Dl302Endpoint,
        strategy: Dl302Strategy,
        task_mode: str = "one_way",
        log: ExecutionLog,
        cancel_checker: _CancelChecker,
        initial_stats: dict[str, Any],
        persist_execution_state: Any,
        records: list[Any] | None = None,
    ) -> tuple[dict[str, Any], list[Any]]:
        """D-37 / v2.41.0: 纯 Python 原生跨盘同步执行器（支持目标 cloud189 / 115 / cloud139 + 删源/假后缀/强制洗码/仅重试失败项）。"""
        from types import SimpleNamespace
        from app.services import cloud115_upload, cloud139_upload, cloud189_upload, library_migrate
        from app.services.account_resolver import resolve_write_adapter

        log.set_stage("copying")
        log.section("纯 Python 原生跨盘同步")
        log.line(f"源端: drive={source.drive_type} account={source.account_name} path={source.path}")
        log.line(f"目标端: drive={target.drive_type} account={target.account_name} path={target.path}")
        fake_ext = _normalize_fake_ext(strategy.fake_ext)
        force_wash = bool(strategy.force_wash_md5)
        delete_source = bool(strategy.delete_source_after_sync) and str(task_mode or "one_way") == "one_way"
        only_paths = tuple(strategy.only_paths or ())
        if fake_ext:
            log.line(f"已启用防和谐假后缀：视频文件目标名追加 {fake_ext}")
        if force_wash:
            log.line("已启用强制洗码：视频文件上传尾部追加 32B 随机填充改写 MD5/SHA1")
        if delete_source:
            log.line("已启用同步后删源：单文件确认上传成功后移入源网盘回收站（跳过/失败不删）")

        with SessionLocal() as rdb:
            # D-45: 必须在退出 SessionLocal（以及 resolve_write_adapter 内部 commit）前快照成纯对象，
            # 否则 ORM 实例属性被 expire 后在 session 外读取 config_json/drive_type 必抛 DetachedInstanceError。
            src_row = library_migrate._snapshot_account(library_migrate._account(rdb, source.account_name))
            src_adapter, _ = resolve_write_adapter(rdb, source.account_name)
            dst_adapter, resolved_dst_name = resolve_write_adapter(rdb, target.account_name)

        src_root = library_migrate._clean(source.path)
        dst_root = library_migrate._clean(target.path)
        dst_account_key = normalize_account_key(resolved_dst_name or target.account_name)
        files, total_bytes = library_migrate._collect(src_adapter, src_root)
        if only_paths:
            filtered = []
            for it in files:
                r = str(it.get("rel") or "").strip("/")
                fd = library_migrate._clean(f"{dst_root}/{r}")
                if _match_only_paths(r, fd, only_paths):
                    filtered.append(it)
            files = filtered
            total_bytes = sum(int(it.get("size") or 0) for it in files)
            log.line(f"仅重试指定失败项：命中 {len(files)} 个文件")
        stats = dict(initial_stats)
        stats["total_files"] = len(files)
        stats["total_bytes"] = int(total_bytes)
        stats["source_deleted_files"] = 0
        stats["recent_events"] = list(stats.get("recent_events") or [])
        stats["active_files"] = dict(stats.get("active_files") or {}) if isinstance(stats.get("active_files"), dict) else {}
        persist_execution_state(stats_payload=stats, message=f"native:{len(files)} files")
        self._emit_progress(log, stats)

        dir_fid_cache: dict[str, str] = {}
        item_records: list[Any] = records if records is not None else []
        cancel_event = threading.Event()
        overwrite = bool(strategy.overwrite)
        done_bytes_base = 0
        last_flush_mono = time.monotonic()

        def _fmt_bytes(num: int) -> str:
            val = max(0, int(num or 0))
            if val < 1024:
                return f"{val}B"
            if val < 1024 * 1024:
                return f"{val / 1024:.1f}KB"
            if val < 1024 * 1024 * 1024:
                return f"{val / (1024 * 1024):.1f}MB"
            return f"{val / (1024 * 1024 * 1024):.2f}GB"

        def _fmt_speed(num_bytes: int, elapsed_s: float) -> str:
            if elapsed_s <= 0.05 or num_bytes <= 0:
                return "-"
            bps = float(num_bytes) / float(elapsed_s)
            if bps >= 1024 * 1024:
                return f"{bps / (1024 * 1024):.1f} MB/s"
            return f"{bps / 1024:.1f} KB/s"

        def _push_native_event(
            full_dst_path: str,
            path_rel: str,
            status: str,
            size_val: int,
            done_val: int,
            msg_text: str | None = None,
            *,
            progress_percent: float | None = None,
            speed_bps: int = 0,
            elapsed_s: float = 0.0,
            transfer_mode: str = "stream",
            stage_label: str = "",
        ) -> None:
            ev: dict[str, Any] = {
                "action": "copy",
                "path": full_dst_path,
                "rel_path": path_rel,
                "status": status,
                "size": int(size_val),
                "done_bytes": int(done_val),
                "progress_percent": (
                    round(max(0.0, min(100.0, float(progress_percent))), 1)
                    if progress_percent is not None
                    else None
                ),
                "speed_bps": max(0, int(speed_bps or 0)),
                "elapsed_s": round(max(0.0, float(elapsed_s or 0.0)), 1),
                "transfer_mode": str(transfer_mode or "stream"),
                "stage_label": str(stage_label or ""),
                "message": msg_text,
                "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            active_map = stats.get("active_files")
            if not isinstance(active_map, dict):
                active_map = {}
                stats["active_files"] = active_map
            if status in ("syncing", "pending", "running"):
                active_map[full_dst_path] = dict(ev)
                while len(active_map) > 32:
                    oldest_key = next(iter(active_map))
                    active_map.pop(oldest_key, None)
            else:
                active_map.pop(full_dst_path, None)
            self._push_recent_event(stats, ev)
            self._emit_progress(log, stats, event=ev)

        def _flush_monotonic_progress(
            full_dst_path: str,
            rel_path: str,
            file_size: int,
            uploaded_bytes: int,
            *,
            file_started_mono: float = 0.0,
            milestone_state: dict[str, Any] | None = None,
            force: bool = False,
        ) -> None:
            nonlocal last_flush_mono
            now_mono = time.monotonic()
            if not force and (now_mono - last_flush_mono) < 1.5:
                return
            last_flush_mono = now_mono
            up_val = max(0, int(uploaded_bytes or 0))
            cur_done = min(int(total_bytes), done_bytes_base + up_val) if total_bytes else (done_bytes_base + up_val)
            # D-45 验收红线：done_bytes 严格单调不减
            stats["done_bytes"] = max(int(stats.get("done_bytes", 0) or 0), cur_done)
            pct = (float(up_val) * 100.0 / float(file_size)) if file_size > 0 else 0.0
            pct = max(0.0, min(100.0, pct))
            elapsed_s = max(0.01, now_mono - file_started_mono) if file_started_mono > 0 else 0.0
            speed_bps = int(float(up_val) / float(elapsed_s)) if (elapsed_s > 0.05 and up_val > 0) else 0
            speed_txt = _fmt_speed(up_val, elapsed_s)
            live_msg = (
                f"下载并流式上传 {pct:.1f}% · {speed_txt}"
                if file_size > 0
                else f"流式传输 {_fmt_bytes(up_val)} · {speed_txt}"
            )
            if isinstance(milestone_state, dict) and file_size > 0:
                bucket = int(pct // 25)
                last_bucket = int(milestone_state.get("bucket", 0))
                last_log_mono = float(milestone_state.get("log_mono", file_started_mono))
                if (bucket > last_bucket and bucket in (1, 2, 3)) or (now_mono - last_log_mono >= 30.0 and up_val > 0):
                    milestone_state["bucket"] = max(last_bucket, bucket)
                    milestone_state["log_mono"] = now_mono
                    log.line(f"[传输进度] {rel_path} · {pct:.1f}% ({_fmt_bytes(up_val)}/{_fmt_bytes(file_size)} · {speed_txt})")
            _push_native_event(
                full_dst_path,
                rel_path,
                "syncing",
                file_size,
                up_val,
                live_msg,
                progress_percent=pct if file_size > 0 else None,
                speed_bps=speed_bps,
                elapsed_s=elapsed_s,
                transfer_mode="stream",
                stage_label="流式上传",
            )
            if isinstance(milestone_state, dict):
                last_row_mono = float(milestone_state.get("row_mono", 0.0))
                if force or (now_mono - last_row_mono >= 3.0):
                    milestone_state["row_mono"] = now_mono
                    self._upsert_single_file_row(
                        execution_id,
                        path=full_dst_path,
                        status="syncing",
                        size=file_size,
                        message=live_msg,
                        swallow_lock=True,
                    )
            persist_execution_state(stats_payload=stats, message=f"copying:{rel_path} ({pct:.0f}%)")

        for item in files:
            if cancel_checker.is_cancelled():
                cancel_event.set()
                raise SyncCancelled(cancel_checker.message or "cancelled")

            rel = str(item.get("rel") or "").strip("/")
            size = int(item.get("size") or 0)
            fid = str(item.get("fid") or "")
            full_src = library_migrate._clean(f"{src_root}/{rel}")
            raw_full_dst = library_migrate._clean(f"{dst_root}/{rel}")
            dst_dir = library_migrate._parent(raw_full_dst)
            orig_file_name = raw_full_dst.rsplit("/", 1)[-1]
            file_name = _apply_fake_ext(orig_file_name, fake_ext)
            full_dst = library_migrate._clean(f"{dst_dir}/{file_name}")
            apply_wash = force_wash and _is_video_filename(orig_file_name)
            wash_pad = (b"\x00" * 16 + os.urandom(16)) if apply_wash else b""
            upload_size = size + len(wash_pad) if size > 0 else 0
            file_started_mono = time.monotonic()
            file_milestone: dict[str, Any] = {"bucket": 0, "log_mono": file_started_mono, "row_mono": file_started_mono}

            log.line(f"[开始传输] {rel} ({_fmt_bytes(size)}) · {source.drive_type} → {target.drive_type}")
            _push_native_event(
                full_dst,
                rel,
                "syncing",
                size,
                0,
                "检查目录/秒传预检...",
                progress_percent=0.0 if size > 0 else None,
                speed_bps=0,
                elapsed_s=0.0,
                transfer_mode="probe",
                stage_label="秒传预检",
            )
            self._upsert_single_file_row(
                execution_id,
                path=full_dst,
                status="syncing",
                size=size,
                message="检查目录/秒传预检...",
                swallow_lock=True,
            )
            try:
                already_exists = False
                with acquire_account_write(
                    dst_account_key,
                    paths=[dst_dir],
                    owner="sync_task",
                    wait_seconds=120.0,
                ):
                    parent_fid = library_migrate._ensure_dst_dir_fid(dst_adapter, dst_dir, dir_fid_cache)
                    if not overwrite:
                        existing = library_migrate._list_entries(dst_adapter, dst_dir)
                        if any(
                            (not e["is_dir"])
                            and e["name"] == file_name
                            and (not size or e["size"] == size or (apply_wash and 0 < int(e["size"]) and abs(int(e["size"]) - size) <= 64))
                            for e in existing
                        ):
                            already_exists = True
                if already_exists:
                    stats["done_files"] = int(stats.get("done_files", 0)) + 1
                    stats["skipped_files"] = int(stats.get("skipped_files", 0)) + 1
                    done_bytes_base += size
                    stats["done_bytes"] = max(int(stats.get("done_bytes", 0) or 0), done_bytes_base)
                    item_records.append(SimpleNamespace(path=rel, dst_path=full_dst, status="skipped", size=size, done_bytes=size, message="已存在跳过"))
                    _push_native_event(
                        full_dst,
                        rel,
                        "skipped",
                        size,
                        size,
                        "已存在跳过",
                        progress_percent=100.0 if size > 0 else None,
                        speed_bps=0,
                        elapsed_s=max(0.0, time.monotonic() - file_started_mono),
                        transfer_mode="skip",
                        stage_label="已存在跳过",
                    )
                    self._upsert_single_file_row(
                        execution_id,
                        path=full_dst,
                        status="skipped",
                        size=size,
                        message="已存在跳过",
                    )
                    log.line(f"[已存在跳过] {rel} ({_fmt_bytes(size)})")
                    persist_execution_state(stats_payload=stats)
                    continue

                def _on_upload_progress(
                    uploaded: int,
                    _expected: int,
                    _dst: str = full_dst,
                    _rel: str = rel,
                    _sz: int = size,
                    _st: float = file_started_mono,
                    _ms: dict[str, Any] = file_milestone,
                ) -> None:
                    if cancel_checker.is_cancelled():
                        cancel_event.set()
                    _flush_monotonic_progress(_dst, _rel, _sz, uploaded, file_started_mono=_st, milestone_state=_ms, force=False)

                if target.drive_type == "115":
                    open_resps: list[Any] = []
                    cached_sha1 = ""
                    cached_pre_sha1 = ""
                    if not apply_wash:
                        try:
                            from app.services import core_client

                            ch = core_client.lookup_cas_cached_hashes(
                                int(getattr(src_row, "id", 0) or 0),
                                full_src,
                                fid,
                                int(size or 0),
                            )
                            if ch is not None:
                                cached_sha1 = str(getattr(ch, "sha1", "") or "")
                                cached_pre_sha1 = str(getattr(ch, "pre_sha1", "") or "")
                        except Exception as hash_exc:
                            logger.debug("native sync lookup cached hashes skipped: %s", hash_exc)

                    def _reopen(_fp: str = full_src, _fid: str = fid, _pad: bytes = wash_pad):
                        r = library_migrate._open_source_stream(src_row, src_adapter, full_path=_fp, fid=_fid)
                        open_resps.append(r)
                        chunks = r.iter_content(chunk_size=1024 * 1024)
                        return _wrap_wash_stream(chunks, _pad) if _pad else chunks

                    try:
                        # D-47: 延迟打开源流（stream=None），先做 115 预检或已知 SHA1 init_upload，失败不白下源流；
                        # 开启强制洗码时跳过历史秒传哈希并追加 32B 随机尾字节（缓存 size=0 时传 0 交由真实流推导，防误截断为 32B）。
                        upload_result = cloud115_upload.upload_stream(
                            dst_adapter,
                            parent_folder_id=parent_fid,
                            file_name=file_name,
                            file_size=upload_size,
                            stream=None,
                            file_sha1=cached_sha1,
                            pre_sha1=cached_pre_sha1,
                            sign_range_reader=(
                                None
                                if apply_wash
                                else (
                                    lambda s, e, _fp=full_src, _fid=fid: library_migrate._read_source_range(
                                        src_row, src_adapter, full_path=_fp, fid=_fid, start=s, end=e
                                    )
                                )
                            ),
                            stream_reopener=_reopen,
                            cancel_event=cancel_event,
                            progress_cb=_on_upload_progress,
                        )
                    finally:
                        for r in open_resps:
                            try:
                                r.close()
                            except Exception as close_exc:
                                logger.debug("native sync close 115 stream failed: %s", close_exc)
                elif target.drive_type == "cloud139":
                    open_resps_139: list[Any] = []
                    cached_sha256 = ""
                    if not apply_wash:
                        try:
                            from app.services import core_client

                            ch = core_client.lookup_cas_cached_hashes(
                                int(getattr(src_row, "id", 0) or 0),
                                full_src,
                                fid,
                                int(size or 0),
                            )
                            if ch is not None:
                                cached_sha256 = str(getattr(ch, "sha256", "") or "")
                        except Exception as hash_exc:
                            logger.debug("native sync lookup cloud139 cached sha256 skipped: %s", hash_exc)

                    def _reopen_139(_fp: str = full_src, _fid: str = fid, _pad: bytes = wash_pad):
                        r = library_migrate._open_source_stream(src_row, src_adapter, full_path=_fp, fid=_fid)
                        open_resps_139.append(r)
                        chunks = r.iter_content(chunk_size=1024 * 1024)
                        return _wrap_wash_stream(chunks, _pad) if _pad else chunks

                    try:
                        upload_result = cloud139_upload.upload_stream(
                            dst_adapter,
                            parent_folder_id=parent_fid,
                            file_name=file_name,
                            file_size=upload_size,
                            stream=None,
                            file_sha256=cached_sha256,
                            stream_reopener=_reopen_139,
                            overwrite=overwrite,
                            cancel_event=cancel_event,
                            progress_cb=_on_upload_progress,
                        )
                    finally:
                        for r in open_resps_139:
                            try:
                                r.close()
                            except Exception as close_exc:
                                logger.debug("native sync close 139 stream failed: %s", close_exc)
                else:
                    resp = library_migrate._open_source_stream(src_row, src_adapter, full_path=full_src, fid=fid)
                    try:
                        content_len = int(resp.headers.get("Content-Length") or size or 0)
                        base_chunks = resp.iter_content(chunk_size=1024 * 1024)
                        stream_iter = _wrap_wash_stream(base_chunks, wash_pad) if wash_pad else base_chunks
                        upload_result = cloud189_upload.upload_stream(
                            dst_adapter,
                            parent_folder_id=parent_fid,
                            file_name=file_name,
                            file_size=(content_len or size) + len(wash_pad),
                            stream=stream_iter,
                            overwrite=overwrite,
                            cancel_event=cancel_event,
                            progress_cb=_on_upload_progress,
                        )
                    finally:
                        resp.close()

                mark_account_write_epoch(dst_account_key, paths=[dst_dir])
                target_fid = library_migrate.verify_native_upload(
                    dst_adapter, dst_dir, file_name, upload_size, upload_result, delete_source=delete_source,
                )
                ok_msg_parts = ["ok"]
                if file_name != orig_file_name:
                    ok_msg_parts.append(f"假后缀:{file_name}")
                if apply_wash:
                    ok_msg_parts.append("已洗码")
                retirement = None
                if delete_source and source.account_id:
                    if same_netdisk_account(source, target) and netdisk_paths_overlap(
                        library_migrate._clean(full_src), library_migrate._clean(full_dst),
                    ):
                        ok_msg_parts.append("源文件和目标文件路径重叠，已保留源文件")
                    else:
                        retirement = dict(path=full_src, fid=fid, size=size, recycle=True)
                        ok_msg_parts.append("待目标快照与播放链接核验")

                file_elapsed = max(0.01, time.monotonic() - file_started_mono)
                is_rapid = bool(size >= 50 * 1024 * 1024 and file_elapsed < 1.5 and not apply_wash)
                speed_summary = "秒传完成" if is_rapid else f"耗时 {file_elapsed:.1f}s · 均速 {_fmt_speed(size, file_elapsed)}"
                avg_speed_bps = int(float(size) / float(file_elapsed)) if (file_elapsed > 0.05 and size > 0) else 0
                ok_msg = " · ".join(ok_msg_parts + [speed_summary])
                stats["done_files"] = int(stats.get("done_files", 0)) + 1
                stats["copied_files"] = int(stats.get("copied_files", 0)) + 1
                done_bytes_base += size
                stats["done_bytes"] = max(int(stats.get("done_bytes", 0) or 0), done_bytes_base)
                item_records.append(SimpleNamespace(path=rel, dst_path=full_dst, status="done", size=size,
                                                    target_size=upload_size, done_bytes=size, message=ok_msg,
                                                    retirement=retirement, target_fid=target_fid, execution_id=execution_id))
                _push_native_event(
                    full_dst,
                    rel,
                    "success",
                    size,
                    size,
                    ok_msg,
                    progress_percent=100.0,
                    speed_bps=avg_speed_bps,
                    elapsed_s=file_elapsed,
                    transfer_mode="rapid" if is_rapid else "stream",
                    stage_label="秒传完成" if is_rapid else "传输完成",
                )
                log.line(f"[同步完成] {rel} ({_fmt_bytes(size)} · {speed_summary}) [{ok_msg}]")
            except (
                cloud189_upload.Cloud189UploadCancelled,
                cloud115_upload.Cloud115UploadCancelled,
                cloud139_upload.Cloud139UploadCancelled,
            ):
                if isinstance(stats.get("active_files"), dict):
                    stats["active_files"].pop(full_dst, None)
                persist_execution_state(stats_payload=stats)
                raise SyncCancelled(cancel_checker.message or "cancelled")
            except Exception as item_exc:
                stats["done_files"] = int(stats.get("done_files", 0)) + 1
                stats["failed_files"] = int(stats.get("failed_files", 0)) + 1
                err_txt = str(getattr(item_exc, "message", None) or str(item_exc) or type(item_exc).__name__).strip()
                item_records.append(SimpleNamespace(path=rel, dst_path=full_dst, status="failed", size=size, done_bytes=0, message=err_txt))
                _push_native_event(
                    full_dst,
                    rel,
                    "failed",
                    size,
                    0,
                    err_txt,
                    speed_bps=0,
                    elapsed_s=max(0.0, time.monotonic() - file_started_mono),
                    transfer_mode="error",
                    stage_label="传输失败",
                )
                log.line(f"同步失败: {rel} err={err_txt}")
            self._sync_file_rows(execution_id, item_records, active_only=False)
            persist_execution_state(stats_payload=stats)
            self._emit_progress(log, stats)

        return stats, item_records

    @staticmethod
    def _write_sync_logs_v2_safe(sync_execution_id: int, run_log: str | None) -> None:
        write_sync_logs_v2_safe(sync_execution_id, run_log)

    def _build_endpoint(self, task: SyncTask, *, side: str) -> Dl302Endpoint:
        if side == "source":
            endpoint_type = str(getattr(task, "source_type", "") or "").strip()
            path = str(getattr(task, "source_path", "") or "").strip()
            account_id = getattr(task, "source_account_id", None)
        else:
            endpoint_type = str(getattr(task, "target_type", "") or "").strip()
            path = str(getattr(task, "target_path", "") or "").strip()
            account_id = getattr(task, "target_account_id", None)
        if endpoint_type == "local":
            root = local_sync_root().resolve()
            candidate = (root / str(path or "").replace("\\", "/").lstrip("/")).resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                raise bad_request("SYNC_LOCAL_PATH_FORBIDDEN", "本地路径不允许")
            return Dl302Endpoint(type="local", path=str(candidate), drive_type="local", account_name="")
        if endpoint_type != "netdisk":
            return Dl302Endpoint(type=endpoint_type, path=path, drive_type=endpoint_type, account_name="")
        if account_id is None:
            raise bad_request("SYNC_NETDISK_ACCOUNT_INVALID", "网盘账号无效")

        def _load_ep_snapshot(db: Session) -> tuple[str, str, str, int]:
            acc = validate_netdisk_sync_account(db, int(account_id))
            if acc is None:
                raise bad_request("SYNC_NETDISK_ACCOUNT_INVALID", "网盘账号不存在")
            bp = get_netdisk_sync_base_path(acc)
            return (
                bp,
                str(getattr(acc, "drive_type", "") or "").strip(),
                str(getattr(acc, "name", "") or "").strip(),
                int(getattr(acc, "id", 0) or 0),
            )

        base_path, acc_drive_type, acc_name, acc_id = self._read_with_session(_load_ep_snapshot)
        if not is_path_within_base(path, base_path):
            raise bad_request("SYNC_NETDISK_PATH_OUT_OF_302_SCOPE", "网盘路径必须位于缓存路径下")
        return Dl302Endpoint(
            type="netdisk",
            path=path,
            drive_type=acc_drive_type,
            account_name=acc_name,
            account_id=acc_id,
            base_path=base_path,
        )

    def _load_strategy(self, task: SyncTask, *, override: dict[str, Any] | None) -> Dl302Strategy:
        base: dict[str, Any] = {}
        raw = getattr(task, "strategy_json", None)
        if raw:
            try:
                base = json.loads(raw)
            except Exception:
                base = {}
        if override:
            base = {**base, **override}
        raw_only = base.get("only_paths")
        only_paths = (
            tuple(str(p).strip() for p in raw_only if str(p or "").strip())
            if isinstance(raw_only, list)
            else ()
        )
        return Dl302Strategy(
            overwrite=bool(base.get("overwrite", False)),
            force_refresh=bool(base.get("force_refresh", False)),
            concurrency=max(1, min(32, int(base.get("concurrency", 4) or 4))),
            auto_wash=bool(base.get("auto_wash", True)),
            delete_source_after_sync=bool(base.get("delete_source_after_sync", False)),
            fake_ext=_normalize_fake_ext(base.get("fake_ext")),
            force_wash_md5=bool(base.get("force_wash_md5", False)),
            only_paths=only_paths,
        )

    def _refresh_netdisk_endpoints_if_needed(
        self,
        *,
        source: Dl302Endpoint,
        target: Dl302Endpoint,
        strategy: Dl302Strategy,
        log: ExecutionLog,
        cancel_checker: _CancelChecker,
        persist_state,
        overwrite: bool,
    ) -> None:
        if not bool(strategy.force_refresh):
            return
        log.set_stage("refresh")
        log.section("刷新网盘目录缓存")
        persist_state()
        target_recursive = True if not bool(overwrite) else False
        for endpoint, recursive, label in ((source, True, "源端"), (target, target_recursive, "目标端")):
            if endpoint.type != "netdisk" or not endpoint.account_id:
                continue
            self._refresh_netdisk_endpoint(
                endpoint=endpoint,
                recursive=recursive,
                label=label,
                log=log,
                cancel_checker=cancel_checker,
                persist_state=persist_state,
            )

    def _refresh_netdisk_endpoint(
        self,
        *,
        endpoint: Dl302Endpoint,
        recursive: bool,
        label: str,
        log: ExecutionLog,
        cancel_checker: _CancelChecker,
        persist_state,
    ) -> None:
        path = str(endpoint.path or "").strip() or str(endpoint.base_path or "/")
        log.line(
            f"{label}刷新: account={endpoint.account_name or '-'} drive={endpoint.drive_type or '-'} "
            f"path={path} recursive={'true' if recursive else 'false'}"
        )
        persist_state()
        last_progress_ts = 0.0

        def _progress_hook(stats, current_path: str, queue_len: int) -> None:
            cancel_checker.raise_if_cancelled()
            nonlocal last_progress_ts
            now_ts = time.monotonic()
            if last_progress_ts and (now_ts - last_progress_ts) < 2.0:
                return
            last_progress_ts = now_ts
            log.line(
                f"{label}刷新进度: scanned_dirs={int(getattr(stats, 'scanned_dirs', 0) or 0)} "
                f"cached_items={int(getattr(stats, 'cached_items', 0) or 0)} queue={int(queue_len or 0)} current={str(current_path or '').strip()}"
            )
            persist_state()

        stats = refresh_drive_account_lsdir_paths(
            int(endpoint.account_id),
            savepath=path,
            relative_dir_paths=None,
            source=f"sync_executor_dl302.{label}",
            recursive_savepath=recursive,
            allow_static_path_rescan=True,
            wait_if_busy=True,
            max_wait_seconds=600.0,
            progress_hook=_progress_hook,
            include_cas_root_dir=False,
            trigger_strm=False,
        )
        log.line(
            f"{label}刷新完成: scanned_dirs={int(getattr(stats, 'scanned_dirs', 0) or 0)} "
            f"cached_items={int(getattr(stats, 'cached_items', 0) or 0)}"
        )
        try:
            from app.services.cache_freshness_coordinator import notify_mutation

            notify_mutation(
                {
                    "id": int(endpoint.account_id),
                    "name": str(getattr(endpoint, "account_name", "") or ""),
                    "drive_type": str(getattr(endpoint, "drive_type", "") or ""),
                },
                [str(path or "/")],
                write_through_done=True,
                invalidate_adapter_cache=True,
                source=f"sync_executor_dl302.{label}",
            )
        except Exception as coord_exc:
            logger.debug("跨盘同步通知缓存新鲜度协调器跳过 account_id=%s err=%s", endpoint.account_id, coord_exc)
        try:
            from app.services.cas_automation import enqueue_cas_auto_paths

            enqueue_cas_auto_paths(int(endpoint.account_id), dir_paths=[str(path)], source=f"sync.{label}")
        except Exception as cas_exc:
            logger.debug("跨盘同步后投递 CAS 自动化防抖队列失败 account_id=%s err=%s", endpoint.account_id, cas_exc)
        persist_state()

    def _item_progress_percent(self, item) -> float | None:
        total = int(getattr(item, "stage_total", 0) or 0)
        done = int(getattr(item, "stage_done", 0) or 0)
        if total <= 0:
            return None
        done = max(0, min(done, total))
        return round((done / total) * 100.0, 1)

    def _item_event_message(self, item) -> str:
        status = str(getattr(item, "status", "") or "").strip()
        stage = str(getattr(item, "stage", "") or "").strip()
        stage_label = self._stage_label(stage)
        if status == "running":
            retry_count = int(getattr(item, "retry_count", 0) or 0)
            last_error = str(getattr(item, "last_error", "") or "").strip()
            if stage == "start" and retry_count > 0:
                if last_error:
                    return f"重试 {retry_count}: {last_error}"
                return f"重试 {retry_count}"
            stage_done = int(getattr(item, "stage_done", 0) or 0)
            if stage in {"start", "resolve_source", "check_conflict", "native_copy"} and stage_done <= 0:
                base_label = stage_label or "准备"
                if retry_count > 0:
                    return f"{base_label}（重试 {retry_count}）"
                return base_label
            progress_percent = self._item_progress_percent(item)
            if progress_percent is not None:
                if stage_label:
                    return f"{stage_label} {progress_percent:.1f}%"
                return f"{progress_percent:.1f}%"
            if stage_label:
                return stage_label
        return str(getattr(item, "last_error", "") or getattr(item, "message", "") or "").strip()

    def _stage_label(self, stage: str) -> str:
        normalized = str(stage or "").strip()
        return {
            "start": "准备",
            "resolve_source": "寻源",
            "check_conflict": "校验去重",
            "native_copy": "服务端复制",
            "downloading": "下载",
            "hashing": "校验",
            "uploading": "上传",
            "rapid_upload": "秒传",
            "rapid_fallback": "秒传回退",
            "export_rapid": "生成秒传",
            "censor_check": "和谐检测",
            "wash_download": "洗码回源",
            "wash_copy": "洗码复制",
            "washing": "洗码",
            "wash_upload": "洗码重传",
            "done": "完成",
        }.get(normalized, normalized)

    def _push_recent_event(self, stats: dict[str, Any], event: dict[str, Any], *, limit: int = 100) -> None:
        items = stats.get("recent_events")
        if not isinstance(items, list):
            items = []
        ev = dict(event or {})
        ev_path = str(ev.get("path") or "").strip()
        if ev_path:
            # v2.61.1 FB-2: 同 path 非终态条目原地替换为最新并移至尾部，防止单文件长传刷爆 100 槽挤掉已完成文件
            items = [
                it
                for it in items
                if not (
                    isinstance(it, dict)
                    and str(it.get("path") or "").strip() == ev_path
                    and str(it.get("status") or "").strip().lower() in ("syncing", "pending", "running")
                )
            ]
        items.append(ev)
        if len(items) > int(limit):
            items = items[-int(limit) :]
        stats["recent_events"] = items

    def _emit_progress(self, log: ExecutionLog, stats: dict[str, Any], event: dict[str, Any] | None = None) -> None:
        raw_active = stats.get("active_files")
        if isinstance(raw_active, dict):
            active_list = [dict(v) for v in list(raw_active.values())[:32] if isinstance(v, dict)]
        elif isinstance(raw_active, list):
            active_list = [dict(v) for v in raw_active[:32] if isinstance(v, dict)]
        else:
            active_list = []
        payload: dict[str, Any] = {
            "execution_id": int(stats.get("execution_id") or 0),
            "total_files": int(stats.get("total_files") or 0),
            "done_files": int(stats.get("done_files") or 0),
            "copied_files": int(stats.get("copied_files") or 0),
            "deleted_files": int(stats.get("deleted_files") or 0),
            "skipped_files": int(stats.get("skipped_files") or 0),
            "failed_files": int(stats.get("failed_files") or 0),
            "total_bytes": int(stats.get("total_bytes") or 0),
            "done_bytes": int(stats.get("done_bytes") or 0),
            "source_deleted_files": int(stats.get("source_deleted_files") or 0),
            "active_files": active_list,
        }
        if event is not None:
            payload["event"] = dict(event)
        log.progress(payload)

    def _item_path(self, item) -> str:
        for raw in (getattr(item, "dst_path", None), getattr(item, "src_path", None), getattr(item, "name", None)):
            text = str(raw or "").strip()
            if text:
                return text
        return f"item-{int(getattr(item, 'id', 0) or 0)}"

    def _enqueue_post_sync_ingest(
        self,
        *,
        skip_media_kinds: frozenset[str] = frozenset(),
        account_id: int,
        mutated_paths: list[str],
        copied_file_paths: list[str],
        log: ExecutionLog,
        want_strm: bool = True,
        allow_in_pytest: bool = False,
    ) -> dict[str, Any]:
        """将跨盘同步落盘变更统一汇入 PostIngestPipeline（STRM → 伴随 → NFO → Emby/Jellyfin 刷库 → CAS → Prewarm）。"""
        if os.getenv("PYTEST_CURRENT_TEST") and not allow_in_pytest:
            return {"ok": True, "queued": False, "reason": "pytest_skipped"}
        try:
            from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

            enq = post_ingest_pipeline.enqueue(
                PostIngestRequest(
                    account_id=int(account_id),
                    storage_kind="cloud",
                    changed_paths=list(mutated_paths or []),
                    trigger="sync_executor",
                    skip_media_kinds=skip_media_kinds,
                    want_strm=want_strm,
                    want_sidecar=True,
                    want_nfo=True,
                    want_media_refresh=True,
                    want_cas=True,
                    want_prewarm=True,
                    cas_file_paths=list(copied_file_paths[:500]),
                )
            )
            if isinstance(enq, dict) and enq.get("queued"):
                log.line(
                    f"后置入库联动: 已入队 STRM/伴随/NFO/媒体库刷库 (key={enq.get('key') or '-'}, paths={len(mutated_paths)})"
                )
            else:
                reason = str((enq or {}).get("reason") or (enq or {}).get("error") or "skipped")
                log.line(f"后置入库联动: 未入队 ({reason})")
            return enq if isinstance(enq, dict) else {"ok": False, "queued": False}
        except Exception as exc:
            log.line(f"后置入库联动: 入队失败（不影响同步结果） err={exc}")
            logger.debug("sync_executor post_ingest enqueue failed account_id=%s err=%s", account_id, exc)
            return {"ok": False, "queued": False, "error": str(exc)[:200]}

    def _trigger_post_sync_lsdir_refresh(
        self,
        *,
        skip_media_kinds: frozenset[str] = frozenset(),
        target: Dl302Endpoint,
        items,
        log: ExecutionLog,
        batch: NativeSyncBatch | None = None,
        allow_in_pytest: bool = False,
    ) -> None:
        """同步结束后，对有新增文件的目标目录刷新 lsdir 缓存并统一汇入 PostIngestPipeline（STRM/伴随/NFO/媒体库刷库）。"""
        if target.type != "netdisk" or not target.account_id:
            return
        base = "/" + str(target.path or "").strip().strip("/")
        prefix = base.rstrip("/") + "/"
        copied = 0
        relative_dirs: set[str] = set()
        copied_file_paths: list[str] = []
        seen_files: set[str] = set()
        for item in items or []:
            if str(getattr(item, "status", "") or "").strip() != "done":
                continue
            copied += 1
            dst_path = str(getattr(item, "dst_path", "") or "").strip()
            if not dst_path:
                continue
            norm_dst = "/" + dst_path.strip("/")
            if norm_dst != "/" and norm_dst not in seen_files:
                seen_files.add(norm_dst)
                copied_file_paths.append(norm_dst)
            parent = posixpath.dirname(norm_dst)
            if parent == base:
                # base 目录本身必扫（savepath 非递归列目录），无需重复登记
                continue
            if not parent.startswith(prefix):
                continue
            relative = parent[len(prefix):].strip("/")
            if relative:
                relative_dirs.add(relative)
        if copied <= 0:
            log.line("ls_dir 缓存刷新: 跳过（本次无新增文件）")
            return

        mutated = [base] + [
            (f"{base.rstrip('/')}/{rel}" if base != "/" else f"/{rel}")
            for rel in sorted(relative_dirs)
        ]
        refreshed_ok = False
        try:
            stats = refresh_drive_account_lsdir_paths(
                int(target.account_id),
                savepath=base,
                relative_dir_paths=sorted(relative_dirs),
                source="sync_executor.post_sync_refresh",
                allow_static_path_rescan=True,
                wait_if_busy=True,
                max_wait_seconds=120.0,
                include_cas_root_dir=False,
                trigger_strm=False,
            )
            refreshed_ok = scan_is_complete(stats) and bool(stats.scanned_dirs)
            log.line(
                "ls_dir 缓存刷新: 完成"
                f" account_id={int(target.account_id)} target={base} copied_files={copied}"
                f" touched_dirs={len(relative_dirs)} scanned_dirs={int(getattr(stats, 'scanned_dirs', 0) or 0)}"
                f" cached_items={int(getattr(stats, 'cached_items', 0) or 0)}"
            )
        except Exception as exc:
            log.line(f"ls_dir 缓存刷新: 失败（将交由后置管线补刷） err={exc}")

        scheduled = after_target_refresh(target, mutated, copied_file_paths, refreshed_ok, batch)

        # 统一汇入 PostIngestPipeline：串行推进 STRM → Sidecar → NFO → Emby/Jellyfin/飞牛刷库 → CAS → Prewarm
        self._enqueue_post_sync_ingest(
            skip_media_kinds=skip_media_kinds,
            account_id=int(target.account_id),
            mutated_paths=mutated,
            copied_file_paths=copied_file_paths,
            want_strm=not scheduled,
            log=log,
            allow_in_pytest=allow_in_pytest,
        )

    def _run_sync_plugins(
        self,
        *,
        task: SyncTask,
        source: Dl302Endpoint,
        target: Dl302Endpoint,
        strategy: Dl302Strategy,
        execution_id: int,
        stats: dict[str, Any],
        log: ExecutionLog,
    ) -> None:
        copied_files = int((stats or {}).get("copied_files", 0) or 0)
        if copied_files <= 0:
            log.set_stage("sync_plugin_run")
            log.section("插件执行")
            log.line("跳过: 本次无新增同步文件")
            return
        try:
            def _load_plugins(db: Session):
                sync_sync_plugin_definitions(db)
                return SyncPluginRegistry(db).load_active_plugins()

            plugins = self._write_with_session(_load_plugins)
            if not plugins:
                return

            addition = sync_task_addition(getattr(task, "addition_json", None))

            sync_task_data: dict[str, Any] = {
                "uid": str(getattr(task, "uid", "") or ""),
                "name": str(getattr(task, "name", "") or ""),
                "enabled": bool(getattr(task, "enabled", True)),
                "source": {"type": source.type, "path": source.path},
                "target": {"type": target.type, "path": target.path},
                "mode": "one_way",
                "strategy": {
                    "overwrite": bool(strategy.overwrite),
                    "force_refresh": bool(strategy.force_refresh),
                    "concurrency": int(strategy.concurrency),
                    "auto_wash": bool(strategy.auto_wash),
                },
                "addition": addition,
                "execution_id": int(execution_id),
                "stats": stats,
            }

            sync_tree = self._build_sync_tree(
                int(execution_id),
                name=sync_task_data.get("name") or "sync",
                uid=sync_task_data.get("uid"),
            )

            log.set_stage("sync_plugin_task_before")
            log.section("插件前置")
            updated_list = PluginHookRunner.task_before(plugins, [sync_task_data], None, emit_line=log.line)
            sync_task_data = updated_list[0] if updated_list else sync_task_data

            log.set_stage("sync_plugin_run")
            log.section("插件执行")
            sync_task_data = PluginHookRunner.run(plugins, sync_task_data, None, sync_tree, emit_line=log.line)

            log.set_stage("sync_plugin_task_after")
            log.section("插件收尾")
            PluginHookRunner.task_after(plugins, [sync_task_data], None, emit_line=log.line)
        except Exception as exc:
            log.set_stage("sync_plugin_error")
            log.section("插件异常")
            log.line(str(exc).strip() or type(exc).__name__)

    def _build_sync_tree(self, execution_id: int, *, name: str, uid: Any) -> Tree:
        sync_tree = Tree()
        sync_tree.create_node(
            str(name or "sync"),
            "root",
            data={"type": "sync_task", "uid": uid},
        )
        file_rows = self._read_with_session(
            lambda db: (
                db.execute(
                    select(SyncExecutionFile)
                    .where(SyncExecutionFile.sync_execution_id == int(execution_id))
                    .order_by(SyncExecutionFile.path.asc())
                )
                .scalars()
                .all()
            )
        )
        for row in file_rows[:5000]:
            p = str(getattr(row, "path", "") or "").strip()
            if not p:
                continue
            segments = [s for s in p.strip("/").split("/") if s]
            parent = "root"
            cur = ""
            for seg in segments[:-1]:
                cur = f"{cur}/{seg}" if cur else seg
                if not sync_tree.contains(cur):
                    sync_tree.create_node(seg, cur, parent=parent, data={"is_dir": True, "path": cur})
                parent = cur
            leaf_id = f"{cur}/{segments[-1]}" if segments else p
            if not sync_tree.contains(leaf_id):
                sync_tree.create_node(
                    segments[-1] if segments else p,
                    leaf_id,
                    parent=parent,
                    data={
                        "path": p,
                        "action": getattr(row, "action", None),
                        "status": getattr(row, "status", None),
                        "size": getattr(row, "size", None),
                        "message": getattr(row, "message", None),
                        "is_dir": False,
                    },
                )
        return sync_tree

    def _map_item_status(self, status: str) -> str:
        return {
            "pending": "pending",
            "running": "syncing",
            "done": "success",
            "skipped": "skipped",
            "failed": "failed",
            "cancelled": "aborted",
        }.get(str(status or "").strip(), "pending")

    @staticmethod
    def _build_sync_execution_file_upsert_stmt(payload: dict[str, Any], *, dialect_name: str):
        set_values = {
            "action": payload["action"],
            "status": payload["status"],
            "size": payload["size"],
            "message": payload["message"],
            "updated_at": payload["updated_at"],
        }
        if str(dialect_name or "").strip().lower() == "mysql":
            stmt = mysql_insert(SyncExecutionFile).values(**payload)
            return stmt.on_duplicate_key_update(**set_values)
        stmt = sqlite_insert(SyncExecutionFile).values(**payload)
        return stmt.on_conflict_do_update(index_elements=["sync_execution_id", "path"], set_=set_values)

    def _upsert_single_file_row(
        self,
        execution_id: int,
        *,
        path: str,
        status: str,
        size: int | None = None,
        message: str | None = None,
        action: str = "copy",
        swallow_lock: bool = False,
    ) -> None:
        clean_path = str(path or "").strip()
        if not clean_path or int(execution_id or 0) <= 0:
            return
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        payload = {
            "sync_execution_id": int(execution_id),
            "path": clean_path,
            "action": str(action or "copy"),
            "status": str(status or "syncing"),
            "size": (int(size) if (size is not None and int(size) > 0) else None),
            "message": (str(message) if message else None),
            "updated_at": now,
            "created_at": now,
        }

        def _write_one(db: Session) -> None:
            dialect_name = db.get_bind().dialect.name
            db.execute(self._build_sync_execution_file_upsert_stmt(payload, dialect_name=dialect_name))

        try:
            self._write_with_session(_write_one)
        except Exception as exc:
            if swallow_lock:
                logger.debug("native sync upsert single file row skipped path=%s err=%s", clean_path, exc)
                return
            raise

    def _sync_file_rows(self, execution_id: int, items, *, active_only: bool = False) -> None:
        rows: list[dict[str, Any]] = []
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        active_paths: set[str] = set()
        for item in items:
            path = self._item_path(item)
            if not path:
                continue
            active_paths.add(path)
            rows.append(
                {
                    "sync_execution_id": int(execution_id),
                    "path": path,
                    "action": "copy",
                    "status": self._map_item_status(str(getattr(item, "status", "") or "pending")),
                    "size": int(getattr(item, "size", 0) or 0) or None,
                    "message": self._item_event_message(item) or None,
                    "updated_at": now,
                    "created_at": now,
                }
            )
        if not rows:
            return

        chunk_size = max(1, int(self._sync_file_rows_chunk_size or 100))
        for start in range(0, len(rows), chunk_size):
            chunk = rows[start : start + chunk_size]

            def _write_chunk(db: Session) -> None:
                dialect_name = db.get_bind().dialect.name
                for payload in chunk:
                    db.execute(self._build_sync_execution_file_upsert_stmt(payload, dialect_name=dialect_name))

            self._write_with_session(_write_chunk)
        if active_only:
            missing_stmt = (
                update(SyncExecutionFile)
                .where(
                    SyncExecutionFile.sync_execution_id == int(execution_id),
                    SyncExecutionFile.status.in_(["pending", "syncing"]),
                )
                .values(status="success", message=None, updated_at=now)
            )
            if active_paths:
                missing_stmt = missing_stmt.where(~SyncExecutionFile.path.in_(sorted(active_paths)))
            self._write_with_session(lambda db: db.execute(missing_stmt))

    def _mark_inflight_rows_aborted(self, execution_id: int) -> None:
        self._write_with_session(
            lambda db: db.execute(
                update(SyncExecutionFile)
                .where(
                    SyncExecutionFile.sync_execution_id == int(execution_id),
                    SyncExecutionFile.status.in_(["pending", "syncing"]),
                )
                .values(status="aborted", message="aborted", updated_at=datetime.now(timezone.utc).replace(tzinfo=None))
            )
        )

    def _mark_inflight_rows_failed(self, execution_id: int, message: str = "failed") -> None:
        err_msg = str(message or "failed").strip()[:240] or "failed"
        self._write_with_session(
            lambda db: db.execute(
                update(SyncExecutionFile)
                .where(
                    SyncExecutionFile.sync_execution_id == int(execution_id),
                    SyncExecutionFile.status.in_(["pending", "syncing"]),
                )
                .values(status="failed", message=err_msg, updated_at=datetime.now(timezone.utc).replace(tzinfo=None))
            )
        )

    def _persist_progress(self, *, execution_id: int, log: ExecutionLog, stats: dict[str, Any], run_log: str | None = None) -> None:
        stats = dict(stats)
        stats["log_version"] = int(log.version)
        values: dict[str, Any] = {
            "stage": log.stage,
            "heartbeat_at": datetime.now(timezone.utc).replace(tzinfo=None),
            "stats_json": json.dumps(stats, ensure_ascii=False),
            "message": str(stats.get("dl302_task_id") or ""),
        }
        if run_log is not None:
            values["run_log"] = run_log
        self._write_with_session(
            lambda db: db.execute(
                update(SyncExecution)
                .where(SyncExecution.id == int(execution_id))
                .values(**values)
            )
        )
