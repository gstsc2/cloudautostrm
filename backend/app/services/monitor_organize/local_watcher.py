"""v2.48.0: 本地目录监控源实时文件事件监听管理器（watchdog / inotify + 防抖）。

设计原则：
1. 仅对已启用、且解析策略为 `local_watch` 的 `source_type='local'` 监控源建立监听；
2. 过滤非视频文件、未完成临时后缀（`.part`/`.td`/`.aria2` 等）与 `BDMV/VIDEO_TS` 原盘内部文件；
3. 按 `source_id` 合并脏子目录并经 `debounce_seconds`（默认 5 秒）防抖后唤醒 `run_monitor_source(source_id, trigger='local_watch', dirty_rel_dirs=...)`；
4. 若容器未安装 `watchdog` 或目标目录位于 SMB/NFS/FUSE（`inotify` 不可靠），优雅降级零崩溃，由周期 `mtime` 剪枝轮询兜底。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import logging
import os
import threading
import time
from typing import Any, Callable

from sqlalchemy import select

from app.db.session import SessionLocal
from app.models.monitor_source import MonitorSource
from app.services.monitor_organize.scanner import (
    BLURAY_DVD_DISC_DIRS,
    is_incomplete_name,
    is_video_name,
    normalize_exts,
    normalize_keywords,
)
from app.services.monitor_organize.strategies import resolve_monitor_strategy

logger = logging.getLogger(__name__)

DEFAULT_WATCH_DEBOUNCE_SECONDS = 5.0


def is_watchdog_available() -> bool:
    return importlib.util.find_spec("watchdog") is not None


class _SourceWatchEntry:
    __slots__ = (
        "source_id",
        "root_path",
        "recursive",
        "exts",
        "exclude_keywords",
        "watch_handle",
    )

    def __init__(
        self,
        *,
        source_id: int,
        root_path: str,
        recursive: bool,
        exts: tuple[str, ...],
        exclude_keywords: tuple[str, ...],
        watch_handle: Any = None,
    ) -> None:
        self.source_id = int(source_id)
        self.root_path = os.path.abspath(root_path)
        self.recursive = bool(recursive)
        self.exts = exts
        self.exclude_keywords = exclude_keywords
        self.watch_handle = watch_handle


class LocalMonitorWatchManager:
    """单例管理全部本地监控源的 OS 文件事件监听与防抖派发。"""

    def __init__(
        self,
        *,
        debounce_seconds: float = DEFAULT_WATCH_DEBOUNCE_SECONDS,
        dispatch_fn: Callable[[int, set[str]], None] | None = None,
    ) -> None:
        self._debounce_seconds = max(0.05, float(debounce_seconds))
        self._dispatch_fn = dispatch_fn
        self._lock = threading.Lock()
        self._observer: Any = None
        self._entries: dict[int, _SourceWatchEntry] = {}
        self._dirty_dirs: dict[int, set[str]] = {}
        self._timers: dict[int, threading.Timer] = {}
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="monitor-local-watch")
        self._started = False
        self._events_triggered = 0

    def _default_dispatch(self, source_id: int, dirty_rel_dirs: set[str]) -> None:
        from app.extensions.runtime.monitor_organize_scheduler import run_monitor_source

        run_monitor_source(source_id, trigger="local_watch", dirty_rel_dirs=dirty_rel_dirs)

    def _should_accept_path(self, entry: _SourceWatchEntry, path: str, *, is_directory: bool) -> str | None:
        # v2.50.0 (M-16): 接受目录创建/原子 mv 事件（如下载器整目录 mv /dl/ShowA /watch/ShowA），
        # 返回该目录相对路径并在扫描阶段递归遍历该新子树，彻底解决 Linux inotify 丢目录移动事件问题！
        from pathlib import Path as _Path
        from app.core.net_safety import is_path_within

        raw_path = str(path or "").strip()
        if not raw_path:
            return None
        try:
            root_resolved = _Path(entry.root_path).resolve()
            target_path = _Path(raw_path)
            if target_path.is_symlink():
                return None
            target_resolved = target_path.resolve()
        except OSError as exc:
            logger.debug("local_watcher resolve skipped path=%s err=%s", raw_path, exc)
            return None
        if not is_path_within(target_resolved, root_resolved, strict_child=True):
            return None
        try:
            rel = target_resolved.relative_to(root_resolved).as_posix()
        except ValueError as exc:
            logger.debug("local_watcher relpath skipped path=%s err=%s", target_resolved, exc)
            return None
        parts = [p for p in rel.split("/") if p and p != "."]
        if not parts:
            return None
        if is_directory:
            if not entry.recursive:
                return None
            if any(p.lower() in BLURAY_DVD_DISC_DIRS for p in parts):
                return None
            if entry.exclude_keywords and any(kw in parts[-1].lower() for kw in entry.exclude_keywords):
                return None
            return "/".join(parts)
        if not entry.recursive and len(parts) > 1:
            return None
        dir_parts = parts[:-1]
        if any(p.lower() in BLURAY_DVD_DISC_DIRS for p in dir_parts):
            return None
        fname = parts[-1]
        if is_incomplete_name(fname) or not is_video_name(fname, entry.exts):
            return None
        if entry.exclude_keywords and any(kw in fname.lower() for kw in entry.exclude_keywords):
            return None
        return "/".join(dir_parts)

    def _record_event_path(self, source_id: int, path: str, *, is_directory: bool = False) -> bool:
        with self._lock:
            entry = self._entries.get(int(source_id))
            if entry is None:
                return False
            rel_dir = self._should_accept_path(entry, path, is_directory=is_directory)
            if rel_dir is None:
                return False
            bucket = self._dirty_dirs.setdefault(int(source_id), set())
            bucket.add(rel_dir)
            prev = self._timers.pop(int(source_id), None)
            if prev is not None:
                prev.cancel()
            timer = threading.Timer(self._debounce_seconds, self._flush_source, args=(int(source_id),))
            timer.daemon = True
            self._timers[int(source_id)] = timer
            timer.start()
            return True

    def _flush_source(self, source_id: int) -> None:
        with self._lock:
            self._timers.pop(int(source_id), None)
            dirty = self._dirty_dirs.pop(int(source_id), set())
            if not dirty:
                return
            self._events_triggered += 1
        fn = self._dispatch_fn or self._default_dispatch

        def _run() -> None:
            try:
                fn(int(source_id), set(dirty))
            except Exception as exc:
                logger.warning("local watch dispatch failed source_id=%s err=%s", source_id, exc)

        try:
            self._executor.submit(_run)
        except RuntimeError as exc:
            logger.debug("local watch executor closed source_id=%s err=%s", source_id, exc)

    def _make_handler(self, source_id: int) -> Any:
        from watchdog.events import FileSystemEventHandler

        mgr = self

        class _Handler(FileSystemEventHandler):
            def on_created(self, event: Any) -> None:
                mgr._record_event_path(source_id, getattr(event, "src_path", ""), is_directory=bool(getattr(event, "is_directory", False)))

            def on_moved(self, event: Any) -> None:
                mgr._record_event_path(source_id, getattr(event, "dest_path", ""), is_directory=bool(getattr(event, "is_directory", False)))

            def on_modified(self, event: Any) -> None:
                # 仅对文件响应 modified，避免目录访问/元数据抖动放大无效扫描
                if bool(getattr(event, "is_directory", False)):
                    return
                mgr._record_event_path(source_id, getattr(event, "src_path", ""), is_directory=False)

        return _Handler()

    def _ensure_observer_started(self) -> Any:
        if not is_watchdog_available():
            return None
        if self._observer is not None and self._started:
            return self._observer
        from watchdog.observers import Observer

        obs = Observer()
        obs.daemon = True
        obs.start()
        self._observer = obs
        self._started = True
        return obs

    def register_local_path_for_test(
        self,
        *,
        source_id: int,
        root_path: str,
        recursive: bool = True,
        exts: tuple[str, ...] | None = None,
        exclude_keywords: tuple[str, ...] = (),
    ) -> bool:
        """供单测直接注册临时本地目录（不依赖数据库）。"""
        with self._lock:
            obs = self._ensure_observer_started()
            if obs is None or not os.path.isdir(root_path):
                return False
            old = self._entries.pop(int(source_id), None)
            if old is not None and old.watch_handle is not None:
                try:
                    obs.unschedule(old.watch_handle)
                except Exception as exc:
                    logger.debug("unschedule old test watch ignored: %s", exc)
            entry = _SourceWatchEntry(
                source_id=int(source_id),
                root_path=root_path,
                recursive=recursive,
                exts=exts or normalize_exts(None),
                exclude_keywords=exclude_keywords,
            )
            entry.watch_handle = obs.schedule(self._make_handler(int(source_id)), entry.root_path, recursive=entry.recursive)
            self._entries[int(source_id)] = entry
            return True

    def sync_watches(self) -> int:
        """按数据库当前启用的 local 监控源热同步 watchdog 监听列表。"""
        if not is_watchdog_available():
            return 0
        desired: dict[int, _SourceWatchEntry] = {}
        try:
            with SessionLocal() as db:
                rows = db.scalars(
                    select(MonitorSource).where(
                        MonitorSource.enabled.is_(True),
                        MonitorSource.source_type == "local",
                    )
                ).all()
                for row in rows:
                    resolved = resolve_monitor_strategy(
                        source_type=row.source_type,
                        drive_type="local",
                        requested_mode=getattr(row, "monitor_mode", "auto"),
                        dir_path=row.dir_path,
                    )
                    if resolved.strategy != "local_watch":
                        continue
                    root_path = str(row.dir_path or "").strip()
                    if not root_path or not os.path.isdir(root_path):
                        continue
                    # v2.50.0 (M-01): 复验 MONITOR_LOCAL_ALLOWED_ROOTS 白名单，拒绝 DB 篡改后的越权目录监听
                    try:
                        from app.core.net_safety import validate_local_organize_path

                        validate_local_organize_path(root_path, field_name="dir_path")
                    except Exception as path_exc:
                        logger.warning("本地监控源路径未通过白名单校验，跳过监听 source_id=%s path=%s err=%s", row.id, root_path, path_exc)
                        continue
                    desired[int(row.id)] = _SourceWatchEntry(
                        source_id=int(row.id),
                        root_path=root_path,
                        recursive=bool(row.recursive),
                        exts=normalize_exts(row.video_exts),
                        exclude_keywords=normalize_keywords(row.exclude_keywords),
                    )
        except Exception as exc:
            logger.debug("sync local monitor watches db query failed: %s", exc)
            return len(self._entries)

        with self._lock:
            if not desired:
                for sid, old in list(self._entries.items()):
                    if self._observer is not None and old.watch_handle is not None:
                        try:
                            self._observer.unschedule(old.watch_handle)
                        except Exception as exc:
                            logger.debug("unschedule local watch source_id=%s ignored: %s", sid, exc)
                    self._entries.pop(sid, None)
                    t_old = self._timers.pop(sid, None)
                    if t_old is not None:
                        t_old.cancel()
                    self._dirty_dirs.pop(sid, None)
                return 0

            obs = self._ensure_observer_started()
            if obs is None:
                return 0

            # 移除失效或路径/递归设置变化的监听，同时取消其挂起防抖 timer（M-16）
            for sid, old in list(self._entries.items()):
                nxt = desired.get(sid)
                if nxt is None or old.root_path != nxt.root_path or old.recursive != nxt.recursive:
                    if old.watch_handle is not None:
                        try:
                            obs.unschedule(old.watch_handle)
                        except Exception as exc:
                            logger.debug("unschedule changed local watch source_id=%s ignored: %s", sid, exc)
                    self._entries.pop(sid, None)
                    t_old = self._timers.pop(sid, None)
                    if t_old is not None:
                        t_old.cancel()
                    self._dirty_dirs.pop(sid, None)
                else:
                    old.exts = nxt.exts
                    old.exclude_keywords = nxt.exclude_keywords

            for sid, entry in desired.items():
                if sid in self._entries:
                    continue
                try:
                    entry.watch_handle = obs.schedule(self._make_handler(sid), entry.root_path, recursive=entry.recursive)
                    self._entries[sid] = entry
                    logger.info("已启动本地实时监控监听 source_id=%s path=%s recursive=%s", sid, entry.root_path, entry.recursive)
                except Exception as exc:
                    logger.warning("本地监控源 watchdog 注册失败（将由周期轮询兜底）source_id=%s path=%s err=%s", sid, entry.root_path, exc)
            return len(self._entries)

    def stop(self, *, shutdown_executor: bool = False) -> None:
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()
            self._dirty_dirs.clear()
            obs = self._observer
            self._observer = None
            self._entries.clear()
            self._started = False
        if obs is not None:
            try:
                obs.stop()
                obs.join(timeout=2.0)
            except Exception as exc:
                logger.debug("local monitor observer stop ignored: %s", exc)
        if shutdown_executor and self._executor is not None:
            try:
                self._executor.shutdown(wait=False, cancel_futures=True)
            except Exception as exc:
                logger.debug("local monitor executor shutdown ignored: %s", exc)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "available": is_watchdog_available(),
                "running": bool(self._started and self._observer is not None),
                "watched_sources": sorted(self._entries.keys()),
                "events_triggered": int(self._events_triggered),
                "updated_at": int(time.time()),
            }


local_monitor_watch_manager = LocalMonitorWatchManager()
