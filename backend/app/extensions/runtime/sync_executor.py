from __future__ import annotations

import hashlib
import json
import logging
import os
import posixpath
import secrets
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from treelib import Tree

from app.core.errors import ApiError, bad_request
from app.core.path_utils import (
    _checked_media_path, ensure_local_sync_root, is_media_staging_name, matches_media_identity, media_identity,
    media_output, verify_published_media,
)
from app.db.session import SessionLocal
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime import sync_openlist_target_guard as scan_guard
from app.extensions.runtime import sync_openlist_delete_guard as delete_guard
from app.extensions.runtime.sync_target_paths import destination_key, native_sync_plan, reserve_destination
from app.extensions.runtime.plugin_hooks import PluginHookRunner
from app.extensions.runtime.sync_executor_dl302 import Dl302SyncExecutor, apply_fake_ext, match_only_paths
from app.extensions.runtime.sync_plugin_loader import sync_sync_plugin_definitions
from app.extensions.runtime.sync_plugin_registry import SyncPluginRegistry
from app.services.sync_plugin_legacy_migration import disabled_media_kinds, sync_task_addition
from app.models.sync_execution import SyncExecution
from app.models.sync_execution_file import SyncExecutionFile
from app.models.sync_file_snapshot import SyncFileSnapshot
from app.models.sync_task import SyncTask
from app.models.sync_task_lock import SyncTaskLock
from app.services import audit
from app.services.account_write_coordinator import (
    acquire_account_write,
    normalize_account_key,
)
from app.services.notifications.sync_notify import send_sync_execution_notification
from app.services.openlist_client_factory import get_openlist_client

logger = logging.getLogger(__name__)


def audit_sync_run_exception(
    exc: Exception,
    *,
    task_name: str,
    task_id: int | None = None,
    actor: Any = None,
    source: str = audit.SOURCE_MANUAL,
    ip: str | None = None,
) -> None:
    """同步任务运行异常的审计兜底。

    若异常已由执行器内部审计过（打了 _sync_run_audited 标记）则不重复记录。
    """
    if bool(getattr(exc, "_sync_run_audited", False)):
        return
    try:
        message = str(getattr(exc, "message", None) or str(exc) or type(exc).__name__).strip()
        audit.audit_log_standalone(
            actor=audit.actor_for_source(actor, source),
            action="sync_task.run",
            summary=f"运行同步任务「{task_name}」：失败——{message}",
            target_type="sync_task",
            target_id=task_id,
            target_name=task_name,
            source=source,
            success=False,
            error_message=message,
            ip=ip,
        )
    except Exception as e:
        logger.debug("[audit] sync_task.run 异常审计写入失败: %s", e)


EndpointType = Literal["local", "openlist", "netdisk"]


@dataclass(frozen=True, slots=True)
class FileMeta:
    is_dir: bool
    size: int
    modified_at: float


@dataclass(frozen=True, slots=True)
class Endpoint:
    type: EndpointType
    path: str


@dataclass(frozen=True, slots=True)
class Strategy:
    overwrite: bool
    one_way_delete_extras: bool
    force_refresh: bool
    concurrency: int
    request_interval_seconds: float
    openlist_copy_batch_size: int
    delete_source_after_sync: bool = False
    fake_ext: str = ""
    force_wash_md5: bool = False
    only_paths: tuple[str, ...] = ()


from app.services.transfer_pipeline_common import (
    SyncCancelChecker as _CancelChecker,
    SyncCancelled,
    read_with_short_session,
    verify_copy_size,
    write_sync_logs_v2_safe,
    write_with_short_session,
)


def _now_ts() -> float:
    return time.time()


