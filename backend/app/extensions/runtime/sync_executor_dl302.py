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
from app.extensions.runtime.sync_plugin_loader import sync_sync_plugin_definitions
from app.extensions.runtime.sync_plugin_registry import SyncPluginRegistry
from app.models.sync_execution import SyncExecution
from app.models.sync_execution_file import SyncExecutionFile
from app.models.sync_task import SyncTask
from app.thirdparty.dl302_grpc_client import is_grpc_error, is_transient_grpc_error
from app.models.sync_task_lock import SyncTaskLock
from app.services.account_write_coordinator import (
    acquire_account_write,
    mark_account_write_epoch,
    normalize_account_key,
)
from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths
from app.services.notifications.sync_notify import send_sync_execution_notification
from app.services.sync_tasks import (
    get_netdisk_sync_base_path,
    is_path_within_base,
    local_sync_root,
    validate_netdisk_sync_account,
)
from app.thirdparty.dl302_grpc_client import cancel_copy_task, get_copy_task, list_copy_task_items, submit_copy_task

logger = logging.getLogger(__name__)
_NATIVE_SYNC_DST_DRIVES = ("cloud189", "115", "cloud139")
_VIDEO_EXTS_SYNC = frozenset({
    ".mp4", ".mkv", ".avi", ".mov", ".ts", ".flv", ".wmv", ".webm",
    ".m4v", ".m2ts", ".rmvb", ".mpg", ".mpeg", ".vob", ".3gp",
})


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


class SyncCancelled(Exception):
    def __init__(self, message: str = "cancelled"):
        super().__init__(message)
        self.message = message


class _CancelChecker:
    def __init__(self, sync_execution_id: int):
        self.sync_execution_id = int(sync_execution_id)
        self._cancelled = False
        self._message: str | None = None
        self._last_check_ts = 0.0

    @property
    def message(self) -> str | None:
        return self._message

    def is_cancelled(self) -> bool:
        if self._cancelled:
            return True
        now_ts = time.time()
        if now_ts - self._last_check_ts < 0.8:
            return False
        self._last_check_ts = now_ts
        with SessionLocal() as rdb:
            row = (
                rdb.execute(
                    select(SyncExecution.cancel_requested_at, SyncExecution.cancel_message).where(SyncExecution.id == self.sync_execution_id)
                )
                .first()
            )
        if not row:
            return False
        cancel_requested_at, cancel_message = row
        if cancel_requested_at is None:
            return False
        self._cancelled = True
        self._message = str(cancel_message).strip() if cancel_message else None
        return True

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled():
            raise SyncCancelled(self._message or "cancelled")