def _parse_iso_ts(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return 0.0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception as exc:
        logger.debug("parse iso ts failed value=%r err=%s", value, exc)
        return 0.0


def _norm_rel(p: str) -> str:
    p = str(p or "").replace("\\", "/").strip()
    p = p.lstrip("/")
    if not p:
        return ""
    p = posixpath.normpath(p)
    if p == ".":
        return ""
    return p


def _join_openlist(root: str, rel: str) -> str:
    root = str(root or "").strip() or "/"
    if not root.startswith("/"):
        root = "/" + root
    root = posixpath.normpath(root)
    rel = _norm_rel(rel)
    if not rel:
        return root
    return posixpath.normpath(posixpath.join(root, rel))


def _local_sync_root() -> Path:
    backend_dir = Path(__file__).resolve().parents[3]
    return backend_dir / "data" / "sync"


def _resolve_local_path(base: Path, rel: str) -> Path:
    rel = _norm_rel(rel)
    try:
        return _checked_media_path(base / rel, stop_at=base)
    except PermissionError as exc:
        raise bad_request("SYNC_LOCAL_PATH_FORBIDDEN", "本地路径不允许或经过符号链接") from exc


def _same_meta(a: FileMeta | None, b: FileMeta | None) -> bool:
    if a is None or b is None:
        return False
    if a.is_dir != b.is_dir:
        return False
    if a.is_dir:
        return True
    return int(a.size) == int(b.size) and int(a.modified_at) == int(b.modified_at)


class _UploadReader:
    """Count and optionally hash exactly the bytes consumed by the provider."""
    def __init__(self, stream, on_chunk, *, bind):
        self.stream = stream
        self.on_chunk = on_chunk
        self.digest = hashlib.sha256() if bind else None
        self.count = 0

    def read(self, n=-1):
        chunk = self.stream.read(n)
        if chunk:
            self.count += len(chunk)
            if self.digest is not None:
                self.digest.update(chunk)
            if self.on_chunk:
                self.on_chunk(len(chunk))
        return chunk

    def __getattr__(self, name):
        return getattr(self.stream, name)


def _conflict_path(rel: str, ts: str) -> str:
    rel = _norm_rel(rel)
    base, ext = posixpath.splitext(rel)
    return f"{base}(conflict-{ts}){ext}"


class SyncExecutor:
    def __init__(self, db: Session | None):
        self.db = db
        self._openlist_client = None

    @staticmethod
    def _read_with_session(loader):
        return read_with_short_session(loader, session_factory=SessionLocal)

    @staticmethod
    def _write_with_session(writer):
        return write_with_short_session(writer, attempts=1, session_factory=SessionLocal)

    @staticmethod
    def _write_sync_logs_v2_safe(sync_execution_id: int, run_log: str | None) -> None:
        write_sync_logs_v2_safe(sync_execution_id, run_log, session_factory=SessionLocal)

    def _get_openlist_client(self):
        if self._openlist_client is None:
            self._openlist_client = self._read_with_session(lambda db: get_openlist_client(db))
        return self._openlist_client

    def run_sync_task(
        self,
        task: SyncTask,
        *,
        log: ExecutionLog | None = None,
        strategy_override: dict[str, Any] | None = None,
        audit_actor: Any = None,
        audit_source: str = audit.SOURCE_MANUAL,
        audit_ip: str | None = None,
        audit_enabled: bool = True,
    ) -> SyncExecution:
        """运行同步任务入口：统一在成功/异常出口写入运行审计。"""
        if not bool((strategy_override or {}).get("dry_run")):
            from app.services.backup_restore_parts.generational_state import assert_external_writes_enabled

            assert_external_writes_enabled("跨盘同步")
        try:
            execution = self._run_sync_task_body(
                task, log=log, strategy_override=strategy_override
            )
        except Exception as exc:
            if audit_enabled:
                try:
                    audit_sync_run_exception(
                        exc,
                        task_name=str(getattr(task, "name", "") or ""),
                        task_id=getattr(task, "id", None),
                        actor=audit_actor,
                        source=audit_source,
                        ip=audit_ip,
                    )
                    setattr(exc, "_sync_run_audited", True)
                except Exception as audit_exc:
                    logger.debug("audit sync run exception skipped: %s", audit_exc)
            raise
        if audit_enabled:
            self._audit_sync_run(
                task=task, execution=execution, actor=audit_actor,
                source=audit_source, ip=audit_ip,
            )
        return execution

    def _audit_sync_run(
        self,
        *,
        task: SyncTask,
        execution: SyncExecution,
        actor: Any = None,
        source: str = audit.SOURCE_MANUAL,
        ip: str | None = None,
    ) -> None:
        """写入一条同步任务运行审计（成功/中止/失败）。"""
        try:
            name = str(getattr(task, "name", "") or "")
            target_id = getattr(task, "id", None)
            act = audit.actor_for_source(actor, source)
            status = str(getattr(execution, "status", "") or "")
            message = str(getattr(execution, "message", "") or "").strip()
            run_log = getattr(execution, "run_log", None)
            success = status == "success"

            copied = deleted = failed = 0
            try:
                stats = json.loads(getattr(execution, "stats_json", None) or "{}")
                copied = int(stats.get("copied_files", 0) or 0)
                deleted = int(stats.get("deleted_files", 0) or 0)
                failed = int(stats.get("failed_files", 0) or 0)
            except Exception as stat_exc:
                logger.debug("parse sync stats summary skipped: %s", stat_exc)

            if success:
                parts: list[str] = []
                if copied:
                    parts.append(f"复制 {copied} 个文件")
                if deleted:
                    parts.append(f"删除 {deleted} 个文件")
                if failed:
                    parts.append(f"{failed} 个失败")
                tail = ("，" + "，".join(parts)) if parts else "，无变更"
                summary = f"运行同步任务「{name}」：成功{tail}"
                error_message = None
            elif status in ("cancelled", "aborted", "stopped"):
                summary = f"运行同步任务「{name}」：已中止" + (f"——{message}" if message else "")
                error_message = None
            else:
                summary = f"运行同步任务「{name}」：失败——{message}"
                error_message = message or None

            audit.audit_log_standalone(
                actor=act,
                action="sync_task.run",
                summary=summary,
                target_type="sync_task",
                target_id=target_id,
                target_name=name,
                source=source,
                detail=run_log,
                success=success,
                error_message=error_message,
                ip=ip,
            )
        except Exception as e:  # 审计绝不影响主流程
            logger.debug("[audit] sync_task.run 审计写入失败: %s", e)

    def _run_sync_task_body(
        self,
        task: SyncTask,
        *,
        log: ExecutionLog | None = None,
        strategy_override: dict[str, Any] | None = None,
    ) -> SyncExecution:
        if not bool(getattr(task, "enabled", True)):
            raise bad_request("SYNC_TASK_DISABLED", "同步任务已禁用")

        log = log or ExecutionLog()
        log.set_stage("start")
        log.section("同步开始")
        log.line(f"执行时间: {log.started_at.strftime('%Y-%m-%d %H:%M:%S')}")
        log.line(f"任务名称: {str(getattr(task, 'name', '') or '')}")
        log.line("")

        source = Endpoint(type=str(task.source_type or "").strip(), path=str(task.source_path or "").strip())
        target = Endpoint(type=str(task.target_type or "").strip(), path=str(task.target_path or "").strip())
        strategy = self._load_strategy(task, override=strategy_override)
        if "netdisk" in {source.type, target.type}:
            with native_sync_plan(getattr(task, "source_account_id", None), strategy.fake_ext):
                return Dl302SyncExecutor(self.db).run_sync_task(task, log=log, strategy_override=strategy_override)
        mode = str(getattr(task, "mode", "") or "one_way").strip() or "one_way"
        if source.type == "openlist" or target.type == "openlist":
            self._get_openlist_client()

        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "sync start sync_task_id=%s mode=%s source=%s:%s target=%s:%s strategy=%s override=%s",
                int(getattr(task, "id", 0) or 0),
                mode,
                source.type,
                source.path,
                target.type,
                target.path,
                json.dumps(
                    {
                        "overwrite": bool(strategy.overwrite),
                        "one_way_delete_extras": bool(strategy.one_way_delete_extras),
                        "force_refresh": bool(strategy.force_refresh),
                        "concurrency": int(strategy.concurrency),
                        "request_interval_seconds": float(strategy.request_interval_seconds),
                        "openlist_copy_batch_size": int(strategy.openlist_copy_batch_size),
                    },
                    ensure_ascii=False,
                ),
                json.dumps(strategy_override or {}, ensure_ascii=False) if strategy_override else None,
            )

        task_id = int(getattr(task, "id", 0) or 0)
        lock_owner = f"{os.getpid()}:{threading.get_ident()}"
        try:
            lock_now = datetime.now(timezone.utc).replace(tzinfo=None)
            self._write_with_session(lambda db: db.add(SyncTaskLock(sync_task_id=task_id, locked_at=lock_now, owner=lock_owner)))
        except IntegrityError:
            raise ApiError(code="SYNC_TASK_RUNNING", message="同步任务正在执行", http_status=409, detail=str(task_id))

        def _release_lock() -> None:
            try:
                with SessionLocal() as ldb:
                    ldb.execute(delete(SyncTaskLock).where(SyncTaskLock.sync_task_id == task_id))
                    ldb.commit()
            except Exception as lock_exc:
                logger.debug("release sync task lock skipped task_id=%s err=%s", task_id, lock_exc)

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        initial_stats: dict[str, Any] = {
            "total_files": 0,
            "done_files": 0,
            "copied_files": 0,
            "deleted_files": 0,
            "skipped_files": 0,
            "failed_files": 0,
            "recent_events": [],
        }
        execution = SyncExecution(
            sync_task_id=task_id,
            status="running",
            stage=log.stage,
            started_at=now,
            created_at=now,
            heartbeat_at=now,
        )
        execution.stats_json = json.dumps(initial_stats, ensure_ascii=False)
        try:
            def _create_execution(db: Session) -> None:
                db.add(execution)
                db.flush()
                db.expunge(execution)

            self._write_with_session(_create_execution)
        except Exception:
            _release_lock()
            raise
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("sync execution created sync_task_id=%s sync_execution_id=%s", int(task.id), int(execution.id))

        cancel_checker = _CancelChecker(int(execution.id), session_factory=SessionLocal)
        stats: dict[str, Any] = dict(initial_stats)

        def persist_execution_state(*, stats_payload: dict[str, Any] | None = None, message: str | None = None) -> None:
            values: dict[str, Any] = {
                "stage": log.stage,
                "heartbeat_at": datetime.now(timezone.utc).replace(tzinfo=None),
                "run_log": log.render(),
            }
            if stats_payload is not None:
                values["stats_json"] = json.dumps(stats_payload, ensure_ascii=False)
            if message is not None:
                values["message"] = str(message)
            with SessionLocal() as w:
                w.execute(update(SyncExecution).where(SyncExecution.id == int(execution.id)).values(**values))
                w.commit()

        try:
            persist_execution_state(stats_payload=initial_stats)
            if getattr(strategy, "force_wash_md5", False):
                log.line("提示：当前本地/OpenList 同步引擎暂不支持强制洗码（force_wash_md5 仅在原生网盘→网盘流式同步中生效），本次将按原文件同步")
            cancel_checker.raise_if_cancelled()
            log.set_stage("scan")
            log.section("扫描文件")
            persist_execution_state(stats_payload=initial_stats)

            try:
                log.line(f"扫描源端: type={source.type} path={source.path}")
                persist_execution_state(stats_payload=initial_stats)
                source_map = self._scan_endpoint(source, strategy=strategy, cancel_checker=cancel_checker, require_existing=True)
                delete_guard.check_scan(source, source_map, strategy, two_way=mode == "two_way")
            except Exception as e:
                log.line(f"扫描源端失败: type={source.type} path={source.path} err={str(e).strip() or type(e).__name__}")
                persist_execution_state(stats_payload=initial_stats)
                raise
            try:
                log.line(f"扫描目标端: type={target.type} path={target.path}")
                persist_execution_state(stats_payload=initial_stats)
                repair = scan_guard.TargetRepair(target.path) if mode == "one_way" else None
                target_map = self._scan_endpoint(target, strategy=strategy, cancel_checker=cancel_checker,
                                                 repair=repair, require_existing=mode == "two_way")
                if repair and repair.created:
                    strategy = repair.strategy_for_run(strategy)
                    log.line("已补建 OpenList 目标目录。为保护已有文件，本轮已暂停覆盖、镜像删除和删除源文件。")
            except Exception as e:
                log.line(f"扫描目标端失败: type={target.type} path={target.path} err={str(e).strip() or type(e).__name__}")
                persist_execution_state(stats_payload=initial_stats)
                raise

            log.line(f"源: {len(source_map)} 项")
            log.line(f"目标: {len(target_map)} 项")
            persist_execution_state(stats_payload=initial_stats)

            log.set_stage("diff")
            log.section("生成差异")
            persist_execution_state(stats_payload=initial_stats)

            actions = self._build_actions(
                source=source,
                target=target,
                mode=mode,
                strategy=strategy,
                source_map=source_map,
                target_map=target_map,
                sync_task_id=int(task.id),
            )

            log.line(f"动作数: {len(actions)}")
            persist_execution_state(stats_payload=initial_stats)
            if logger.isEnabledFor(logging.DEBUG):
                head = []
                for a in actions[:10]:
                    try:
                        src: Endpoint | None = a.get("src") if isinstance(a.get("src"), Endpoint) else None
                        dst: Endpoint | None = a.get("dst") if isinstance(a.get("dst"), Endpoint) else None
                        head.append(
                            {
                                "kind": str(a.get("kind") or ""),
                                "src": f"{src.type}:{src.path}" if src else None,
                                "dst": f"{dst.type}:{dst.path}" if dst else None,
                                "src_rel": str(a.get("src_rel") or ""),
                                "dst_rel": str(a.get("dst_rel") or ""),
                                "dst_exists": bool(a.get("dst_exists")) if a.get("dst_exists") is not None else None,
                                "conflict": bool(a.get("conflict")) if a.get("conflict") is not None else None,
                            }
                        )
                    except Exception as head_exc:
                        logger.debug("format sync action head skipped: %s", head_exc)
                        continue
                logger.debug(
                    "sync actions built sync_execution_id=%s total=%s head=%s",
                    int(execution.id),
                    len(actions),
                    json.dumps(head, ensure_ascii=False),
                )

            log.set_stage("apply")
            log.section("执行同步")

            max_events = 500
            def display_path(ep: Endpoint, rel: str) -> str:
                rel = _norm_rel(rel)
                if ep.type == "openlist":
                    return _join_openlist(ep.path, rel)
                base = _norm_rel(ep.path)
                if base:
                    return posixpath.normpath(posixpath.join("data/sync", base, rel))
                return posixpath.normpath(posixpath.join("data/sync", rel))

            file_rows: dict[str, dict[str, Any]] = {}
            if mode == "one_way":
                for rel, meta in source_map.items():
                    if meta.is_dir:
                        continue
                    dst_rel = apply_fake_ext(rel, strategy.fake_ext)
                    p = display_path(target, dst_rel)
                    if not p:
                        continue
                    tmeta = target_map.get(dst_rel)
                    status = "pending"
                    message = None
                    if tmeta is not None and not tmeta.is_dir:
                        if not strategy.overwrite:
                            status = "skipped"
                            message = "exists"
                        elif _same_meta(meta, tmeta):
                            status = "skipped"
                            message = "up_to_date"
                    file_rows[p] = {"action": "copy", "size": int(meta.size), "status": status, "message": message}

                if strategy.one_way_delete_extras:
                    for action in actions:
                        if action["kind"] != "delete":
                            continue
                        rel = action["dst_rel"]
                        meta = target_map[rel]
                        p = display_path(target, rel)
                        if not p:
                            continue
                        file_rows[p] = {"action": "delete", "size": int(meta.size), "status": "pending", "message": None}
            else:
                for a in actions:
                    kind = str(a.get("kind") or "")
                    if kind not in {"copy", "delete"}:
                        continue
                    dst: Endpoint = a["dst"]
                    dst_rel = str(a.get("dst_rel") or "")
                    p = display_path(dst, dst_rel)
                    if not p:
                        continue
                    action = "copy" if kind == "copy" else "delete"
                    size = None
                    if kind == "copy":
                        src: Endpoint = a["src"]
                        src_rel = _norm_rel(str(a.get("src_rel") or ""))
                        meta = None
                        if src == source:
                            meta = source_map.get(src_rel)
                        elif src == target:
                            meta = target_map.get(src_rel)
                        if meta and not meta.is_dir:
                            size = int(meta.size)
                    if p not in file_rows:
                        file_rows[p] = {"action": action, "size": size, "status": "pending", "message": None}

            init_done = int(sum(1 for v in file_rows.values() if str(v.get("status")) in {"success", "skipped", "failed"}))
            init_skipped = int(sum(1 for v in file_rows.values() if str(v.get("status")) == "skipped"))
            stats: dict[str, Any] = {
                "total_files": int(len(file_rows)),
                "done_files": init_done,
                "copied_files": 0,
                "deleted_files": 0,
                "skipped_files": init_skipped,
                "failed_files": 0,
                "recent_events": [],
            }

            if file_rows and execution.id:
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                def _persist_initial_rows(db: Session) -> None:
                    db.execute(delete(SyncExecutionFile).where(SyncExecutionFile.sync_execution_id == int(execution.id)))
                    db.add_all(
                        [
                            SyncExecutionFile(
                                sync_execution_id=int(execution.id),
                                path=str(p),
                                action=str(v.get("action") or "copy"),
                                status=str(v.get("status") or "pending"),
                                size=v.get("size"),
                                message=v.get("message"),
                                created_at=now,
                                updated_at=now,
                            )
                            for p, v in file_rows.items()
                        ]
                    )

                self._write_with_session(_persist_initial_rows)

            last_persist = 0.0
            pending_file_updates: dict[str, dict[str, Any]] = {}

            def persist(force: bool = False) -> None:
                nonlocal last_persist
                now_ts = _now_ts()
                if not force and now_ts - last_persist < 0.8:
                    return
                last_persist = now_ts
                updates = list(pending_file_updates.items())
                pending_file_updates.clear()
                if len(updates) > 200:
                    keep = updates[200:]
                    for k, v in keep:
                        pending_file_updates[k] = v
                    updates = updates[:200]
                with SessionLocal() as w:
                    w.execute(
                        update(SyncExecution)
                        .where(SyncExecution.id == int(execution.id))
                        .values(
                            stage=log.stage,
                            heartbeat_at=datetime.now(timezone.utc).replace(tzinfo=None),
                            stats_json=json.dumps(stats, ensure_ascii=False),
                            run_log=log.render(),
                        )
                    )
                    for p, payload in updates:
                        w.execute(
                            update(SyncExecutionFile)
                            .where(SyncExecutionFile.sync_execution_id == int(execution.id), SyncExecutionFile.path == str(p))
                            .values(**payload)
                        )
                    w.commit()

            def update_file_row(path: str, *, action: str, status: str, size: int | None = None, message: str | None = None) -> None:
                if not path:
                    return
                payload: dict[str, Any] = {"action": str(action), "status": str(status), "updated_at": datetime.now(timezone.utc).replace(tzinfo=None)}
                if size is not None:
                    payload["size"] = int(size)
                if message is not None:
                    payload["message"] = str(message)
                pending_file_updates[str(path)] = payload

            def emit_progress(event: dict[str, Any] | None = None) -> None:
                raw_active = stats.get("active_files")
                if isinstance(raw_active, dict):
                    active_list = [dict(v) for v in list(raw_active.values())[:32] if isinstance(v, dict)]
                elif isinstance(raw_active, list):
                    active_list = [dict(v) for v in raw_active[:32] if isinstance(v, dict)]
                else:
                    active_list = []
                payload: dict[str, Any] = {
                    "execution_id": int(execution.id),
                    "total_files": int(stats.get("total_files") or 0),
                    "done_files": int(stats.get("done_files") or 0),
                    "copied_files": int(stats.get("copied_files") or 0),
                    "deleted_files": int(stats.get("deleted_files") or 0),
                    "skipped_files": int(stats.get("skipped_files") or 0),
                    "failed_files": int(stats.get("failed_files") or 0),
                    "total_bytes": int(stats.get("total_bytes") or 0),
                    "done_bytes": int(stats.get("done_bytes") or 0),
                    "active_files": active_list,
                }
                if event is not None:
                    payload["event"] = event
                log.progress(payload)

            persist(True)
            emit_progress(None)

            self._apply_actions(
                actions,
                strategy=strategy,
                log=log,
                sync_execution_id=int(execution.id),
                on_event=emit_progress,
                on_persist=persist,
                max_events=max_events,
                stats=stats,
                display_path=display_path,
                on_file_update=update_file_row,
                cancel_checker=cancel_checker,
            )

            if stats.get("failed_files"):
                raise RuntimeError("同步存在未确认的文件操作，已保留原快照，请核对")
            if mode == "two_way":
                log.set_stage("rescan")
                log.section("刷新快照")
                cancel_checker.raise_if_cancelled()
                source_map = self._scan_endpoint(source, strategy=strategy, cancel_checker=cancel_checker, require_existing=True)
                target_map = self._scan_endpoint(target, strategy=strategy, cancel_checker=cancel_checker, require_existing=True)
                delete_guard.check_scan(source, source_map, strategy, two_way=True)
                delete_guard.check_scan(target, target_map, strategy, two_way=True)
            elif strategy.delete_source_after_sync and actions:
                # 删源判重必须使用复制后的真实目标，不能保存复制前的空列表。
                target_map = self._scan_endpoint(target, strategy=strategy, cancel_checker=cancel_checker, require_existing=True)
                delete_guard.check_scan(target, target_map, strategy)

            self._persist_snapshots(int(task.id), source_map, target_map)

            addition = sync_task_addition(getattr(task, "addition_json", None))
            skip_media_kinds = disabled_media_kinds(addition)
            copied_files = int(stats.get("copied_files") or 0)
            if copied_files <= 0:
                log.set_stage("sync_plugin_run")
                log.section("插件执行")
                log.line("跳过: 本次无新增同步文件")
            else:
                try:
                    def _load_plugins(db: Session):
                        sync_sync_plugin_definitions(db)
                        return SyncPluginRegistry(db).load_active_plugins()

                    plugins = self._write_with_session(_load_plugins)
                    if plugins:
                        sync_task_data: dict[str, Any] = {
                            "uid": str(getattr(task, "uid", "") or ""),
                            "name": str(getattr(task, "name", "") or ""),
                            "enabled": bool(getattr(task, "enabled", True)),
                            "source": {"type": source.type, "path": source.path},
                            "target": {"type": target.type, "path": target.path},
                            "mode": str(mode),
                            "strategy": {
                                "overwrite": bool(strategy.overwrite),
                                "one_way_delete_extras": bool(strategy.one_way_delete_extras),
                                "force_refresh": bool(strategy.force_refresh),
                                "concurrency": int(strategy.concurrency),
                                "request_interval_seconds": float(strategy.request_interval_seconds),
                                "openlist_copy_batch_size": int(strategy.openlist_copy_batch_size),
                            },
                            "addition": addition,
                            "execution_id": int(getattr(execution, "id", 0) or 0),
                            "stats": stats,
                        }

                        sync_tree = Tree()
                        sync_tree.create_node(
                            str(sync_task_data.get("name") or "sync"),
                            "root",
                            data={"type": "sync_task", "uid": sync_task_data.get("uid")},
                        )
                        file_rows_for_tree = self._read_with_session(
                            lambda db: (
                                db.execute(
                                    select(SyncExecutionFile)
                                    .where(SyncExecutionFile.sync_execution_id == int(execution.id))
                                    .order_by(SyncExecutionFile.path.asc())
                                )
                                .scalars()
                                .all()
                            )
                        )
                        for row in file_rows_for_tree[:5000]:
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
                except Exception as e:
                    log.set_stage("sync_plugin_error")
                    log.section("插件异常")
                    log.line(str(e).strip() or type(e).__name__)

            # 同步落盘后汇入 PostIngestPipeline（本地目标补 NFO + 媒体库刷库；OpenList 目标触发媒体库局部刷库）
            try:
                self._trigger_post_sync_ingest(
                    target=target,
                    skip_media_kinds=skip_media_kinds,
                    actions=actions,
                    stats=stats,
                    log=log,
                )
            except Exception as ingest_exc:
                log.line(f"WARN: 后置入库联动触发失败 err={str(ingest_exc).strip() or type(ingest_exc).__name__}")

            execution.status = "success"
            execution.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            execution.stage = log.stage
            stats["active_files"] = {}
            execution.stats_json = json.dumps(stats, ensure_ascii=False)
            execution.run_log = log.render()
            execution.message = "success"
            execution.heartbeat_at = datetime.now(timezone.utc).replace(tzinfo=None)
            self._write_with_session(lambda db: db.merge(execution))
            self._write_sync_logs_v2_safe(int(execution.id), execution.run_log)
            _release_lock()
            with SessionLocal() as ndb:
                send_sync_execution_notification(ndb, ndb.get(SyncTask, task_id), ndb.get(SyncExecution, int(execution.id)))
            log.section("同步完成")
            return execution
        except SyncCancelled as exc:
            message = str(getattr(exc, "message", None) or str(exc) or "cancelled").strip() or "cancelled"
            log.set_stage("aborted")
            log.section("已停止")
            log.line(message)

            with SessionLocal() as w:
                w.execute(
                    update(SyncExecutionFile)
                    .where(
                        SyncExecutionFile.sync_execution_id == int(execution.id),
                        SyncExecutionFile.status.in_(["pending", "syncing"]),
                    )
                    .values(status="aborted", message="aborted", updated_at=datetime.now(timezone.utc).replace(tzinfo=None))
                )
                w.commit()

            final_abort_stats = dict(stats)
            final_abort_stats["active_files"] = {}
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
            message = getattr(exc, "message", None) or str(exc).strip() or type(exc).__name__
            log.set_stage("error")
            log.section("异常")
            log.line(message)

            try:
                with SessionLocal() as w:
                    w.execute(
                        update(SyncExecutionFile)
                        .where(
                            SyncExecutionFile.sync_execution_id == int(execution.id),
                            SyncExecutionFile.status.in_(["pending", "syncing"]),
                        )
                        .values(
                            status="failed",
                            message=str(message or "failed").strip()[:240] or "failed",
                            updated_at=datetime.now(timezone.utc).replace(tzinfo=None),
                        )
                    )
                    w.commit()
            except Exception as row_exc:
                logger.debug("sync_executor fail-close inflight rows skipped execution_id=%s err=%s", execution.id, row_exc)

            final_err_stats = dict(stats)
            final_err_stats["active_files"] = {}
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
            raise

    def _trigger_post_sync_ingest(
        self,
        *,
        target: Endpoint,
        skip_media_kinds: frozenset[str] = frozenset(),
        actions: list[dict[str, Any]],
        stats: dict[str, Any],
        log: ExecutionLog,
        allow_in_pytest: bool = False,
    ) -> dict[str, Any]:
        """本地 / OpenList 同步完成后，若有新增或删除文件，汇入 PostIngestPipeline 触发 NFO/媒体库刷库。"""
        copied_files = int((stats or {}).get("copied_files") or 0)
        deleted_files = int((stats or {}).get("deleted_files") or 0)
        if copied_files <= 0 and deleted_files <= 0:
            return {"ok": True, "queued": False, "reason": "no_changes"}

        base = str(target.path or "").strip().replace("\\", "/").rstrip("/") or "/"
        changed_paths: list[str] = []
        removed_paths: list[str] = []
        seen_changed: set[str] = set()
        seen_removed: set[str] = set()
        for act in actions or []:
            if not isinstance(act, dict):
                continue
            dst_ep = act.get("dst")
            if dst_ep is not None and (
                getattr(dst_ep, "type", None) != target.type
                or str(getattr(dst_ep, "path", "") or "").strip() != str(target.path or "").strip()
            ):
                continue
            rel = str(act.get("dst_rel") or "").strip().replace("\\", "/").lstrip("/")
            full_p = f"{base}/{rel}" if (rel and base != "/") else (f"/{rel}" if rel else base)
            kind = str(act.get("kind") or "").strip().lower()
            if kind == "delete":
                if full_p not in seen_removed:
                    seen_removed.add(full_p)
                    removed_paths.append(full_p)
            else:
                if full_p not in seen_changed:
                    seen_changed.add(full_p)
                    changed_paths.append(full_p)

        if not changed_paths and copied_files > 0:
            changed_paths.append(base)
        if not removed_paths and deleted_files > 0:
            removed_paths.append(base)

        if os.getenv("PYTEST_CURRENT_TEST") and not allow_in_pytest:
            return {"ok": True, "queued": False, "reason": "pytest_skipped"}

        try:
            from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

            is_local = str(target.type or "").strip().lower() == "local"
            enq = post_ingest_pipeline.enqueue(
                PostIngestRequest(
                    account_id=0,
                    storage_kind="local",
                    changed_paths=changed_paths[:500],
                    removed_paths=removed_paths[:500],
                    trigger="sync_executor_local" if is_local else "sync_executor_openlist",
                    skip_media_kinds=skip_media_kinds,
                    want_strm=False,
                    want_sidecar=False,
                    want_nfo=bool(is_local and changed_paths),
                    want_media_refresh=True,
                    want_cas=False,
                    want_prewarm=False,
                )
            )
            if isinstance(enq, dict) and enq.get("queued"):
                log.line(
                    f"后置入库联动: 已入队媒体库刷新 (target={target.type}, changed={len(changed_paths)}, removed={len(removed_paths)})"
                )
            else:
                reason = str((enq or {}).get("reason") or (enq or {}).get("error") or "skipped")
                log.line(f"后置入库联动: 未入队 ({reason})")
            return enq if isinstance(enq, dict) else {"ok": False, "queued": False}
        except Exception as exc:
            log.line(f"后置入库联动: 入队失败（不影响同步结果） err={exc}")
            logger.debug("sync_executor local/openlist post_ingest enqueue failed err=%s", exc)
            return {"ok": False, "queued": False, "error": str(exc)[:200]}

    def _load_strategy(self, task: SyncTask, *, override: dict[str, Any] | None) -> Strategy:
        base: dict[str, Any] = {}
        raw = getattr(task, "strategy_json", None)
        if raw:
            try:
                base = json.loads(raw)
            except Exception:
                base = {}
        if override:
            base = {**base, **override}

        def _b(name: str, default: bool) -> bool:
            return base.get(name, default) is True

        def _i(name: str, default: int, lo: int, hi: int) -> int:
            v = base.get(name, default)
            try:
                v = int(v)
            except Exception:
                v = default
            return max(lo, min(hi, v))

        def _f(name: str, default: float, lo: float, hi: float) -> float:
            v = base.get(name, default)
            try:
                v = float(v)
            except Exception:
                v = default
            return max(lo, min(hi, v))

        raw_only = base.get("only_paths")
        only_paths = (
            tuple(str(p).strip() for p in raw_only if str(p or "").strip())
            if isinstance(raw_only, list)
            else ()
        )
        raw_fake_ext = str(base.get("fake_ext") or "").strip().lower()
        if raw_fake_ext and not raw_fake_ext.startswith("."):
            raw_fake_ext = "." + raw_fake_ext
        if len(raw_fake_ext) > 12 or "/" in raw_fake_ext or "\\" in raw_fake_ext or ".." in raw_fake_ext:
            raw_fake_ext = ""

        return Strategy(
            overwrite=_b("overwrite", False),
            one_way_delete_extras=_b("one_way_delete_extras", False),
            force_refresh=_b("force_refresh", False),
            concurrency=_i("concurrency", 4, 1, 32),
            request_interval_seconds=_f("request_interval_seconds", 0.0, 0.0, 5.0),
            openlist_copy_batch_size=_i("openlist_copy_batch_size", 200, 1, 5000),
            delete_source_after_sync=_b("delete_source_after_sync", False),
            fake_ext=raw_fake_ext,
            force_wash_md5=_b("force_wash_md5", False),
            only_paths=only_paths,
        )

    def _scan_endpoint(self, endpoint: Endpoint, *, strategy: Strategy, cancel_checker: _CancelChecker | None = None,
                       repair: scan_guard.TargetRepair | None = None, require_existing: bool = False) -> dict[str, FileMeta]:
        if cancel_checker is not None:
            cancel_checker.raise_if_cancelled()
        if endpoint.type == "openlist":
            client = self._get_openlist_client()
            return self._scan_openlist(
                client,
                endpoint.path,
                refresh=strategy.force_refresh,
                interval=strategy.request_interval_seconds,
                repair=repair,
                cancel_checker=cancel_checker,
            )
        if endpoint.type == "local":
            root = _local_sync_root()
            if require_existing:
                if not _resolve_local_path(root, "").is_dir():
                    raise bad_request("SYNC_LOCAL_PATH_INVALID", "本地同步目录不存在")
            else:
                ensure_local_sync_root(root)
            base = _resolve_local_path(root, endpoint.path)
            return self._scan_local(base, cancel_checker=cancel_checker, require_existing=require_existing)
        raise bad_request("SYNC_ENDPOINT_INVALID", "无效的同步端点类型")

    def _scan_openlist(
        self,
        client,
        root_path: str,
        *,
        refresh: bool,
        interval: float,
        cancel_checker: _CancelChecker | None,
        repair: scan_guard.TargetRepair | None = None,
    ) -> dict[str, FileMeta]:
        root_path = scan_guard.checked_path(root_path)

        out: dict[str, FileMeta] = {"": FileMeta(is_dir=True, size=0, modified_at=0.0)}
        stack: list[tuple[str, str]] = [(root_path, "")]
        while stack:
            if cancel_checker is not None:
                cancel_checker.raise_if_cancelled()
            abs_dir, rel_dir = stack.pop()
            page = 1
            per_page = 100
            total = None
            while True:
                if cancel_checker is not None:
                    cancel_checker.raise_if_cancelled()
                if interval > 0:
                    time.sleep(interval)
                content, reported = scan_guard.read_page(
                    client, abs_dir, page=page, per_page=per_page, refresh=refresh,
                    repair=repair if not rel_dir else None, cancel_checker=cancel_checker,
                )
                if page > 1 and total != reported:
                    raise RuntimeError("OpenList 扫描期间目录内容变动")
                total = reported
                if logger.isEnabledFor(logging.DEBUG):
                    logger.debug(
                        "sync scan(openlist) dir=%s rel=%s page=%s per_page=%s refresh=%s items=%s total=%s",
                        abs_dir,
                        rel_dir,
                        page,
                        per_page,
                        bool(refresh),
                        len(content),
                        total,
                    )
                for item in content:
                    name = item["name"]
                    if is_media_staging_name(name):
                        continue
                    is_dir = bool(item.get("is_dir") or item.get("isDir") or False)
                    size = int(item.get("size") or 0)
                    modified_at = _parse_iso_ts(
                        item.get("modified")
                        or item.get("updated")
                        or item.get("updated_at")
                        or item.get("updatedAt")
                        or item.get("created")
                        or item.get("created_at")
                        or item.get("createdAt")
                    )
                    rel = _norm_rel(posixpath.join(rel_dir, name))
                    if rel in out:
                        raise RuntimeError("OpenList 目录返回重复条目")
                    out[rel] = FileMeta(is_dir=is_dir, size=size, modified_at=modified_at)
                    if is_dir:
                        stack.append((_join_openlist(abs_dir, name), rel))
                if len(content) < per_page or (total is not None and page * per_page >= total):
                    break
                page += 1
        return out

    def _scan_local(self, base: Path, *, cancel_checker: _CancelChecker | None, require_existing: bool = False) -> dict[str, FileMeta]:
        if not require_existing and not base.exists():
            return {"": FileMeta(is_dir=True, size=0, modified_at=0.0)}
        if not base.is_dir():
            raise bad_request("SYNC_LOCAL_PATH_INVALID", "本地路径必须是目录")
        out: dict[str, FileMeta] = {"": FileMeta(is_dir=True, size=0, modified_at=base.stat().st_mtime)}
        for root, dirs, files in os.walk(base, onerror=scan_guard.raise_walk_error):
            if cancel_checker is not None:
                cancel_checker.raise_if_cancelled()
            root_p = Path(root)
            rel_root = _norm_rel(root_p.relative_to(base).as_posix())
            dirs[:] = [d for d in dirs if not is_media_staging_name(d)]
            for d in dirs:
                p = root_p / d
                rel = _norm_rel(posixpath.join(rel_root, d))
                out[rel] = FileMeta(is_dir=True, size=0, modified_at=p.stat().st_mtime)
            for f in files:
                if is_media_staging_name(f):
                    continue
                p = root_p / f
                rel = _norm_rel(posixpath.join(rel_root, f))
                st = p.stat()
                out[rel] = FileMeta(is_dir=False, size=int(st.st_size), modified_at=float(st.st_mtime))
        return out

    def _load_baseline(self, sync_task_id: int) -> tuple[dict[str, FileMeta], dict[str, FileMeta]]:
        rows = self._read_with_session(
            lambda db: db.execute(select(SyncFileSnapshot).where(SyncFileSnapshot.sync_task_id == sync_task_id)).scalars().all()
        )
        src: dict[str, FileMeta] = {}
        dst: dict[str, FileMeta] = {}
        for row in rows:
            side = str(getattr(row, "side", "") or "").strip()
            rel = _norm_rel(getattr(row, "rel_path", "") or "")
            meta = FileMeta(
                is_dir=bool(getattr(row, "is_dir", False)),
                size=int(getattr(row, "size", 0) or 0),
                modified_at=float(getattr(row, "modified_at", 0.0) or 0.0),
            )
            if side == "source":
                src[rel] = meta
            elif side == "target":
                dst[rel] = meta
        return src, dst

    def _build_actions(
        self,
        *,
        source: Endpoint,
        target: Endpoint,
        mode: str,
        strategy: Strategy,
        source_map: dict[str, FileMeta],
        target_map: dict[str, FileMeta],
        sync_task_id: int,
    ) -> list[dict[str, Any]]:
        mode = str(mode or "one_way").strip() or "one_way"
        if mode not in ("one_way", "two_way"):
            raise bad_request("SYNC_MODE_INVALID", "无效的同步模式")

        delete_guard.check_roots(source, target, _local_sync_root())
        delete_guard.check_scan(source, source_map, strategy, two_way=mode == "two_way")
        if mode == "one_way":
            actions = self._build_one_way_actions(source, target, strategy, source_map, target_map)
            delete_guard.check_actions(source, target, actions, source_map)
            return actions
        delete_guard.check_scan(target, target_map, strategy, two_way=True)
        actions = self._build_two_way_actions(sync_task_id, source, target, source_map, target_map)
        for action in actions:
            if action["kind"] == "copy":
                entries = source_map if action["src"] == source else target_map
                action["_size"] = entries[action["src_rel"]].size
        return actions

    def _build_one_way_actions(
        self,
        source: Endpoint,
        target: Endpoint,
        strategy: Strategy,
        source_map: dict[str, FileMeta],
        target_map: dict[str, FileMeta],
    ) -> list[dict[str, Any]]:
        actions: list[dict[str, Any]] = []
        only_paths = tuple(getattr(strategy, "only_paths", ()) or ())
        fake_ext = str(getattr(strategy, "fake_ext", "") or "")
        local = target.type == "local"
        expected: set[str] = set()
        for rel, meta in source_map.items():
            dst_rel = rel if meta.is_dir else apply_fake_ext(rel, fake_ext)
            reserve_destination(expected, dst_rel, local=local)
            if meta.is_dir:
                continue
            if only_paths and not match_only_paths(rel, _join_openlist(target.path, dst_rel), only_paths):
                continue
            tmeta = target_map.get(dst_rel)
            exists = tmeta is not None and not tmeta.is_dir
            if exists and not only_paths and (not strategy.overwrite or _same_meta(meta, tmeta)):
                continue
            actions.append({
                "kind": "copy", "src": source, "dst": target, "src_rel": rel, "dst_rel": dst_rel,
                "dst_exists": exists, "one_way": True, "_size": meta.size,
            })
        # 已按策略删源的文件只剩目标副本，下一轮不能再把它当作镜像多余文件。
        if strategy.one_way_delete_extras and not only_paths and not strategy.delete_source_after_sync:
            for rel, meta in target_map.items():
                if meta.is_dir:
                    continue
                if destination_key(rel, local=local) not in expected:
                    actions.append({"kind": "delete", "src": source, "dst": target, "dst_rel": rel})
        return actions

    def _build_two_way_actions(
        self,
        sync_task_id: int,
        source: Endpoint,
        target: Endpoint,
        source_map: dict[str, FileMeta],
        target_map: dict[str, FileMeta],
    ) -> list[dict[str, Any]]:
        base_src, base_dst = self._load_baseline(int(sync_task_id))
        actions: list[dict[str, Any]] = []
        ts = datetime.now().strftime("%Y%m%d%H%M%S")
        if not base_src and not base_dst:
            rels = {rel for rel, meta in source_map.items() if not meta.is_dir} | {
                rel for rel, meta in target_map.items() if not meta.is_dir
            }
            for rel in sorted(rels):
                s_meta = source_map.get(rel)
                t_meta = target_map.get(rel)
                if s_meta is None and t_meta is None:
                    continue
                if s_meta is not None and (t_meta is None or t_meta.is_dir):
                    actions.append(
                        {
                            "kind": "copy",
                            "src": source,
                            "dst": target,
                            "src_rel": rel,
                            "dst_rel": rel,
                            "dst_exists": False,
                        }
                    )
                    continue
                if t_meta is not None and (s_meta is None or s_meta.is_dir):
                    actions.append(
                        {
                            "kind": "copy",
                            "src": target,
                            "dst": source,
                            "src_rel": rel,
                            "dst_rel": rel,
                            "dst_exists": False,
                        }
                    )
                    continue
                if _same_meta(s_meta, t_meta):
                    continue
                actions.append(
                    {
                        "kind": "copy",
                        "src": source,
                        "dst": target,
                        "src_rel": rel,
                        "dst_rel": _conflict_path(rel, ts),
                        "conflict": True,
                        "dst_exists": bool(target_map.get(_conflict_path(rel, ts)) and not target_map.get(_conflict_path(rel, ts)).is_dir),
                    }
                )
                actions.append(
                    {
                        "kind": "copy",
                        "src": target,
                        "dst": source,
                        "src_rel": rel,
                        "dst_rel": _conflict_path(rel, ts),
                        "conflict": True,
                        "dst_exists": bool(source_map.get(_conflict_path(rel, ts)) and not source_map.get(_conflict_path(rel, ts)).is_dir),
                    }
                )
            return actions

        changed_src = {
            rel for rel, meta in source_map.items() if not meta.is_dir and not _same_meta(meta, base_src.get(rel))
        }
        changed_dst = {
            rel for rel, meta in target_map.items() if not meta.is_dir and not _same_meta(meta, base_dst.get(rel))
        }

        for rel in sorted(changed_src | changed_dst):
            in_src = rel in changed_src
            in_dst = rel in changed_dst
            if in_src and in_dst:
                conflict_rel = _conflict_path(rel, ts)
                actions.append(
                    {
                        "kind": "copy",
                        "src": source,
                        "dst": target,
                        "src_rel": rel,
                        "dst_rel": conflict_rel,
                        "conflict": True,
                        "dst_exists": bool(target_map.get(conflict_rel) and not target_map.get(conflict_rel).is_dir),
                    }
                )
                actions.append(
                    {
                        "kind": "copy",
                        "src": target,
                        "dst": source,
                        "src_rel": rel,
                        "dst_rel": conflict_rel,
                        "conflict": True,
                        "dst_exists": bool(source_map.get(conflict_rel) and not source_map.get(conflict_rel).is_dir),
                    }
                )
                continue
            if in_src:
                actions.append(
                    {
                        "kind": "copy",
                        "src": source,
                        "dst": target,
                        "src_rel": rel,
                        "dst_rel": rel,
                        "dst_exists": bool(target_map.get(rel) and not target_map.get(rel).is_dir),
                    }
                )
            if in_dst:
                actions.append(
                    {
                        "kind": "copy",
                        "src": target,
                        "dst": source,
                        "src_rel": rel,
                        "dst_rel": rel,
                        "dst_exists": bool(source_map.get(rel) and not source_map.get(rel).is_dir),
                    }
                )
        return actions

    def _apply_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        strategy: Strategy,
        log: ExecutionLog,
        sync_execution_id: int,
        stats: dict[str, Any],
        max_events: int,
        on_event: Callable[[dict[str, Any] | None], None],
        on_persist: Callable[[bool], None],
        display_path: Callable[[Endpoint, str], str],
        on_file_update: Callable[..., None],
        cancel_checker: _CancelChecker | None,
    ) -> None:
        if not actions:
            return

        local_actions, server_actions = [], []
        local_deletes, server_deletes = [], []
        for a in actions:
            src = a.get("src")
            dst = a.get("dst")
            if a.get("kind") == "delete":
                if isinstance(dst, Endpoint) and dst.type == "openlist":
                    server_deletes.append(a)
                else:
                    local_deletes.append(a)
                continue
            if a.get("kind") == "copy":
                src_rel = str(a.get("src_rel") or "")
                dst_rel = str(a.get("dst_rel") or "")
                if (
                    isinstance(src, Endpoint)
                    and isinstance(dst, Endpoint)
                    and src.type == "openlist"
                    and dst.type == "openlist"
                    and src_rel == dst_rel
                ):
                    server_actions.append(a)
                else:
                    local_actions.append(a)
                continue

        finished: set[str] = set()
        copy_unconfirmed = False

        def _append_event(action: str, status: str, path: str, *, size: int | None = None, message: str | None = None) -> dict[str, Any]:
            nonlocal copy_unconfirmed
            if action == "copy" and status in {"failed", "skipped"}:
                copy_unconfirmed = True
            evt: dict[str, Any] = {
                "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "action": str(action),
                "status": str(status),
                "path": str(path),
            }
            if size is not None:
                evt["size"] = int(size)
            if message:
                evt["message"] = str(message)

            if sync_execution_id and path:
                on_file_update(path, action=str(action), status=str(status), size=size, message=(str(message) if message else None))

            terminal = status in {"success", "skipped", "failed"}
            if terminal and path and path not in finished:
                finished.add(path)
                stats["done_files"] = int(stats.get("done_files") or 0) + 1
                if status == "success":
                    if action == "copy":
                        stats["copied_files"] = int(stats.get("copied_files") or 0) + 1
                    elif action == "delete":
                        stats["deleted_files"] = int(stats.get("deleted_files") or 0) + 1
                elif status == "skipped":
                    stats["skipped_files"] = int(stats.get("skipped_files") or 0) + 1
                else:
                    stats["failed_files"] = int(stats.get("failed_files") or 0) + 1

            active_map = stats.get("active_files")
            if not isinstance(active_map, dict):
                active_map = {}
                stats["active_files"] = active_map
            ev_path = str(path or "").strip()
            if ev_path:
                if status in ("syncing", "pending", "running"):
                    active_map[ev_path] = dict(evt)
                    while len(active_map) > 32:
                        oldest_key = next(iter(active_map))
                        active_map.pop(oldest_key, None)
                else:
                    active_map.pop(ev_path, None)

            recent = stats.get("recent_events")
            if not isinstance(recent, list):
                recent = []
            if ev_path:
                recent = [
                    it
                    for it in recent
                    if not (
                        isinstance(it, dict)
                        and str(it.get("path") or "").strip() == ev_path
                        and str(it.get("status") or "").strip().lower() in ("syncing", "pending", "running")
                    )
                ]
            recent.append(evt)
            if len(recent) > int(max_events):
                del recent[: len(recent) - int(max_events)]
            stats["recent_events"] = recent

            if terminal:
                if status == "success":
                    log.line(f"[ok] {action} {path}" + (f" · {message}" if message else ""))
                elif status == "skipped":
                    log.line(f"[skip] {action} {path}")
                else:
                    log.line(f"[fail] {action} {path}{(': ' + message) if message else ''}")

            on_event(evt)
            on_persist(False)
            return evt

        def flush_now() -> None:
            on_persist(True)

        options = dict(strategy=strategy, log=log, push_event=_append_event, flush_now=flush_now,
                       cancel_checker=cancel_checker)
        if local_actions:
            self._apply_local_actions(local_actions, display_path=display_path, **options)
        if server_actions:
            self._apply_server_actions(server_actions, **options)
        if (local_deletes or server_deletes) and (copy_unconfirmed or stats.get("failed_files")):
            raise RuntimeError("复制未全部确认，已暂停镜像清理")
        if local_deletes:
            self._apply_local_actions(local_deletes, display_path=display_path, **options)
        if server_deletes:
            self._apply_server_actions(server_deletes, **options)

        on_persist(True)

    @staticmethod
    def _report_server_copy(client, push_event, path: str, expected_size: int) -> None:
        try:
            if expected_size > 0:
                reply = client.fs_get(path)
                data = reply.get("data") or {}
                if (str(reply.get("code")) != "200" or data.get("is_dir") is not False
                        or type(data.get("size")) is not int or data.get("name") != posixpath.basename(path)):
                    raise RuntimeError("无法确认 OpenList 复制目标")
                verify_copy_size(expected_size, data.get("size"), before_delete=True)
        except Exception as exc:
            push_event("copy", "failed", path, message=str(exc))
            return
        push_event("copy", "success", path)

    def _apply_server_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        strategy: Strategy,
        log: ExecutionLog,
        push_event: Callable[[str, str, str], dict[str, Any]],
        flush_now: Callable[[], None],
        cancel_checker: _CancelChecker | None,
    ) -> None:
        client = self._get_openlist_client()

        copy_groups: dict[tuple, dict[str, Any]] = {}
        expected_sizes: dict[str, int] = {}
        delete_groups: dict[tuple, list[str]] = {}

        for a in actions:
            kind = a.get("kind")
            if kind == "copy":
                src: Endpoint = a["src"]
                dst: Endpoint = a["dst"]
                src_abs = delete_guard.file_path(src.path, a["src_rel"])
                dst_abs = delete_guard.file_path(dst.path, a["dst_rel"])
                expected_sizes[dst_abs] = int(a.get("_size") or 0)
                src_dir = posixpath.dirname(src_abs) or "/"
                name = posixpath.basename(src_abs)
                dst_dir = posixpath.dirname(dst_abs) or "/"
                if name != posixpath.basename(dst_abs):
                    raise RuntimeError("OpenList 服务端复制不能更改文件名")
                overwrite = strategy.overwrite and a.get("dst_exists") is not False
                group = copy_groups.setdefault((src_dir, dst_dir, overwrite), {
                    "src_dir": src_dir, "dst_dir": dst_dir, "names": [], "base": dst.path,
                    "rel": a["dst_rel"], "overwrite": overwrite})
                group["names"].append(name)
            elif kind == "delete":
                dst: Endpoint = a["dst"]
                dst_abs = delete_guard.file_path(dst.path, a["dst_rel"])
                dst_dir = posixpath.dirname(dst_abs) or "/"
                name = posixpath.basename(dst_abs)
                local_source = getattr(a.get("src"), "type", None) == "local"
                delete_groups.setdefault((dst_dir, local_source), []).append(name)

        for group in copy_groups.values():
            names: list[str] = list(group["names"])
            for i in range(0, len(names), strategy.openlist_copy_batch_size):
                if cancel_checker is not None:
                    cancel_checker.raise_if_cancelled()
                batch = names[i : i + strategy.openlist_copy_batch_size]
                batch_paths = [posixpath.normpath(posixpath.join(group["dst_dir"], str(name))) for name in batch]
                if strategy.request_interval_seconds > 0:
                    time.sleep(strategy.request_interval_seconds)
                dst_dir_str = str(group["dst_dir"]) or "/"
                openlist_key = normalize_account_key("openlist")
                with acquire_account_write(
                    openlist_key,
                    paths=[dst_dir_str],
                    owner="sync_task",
                    wait_seconds=120.0,
                ):
                    self._ensure_openlist_dirs(client, group["base"], group["rel"])
                for p in batch_paths:
                    push_event("copy", "syncing", p)
                flush_now()
                try:
                    log.line(f"openlist fs_copy: src_dir={group['src_dir']} dst_dir={group['dst_dir']} count={len(batch)}")
                    with acquire_account_write(
                        openlist_key,
                        paths=[dst_dir_str],
                        owner="sync_task",
                        wait_seconds=120.0,
                    ):
                        resp = delete_guard.copy_checked(client, group["src_dir"], dst_dir_str, batch,
                                                         overwrite=group["overwrite"])
                    tasks = []
                    data = resp.get("data") if isinstance(resp, dict) else None
                    if isinstance(data, dict):
                        tasks = data.get("tasks") or []
                    done_paths: set[str] = set()
                    if isinstance(tasks, list) and tasks:
                        tid_to_path: dict[str, str] = {}
                        name_to_paths: dict[str, list[str]] = {}
                        for bp in batch_paths:
                            name_to_paths.setdefault(posixpath.basename(bp), []).append(bp)
                        for idx, t in enumerate(tasks):
                            if not isinstance(t, dict):
                                continue
                            tid = str(t.get("id") or "").strip()
                            if not tid:
                                continue
                            mapped = None
                            if len(tasks) == len(batch_paths) and idx < len(batch_paths):
                                mapped = batch_paths[idx]
                            else:
                                tname = str(t.get("name") or "").strip()
                                cand = posixpath.basename(tname) if tname else ""
                                options = name_to_paths.get(cand) if cand else None
                                if options and len(options) == 1:
                                    mapped = options[0]
                            if mapped:
                                tid_to_path[tid] = mapped

                        def _emit_terminal(tid: str, data: dict[str, Any]) -> None:
                            path = tid_to_path.get(str(tid))
                            if not path or path in done_paths:
                                return
                            done_paths.add(path)
                            state_raw: Any = data.get("state") if "state" in data else data.get("State")
                            state = str(state_raw or "").strip().lower()
                            status_raw: Any = data.get("status") if "status" in data else data.get("Status")
                            status_text = str(status_raw or "").strip().lower()
                            err_raw: Any = data.get("error") if "error" in data else data.get("Error")
                            err = str(err_raw or "").strip()
                            failed_state = state.isdecimal() and int(state) in {4, 5}
                            if err or "fail" in status_text or "error" in status_text or failed_state:
                                push_event("copy", "failed", path, message=err)
                            else:
                                self._report_server_copy(client, push_event, path, expected_sizes[path])
                            flush_now()

                        self._wait_openlist_tasks(
                            client,
                            "copy",
                            tasks,
                            log=log,
                            flush_now=flush_now,
                            on_item_progress=lambda tid, p: (push_event("copy", "syncing", tid_to_path.get(str(tid)) or "", message=f"{float(p):.1f}%") if tid_to_path.get(str(tid)) and (tid_to_path.get(str(tid)) not in done_paths) else None),
                            on_terminal=_emit_terminal,
                            cancel_checker=cancel_checker,
                        )
                    for p in batch_paths:
                        if p in done_paths:
                            continue
                        self._report_server_copy(client, push_event, p, expected_sizes[p])
                except Exception as e:
                    log.line(
                        "openlist fs_copy failed: "
                        f"src_dir={group.get('src_dir')} dst_dir={group.get('dst_dir')} "
                        f"batch={batch[:10]}{'...' if len(batch) > 10 else ''} "
                        f"err={str(e).strip() or type(e).__name__} "
                        f"http_status={getattr(e, 'http_status', None)} api_code={getattr(e, 'api_code', None)} api_message={getattr(e, 'api_message', None)}"
                    )
                    for p in batch_paths:
                        push_event("copy", "failed", p, message=str(e))

        for (dst_dir, local_source), names in delete_groups.items():
            for i in range(0, len(names), 200):
                if cancel_checker is not None:
                    cancel_checker.raise_if_cancelled()
                batch = names[i : i + 200]
                try:
                    if strategy.request_interval_seconds > 0:
                        time.sleep(strategy.request_interval_seconds)
                    for name in batch:
                        push_event("delete", "syncing", posixpath.normpath(posixpath.join(dst_dir, str(name))))
                    flush_now()
                    with acquire_account_write(
                        normalize_account_key("openlist"),
                        paths=[dst_dir or "/"],
                        owner="sync_task",
                        wait_seconds=120.0,
                    ):
                        delete_guard.remove_checked(client, dst_dir, batch, local_source=local_source)
                    for name in batch:
                        push_event("delete", "success", posixpath.normpath(posixpath.join(dst_dir, str(name))))
                except Exception as e:
                    for name in batch:
                        push_event("delete", "failed", posixpath.normpath(posixpath.join(dst_dir, str(name))), message=str(e))
        return

    def _wait_openlist_tasks(
        self,
        client,
        task_type: str,
        tasks: list[Any],
        *,
        log: ExecutionLog,
        flush_now: Callable[[], None] | None = None,
        on_progress: Callable[[float | None], None] | None = None,
        on_item_progress: Callable[[str, float], None] | None = None,
        on_terminal: Callable[[str, dict[str, Any]], None] | None = None,
        cancel_checker: _CancelChecker | None,
    ) -> None:
        tids: list[str] = []
        for t in tasks:
            if isinstance(t, dict):
                tid = str(t.get("id") or "").strip()
                if tid:
                    tids.append(tid)
        if not tids:
            return
        pending = set(tids)
        last_print = 0.0
        start_ts = _now_ts()
        fail_counts: dict[str, int] = {tid: 0 for tid in tids}
        progresses: dict[str, float | None] = {tid: None for tid in tids}
        states: dict[str, str] = {tid: "" for tid in tids}
        terminal_sent: set[str] = set()
        progress_last_emit: dict[str, float] = {tid: 0.0 for tid in tids}
        progress_last_val: dict[str, float | None] = {tid: None for tid in tids}
        while pending:
            if cancel_checker is not None and cancel_checker.is_cancelled():
                try:
                    client.task_cancel_some(task_type, list(pending))
                except Exception as exc:
                    logger.debug("cancel openlist pending tasks failed type=%s err=%s", task_type, exc)
                if flush_now is not None:
                    flush_now()
                raise SyncCancelled(cancel_checker.message or "cancelled")
            done: set[str] = set()
            for tid in list(pending):
                try:
                    info = client.task_info(task_type, tid)
                    data = info.get("data") if isinstance(info, dict) else None
                    state_raw: Any = ""
                    state = ""
                    progress = None
                    if isinstance(data, dict):
                        state_raw = data.get("state") if "state" in data else data.get("State")
                        state = str(state_raw or "").strip().lower()
                        progress = data.get("progress")
                    prev_state = states.get(tid) or ""
                    prev_progress = progresses.get(tid)
                    try:
                        progresses[tid] = float(progress) if progress is not None and str(progress).strip() != "" else None
                    except Exception:
                        progresses[tid] = None
                    if on_item_progress is not None:
                        pv = progresses.get(tid)
                        if pv is not None:
                            now_ts = _now_ts()
                            last_ts = float(progress_last_emit.get(tid) or 0.0)
                            last_val = progress_last_val.get(tid)
                            if now_ts - last_ts >= 2.0:
                                if last_val is None or abs(float(pv) - float(last_val)) >= 0.5 or now_ts - last_ts >= 6.0:
                                    try:
                                        on_item_progress(tid, float(pv))
                                    except Exception as exc:
                                        logger.debug("openlist on_item_progress callback failed tid=%s err=%s", tid, exc)
                                    progress_last_emit[tid] = now_ts
                                    progress_last_val[tid] = float(pv)
                    if logger.isEnabledFor(logging.DEBUG):
                        states[tid] = state
                        cur_progress = progresses.get(tid)
                        changed = (state != prev_state) or (
                            (cur_progress is not None and prev_progress is not None and abs(float(cur_progress) - float(prev_progress)) >= 5.0)
                            or (cur_progress is not None and prev_progress is None)
                            or (cur_progress is None and prev_progress is not None)
                        )
                        if changed:
                            logger.debug(
                                "sync openlist task progress type=%s tid=%s state=%s raw_state=%s progress=%s pending=%s",
                                task_type,
                                tid,
                                state,
                                state_raw,
                                progress,
                                len(pending),
                            )

                    terminal = False
                    if state in {"succeeded", "success", "finished", "done", "completed", "failed", "error", "canceled", "cancelled"}:
                        terminal = True
                    if not terminal:
                        try:
                            sv = int(state) if state.isdigit() else None
                        except Exception:
                            sv = None
                        if sv is not None:
                            if sv in {2, 3, 4, 5}:
                                terminal = True
                        if not terminal and progress is not None:
                            try:
                                if float(progress) >= 100.0:
                                    terminal = True
                            except Exception as exc:
                                logger.debug("parse openlist task progress failed tid=%s val=%r err=%s", tid, progress, exc)

                    if terminal:
                        if on_terminal is not None and tid not in terminal_sent and isinstance(data, dict):
                            try:
                                on_terminal(tid, dict(data))
                            except Exception as exc:
                                logger.debug("openlist on_terminal callback failed tid=%s err=%s", tid, exc)
                            terminal_sent.add(tid)
                        done.add(tid)
                    if _now_ts() - last_print > 2:
                        log.line(f"openlist task {tid}: state={state} raw_state={state_raw} progress={progress}")
                        if flush_now is not None:
                            flush_now()
                except Exception as e:
                    fail_counts[tid] = int(fail_counts.get(tid) or 0) + 1
                    if logger.isEnabledFor(logging.DEBUG):
                        logger.debug(
                            "sync openlist task_info failed type=%s tid=%s fail_count=%s err=%s http_status=%s api_code=%s api_message=%s",
                            task_type,
                            tid,
                            fail_counts[tid],
                            str(e).strip() or type(e).__name__,
                            getattr(e, "http_status", None),
                            getattr(e, "api_code", None),
                            getattr(e, "api_message", None),
                        )
                    if fail_counts[tid] >= 3:
                        try:
                            d = client.task_done(task_type)
                            dd = d.get("data") if isinstance(d, dict) else None
                            items = []
                            if isinstance(dd, dict):
                                items = dd.get("tasks") or dd.get("items") or dd.get("content") or []
                            if isinstance(items, list):
                                for it in items:
                                    if isinstance(it, dict) and str(it.get("id") or "").strip() == tid:
                                        log.line(f"openlist task {tid}: found in done list, treat as done")
                                        done.add(tid)
                                        break
                        except Exception as exc:
                            logger.debug("openlist task_done fallback lookup failed tid=%s err=%s", tid, exc)
                    if _now_ts() - last_print > 2:
                        log.line(
                            f"openlist task {tid}: info failed err={str(e).strip() or type(e).__name__} "
                            f"http_status={getattr(e, 'http_status', None)} api_code={getattr(e, 'api_code', None)} api_message={getattr(e, 'api_message', None)}"
                        )
                        if flush_now is not None:
                            flush_now()
                    continue
            if done:
                pending -= done
            if on_progress is not None:
                vals = [v for v in progresses.values() if isinstance(v, (int, float))]
                on_progress((sum(vals) / len(vals)) if vals else None)
            if not pending:
                break
            if _now_ts() - start_ts > 6 * 3600:
                raise RuntimeError(f"openlist tasks timeout: {sorted(pending)[:5]}{'...' if len(pending) > 5 else ''}")
            if _now_ts() - last_print > 2:
                last_print = _now_ts()
            time.sleep(1.0)

    def _verify_copy_destination(self, dst: Endpoint, rel: str, expected_size: int, *, before_delete: bool) -> None:
        if expected_size <= 0:
            if before_delete:
                raise RuntimeError("源文件大小无法确认，已阻止删源")
            return
        if dst.type == "openlist":
            reply = self._get_openlist_client().fs_get(delete_guard.file_path(dst.path, rel))
            data = reply.get("data") or {}
            if before_delete and (str(reply.get("code")) != "200" or type(data.get("size")) is not int or data.get("is_dir") is not False
                                  or data.get("name") != posixpath.basename(rel)):
                raise RuntimeError("目标文件未确认，已保留源文件")
            actual = None if data.get("is_dir") else data.get("size")
        else:
            base = _resolve_local_path(_local_sync_root(), dst.path)
            path = _resolve_local_path(base, rel)
            actual = path.stat().st_size if path.is_file() else None
        verify_copy_size(expected_size, actual, before_delete=before_delete)

    def _finish_local_copy(self, action, strategy, size, display_path, source_identity=None, published=None):
        src, dst = action["src"], action["dst"]
        src_rel, dst_rel = action["src_rel"], action["dst_rel"]
        retire = strategy.delete_source_after_sync and action.get("one_way")
        if src.type == "openlist" and size == 0:
            retire = False  # 零字节伴随标记仅复制，保留源端。
        mirror = strategy.one_way_delete_extras and dst.type == "openlist" and size != 0
        remote_move = retire and dst.type == "openlist"
        if remote_move and strategy.overwrite:
            if not (published or {}).get("remote"):
                return "OpenList 无法确认上传文件身份，已保留源文件"
        else:
            self._verify_copy_destination(dst, dst_rel, int(size or 0), before_delete=bool(retire or mirror))
        if not retire:
            return None
        if remote_move and not strategy.overwrite:
            return "OpenList 无法确认独占写入和文件身份，已保留源文件"
        if src.type == "openlist" and not source_identity:
            return "OpenList 无法确认源文件身份，已保留源文件"
        destination = display_path(dst, dst_rel).rstrip("/")
        if src.type == dst.type and display_path(src, src_rel).rstrip("/") == destination:
            return "防自毁保护：源与目标路径相同，已跳过删源"
        try:
            result = self._delete_at(src, src_rel, size=size, source_identity=source_identity, published=published,
                                     other=delete_guard.file_path(dst.path, dst_rel) if remote_move else None)
            if result != "success":
                raise RuntimeError("源文件已移动或不存在")
        except Exception as exc:
            logger.warning("同步后删源未确认（%s）", type(exc).__name__)
            raise RuntimeError("文件已复制，源文件清理未确认，请核对") from exc
        return "已删源"

    def _apply_local_actions(
        self,
        actions: list[dict[str, Any]],
        *,
        strategy: Strategy,
        log: ExecutionLog,
        push_event: Callable[..., dict[str, Any]],
        display_path: Callable[[Endpoint, str], str],
        flush_now: Callable[[], None],
        cancel_checker: _CancelChecker | None,
    ) -> None:
        if cancel_checker is not None:
            cancel_checker.raise_if_cancelled()

        def run_one(a: dict[str, Any]) -> dict[str, Any]:
            kind = str(a.get("kind") or "")
            if kind == "copy":
                src: Endpoint = a["src"]
                dst: Endpoint = a["dst"]
                src_rel = str(a.get("src_rel") or "")
                dst_rel = str(a.get("dst_rel") or "")
                path = display_path(dst, dst_rel)
                size = a.get("_size")
                try:
                    identity = None
                    if src.type == "local":
                        base = _resolve_local_path(_local_sync_root(), src.path)
                        identity = media_identity(_resolve_local_path(base, src_rel))
                        if size is None:
                            size = identity["size"]
                        elif size != identity["size"]:
                            raise RuntimeError("扫描后源文件大小已变化，已停止复制")
                    elif src.type == "openlist" and strategy.delete_source_after_sync and a.get("one_way") and size:
                        identity = delete_guard.remote_identity(
                            self._get_openlist_client(), delete_guard.file_path(src.path, src_rel), size)
                    on_chunk = None
                    total = int(size or 0)
                    if total > 0:
                        bytes_done = 0
                        started_chunk_ts = _now_ts()
                        last_emit_ts = 0.0
                        last_log_ts = started_chunk_ts
                        last_pct: float | None = None
                        last_milestone_bucket = 0
                        if src.type == "openlist" and dst.type == "local":
                            dir_verb = "下载"
                        elif src.type == "local" and dst.type == "openlist":
                            dir_verb = "上传"
                        elif src.type == "openlist" and dst.type == "openlist":
                            dir_verb = "拉取并上传"
                        else:
                            dir_verb = "复制"

                        def _fmt_sz(v: int) -> str:
                            if v < 1024 * 1024:
                                return f"{v / 1024:.1f}KB"
                            if v < 1024 * 1024 * 1024:
                                return f"{v / (1024 * 1024):.1f}MB"
                            return f"{v / (1024 * 1024 * 1024):.2f}GB"

                        def _on_chunk(n: int) -> None:
                            nonlocal bytes_done, last_emit_ts, last_log_ts, last_pct, last_milestone_bucket
                            try:
                                bytes_done += int(n or 0)
                            except Exception as chunk_exc:
                                logger.debug("chunk byte count skipped: %s", chunk_exc)
                                return
                            if bytes_done < 0:
                                bytes_done = 0
                            now = _now_ts()
                            pct = (float(bytes_done) * 100.0) / float(total) if total > 0 else 0.0
                            if pct < 0:
                                pct = 0.0
                            if pct > 100.0:
                                pct = 100.0
                            if last_pct is not None:
                                if (now - last_emit_ts) < 0.8 and abs(float(pct) - float(last_pct)) < 1.0:
                                    return
                            last_emit_ts = now
                            last_pct = float(pct)
                            elapsed = max(0.05, now - started_chunk_ts)
                            bps = float(bytes_done) / elapsed
                            rate_txt = f"{bps / (1024 * 1024):.1f} MB/s" if bps >= 1024 * 1024 else f"{bps / 1024:.1f} KB/s"
                            push_event("copy", "syncing", path, size=total, message=f"{dir_verb} {pct:.1f}% · {rate_txt}")
                            bucket = int(pct // 25)
                            if (bucket > last_milestone_bucket and bucket in (1, 2, 3)) or (now - last_log_ts >= 30.0 and bytes_done > 0):
                                last_milestone_bucket = max(last_milestone_bucket, bucket)
                                last_log_ts = now
                                log.line(f"[{dir_verb}进度] {path} · {pct:.1f}% ({_fmt_sz(bytes_done)}/{_fmt_sz(total)} · {rate_txt})")

                        on_chunk = _on_chunk
                    published = {} if dst.type == "local" or a.get("one_way") else None
                    st = self._copy_between(
                        src, dst, src_rel, dst_rel, strategy=strategy, expected_size=size, published=published,
                        dst_exists=bool(a.get("dst_exists")) if a.get("dst_exists") is not None else None,
                        on_chunk=on_chunk,
                    )
                    del_msg = self._finish_local_copy(a, strategy, size, display_path, identity, published) if st == "success" else None
                    return {"action": "copy", "status": st, "path": path, "size": size, "message": del_msg}
                except Exception as e:
                    msg = str(e).strip() or type(e).__name__
                    return {"action": "copy", "status": "failed", "path": path, "size": size, "message": msg}

            if kind == "delete":
                dst: Endpoint = a["dst"]
                dst_rel = str(a.get("dst_rel") or "")
                path = display_path(dst, dst_rel)
                try:
                    st = self._delete_at(dst, dst_rel)
                    return {"action": "delete", "status": st, "path": path, "size": None, "message": None}
                except Exception as e:
                    msg = str(e).strip() or type(e).__name__
                    return {"action": "delete", "status": "failed", "path": path, "size": None, "message": msg}

            return {"action": "unknown", "status": "skipped", "path": "", "size": None, "message": None}

        workers = int(getattr(strategy, "concurrency", 1) or 1)
        if any(getattr(a.get(side), "type", None) == "openlist" for a in actions for side in ("src", "dst")):
            workers = 1

        for a in actions:
            if a.get("kind") in {"copy", "delete"}:
                push_event(a["kind"], "syncing", display_path(a["dst"], a["dst_rel"]), size=a.get("_size"))
                flush_now()

        cancelled = False
        with ThreadPoolExecutor(max_workers=workers) as ex:
            it = iter(actions)
            inflight: set[Any] = set()

            def submit_next() -> bool:
                nonlocal cancelled
                if cancelled:
                    return False
                if cancel_checker is not None and cancel_checker.is_cancelled():
                    cancelled = True
                    return False
                a = next(it, None)
                if a is None:
                    return False
                inflight.add(ex.submit(run_one, a))
                return True

            for _ in range(max(0, int(workers))):
                if not submit_next():
                    break

            while inflight:
                done, pending = wait(inflight, return_when=FIRST_COMPLETED)
                inflight = pending
                for fut in done:
                    r = fut.result()
                    push_event(
                        r.get("action") or "",
                        r.get("status") or "",
                        r.get("path") or "",
                        size=r.get("size"),
                        message=r.get("message"),
                    )
                while len(inflight) < int(workers):
                    if not submit_next():
                        break

            if cancel_checker is not None and cancel_checker.is_cancelled():
                cancelled = True

        if cancelled:
            flush_now()
            raise SyncCancelled(cancel_checker.message if cancel_checker is not None else "cancelled")
        return

    def _copy_between(
        self,
        src: Endpoint, dst: Endpoint, src_rel: str, dst_rel: str,
        *,
        strategy: Strategy,
        published: dict | None = None,
        expected_size: int | None = None,
        dst_exists: bool | None = None,
        on_chunk: Callable[[int], None] | None = None,
    ) -> str:
        if src.type == "openlist":
            delete_guard.file_path(src.path, src_rel)
        if dst.type == "openlist":
            delete_guard.file_path(dst.path, dst_rel)
        src_rel = _norm_rel(src_rel)
        dst_rel = _norm_rel(dst_rel)
        args = src.path, dst.path, src_rel, dst_rel
        options = dict(strategy=strategy, expected_size=expected_size, on_chunk=on_chunk, published=published)
        if src.type == "local" and dst.type == "openlist":
            return self._copy_local_to_openlist(*args, dst_exists=dst_exists, **options)
        if src.type == "openlist" and dst.type == "local":
            return self._copy_openlist_to_local(*args, **options)
        if src.type == "local" and dst.type == "local":
            return self._copy_local_to_local(*args, **options)
        if src.type == "openlist" and dst.type == "openlist":
            return self._copy_openlist_to_openlist(*args, dst_exists=dst_exists, **options)
        raise bad_request("SYNC_COPY_UNSUPPORTED", "不支持的复制方向")

    def _copy_local_to_openlist(
        self,
        local_base: str,
        openlist_base: str,
        src_rel: str,
        dst_rel: str,
        *,
        strategy: Strategy,
        published: dict | None = None,
        expected_size: int | None = None,
        dst_exists: bool | None = None,
        on_chunk: Callable[[int], None] | None = None,
    ) -> str:
        root = _local_sync_root()
        base = _resolve_local_path(root, local_base)
        src_path = _resolve_local_path(base, src_rel)
        if not src_path.exists() or not src_path.is_file():
            return "skipped"
        with src_path.open("rb") as f:
            return self._upload_openlist(f, openlist_base, dst_rel, strategy=strategy, expected_size=expected_size,
                                         dst_exists=dst_exists, published=published, on_chunk=on_chunk)

    def _upload_openlist(self, stream, base, rel, *, strategy, expected_size, dst_exists, published,
                         other=None, on_chunk=None):
        client = self._get_openlist_client()
        dst_abs = delete_guard.file_path(base, rel)
        dst_dir, dst_name = posixpath.split(dst_abs)
        if not strategy.overwrite:
            if dst_exists or not delete_guard.target_absent(client, dst_abs):
                return "skipped"
            delete_guard.require_exclusive_rename(client)
        if other:
            # Only spool a bridge download after checking the promotion contract.
            client.download_by_path(other, fileobj=stream, on_chunk=on_chunk)
            stream.seek(0)
            on_chunk = None
        length = os.fstat(stream.fileno()).st_size
        if expected_size is not None and length != expected_size:
            raise RuntimeError("源文件大小已变化，已停止上传")
        with delete_guard.sync_writes(remote=[dst_dir]):
            self._ensure_openlist_dirs(client, base, rel)
        use_tmp = not strategy.overwrite or dst_exists
        upload_abs = posixpath.join(dst_dir, ".sync_tmp_" + secrets.token_hex(16)) if use_tmp else dst_abs
        bind = strategy.delete_source_after_sync and strategy.overwrite and published is not None and length > 0
        reader = _UploadReader(stream, on_chunk, bind=bind)
        # Only random staging names can be written outside the publication lease.
        with nullcontext() if use_tmp else delete_guard.sync_writes(remote=[dst_dir]):
            reply = client.fs_put(upload_abs, reader, content_length=length)
        if not isinstance(reply, dict) or str(reply.get("code")) != "200":
            raise RuntimeError("OpenList 未确认上传，已保留源文件")
        if bind and reader.count != length:
            raise RuntimeError("OpenList 未完整读取源文件，已保留源文件")
        digest = reader.digest.hexdigest() if bind else None
        receipt = delete_guard.upload_receipt(upload_abs, length, reply.get("data")) if bind else None
        if use_tmp:
            with delete_guard.sync_writes(remote=[dst_dir]):
                receipt = delete_guard.finish_overwrite(client, upload_abs, dst_name, length, other=other,
                                                        overwrite=strategy.overwrite, sha256=digest, receipt=receipt)
        if bind:
            current = delete_guard.remote_identity(client, dst_abs, length)
            published.update(remote=delete_guard.confirm_upload(current, digest, receipt), sha256=digest)
        if strategy.request_interval_seconds > 0:
            time.sleep(strategy.request_interval_seconds)
        return "success"

    def _copy_openlist_to_local(
        self,
        openlist_base: str, local_base: str, src_rel: str, dst_rel: str,
        *,
        strategy: Strategy,
        published: dict | None = None,
        expected_size: int | None = None,
        on_chunk: Callable[[int], None] | None = None,
    ) -> str:
        root = _local_sync_root()
        base = _resolve_local_path(root, local_base)
        dst_path = _resolve_local_path(base, dst_rel)
        if dst_path.exists() and not strategy.overwrite:
            return "skipped"
        client = self._get_openlist_client()
        with ExitStack() as publication, media_output(
            dst_path, stop_at=root, published=published, exclusive=not strategy.overwrite or expected_size is None,
        ) as out:
            client.download_by_path(_join_openlist(openlist_base, src_rel), fileobj=out, on_chunk=on_chunk)
            if expected_size is not None:
                delete_guard.verify_staged_size(out, expected_size)
            publication.enter_context(delete_guard.sync_writes(local=[dst_path.parent]))
        if strategy.request_interval_seconds > 0:
            time.sleep(strategy.request_interval_seconds)
        return "success"

    def _copy_local_to_local(
        self,
        src_base: str, dst_base: str, src_rel: str, dst_rel: str,
        *,
        strategy: Strategy,
        published: dict | None = None,
        expected_size: int | None = None,
        on_chunk: Callable[[int], None] | None = None,
    ) -> str:
        root = _local_sync_root()
        src_root = _resolve_local_path(root, src_base)
        dst_root = _resolve_local_path(root, dst_base)
        src_path = _resolve_local_path(src_root, src_rel)
        dst_path = _resolve_local_path(dst_root, dst_rel)
        if not src_path.exists() or not src_path.is_file():
            return "skipped"
        if dst_path.exists() and not strategy.overwrite:
            return "skipped"
        with ExitStack() as publication, src_path.open("rb") as rf, media_output(
            dst_path, stop_at=root, exclusive=not strategy.overwrite, published=published,
        ) as wf:
            meta = os.fstat(rf.fileno())
            while chunk := rf.read(1024 * 1024):
                wf.write(chunk)
                if on_chunk:
                    on_chunk(len(chunk))
            delete_guard.verify_staged_size(wf, meta.st_size if expected_size is None else expected_size)
            os.utime(wf.name, ns=(meta.st_atime_ns, meta.st_mtime_ns))
            publication.enter_context(delete_guard.sync_writes(local=[dst_path.parent]))
        return "success"

    def _copy_openlist_to_openlist(
        self,
        src_base: str,
        dst_base: str,
        src_rel: str,
        dst_rel: str,
        *,
        strategy: Strategy,
        published: dict | None = None,
        expected_size: int | None = None,
        dst_exists: bool | None = None,
        on_chunk: Callable[[int], None] | None = None,
    ) -> str:
        client = self._get_openlist_client()
        openlist_key = normalize_account_key("openlist")
        src_abs = delete_guard.file_path(src_base, src_rel)
        dst_abs = delete_guard.file_path(dst_base, dst_rel)
        dst_dir = posixpath.dirname(dst_abs)
        if src_rel == dst_rel:
            src_dir = posixpath.dirname(src_abs) or "/"
            name = posixpath.basename(src_abs)
            with acquire_account_write(openlist_key, paths=[dst_dir], owner="sync_task", wait_seconds=120.0):
                self._ensure_openlist_dirs(client, dst_base, dst_rel)
                delete_guard.copy_checked(client, src_dir, dst_dir, [name],
                                          overwrite=strategy.overwrite and dst_exists is not False)
            return "success"

        # Private bridge spool, never visible to sync or media scans.
        with tempfile.TemporaryFile() as spool:
            return self._upload_openlist(spool, dst_base, dst_rel, strategy=strategy, expected_size=expected_size,
                                         dst_exists=dst_exists, published=published, other=src_abs, on_chunk=on_chunk)

    def _delete_at(self, dst: Endpoint, dst_rel: str, *, size=None, other=None, source_identity=None, published=None) -> str:
        retiring = size is not None
        if retiring and (size <= 0 or not published or not published.get("sha256")):
            raise RuntimeError("缺少目标文件校验值，已保留源文件")
        local_dirs = [Path(published["path"]).parent] if published and not other else []
        remote_paths = [other] if other else []
        if dst.type == "openlist":
            abs_path = delete_guard.file_path(dst.path, dst_rel)
            client = self._get_openlist_client()
            dir_path = posixpath.dirname(abs_path) or "/"
            name = posixpath.basename(abs_path)
            with delete_guard.sync_writes(local=local_dirs, remote=[abs_path, *remote_paths]):
                if retiring and source_identity and source_identity.get("sha256", published["sha256"]) != published["sha256"]:
                    raise RuntimeError("下载内容与源文件不一致，已保留源文件")
                if other:
                    delete_guard.verify_remote_identity(client, other, size, published.get("remote"))
                delete_guard.remove_checked(client, dir_path, [name], other=other, size=size,
                                            source_identity=source_identity, published=None if other else published)
            return "success"
        if dst.type == "local":
            scan_guard.checked_path(dst_rel)
            dst_rel = _norm_rel(dst_rel)
            root = _local_sync_root()
            base = _resolve_local_path(root, dst.path)
            p = _resolve_local_path(base, dst_rel)
            with delete_guard.sync_writes(local=[p.parent, *local_dirs], remote=remote_paths):
                if p.exists() and p.is_file():
                    delete_guard.check_local_removal(p, source_identity=source_identity, retiring=retiring)
                    if other:
                        delete_guard.verify_remote_identity(self._get_openlist_client(), other, size, published.get("remote"))
                    elif published is not None:
                        verify_published_media(published, require_digest=True)
                    if retiring and not matches_media_identity(p, dict(source_identity, sha256=published["sha256"])):
                        raise RuntimeError("核对目标期间源文件已变化，已保留源文件")
                    if other:
                        delete_guard.verify_remote_identity(self._get_openlist_client(), other, size, published.get("remote"))
                    if retiring and not matches_media_identity(p, source_identity):
                        raise RuntimeError("核对目标期间源文件已变化，已保留源文件")
                    p.unlink()
                    return "success"
            return "skipped"
        raise bad_request("SYNC_DELETE_UNSUPPORTED", "不支持的删除方向")

    def _ensure_openlist_dirs(self, client, openlist_base: str, rel: str) -> None:
        cur = scan_guard.checked_path(openlist_base)
        scan_guard.checked_path(rel)
        rel = _norm_rel(rel)
        parent = posixpath.dirname(rel)
        if not parent or parent == ".":
            return
        parts = [p for p in parent.split("/") if p]
        for p in parts:
            cur = posixpath.normpath(posixpath.join(cur, p))
            try:
                client.request_json("POST", "/api/fs/mkdir", json={"path": cur}, ensure_success=False)
            except Exception as exc:
                logger.debug("openlist mkdir skipped path=%s err=%s", cur, exc)

    def _persist_snapshots(self, sync_task_id: int, source_map: dict[str, FileMeta], target_map: dict[str, FileMeta]) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        rows: list[SyncFileSnapshot] = []
        for side, mp in (("source", source_map), ("target", target_map)):
            for rel, meta in mp.items():
                rows.append(
                    SyncFileSnapshot(
                        sync_task_id=sync_task_id,
                        side=side,
                        rel_path=_norm_rel(rel),
                        is_dir=bool(meta.is_dir),
                        size=int(meta.size),
                        modified_at=float(meta.modified_at),
                        hash=None,
                        created_at=now,
                    )
                )

        def _persist(db: Session) -> None:
            db.execute(delete(SyncFileSnapshot).where(SyncFileSnapshot.sync_task_id == sync_task_id))
            db.add_all(rows)
            db.flush()

        self._write_with_session(_persist)