class Dl302SyncExecutor:
    _sync_file_rows_chunk_size = 100
    _sqlite_write_attempts = 6
    _sqlite_write_backoff_seconds = 0.05
    _sqlite_write_max_backoff_seconds = 0.5

    def __init__(self, db: Session | None):
        self.db = db

    @staticmethod
    def _read_with_session(loader):
        with SessionLocal() as db:
            return loader(db)

    @classmethod
    def _lock_retry_sleep_seconds(cls, attempt: int) -> float:
        sleep_s = float(cls._sqlite_write_backoff_seconds or 0.0) * (2 ** max(0, int(attempt) - 1))
        max_sleep_s = float(cls._sqlite_write_max_backoff_seconds or 0.0)
        if max_sleep_s > 0:
            sleep_s = min(sleep_s, max_sleep_s)
        return max(0.0, sleep_s)

    @classmethod
    def _write_with_session(cls, writer):
        attempts = max(1, int(cls._sqlite_write_attempts or 1))
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            with SessionLocal() as db:
                try:
                    result = writer(db)
                    db.commit()
                    return result
                except Exception as exc:
                    db.rollback()
                    if attempt >= attempts or not is_lock_error(exc):
                        raise
                    last_exc = exc
            sleep_s = cls._lock_retry_sleep_seconds(attempt)
            if sleep_s > 0:
                time.sleep(sleep_s)
        if last_exc is not None:
            raise last_exc
        raise OperationalError("sqlite write retry exhausted", None, None)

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

        log = log or ExecutionLog()
        log.set_stage("start")
        if not log.lines:
            log.section("同步开始")
            log.line(f"执行时间: {log.started_at.strftime('%Y-%m-%d %H:%M:%S')}")
            log.line(f"任务名称: {str(getattr(task, 'name', '') or '')}")
            log.line("")

        source = self._build_endpoint(task, side="source")
        target = self._build_endpoint(task, side="target")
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
        dl302_task_id = ""
        cancel_sent = False
        last_status = ""
        last_task_message = ""
        last_task_message_ts = 0.0
        item_event_cache: dict[str, tuple[str, str, int, int, str]] = {}
        last_stats: dict[str, Any] = dict(initial_stats)
        cached_items: list[Any] = []
        last_items_fetch_ts = 0.0
        last_persisted_log_version = -1

        def _run_log_if_changed() -> str | None:
            nonlocal last_persisted_log_version
            if int(log.version) == last_persisted_log_version:
                return None
            last_persisted_log_version = int(log.version)
            return log.render()

        def _final_items_for_refresh() -> list[Any]:
            # 停止/异常时 cached_items 可能是节流下的旧快照，优先拉一次最新状态
            if dl302_task_id:
                try:
                    resp = list_copy_task_items(task_id=dl302_task_id)
                    fetched = list(getattr(resp, "items", []) or [])
                    if fetched:
                        return fetched
                except Exception as fetch_exc:
                    logger.debug("fetch final copy task items skipped task_id=%s err=%s", dl302_task_id, fetch_exc)
            return list(cached_items)

        def persist_execution_state(*, stats_payload: dict[str, Any] | None = None, message: str | None = None) -> None:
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
                native_stats, native_items = self._run_native_netdisk_sync(
                    execution_id=int(execution.id),
                    source=source,
                    target=target,
                    strategy=strategy,
                    task_mode=str(getattr(task, "mode", "one_way") or "one_way"),
                    log=log,
                    cancel_checker=cancel_checker,
                    initial_stats=initial_stats,
                    persist_execution_state=persist_execution_state,
                )
                cached_items = native_items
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
                try:
                    self._trigger_post_sync_lsdir_refresh(target=target, items=native_items, log=log)
                except Exception as exc:
                    log.line(f"WARN: ls_dir 缓存刷新触发失败 err={str(exc).strip() or type(exc).__name__}")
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

            log.set_stage("submit")
            log.section("提交 dl302 复制任务")
            log.line(f"源端: type={source.type} drive={source.drive_type} account={source.account_name or '-'} path={source.path}")
            log.line(f"目标端: type={target.type} drive={target.drive_type} account={target.account_name or '-'} path={target.path}")
            persist_execution_state(stats_payload=initial_stats)
            submit_resp = submit_copy_task(
                src_drive_type=source.drive_type,
                src_account=source.account_name,
                src_path=source.path,
                dst_drive_type=target.drive_type,
                dst_account=target.account_name,
                dst_path=target.path,
                conflict_policy=conflict_policy,
                concurrency=int(getattr(strategy, "concurrency", 4) or 4),
                auto_wash=bool(getattr(strategy, "auto_wash", True)),
            )
            dl302_task_id = str(getattr(submit_resp, "task_id", "") or "").strip()
            if not dl302_task_id:
                raise RuntimeError("dl302 copy task id 为空")
            log.line(f"dl302_task_id={dl302_task_id}")
            persisted_stats = dict(initial_stats)
            persisted_stats["dl302_task_id"] = dl302_task_id
            persist_execution_state(stats_payload=persisted_stats, message=dl302_task_id)
            self._emit_progress(log, persisted_stats)
            last_stats = dict(persisted_stats)

            task_resp = None
            items = list(cached_items)
            task_status = "pending"
            while True:
                cancel_checker.raise_if_cancelled()
                try:
                    task_resp = get_copy_task(task_id=dl302_task_id)
                    task_status = str(getattr(task_resp, "status", "") or "").strip() or "pending"
                    fetched_items = False
                    items = cached_items
                    if self._should_fetch_copy_task_items(
                        task_resp,
                        task_status=task_status,
                        has_cached_items=bool(cached_items),
                        last_fetch_ts=last_items_fetch_ts,
                    ):
                        items_resp = list_copy_task_items(task_id=dl302_task_id)
                        items = list(getattr(items_resp, "items", []) or [])
                        cached_items = items
                        last_items_fetch_ts = time.monotonic()
                        fetched_items = True
                except Exception as exc:
                    if self._is_transient_rpc_error(exc):
                        log.line(f"dl302 轮询超时，稍后重试: {self._rpc_error_text(exc)}")
                        self._persist_progress(execution_id=int(execution.id), log=log, stats=last_stats, run_log=_run_log_if_changed())
                        time.sleep(1.5)
                        continue
                    raise

                stats = self._build_stats(task_resp, items, dl302_task_id=dl302_task_id, prev_stats=last_stats)
                task_message = str(getattr(task_resp, "message", "") or "").strip()
                recent_events = last_stats.get("recent_events")
                if isinstance(recent_events, list):
                    stats["recent_events"] = list(recent_events)
                if fetched_items:
                    self._sync_file_rows(int(execution.id), items, active_only=task_status in {"pending", "running"})

                if task_status != last_status:
                    log.set_stage(self._map_stage(task_status))
                    log.line(
                        f"dl302 状态: {task_status} "
                        f"items={int(stats.get('done_files', 0) or 0)}/{int(stats.get('total_files', 0) or 0)} "
                        f"bytes={int(stats.get('done_bytes', 0) or 0)}/{int(stats.get('total_bytes', 0) or 0)}"
                    )
                    last_status = task_status

                if task_message and task_message != "ok" and task_message != last_task_message:
                    now_ts = time.monotonic()
                    if not last_task_message or (now_ts - float(last_task_message_ts)) >= 5.0:
                        log.line(f"dl302 进度: {task_message}")
                        last_task_message = task_message
                        last_task_message_ts = now_ts

                if fetched_items:
                    for item in items:
                        path = self._item_path(item)
                        status = str(getattr(item, "status", "") or "").strip() or "pending"
                        signature = self._item_event_signature(item)
                        prev = item_event_cache.get(path)
                        if prev == signature:
                            continue
                        item_event_cache[path] = signature
                        mapped_status = self._map_item_status(status)
                        msg = self._item_event_message(item)
                        if status in {"running", "done", "failed", "skipped", "cancelled"}:
                            if status in {"failed", "cancelled"}:
                                suffix = f" msg={msg}" if msg else ""
                                log.line(f"文件状态: {status} path={path}{suffix}")
                            event = self._build_progress_event(item, path=path, status=mapped_status, message=msg or None)
                            self._push_recent_event(stats, event)
                            self._emit_progress(log, stats, event=event)

                if cancel_checker.is_cancelled() and not cancel_sent:
                    try:
                        cancel_copy_task(task_id=dl302_task_id)
                        cancel_sent = True
                        log.line("已向 dl302 发送取消请求")
                    except Exception as exc:
                        log.line(f"dl302 取消请求失败: {str(exc).strip() or type(exc).__name__}")

                self._persist_progress(execution_id=int(execution.id), log=log, stats=stats, run_log=_run_log_if_changed())
                self._emit_progress(log, stats)
                last_stats = dict(stats)

                if task_status in {"done", "failed", "cancelled"}:
                    break

                time.sleep(1.0)

            final_resp = task_resp
            final_items = list(items or [])
            final_stats = self._build_stats(final_resp, final_items, dl302_task_id=dl302_task_id, prev_stats=last_stats)
            recent_events = last_stats.get("recent_events")
            if isinstance(recent_events, list):
                final_stats["recent_events"] = list(recent_events)
            self._sync_file_rows(int(execution.id), final_items, active_only=False)

            final_status = str(getattr(final_resp, "status", "") or "").strip() or "failed"
            if final_status == "done":
                log.set_stage("done")
                log.section("同步完成")
                log.line(
                    f"完成: items={int(getattr(final_resp, 'done_items', 0) or 0)}/{int(getattr(final_resp, 'total_items', 0) or 0)} "
                    f"bytes={int(getattr(final_resp, 'done_bytes', 0) or 0)}/{int(getattr(final_resp, 'total_bytes', 0) or 0)}"
                )
                execution.status = "success"
                execution.message = "success"
                try:
                    self._run_sync_plugins(
                        task=task,
                        source=source,
                        target=target,
                        strategy=strategy,
                        execution_id=int(execution.id),
                        stats=final_stats,
                        log=log,
                    )
                finally:
                    log.set_stage("done")
            elif final_status == "cancelled":
                self._mark_inflight_rows_aborted(int(execution.id))
                log.set_stage("aborted")
                log.section("已停止")
                log.line(str(getattr(final_resp, "message", "") or "cancelled"))
                execution.status = "aborted"
                execution.message = str(getattr(final_resp, "message", "") or "cancelled")
            else:
                last_error = str(getattr(final_resp, "last_error", "") or getattr(final_resp, "message", "") or "failed").strip() or "failed"
                log.set_stage("error")
                log.section("异常")
                log.line(last_error)
                execution.status = "failed"
                execution.message = last_error

            # 无论 done/cancelled/failed，只要有成功复制的文件就刷新对应目录的 lsdir 缓存
            try:
                self._trigger_post_sync_lsdir_refresh(target=target, items=final_items, log=log)
            except Exception as exc:
                log.line(f"WARN: ls_dir 缓存刷新触发失败 err={str(exc).strip() or type(exc).__name__}")

            execution.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            execution.stage = log.stage
            final_stats["log_version"] = int(log.version)
            execution.stats_json = json.dumps(final_stats, ensure_ascii=False)
            execution.run_log = log.render()
            execution.heartbeat_at = datetime.now(timezone.utc).replace(tzinfo=None)
            self._write_with_session(lambda db: db.merge(execution))
            self._write_sync_logs_v2_safe(int(execution.id), execution.run_log)
            _release_lock()
            if execution.status != "aborted":
                with SessionLocal() as ndb:
                    send_sync_execution_notification(ndb, ndb.get(SyncTask, task_id), ndb.get(SyncExecution, int(execution.id)))
            return execution
        except SyncCancelled as exc:
            message = str(getattr(exc, "message", None) or str(exc) or "cancelled").strip() or "cancelled"
            if dl302_task_id and not cancel_sent:
                try:
                    cancel_copy_task(task_id=dl302_task_id)
                except Exception as cancel_exc:
                    logger.debug("cancel dl302 copy task skipped task_id=%s err=%s", dl302_task_id, cancel_exc)
            self._mark_inflight_rows_aborted(int(execution.id))
            log.set_stage("aborted")
            log.section("已停止")
            log.line(message)
            # 已复制成功的文件仍需刷新目录缓存（尽力而为）
            try:
                aborted_items = _final_items_for_refresh()
                self._sync_file_rows(int(execution.id), aborted_items, active_only=False)
                self._mark_inflight_rows_aborted(int(execution.id))
                self._trigger_post_sync_lsdir_refresh(target=target, items=aborted_items, log=log)
            except Exception as abort_refresh_exc:
                logger.debug("aborted sync post-refresh skipped err=%s", abort_refresh_exc)
            execution.status = "aborted"
            execution.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            execution.stage = log.stage
            execution.run_log = log.render()
            execution.message = f"aborted: {message}"
            execution.heartbeat_at = datetime.now(timezone.utc).replace(tzinfo=None)
            self._write_with_session(lambda db: db.merge(execution))
            self._write_sync_logs_v2_safe(int(execution.id), execution.run_log)
            _release_lock()
            return execution
        except Exception as exc:
            # D-38: 若底层仍触及已移除的 Go dl302 stub（RuntimeError），统一翻译为业务码 SYNC_BACKEND_UNAVAILABLE (400)
            if isinstance(exc, RuntimeError) and ("dl302" in str(exc) or "v2.33" in str(exc)):
                exc = ApiError(
                    code="SYNC_BACKEND_UNAVAILABLE",
                    http_status=400,
                    message=f"同步后端不可用：{exc}（纯 Python 原生跨盘同步当前支持目标：天翼云盘 cloud189、115 网盘）",
                )
            message = str(getattr(exc, "message", None) or str(exc) or type(exc).__name__).strip()
            log.set_stage("error")
            log.section("异常")
            log.line(message)
            # 已复制成功的文件仍需刷新目录缓存（尽力而为）
            try:
                self._trigger_post_sync_lsdir_refresh(target=target, items=_final_items_for_refresh(), log=log)
            except Exception as err_refresh_exc:
                logger.debug("failed sync post-refresh skipped err=%s", err_refresh_exc)
            execution.status = "failed"
            execution.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            execution.stage = log.stage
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
    ) -> tuple[dict[str, Any], list[Any]]:
        """D-37 / v2.41.0: 纯 Python 原生跨盘同步执行器（支持目标 cloud189 / 115 / cloud139 + 删源/假后缀/强制洗码/仅重试失败项）。"""
        from types import SimpleNamespace
        from app.services import cloud115_upload, cloud139_upload, cloud189_upload, drive_trash, library_migrate
        from app.services.account_resolver import resolve_write_adapter
        from app.services.file_manager import invalidate_lsdir_cache_for_paths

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
        persist_execution_state(stats_payload=stats, message=f"native:{len(files)} files")
        self._emit_progress(log, stats)

        dir_fid_cache: dict[str, str] = {}
        item_records: list[Any] = []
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
            path_rel: str,
            status: str,
            size_val: int,
            done_val: int,
            msg_text: str | None = None,
            *,
            progress_percent: float | None = None,
        ) -> None:
            ev: dict[str, Any] = {
                "action": "copy",
                "path": path_rel,
                "status": status,
                "size": int(size_val),
                "done_bytes": int(done_val),
                "message": msg_text,
                "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            if progress_percent is not None:
                ev["progress_percent"] = round(max(0.0, min(100.0, float(progress_percent))), 1)
            self._push_recent_event(stats, ev)
            self._emit_progress(log, stats, event=ev)

        def _flush_monotonic_progress(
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
            _push_native_event(rel_path, "syncing", file_size, up_val, live_msg, progress_percent=pct if file_size > 0 else None)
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
            file_started_mono = time.monotonic()
            file_milestone: dict[str, Any] = {"bucket": 0, "log_mono": file_started_mono}

            log.line(f"[开始传输] {rel} ({_fmt_bytes(size)}) · {source.drive_type} → {target.drive_type}")
            _push_native_event(rel, "syncing", size, 0, "检查目录/秒传预检...", progress_percent=0.0 if size > 0 else None)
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
                            and (not size or e["size"] == size or (apply_wash and abs(int(e["size"]) - size) <= 64))
                            for e in existing
                        ):
                            already_exists = True
                if already_exists:
                    stats["done_files"] = int(stats.get("done_files", 0)) + 1
                    stats["skipped_files"] = int(stats.get("skipped_files", 0)) + 1
                    done_bytes_base += size
                    stats["done_bytes"] = max(int(stats.get("done_bytes", 0) or 0), done_bytes_base)
                    item_records.append(SimpleNamespace(path=rel, dst_path=full_dst, status="skipped", size=size, done_bytes=size, message="已存在跳过"))
                    _push_native_event(rel, "skipped", size, size, "已存在跳过")
                    log.line(f"[已存在跳过] {rel} ({_fmt_bytes(size)})")
                    persist_execution_state(stats_payload=stats)
                    continue

                def _on_upload_progress(
                    uploaded: int,
                    _expected: int,
                    _rel: str = rel,
                    _sz: int = size,
                    _st: float = file_started_mono,
                    _ms: dict[str, Any] = file_milestone,
                ) -> None:
                    if cancel_checker.is_cancelled():
                        cancel_event.set()
                    _flush_monotonic_progress(_rel, _sz, uploaded, file_started_mono=_st, milestone_state=_ms, force=False)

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
                        raw_sz = int(size or 0)
                        upload_size = (raw_sz + len(wash_pad)) if raw_sz > 0 else 0
                        cloud115_upload.upload_stream(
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
                        raw_sz_139 = int(size or 0)
                        upload_size = (raw_sz_139 + len(wash_pad)) if raw_sz_139 > 0 else 0
                        cloud139_upload.upload_stream(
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
                        cloud189_upload.upload_stream(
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
                ok_msg_parts = ["ok"]
                if file_name != orig_file_name:
                    ok_msg_parts.append(f"假后缀:{file_name}")
                if apply_wash:
                    ok_msg_parts.append("已洗码")
                if delete_source and source.account_id:
                    same_account = (
                        (target.account_id and int(source.account_id) == int(target.account_id))
                        or (
                            source.account_name
                            and target.account_name
                            and str(source.account_name).strip() == str(target.account_name).strip()
                            and str(source.drive_type or "").strip().lower() == str(target.drive_type or "").strip().lower()
                        )
                    )
                    if same_account and library_migrate._clean(full_src) == library_migrate._clean(full_dst):
                        log.line(f"[防自毁保护] {rel} 源与目标指向同账号同路径（{full_src}），已跳过删源")
                        ok_msg_parts.append("防自毁跳过删源")
                    else:
                        try:
                            with SessionLocal() as ddb:
                                trash_res = drive_trash.trash_drive_files(
                                    ddb,
                                    account_id=int(source.account_id),
                                    fids=[fid] if fid else None,
                                    paths=[full_src],
                                    dry_run=False,
                                    confirm=True,
                                    permanent=False,
                                    deleted_by="sync_task",
                                    reason="跨盘同步完成后自动清理源文件",
                                )
                                trashed_cnt = int((trash_res or {}).get("trashed_count") or 0)
                                if trashed_cnt > 0:
                                    invalidate_lsdir_cache_for_paths(ddb, account_id=int(source.account_id), paths=[full_src])
                                    ddb.commit()
                                    stats["source_deleted_files"] = int(stats.get("source_deleted_files", 0)) + 1
                                    ok_msg_parts.append("已删源")
                                else:
                                    ddb.rollback()
                                    raw_errs = (trash_res or {}).get("errors") or []
                                    hint = "; ".join(str(x) for x in raw_errs[:2]) if raw_errs else "trashed_count=0"
                                    log.line(f"[删源警告] {rel} 上传成功但源文件未移入回收站：{hint}")
                                    ok_msg_parts.append("删源未命中")
                        except Exception as del_exc:
                            logger.warning("native sync delete source failed path=%s err=%s", full_src, del_exc)
                            log.line(f"[删源警告] {rel} 上传成功但删除源文件失败：{del_exc}")
                            ok_msg_parts.append("删源失败")

                file_elapsed = max(0.01, time.monotonic() - file_started_mono)
                speed_summary = (
                    "秒传完成"
                    if (size >= 50 * 1024 * 1024 and file_elapsed < 1.5 and not apply_wash)
                    else f"耗时 {file_elapsed:.1f}s · 均速 {_fmt_speed(size, file_elapsed)}"
                )
                ok_msg = " · ".join(ok_msg_parts + [speed_summary])
                stats["done_files"] = int(stats.get("done_files", 0)) + 1
                stats["copied_files"] = int(stats.get("copied_files", 0)) + 1
                done_bytes_base += size
                stats["done_bytes"] = max(int(stats.get("done_bytes", 0) or 0), done_bytes_base)
                item_records.append(SimpleNamespace(path=rel, dst_path=full_dst, status="done", size=size, done_bytes=size, message=ok_msg))
                _push_native_event(rel, "success", size, size, ok_msg, progress_percent=100.0)
                log.line(f"[同步完成] {rel} ({_fmt_bytes(size)} · {speed_summary}) [{ok_msg}]")
            except (
                cloud189_upload.Cloud189UploadCancelled,
                cloud115_upload.Cloud115UploadCancelled,
                cloud139_upload.Cloud139UploadCancelled,
            ):
                raise SyncCancelled(cancel_checker.message or "cancelled")
            except Exception as item_exc:
                stats["done_files"] = int(stats.get("done_files", 0)) + 1
                stats["failed_files"] = int(stats.get("failed_files", 0)) + 1
                err_txt = str(getattr(item_exc, "message", None) or str(item_exc) or type(item_exc).__name__).strip()
                item_records.append(SimpleNamespace(path=rel, dst_path=full_dst, status="failed", size=size, done_bytes=0, message=err_txt))
                _push_native_event(rel, "failed", size, 0, err_txt)
                log.line(f"同步失败: {rel} err={err_txt}")
            self._sync_file_rows(execution_id, item_records, active_only=False)
            persist_execution_state(stats_payload=stats)
            self._emit_progress(log, stats)

        return stats, item_records

    @staticmethod
    def _write_sync_logs_v2_safe(sync_execution_id: int, run_log: str | None) -> None:
        try:
            from app.services.execution_logs_v2 import persist_sync_execution_logs_v2

            with SessionLocal() as w:
                persist_sync_execution_logs_v2(w, sync_execution_id=sync_execution_id, run_log=run_log)
                w.commit()
        except Exception as exc:
            logger.debug("dl302 同步日志拆表 v2 写入跳过 sync_execution_id=%s err=%s", sync_execution_id, exc)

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

    def _is_transient_rpc_error(self, exc: Exception) -> bool:
        return is_transient_grpc_error(exc)

    def _rpc_error_text(self, exc: Exception) -> str:
        if not is_grpc_error(exc):
            return str(exc).strip() or type(exc).__name__
        code_fn = getattr(exc, "code", None)
        details_fn = getattr(exc, "details", None)
        code = code_fn() if callable(code_fn) else None
        details = details_fn() if callable(details_fn) else ""
        detail_text = str(details or "").strip()
        if detail_text:
            return f"{code.name if code else 'RPC_ERROR'}: {detail_text}"
        return code.name if code else (str(exc).strip() or type(exc).__name__)

    def _map_stage(self, status: str) -> str:
        return {
            "pending": "queue",
            "running": "copy",
            "done": "done",
            "failed": "error",
            "cancelled": "aborted",
        }.get(str(status or "").strip(), "copy")

    def _build_stats(self, task_resp, items, *, dl302_task_id: str, prev_stats: dict[str, Any] | None = None) -> dict[str, Any]:
        skipped = 0
        copied = 0
        failed = 0
        computed_done_bytes = 0
        for item in items:
            status = self._map_item_status(str(getattr(item, "status", "") or "").strip())
            if status == "skipped":
                skipped += 1
            elif status == "success":
                copied += 1
                computed_done_bytes += int(getattr(item, "size", 0) or 0)
            elif status == "failed":
                failed += 1
            elif status == "syncing":
                computed_done_bytes += self._item_progress_bytes(item)
        prev_stats = prev_stats or {}
        prev_copied = max(0, int(prev_stats.get("copied_files", 0) or 0))
        prev_skipped = max(0, int(prev_stats.get("skipped_files", 0) or 0))
        done_total = max(0, int(getattr(task_resp, "done_items", 0) or 0))
        known_skipped = max(skipped, prev_skipped)
        known_copied = max(copied, prev_copied)
        known_done = known_copied + known_skipped
        if done_total > known_done:
            # Running-state item queries may omit successful/skipped rows entirely.
            # Keep known skipped counts and attribute the unresolved done delta to copied
            # until a terminal full refresh arrives.
            known_copied += done_total - known_done
        done_bytes = int(getattr(task_resp, "done_bytes", 0) or 0)
        if computed_done_bytes > done_bytes:
            done_bytes = computed_done_bytes
        total_bytes = int(getattr(task_resp, "total_bytes", 0) or 0)
        if total_bytes > 0 and done_bytes > total_bytes:
            done_bytes = total_bytes
        return {
            "total_files": int(getattr(task_resp, "total_items", 0) or 0),
            "done_files": done_total,
            "copied_files": known_copied,
            "deleted_files": 0,
            "skipped_files": known_skipped,
            "failed_files": int(getattr(task_resp, "failed_items", 0) or failed),
            "total_bytes": total_bytes,
            "done_bytes": done_bytes,
            "dl302_task_id": dl302_task_id,
        }

    def _copy_task_items_poll_interval_seconds(self, total_items: int) -> float:
        total = max(0, int(total_items or 0))
        if total >= 5000:
            return 10.0
        if total >= 2000:
            return 6.0
        if total >= 500:
            return 3.0
        return 1.0

    def _should_fetch_copy_task_items(
        self,
        task_resp,
        *,
        task_status: str,
        has_cached_items: bool,
        last_fetch_ts: float,
    ) -> bool:
        if task_status in {"done", "failed", "cancelled"}:
            return True
        if not has_cached_items:
            return True
        total_items = int(getattr(task_resp, "total_items", 0) or 0)
        return (time.monotonic() - float(last_fetch_ts)) >= self._copy_task_items_poll_interval_seconds(total_items)

    def _build_progress_event(self, item, *, path: str, status: str, message: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "action": "copy",
            "status": str(status or "").strip() or "pending",
            "path": str(path or "").strip(),
        }
        size = int(getattr(item, "size", 0) or 0)
        if size > 0:
            payload["size"] = size
        stage = str(getattr(item, "stage", "") or "").strip()
        if stage:
            payload["stage"] = stage
            payload["stage_label"] = self._stage_label(stage)
        stage_done = int(getattr(item, "stage_done", 0) or 0)
        stage_total = int(getattr(item, "stage_total", 0) or 0)
        if stage_done > 0:
            payload["stage_done"] = stage_done
        if stage_total > 0:
            payload["stage_total"] = stage_total
        progress_percent = self._item_progress_percent(item)
        if progress_percent is not None:
            payload["progress_percent"] = progress_percent
        if message:
            payload["message"] = str(message)
        return payload

    def _item_progress_percent(self, item) -> float | None:
        total = int(getattr(item, "stage_total", 0) or 0)
        done = int(getattr(item, "stage_done", 0) or 0)
        if total <= 0:
            return None
        done = max(0, min(done, total))
        return round((done / total) * 100.0, 1)

    def _item_progress_bytes(self, item) -> int:
        size = int(getattr(item, "size", 0) or 0)
        stage_total = int(getattr(item, "stage_total", 0) or 0)
        if size <= 0 and stage_total > 0:
            size = stage_total
        if size < 0:
            size = 0
        status = str(getattr(item, "status", "") or "").strip()
        if status == "done":
            return size
        if status != "running":
            return 0
        total = stage_total if stage_total > 0 else size
        done = int(getattr(item, "stage_done", 0) or 0)
        done = max(0, done)
        if total > 0:
            done = min(done, total)
        if size > 0:
            done = min(done, size)
        stage = str(getattr(item, "stage", "") or "").strip()
        if stage == "downloading":
            return done // 3
        if stage == "hashing":
            return size // 3 + done // 3
        if stage == "uploading":
            return (2 * size) // 3 + done // 3
        if stage in {"rapid_upload", "export_rapid", "done"}:
            return size
        return min(done, size) if size > 0 else done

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
        return str(getattr(item, "last_error", "") or "").strip()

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

    def _item_event_signature(self, item) -> tuple[str, str, int, int, str]:
        return (
            str(getattr(item, "status", "") or "").strip(),
            str(getattr(item, "stage", "") or "").strip(),
            int(getattr(item, "stage_done", 0) or 0),
            int(getattr(item, "stage_total", 0) or 0),
            str(getattr(item, "last_error", "") or "").strip(),
        )

    def _push_recent_event(self, stats: dict[str, Any], event: dict[str, Any], *, limit: int = 100) -> None:
        items = stats.get("recent_events")
        if not isinstance(items, list):
            items = []
        items.append(dict(event or {}))
        if len(items) > int(limit):
            items = items[-int(limit) :]
        stats["recent_events"] = items

    def _emit_progress(self, log: ExecutionLog, stats: dict[str, Any], event: dict[str, Any] | None = None) -> None:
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
        account_id: int,
        mutated_paths: list[str],
        copied_file_paths: list[str],
        log: ExecutionLog,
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
                    want_strm=True,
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
        target: Dl302Endpoint,
        items,
        log: ExecutionLog,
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
            refreshed_ok = True
            log.line(
                "ls_dir 缓存刷新: 完成"
                f" account_id={int(target.account_id)} target={base} copied_files={copied}"
                f" touched_dirs={len(relative_dirs)} scanned_dirs={int(getattr(stats, 'scanned_dirs', 0) or 0)}"
                f" cached_items={int(getattr(stats, 'cached_items', 0) or 0)}"
            )
        except Exception as exc:
            log.line(f"ls_dir 缓存刷新: 失败（将交由后置管线补刷） err={exc}")

        # 统一上报变更协调中枢（失效适配器缓存、未刷成时标记脏目录，并防抖唤醒匹配监控整理源）
        try:
            from app.services.cache_freshness_coordinator import notify_mutation

            notify_mutation(
                {
                    "id": int(target.account_id),
                    "name": str(target.account_name or ""),
                    "drive_type": str(target.drive_type or ""),
                },
                mutated,
                write_through_done=refreshed_ok,
                invalidate_adapter_cache=True,
                source="sync_executor.post_sync_refresh",
                wake_monitor=True,
            )
        except Exception as hook_exc:
            logger.debug("sync_executor unified monitor wakeup skipped err=%s", hook_exc)

        # 统一汇入 PostIngestPipeline：串行推进 STRM → Sidecar → NFO → Emby/Jellyfin/飞牛刷库 → CAS → Prewarm
        self._enqueue_post_sync_ingest(
            account_id=int(target.account_id),
            mutated_paths=mutated,
            copied_file_paths=copied_file_paths,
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

            addition: dict[str, Any] = {}
            raw_addition = getattr(task, "addition_json", None)
            if raw_addition:
                try:
                    parsed = json.loads(raw_addition)
                except Exception:
                    parsed = None
                if isinstance(parsed, dict):
                    addition = parsed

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
