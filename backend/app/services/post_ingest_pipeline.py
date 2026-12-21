"""v2.50.0 Item 22 · P0: 统一入库后处理编排管线 PostIngestPipeline。

职责：
1. 按存储类型、账号和任务禁刷范围对短时间内来自整理、追剧转存、文件管理、115 生活事件增量、
   手动/自动 STRM 重建、CAS 自动化与 302 预热的并发触发做有界防抖聚合；
2. 将零散后置动作收敛为确定性 6 阶段串行有向无环图（DAG）：
   Stage 1 `strm`（先同步排空 cache_freshness 脏目录 + 定向刷新 → STRM 重建 + 清理死刮削索引）
   → Stage 2 `sidecar`（伴随字幕 / NFO / 海报限速去重镜像）
   → Stage 3 `nfo`（缺失 TMDB NFO / 封面自动补齐，与伴随镜像严格错峰不竞写）
   → Stage 4 `media_refresh`（单次精准合并 Emby / Jellyfin / Plex / 飞牛 局部刷库，绝不双刷）
   → Stage 5 `cas`（CAS 自动化防抖增量入队，保留四道护栏与遇忙指数退避）
   → Stage 6 `prewarm`（302 热链单飞限速预热）
3. 单阶段异常严格隔离，绝不阻断下游阶段；全阶段使用独立短数据库会话，杜绝持长连接阻塞 SQLite 写锁。
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import inspect
import logging
import os
import threading
import time
from typing import Any, Iterator, NamedTuple
import uuid
from weakref import WeakValueDictionary

from sqlalchemy.orm import Session

from app.db.session import session_scope
from app.services.background_jobs import background_job_manager

logger = logging.getLogger(__name__)

DEFAULT_DEBOUNCE_SECONDS = 10.0
_MAX_BUSY_RETRIES = 3
_SYNC_REFRESH_LIMIT = 20
RECENT_RUNS_MAX = 20
STAGE_ORDER: tuple[str, ...] = (
    "strm",
    "sidecar",
    "nfo",
    "media_refresh",
    "cas",
    "prewarm",
    "mediainfo_preprobe",
)


def _resolve_post_ingest_sidecar_args(db: Session, mirror_targets: set[str]) -> dict[str, Any]:
    """Only the explicit maintenance endpoint may mirror the whole library."""
    from app.services import dl302_strm
    from app.services.dl302_strm_parts.sidecar_policy import parse_strm_sidecar_categories, resolve_sidecar_mode

    if not mirror_targets:
        return {}
    cfg = dl302_strm.load_effective_strm_config(db, create_if_missing=False)
    mode = resolve_sidecar_mode(cfg.get("strm_sidecar_mode"), cfg.get("strm_mirror_sidecars"))
    if mode == "off":
        return {}
    categories = ("subtitle",) if mode == "incremental_subtitle" else tuple(
        parse_strm_sidecar_categories(cfg.get("strm_sidecar_categories"))
    )
    return {
        "root_dir": str(cfg.get("strm_root_dir") or "/strm"),
        "dirty_dirs": mirror_targets,
        "categories": categories,
        "max_files": max(10, min(2000, int(cfg.get("strm_sidecar_max_files") or 200))),
        "overwrite_existing": bool(cfg.get("strm_sidecar_overwrite_existing")),
    }


def _mirror_by_scan_root(*, account_id, categories, max_files, overwrite_existing, dry_run, trigger,
                         dirty_dirs=None, bind=None, asynchronous=False, actor_user_id=None, ip=None, user_agent=None):
    """Run one bounded candidate batch with the shared mirror lock, pacing and cancellation."""
    from app.services.dl302_strm_parts import sidecar_mirror as mirror
    from app.services.dl302_strm_parts.sidecar_policy import collect_by_scan_root

    try:
        allowed = mirror.normalize_sidecar_categories(categories)
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}
    if not dry_run:
        with mirror._MIRROR_LOCK:
            if mirror._MIRROR_RUNNING or mirror._MIRROR_SHUTDOWN_EVENT.is_set():
                return {"ok": False, "queued": False, "message": "伴随文件镜像正在执行或停止中"}
            mirror._MIRROR_RUNNING = True
            mirror._MIRROR_CANCEL_EVENT.clear()

    def finish():
        if not dry_run:
            with mirror._MIRROR_LOCK:
                mirror._MIRROR_RUNNING = False
                mirror._MIRROR_PROGRESS.clear()
                mirror._MIRROR_CANCEL_EVENT.clear()

    def progress(snapshot):
        with mirror._MIRROR_LOCK:
            mirror._MIRROR_PROGRESS.update(snapshot)

    def run(ctx=None):
        started = time.monotonic()
        try:
            with session_scope(bind=bind, auto_commit=False) as db:
                collected = collect_by_scan_root(
                    db, account_id=account_id, dirty_dirs=dirty_dirs, max_files=max_files,
                    categories=allowed, overwrite_existing=overwrite_existing,
                )
            if not dry_run:
                progress({"started_mono": started, "trigger": trigger, "categories": list(allowed)})
            downloads = mirror._execute_sidecar_downloads(
                collected["candidates"], db_for_downloader=None, dry_run=dry_run,
                max_bytes=mirror.DEFAULT_MAX_SIDECAR_BYTES, pace_seconds=None,
                downloader=None, progress_cb=None if dry_run else progress,
            )
            result = mirror._build_mirror_result(
                dry_run=dry_run, trigger=trigger, started_mono=started, eff_max_files=max_files,
                collected=collected, exec_res=downloads, allowed_categories=allowed,
                overwrite_existing=overwrite_existing,
            )
            if actor_user_id is not None:
                from app.services import audit

                with session_scope(bind=bind) as db:
                    audit.write_audit_log(
                        db, actor_user_id=actor_user_id, action="dl302.strm.mirror_sidecars",
                        target_type="dl302_setting", target_id=str(account_id or "all"),
                        ip=ip, user_agent=user_agent, success=result["ok"], detail=result["message"][:200],
                    )
            return result
        finally:
            finish()

    if dry_run or not asynchronous:
        return run()
    try:
        background_job_manager.submit(
            "sidecar_mirror", run, name="伴随文件镜像", max_concurrency=1,
            cancel_event=mirror._MIRROR_CANCEL_EVENT, on_cancel=finish,
        )
    except Exception:
        finish()
        raise
    return {"ok": True, "queued": True, "started": True, "running": True, "categories": list(allowed)}


def run_manual_sidecar_mirror(*, account_id, sync, **options):
    from app.services.dl302_strm_parts import sidecar_mirror, sidecar_policy

    with session_scope(auto_commit=False) as db:
        split = sidecar_policy.needs_split_collection(db, account_id)
    if split:
        return _mirror_by_scan_root(account_id=account_id, asynchronous=not sync, trigger="manual", **options)
    return sidecar_mirror.run_sidecar_mirror_for_api(account_id=account_id, sync=sync, **options)


def _run_auto_sidecar(db, account_id, trigger, args, split):
    from app.services.dl302_strm_parts import sidecar_mirror

    if split:
        return _mirror_by_scan_root(
            account_id=account_id, dry_run=False, trigger=trigger, bind=db.get_bind() if db is not None else None,
            **{k: v for k, v in args.items() if k != "root_dir"},
        )
    # The standard engine uses the collector's short-session path, releasing
    # the read connection before contacting the drive.
    from app.db.session import engine
    provided = db if db is not None and db.get_bind() is not engine else None
    return sidecar_mirror.run_sidecar_mirror_once(
        **args, account_id=account_id, trigger=trigger, dry_run=False, db=provided,
    )


def _notify_workflow_ingest_done(primary_trigger, strm_rebuilt, media_refreshed):
    if primary_trigger.startswith("workflow") or not (strm_rebuilt or media_refreshed):
        return
    try:
        from app.services.workflow_engine import dispatch_workflow_event
        dispatch_workflow_event("ingest_done", {"new_files": max(int(strm_rebuilt), 1), "strm_written": int(strm_rebuilt)})
    except Exception as exc:
        logger.warning("入库工作流触发失败: %s", type(exc).__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _norm_posix_path(raw: str | None) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    while "//" in text:
        text = text.replace("//", "/")
    if text != "/":
        text = text.rstrip("/")
    return text or "/"


def _norm_rel_dir(raw: str | None) -> str:
    text = str(raw or "").strip().replace("\\", "/").strip("/")
    if not text or text == ".":
        return ""
    while "//" in text:
        text = text.replace("//", "/")
    return text


def _extend_unique(dst: list[str], items: list[str] | tuple[str, ...] | set[str], *, normalizer: Any = None) -> None:
    seen = set(dst)
    for raw in items or ():
        val = normalizer(raw) if normalizer is not None else str(raw or "").strip()
        if not val or val in seen:
            continue
        seen.add(val)
        dst.append(val)


def _derive_refresh_dirs(paths: list[str] | None) -> list[str]:
    dirs: list[str] = []
    seen: set[str] = set()
    for raw in paths or []:
        p = str(raw or "").strip().replace("\\", "/").rstrip("/")
        if not p:
            continue
        base = p.rsplit("/", 1)[-1]
        cand = p.rsplit("/", 1)[0] if ("." in base and "/" in p) else p
        cand = cand or "/"
        if cand not in seen:
            seen.add(cand)
            dirs.append(cand)
    return dirs


def _pre_refresh_dirs(account_id: int, dirs: list[str], trigger: str) -> list[str]:
    """按首次出现顺序同步补刷，返回超出预算或未能完成的目录。"""
    from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths, scan_is_complete

    pending = []
    for path in dirs[:_SYNC_REFRESH_LIMIT]:
        try:
            stats = refresh_drive_account_lsdir_paths(
                account_id, savepath=path, relative_dir_paths=None,
                source=f"{trigger}.pre_strm_refresh", recursive_savepath=False,
                allow_static_path_rescan=True, wait_if_busy=True,
                max_wait_seconds=30.0, trigger_strm=False,
            )
            if scan_is_complete(stats):
                continue
        except Exception as exc:
            logger.warning("post_ingest pre-strm refresh failed trigger=%s account_id=%s: %s", trigger, account_id, exc)
        pending.append(path)
    pending.extend(dirs[_SYNC_REFRESH_LIMIT:])
    return pending


def _resolve_debounce_seconds(override: float | None = None) -> float:
    if override is not None:
        return max(0.05, min(600.0, float(override)))
    raw_env = str(os.getenv("POST_INGEST_DEBOUNCE_SECONDS") or "").strip()
    if raw_env:
        try:
            return max(0.05, min(60.0, float(raw_env)))
        except ValueError:
            logger.debug("ignore invalid POST_INGEST_DEBOUNCE_SECONDS=%r", raw_env)
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("XXM_TESTING") == "1":
        return 0.05
    return DEFAULT_DEBOUNCE_SECONDS


class _BatchKey(NamedTuple):
    storage_kind: str
    account_id: int
    skip_media_kinds: frozenset[str]


class _RefreshScope(NamedTuple):
    account_id: int
    skip: frozenset[str]
    trigger: str
    paths: tuple[str, ...]
    dirs: tuple[str, ...]


def _normalize_batch_key(req: PostIngestRequest) -> _BatchKey:
    sk = str(req.storage_kind or "cloud").strip().lower() or "cloud"
    try:
        aid = max(0, int(req.account_id or 0))
    except (TypeError, ValueError):
        aid = 0
    # 同一账号上不同任务的路径不能跨禁刷范围合并。
    return _BatchKey(sk, aid, frozenset(req.skip_media_kinds))


@dataclass
class PostIngestRequest:
    account_id: int | None = None
    storage_kind: str = "cloud"  # "cloud" | "local"
    changed_paths: list[str] = field(default_factory=list)
    removed_paths: list[str] = field(default_factory=list)
    trigger: str = "storage_mutation"
    want_strm: bool = True
    strm_sync_safe: bool | None = None
    want_sidecar: bool = True
    want_nfo: bool = True
    want_media_refresh: bool = True
    want_mediainfo_preprobe: bool = True
    want_cas: bool = True
    want_prewarm: bool = True
    # Optional metadata for direct/sync execution
    root_dir: str | None = None
    prewarm_urls: list[str] = field(default_factory=list)
    cas_file_paths: list[str] = field(default_factory=list)
    debounce_seconds: float | None = None
    # Optional pre-resolved relative STRM dirs (for want_strm=False callers)
    changed_dirs: list[str] = field(default_factory=list)
    removed_dirs: list[str] = field(default_factory=list)
    removed_strm_paths: list[str] = field(default_factory=list)
    sidecar_dirty_dirs: list[str] = field(default_factory=list)
    changed_strm_paths: list[str] = field(default_factory=list)
    changed_strm_count: int = 0
    sidecar_full_library: bool = False  # Accepted for older callers. Automatic batches ignore this flag.
    force_prewarm_in_testing: bool = False
    source_ref: str = field(default="", repr=False)
    source_task_id: int | None = None
    tmdb_id: int | None = None
    media_type: str | None = None
    season: int | None = None
    episode: int | None = None
    skip_media_kinds: frozenset[str] = frozenset()
    busy_retries: int = 0


@dataclass
class _PendingBatch:
    key: _BatchKey
    storage_kind: str
    account_id: int
    busy_retries: int = 0
    refresh_scopes: dict[int, _RefreshScope] = field(default_factory=dict, repr=False)
    changed_paths: list[str] = field(default_factory=list)
    removed_paths: list[str] = field(default_factory=list)
    changed_dirs: list[str] = field(default_factory=list)
    removed_dirs: list[str] = field(default_factory=list)
    removed_strm_paths: list[str] = field(default_factory=list)
    sidecar_dirty_dirs: list[str] = field(default_factory=list)
    changed_strm_paths: list[str] = field(default_factory=list)
    changed_strm_count: int = 0
    prewarm_urls: list[str] = field(default_factory=list)
    cas_file_paths: list[str] = field(default_factory=list)
    triggers: list[str] = field(default_factory=list)
    root_dir: str | None = None
    want_strm: bool = False
    strm_sync_safe: bool | None = None
    want_sidecar: bool = False
    want_nfo: bool = False
    want_media_refresh: bool = False
    want_mediainfo_preprobe: bool = False
    want_cas: bool = False
    want_prewarm: bool = False
    force_prewarm_in_testing: bool = False
    enqueued_at: str = field(default_factory=_utc_now_iso)
    timer: threading.Timer | None = field(default=None, repr=False)
    timer_token: int = 0
    coalesced_events: int = 0
    lineage_refs: dict[str, tuple[str, str, int | None, dict[str, Any]]] = field(default_factory=dict, repr=False)

    def can_remove_dead_items(self, status):
        if self.want_strm:
            return status == "ok" and self.strm_sync_safe is not False
        return self.strm_sync_safe is True

    def remember_source(self, paths, trig, req):
        identity = dict(tmdb_id=req.tmdb_id, media_type=req.media_type, season=req.season,
                        episode=req.episode) if req.tmdb_id else {}
        self.lineage_refs.update(dict.fromkeys(paths, (trig, req.source_ref, req.source_task_id, identity)))


class _CombinedCancelEvent:
    """组合多个只读取消事件（任一置位即返回 True，避免将单例 _shutdown_event 传给作业管理器被单任务 cancel 毒化）。"""

    def __init__(self, *events: Any) -> None:
        self._events = tuple(ev for ev in events if ev is not None)

    def is_set(self) -> bool:
        return any(bool(ev.is_set()) for ev in self._events)

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        if timeout is not None and float(timeout) <= 0:
            return self.is_set()
        deadline = None if timeout is None else (time.monotonic() + float(timeout))
        while True:
            if self.is_set():
                return True
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return self.is_set()
                step = min(0.1, rem)
            else:
                step = 0.1
            if self._events:
                self._events[0].wait(step)
            else:
                time.sleep(step)


class PostIngestPipeline:
    """进程内统一入库后处理防抖聚合与 6 阶段 DAG 编排器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending_batches: dict[_BatchKey, _PendingBatch] = {}
        # 定时器弹出后、后台作业开跑前仍需知道同轮其他任务的禁刷路径。
        self._cloud_batches: WeakValueDictionary[int, _PendingBatch] = WeakValueDictionary()
        self._shutting_down = False
        self._shutdown_event = threading.Event()
        self._active_runs = 0
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._running_stage: str | None = None
        self._stats: dict[str, int] = {
            "merged_events": 0,
            "total_runs": 0,
            "failed_stages": 0,
        }
        self._stage_durations_ms: dict[str, int] = {s: 0 for s in STAGE_ORDER}
        self._recent_runs: deque[dict[str, Any]] = deque(maxlen=RECENT_RUNS_MAX)

    @contextmanager
    def _stage_db(self, provided_db: Session | None) -> Iterator[Session]:
        if provided_db is not None:
            yield provided_db
            return
        with session_scope(auto_commit=False) as wdb:
            yield wdb

    def _build_batch_from_request(self, req: PostIngestRequest) -> _PendingBatch:
        key = _normalize_batch_key(req)
        batch = _PendingBatch(
            key=key,
            storage_kind=key.storage_kind,
            account_id=key.account_id,
            busy_retries=req.busy_retries,
            root_dir=str(req.root_dir).strip() if req.root_dir else None,
            want_strm=bool(req.want_strm), strm_sync_safe=req.strm_sync_safe,
            want_sidecar=bool(req.want_sidecar),
            want_nfo=bool(req.want_nfo),
            want_media_refresh=bool(req.want_media_refresh),
            want_mediainfo_preprobe=bool(req.want_mediainfo_preprobe),
            want_cas=bool(req.want_cas),
            want_prewarm=bool(req.want_prewarm),
            changed_strm_count=max(0, int(req.changed_strm_count or 0)),
            force_prewarm_in_testing=bool(req.force_prewarm_in_testing),
        )
        _extend_unique(batch.changed_paths, req.changed_paths, normalizer=_norm_posix_path)
        _extend_unique(batch.removed_paths, req.removed_paths, normalizer=_norm_posix_path)
        _extend_unique(batch.changed_dirs, req.changed_dirs, normalizer=_norm_rel_dir)
        _extend_unique(batch.removed_dirs, req.removed_dirs, normalizer=_norm_rel_dir)
        _extend_unique(batch.removed_strm_paths, req.removed_strm_paths, normalizer=_norm_rel_dir)
        _extend_unique(batch.sidecar_dirty_dirs, req.sidecar_dirty_dirs, normalizer=_norm_rel_dir)
        _extend_unique(batch.changed_strm_paths, req.changed_strm_paths, normalizer=_norm_rel_dir)
        _extend_unique(batch.prewarm_urls, req.prewarm_urls)
        _extend_unique(batch.cas_file_paths, req.cas_file_paths, normalizer=_norm_posix_path)
        trig = str(req.trigger or "storage_mutation").strip() or "storage_mutation"
        batch.triggers.append(trig)
        batch.remember_source(batch.changed_paths, trig, req)
        return batch

    def enqueue(self, req: PostIngestRequest) -> dict[str, Any]:
        key = _normalize_batch_key(req)
        key_str = f"{key[0]}:{key[1]}"

        norm_changed = []
        _extend_unique(norm_changed, req.changed_paths, normalizer=_norm_posix_path)
        norm_removed = []
        _extend_unique(norm_removed, req.removed_paths, normalizer=_norm_posix_path)
        norm_cdirs = []
        _extend_unique(norm_cdirs, req.changed_dirs, normalizer=_norm_rel_dir)
        norm_rdirs = []
        _extend_unique(norm_rdirs, req.removed_dirs, normalizer=_norm_rel_dir)
        norm_rstrm = []
        _extend_unique(norm_rstrm, req.removed_strm_paths, normalizer=_norm_rel_dir)
        norm_sdirs = []
        _extend_unique(norm_sdirs, req.sidecar_dirty_dirs, normalizer=_norm_rel_dir)
        norm_strm_paths = []
        _extend_unique(norm_strm_paths, req.changed_strm_paths, normalizer=_norm_rel_dir)
        norm_urls = []
        _extend_unique(norm_urls, req.prewarm_urls)
        norm_cas_files = []
        _extend_unique(norm_cas_files, req.cas_file_paths, normalizer=_norm_posix_path)

        has_payload = bool(
            norm_changed
            or norm_removed
            or norm_cdirs
            or norm_rdirs
            or norm_rstrm
            or norm_sdirs
            or norm_strm_paths
            or req.want_strm
            or req.want_nfo
            or norm_urls
            or norm_cas_files
        )

        with self._lock:
            if self._shutting_down or getattr(background_job_manager, "_shutdown_flag", False):
                return {"ok": False, "queued": False, "reason": "shutting_down"}
            if not has_payload:
                return {"ok": True, "queued": False, "reason": "empty_request"}

            delay = _resolve_debounce_seconds(req.debounce_seconds)
            existing = self._pending_batches.get(key)
            if existing is not None:
                if existing.timer is not None:
                    try:
                        existing.timer.cancel()
                    except Exception as exc:
                        logger.debug("cancel existing post_ingest timer failed key=%s err=%s", key_str, exc)
                    existing.timer = None
                _extend_unique(existing.changed_paths, norm_changed)
                _extend_unique(existing.removed_paths, norm_removed)
                _extend_unique(existing.changed_dirs, norm_cdirs)
                _extend_unique(existing.removed_dirs, norm_rdirs)
                _extend_unique(existing.removed_strm_paths, norm_rstrm)
                _extend_unique(existing.sidecar_dirty_dirs, norm_sdirs)
                _extend_unique(existing.changed_strm_paths, norm_strm_paths)
                existing.changed_strm_count += max(0, int(req.changed_strm_count or 0))
                _extend_unique(existing.prewarm_urls, norm_urls)
                _extend_unique(existing.cas_file_paths, norm_cas_files)
                trig = str(req.trigger or "storage_mutation").strip() or "storage_mutation"
                existing.remember_source(norm_changed, trig, req)
                if trig not in existing.triggers:
                    existing.triggers.append(trig)
                if req.root_dir:
                    existing.root_dir = str(req.root_dir).strip()
                existing.want_strm = existing.want_strm or bool(req.want_strm)
                existing.strm_sync_safe = existing.strm_sync_safe is True and req.strm_sync_safe is True
                existing.want_sidecar = existing.want_sidecar or bool(req.want_sidecar)
                existing.want_nfo = existing.want_nfo or bool(req.want_nfo)
                existing.want_media_refresh = existing.want_media_refresh or bool(req.want_media_refresh)
                existing.want_mediainfo_preprobe = existing.want_mediainfo_preprobe or bool(req.want_mediainfo_preprobe)
                existing.want_cas = existing.want_cas or bool(req.want_cas)
                existing.want_prewarm = existing.want_prewarm or bool(req.want_prewarm)
                existing.force_prewarm_in_testing = existing.force_prewarm_in_testing or bool(req.force_prewarm_in_testing)
                existing.coalesced_events += 1
                existing.busy_retries = max(existing.busy_retries, req.busy_retries)
                self._stats["merged_events"] += 1
                batch = existing
            else:
                batch = self._build_batch_from_request(req)
                self._pending_batches[key] = batch

            if batch.storage_kind == "cloud" and batch.want_strm:
                self._cloud_batches[id(batch)] = batch
            batch.timer_token += 1
            tok = batch.timer_token
            timer = threading.Timer(delay, self._on_debounce_fire, args=(key, tok))
            timer.daemon = True
            batch.timer = timer
            timer.start()

            pending_changed = len(batch.changed_paths) + len(batch.changed_dirs)
            pending_removed = len(batch.removed_paths) + len(batch.removed_dirs)

        return {
            "ok": True,
            "queued": True,
            "key": key_str,
            "debounce_seconds": delay,
            "pending_changed": pending_changed,
            "pending_removed": pending_removed,
        }

    def _submit_batch(self, batch: _PendingBatch) -> dict[str, Any]:
        key_str = f"{batch.storage_kind}:{batch.account_id}"
        return background_job_manager.submit(
            "post_ingest",
            lambda ctx: self._execute_dag(batch, ctx=ctx),
            name=f"入库后处理:{key_str}",
            max_concurrency=1,
            stoppable=False,
        )

    def _on_debounce_fire(self, key: _BatchKey, expected_token: int) -> None:
        with self._lock:
            if self._shutting_down:
                return
            batch = self._pending_batches.get(key)
            if batch is None or batch.timer_token != expected_token:
                return
            self._pending_batches.pop(key, None)
            batch.timer = None

        try:
            self._submit_batch(batch)
        except Exception as exc:
            logger.warning("post_ingest submit failed key=%s:%s err=%s", key[0], key[1], exc)

    def flush_now(self, key: tuple[str, int] | None = None, *, sync: bool = False) -> list[dict[str, Any]]:
        popped: list[_PendingBatch] = []
        with self._lock:
            target_keys = [k for k in self._pending_batches if key is None or k[:2] == key]
            for k in target_keys:
                b = self._pending_batches.pop(k, None)
                if b is None:
                    continue
                if b.timer is not None:
                    try:
                        b.timer.cancel()
                    except Exception as exc:
                        logger.debug("cancel post_ingest timer on flush failed key=%s err=%s", k, exc)
                    b.timer = None
                popped.append(b)

        results: list[dict[str, Any]] = []
        for b in popped:
            if sync:
                results.append(self._execute_dag(b, sync_mode=True))
            else:
                snap = self._submit_batch(b)
                results.append(
                    {
                        "ok": True,
                        "queued": True,
                        "key": f"{b.storage_kind}:{b.account_id}",
                        "job_id": str((snap or {}).get("job_id") or ""),
                    }
                )
        return results

    def run_sync(self, req: PostIngestRequest, db: Session | None = None) -> dict[str, Any]:
        batch = self._build_batch_from_request(req)
        if db is None:
            return self._execute_dag(batch, db=None, sync_mode=True)

        # STRM、NFO 和预探测内部会结束各自的事务。复用调用方连接，仅允许它们释放保存点。
        db.flush()
        conn = db.connection()
        if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
            # SQLite 延迟 BEGIN，缺少外层事务时 RELEASE 首个保存点会直接提交。
            conn.exec_driver_sql("BEGIN")
        with Session(bind=conn, join_transaction_mode="create_savepoint", autoflush=db.autoflush) as stage_db:
            result = self._execute_dag(batch, db=stage_db, sync_mode=True)
            stage_db.commit()
            return result

    def _snapshot_refresh_scopes(self, batch: _PendingBatch) -> None:
        # 同步调用可能在全局重建与刷库之间完成并退出，先保留参与本轮的路径。
        with self._lock:
            peers = {id(peer): peer for peer in self._cloud_batches.values()}
            peers[id(batch)] = batch
            if not any(b.key.skip_media_kinds for b in peers.values()):
                return
            for peer in peers.values():
                if not peer.want_media_refresh or (peer.root_dir and batch.root_dir and peer.root_dir != batch.root_dir):
                    continue
                batch.refresh_scopes[id(peer)] = _RefreshScope(
                    peer.account_id, peer.key.skip_media_kinds, peer.triggers[0],
                    (*peer.changed_paths, *peer.removed_paths), (*peer.changed_dirs, *peer.removed_dirs),
                )

    def _refresh_groups(self, db, cfg, batch, changed, removed, deleted):
        """首次全库重建可能已写完其他批次的文件，按输出目录一次分发，不等第二次空重建。"""
        from app.models.drive_account import DriveAccount
        from app.services.dl302_strm_parts.media_refresh import cloud_batch_output_dirs

        default = (batch.key.skip_media_kinds, batch.triggers[0])
        if batch.storage_kind == "cloud" and batch.want_strm:
            self._snapshot_refresh_scopes(batch)
        if not batch.refresh_scopes:
            return {default: (sorted(changed), sorted(removed), list(deleted))}

        owners = {}
        for account_id, skip, trigger, paths, explicit in batch.refresh_scopes.values():
            account = db.get(DriveAccount, account_id) if account_id else None
            dirs = cloud_batch_output_dirs(cfg, account, paths)
            for directory in dirs.union(explicit):
                # 多任务共用同一刷新目录时，仅跳过所有任务都明确禁用的服务。
                if directory in owners:
                    skip_here, previous = owners[directory]
                    owners[directory] = (skip_here & skip, trigger if not skip else previous)
                else:
                    owners[directory] = (skip, trigger)

        groups = {}
        for index, values in enumerate((sorted(changed), sorted(removed), deleted)):
            for value in values:
                directory = value.rpartition("/")[0] if index == 2 else value
                policy = owners.get(directory, (frozenset(), batch.triggers[0]))
                groups.setdefault(policy, ([], [], []))[index].append(value)
        return groups

    def _run_stage4_media_refresh(
        self,
        batch: _PendingBatch,
        *,
        db: Session | None,
        eff_root_dir: str,
        changed_dirs_set: set[str],
        removed_dirs_set: set[str],
        removed_strm_paths_list: list[str],
        primary_trigger: str,
        strm_stage_status: str,
    ) -> tuple[str, bool, str | None]:
        from app.services import dl302_strm
        from app.services.dl302_strm_parts import media_refresh as strm_media_refresh
        from app.services.media_post.refresh import refresh_all_enabled

        with self._stage_db(db) as wdb:
            cfg = dl302_strm.load_effective_strm_config(wdb)
            eff_root = str(batch.root_dir or cfg.get("strm_root_dir") or eff_root_dir).strip() or "/strm"
            if changed_dirs_set or removed_dirs_set or removed_strm_paths_list:
                groups = self._refresh_groups(wdb, cfg, batch, changed_dirs_set, removed_dirs_set, removed_strm_paths_list)
                results = []
                # 仍按上限分批，但不允许跨任务向上折叠到共同父目录。
                scope_options = {"preserve_directories": True} if batch.refresh_scopes else {}
                for (skip, trigger), (changed, removed, deleted) in groups.items():
                    results.append(strm_media_refresh.refresh_media_for_strm_dirty_dirs(
                        wdb, root_dir=eff_root, changed_dirs=changed, removed_dirs=removed,
                        removed_strm_paths=deleted, trigger=trigger, skip_media_kinds=skip,
                        sync_safe=batch.can_remove_dead_items(strm_stage_status), **scope_options,
                    ))
            elif batch.storage_kind == "cloud" and batch.want_strm and strm_stage_status == "ok":
                return "skipped", False, None
            else:
                fallback_dirs = _derive_refresh_dirs([*batch.changed_paths, *batch.removed_paths])[:20]
                if not (fallback_dirs or batch.storage_kind == "local"):
                    return "skipped", False, None
                results = [refresh_all_enabled(
                    wdb, paths=fallback_dirs or None, trigger=primary_trigger, strm_root_dir=eff_root,
                    skip_media_kinds=batch.key.skip_media_kinds,
                )]
            if db is None:
                wdb.commit()
            refreshed = False
            for res in results:
                if res and (res.get("skipped") or res.get("message") == "no_enabled_target"):
                    continue
                if res and res.get("ok") is False:
                    return "failed", False, str(res.get("message") or "media refresh failed")[:300]
                refreshed = True
            return ("ok" if refreshed else "skipped"), refreshed, None

    def _rebuild_for_batch(self, db: Session, batch: _PendingBatch, options: dict[str, Any]):
        from app.services.dl302_strm import maybe_auto_generate_dl302_strm

        # 普通批次也可能写出禁刷任务的文件，锁忙时统一留在本管线重试。
        self._snapshot_refresh_scopes(batch)
        if "defer_busy_rebuild" in inspect.signature(maybe_auto_generate_dl302_strm).parameters:
            options = dict(options, defer_busy_rebuild=True)
        result = maybe_auto_generate_dl302_strm(db, **options)
        if not result or result.get("reason") != "strm_sync_running":
            return result
        if batch.busy_retries >= _MAX_BUSY_RETRIES:
            return dict(result, queued=False, exhausted=True)
        try:
            retry = self.enqueue(PostIngestRequest(
                account_id=batch.account_id, storage_kind=batch.storage_kind, trigger=options["source"],
                changed_paths=batch.changed_paths, removed_paths=batch.removed_paths,
                root_dir=batch.root_dir, want_mediainfo_preprobe=batch.want_mediainfo_preprobe,
                changed_dirs=batch.changed_dirs, removed_dirs=batch.removed_dirs,
                removed_strm_paths=batch.removed_strm_paths, sidecar_dirty_dirs=batch.sidecar_dirty_dirs,
                changed_strm_paths=batch.changed_strm_paths, changed_strm_count=batch.changed_strm_count,
                busy_retries=batch.busy_retries + 1, strm_sync_safe=batch.strm_sync_safe,
                skip_media_kinds=batch.key.skip_media_kinds, want_media_refresh=batch.want_media_refresh,
                want_strm=True, want_sidecar=batch.want_sidecar, want_nfo=batch.want_nfo,
                want_cas=False, want_prewarm=batch.want_prewarm, debounce_seconds=DEFAULT_DEBOUNCE_SECONDS,
            ))
        except RuntimeError:
            if not (self._shutting_down or getattr(background_job_manager, "_shutdown_flag", False)):
                raise
            return dict(result, queued=False)
        return dict(result, queued=bool(retry.get("queued")))

    def _execute_dag(
        self,
        batch: _PendingBatch,
        *,
        db: Session | None = None,
        ctx: Any = None,
        sync_mode: bool = False,
    ) -> dict[str, Any]:
        run_id = uuid.uuid4().hex[:12]
        key_str = f"{batch.storage_kind}:{batch.account_id}"
        primary_trigger = batch.triggers[0] if batch.triggers else "storage_mutation"
        started_iso = _utc_now_iso()
        started_mono = time.monotonic()

        with self._lock:
            self._active_runs += 1
            if batch.storage_kind == "cloud" and batch.want_strm:
                self._cloud_batches[id(batch)] = batch
            self._idle_event.clear()

        stage_statuses: dict[str, str] = {s: "skipped" for s in STAGE_ORDER}
        stage_errors: dict[str, str] = {}
        stage_ms: dict[str, int] = {s: 0 for s in STAGE_ORDER}

        eff_root_dir = str(batch.root_dir or "/strm").strip() or "/strm"
        changed_dirs_set: set[str] = {d for d in batch.changed_dirs if d}
        removed_dirs_set: set[str] = {d for d in batch.removed_dirs if d}
        removed_strm_paths_list: list[str] = list(batch.removed_strm_paths)
        sidecar_dirty_set: set[str] = {d for d in batch.sidecar_dirty_dirs if d}
        changed_strm_paths_list: list[str] = list(batch.changed_strm_paths)
        changed_strm_count = max(0, int(batch.changed_strm_count or 0))
        prewarm_urls: list[str] = list(batch.prewarm_urls)
        has_strm_writes = bool(changed_strm_paths_list or changed_strm_count > 0)
        strm_rebuilt = False
        strm_busy = False
        scrape_pruned = 0
        sidecar_mirrored = False
        nfo_backfilled = False
        media_refreshed = False
        mediainfo_preprobed = 0
        cas_submitted = False
        prewarm_warmed = 0

        def _is_cancelled() -> bool:
            return self._shutdown_event.is_set() or bool(ctx is not None and ctx.cancelled)

        try:
            if _is_cancelled():
                return {
                    "ok": True,
                    "cancelled": True,
                    "run_id": run_id,
                    "key": key_str,
                    "trigger": primary_trigger,
                    "duration_ms": 0,
                    "stages": stage_statuses,
                    "errors": stage_errors,
                    "strm_rebuilt": False,
                    "scrape_pruned": 0,
                    "sidecar_mirrored": False,
                    "nfo_backfilled": False,
                    "media_refreshed": False,
                    "mediainfo_preprobed": 0,
                    "cas_submitted": False,
                    "prewarm_warmed": 0,
                }

            # ------------------------------------------------------------------
            # Stage 1: STRM (cache_freshness flush + pre-refresh + STRM + prune)
            # ------------------------------------------------------------------
            st_mono = time.monotonic()
            with self._lock:
                self._running_stage = "strm"
            try:
                if ctx is not None:
                    ctx.update(stage="strm", message=f"Stage 1/6 STRM ({key_str})")
                if batch.want_strm and batch.storage_kind == "cloud":
                    from app.services import cache_freshness_coordinator, dl302_strm
                    from app.services.media_sync_hooks import prune_dead_strm_scrape_items

                    pre_dirs = _derive_refresh_dirs(batch.changed_paths) if batch.account_id > 0 else []
                    # 大批量整理已把全部父目录标脏，不能先同步排空整个队列绕过预算。
                    if batch.account_id > 0 and len(pre_dirs) <= _SYNC_REFRESH_LIMIT:
                        try:
                            cache_freshness_coordinator.flush_dirty_dirs_now(
                                int(batch.account_id),
                                source=f"post_ingest:{primary_trigger}",
                            )
                        except Exception as flush_exc:
                            logger.warning(
                                "post_ingest Stage 1 flush_dirty_dirs_now failed account_id=%s err=%s",
                                batch.account_id,
                                flush_exc,
                            )

                    with self._stage_db(db) as wdb:
                        cfg = dl302_strm.load_effective_strm_config(wdb)
                        eff_root_dir = str(batch.root_dir or cfg.get("strm_root_dir") or eff_root_dir).strip() or "/strm"
                        strm_ready = bool(cfg.get("strm_enabled")) and bool(str(cfg.get("strm_prefix_url") or "").strip())

                    pending = _pre_refresh_dirs(batch.account_id, pre_dirs, primary_trigger) if strm_ready and pre_dirs else []
                    if pending:
                        from app.models.drive_account import DriveAccount

                        account = {"id": batch.account_id}
                        with self._stage_db(db) as wdb:
                            row = wdb.get(DriveAccount, batch.account_id)
                            if row is not None:
                                account.update(name=row.name, drive_type=row.drive_type)
                        cache_freshness_coordinator.notify_mutation(
                            account, pending, source=f"{primary_trigger}.deferred_strm_refresh",
                            write_through_done=False, invalidate_adapter_cache=False, wake_monitor=False,
                        )

                    with self._stage_db(db) as wdb:
                        if strm_ready:
                            sig = inspect.signature(dl302_strm.maybe_auto_generate_dl302_strm)
                            call_kw: dict[str, Any] = {
                                "source": primary_trigger,
                                "skip_async_nfo_backfill": True,
                            }
                            if "skip_post_hooks" in sig.parameters:
                                call_kw["skip_post_hooks"] = True
                            if (pending or cache_freshness_coordinator.has_pending_dirty_dirs(batch.account_id)) and "prune_orphans" in sig.parameters:
                                call_kw["prune_orphans"] = False
                            strm_res = self._rebuild_for_batch(wdb, batch, call_kw)
                            if (strm_res or {}).get("reason") == "strm_sync_running":
                                strm_busy = True
                                stage_statuses["strm"] = "queued" if strm_res.get("queued") else "skipped"
                                if strm_res.get("exhausted"):
                                    stage_statuses["strm"] = "failed"
                                    stage_errors["strm"] = "STRM 重建持续忙碌，已达到重试上限"
                            elif isinstance(strm_res, dict):
                                strm_rebuilt = bool(strm_res.get("ok", True))
                                eff_root_dir = str(strm_res.get("strm_root_dir") or eff_root_dir).strip() or eff_root_dir
                                added_cnt = int(strm_res.get("added_files") or 0)
                                updated_cnt = int(strm_res.get("updated_files") or 0)
                                has_strm_writes = has_strm_writes or added_cnt > 0 or updated_cnt > 0
                                changed_strm_count += added_cnt + updated_cnt
                                _extend_unique(
                                    changed_strm_paths_list,
                                    list(strm_res.get("changed_strm_paths") or []),
                                    normalizer=_norm_rel_dir,
                                )
                                for d in strm_res.get("changed_dirs") or ():
                                    nd = _norm_rel_dir(d)
                                    if nd:
                                        changed_dirs_set.add(nd)
                                for d in strm_res.get("removed_dirs") or ():
                                    nd = _norm_rel_dir(d)
                                    if nd:
                                        removed_dirs_set.add(nd)
                                _extend_unique(
                                    removed_strm_paths_list,
                                    list(strm_res.get("removed_strm_paths") or strm_res.get("pruned_paths") or []),
                                    normalizer=_norm_rel_dir,
                                )
                                for d in strm_res.get("sidecar_dirty_dirs") or ():
                                    nd = _norm_rel_dir(d)
                                    if nd:
                                        sidecar_dirty_set.add(nd)
                                # v2.60.0 Stage 2: 优先预热本次新增/变更 .strm URL，排在存量 all_urls 之前
                                newly_changed_urls: list[str] = []
                                _extend_unique(newly_changed_urls, list(strm_res.get("changed_urls") or []))
                                if newly_changed_urls:
                                    prioritized = list(newly_changed_urls)
                                    _extend_unique(prioritized, prewarm_urls)
                                    prewarm_urls = prioritized
                                _extend_unique(prewarm_urls, list(strm_res.get("prewarm_urls") or []))
                                _extend_unique(prewarm_urls, list(strm_res.get("all_urls") or []))
                                stage_statuses["strm"] = "ok" if strm_rebuilt and not strm_res.get("prune_downgraded_reason") else "failed"
                            else:
                                stage_statuses["strm"] = "skipped"
                        else:
                            stage_statuses["strm"] = "skipped"

                        try:
                            pruned = int(prune_dead_strm_scrape_items(wdb) or 0)
                            scrape_pruned += pruned
                            if pruned > 0 and db is None:
                                wdb.commit()
                        except Exception as prune_exc:
                            logger.debug("post_ingest prune scrape index failed: %s", prune_exc)
                else:
                    # F-M03: 纯 NFO 局部刷库（如 strm_scrape_nfo / strm_scrape_one / strm_scrape_rematch）不删 STRM，跳过全表扫盘 prune
                    is_pure_nfo_refresh = bool(batch.triggers) and all(
                        str(t or "").startswith("strm_scrape") for t in batch.triggers
                    )
                    if not is_pure_nfo_refresh:
                        with self._stage_db(db) as wdb:
                            try:
                                from app.services.media_sync_hooks import prune_dead_strm_scrape_items

                                pruned = int(prune_dead_strm_scrape_items(wdb) or 0)
                                scrape_pruned += pruned
                                if pruned > 0 and db is None:
                                    wdb.commit()
                            except Exception as prune_exc:
                                logger.debug("post_ingest prune scrape index skipped: %s", prune_exc)
                    stage_statuses["strm"] = "skipped"
            except Exception as exc:
                stage_statuses["strm"] = "failed"
                stage_errors["strm"] = str(exc)[:300]
                logger.warning("post_ingest Stage 1 (strm) failed key=%s: %s", key_str, exc)
            finally:
                stage_ms["strm"] = max(0, int((time.monotonic() - st_mono) * 1000))

            if batch.storage_kind == "cloud" and batch.account_id > 0 and batch.changed_paths and not _is_cancelled():
                from app.services.media_lineage import store
                try:
                    with self._stage_db(db) as wdb:
                        if store.record_batch(wdb, batch, primary_trigger) and db is None:
                            wdb.commit()
                except Exception as exc:
                    logger.warning("post_ingest lineage unavailable (%s)", type(exc).__name__)

            # ------------------------------------------------------------------
            # Stage 2: Sidecar Mirror
            # ------------------------------------------------------------------
            st_mono = time.monotonic()
            with self._lock:
                self._running_stage = "sidecar"
            try:
                if _is_cancelled() or strm_busy:
                    stage_statuses["sidecar"] = "skipped"
                else:
                    if ctx is not None:
                        ctx.update(stage="sidecar", message=f"Stage 2/6 Sidecar ({key_str})")
                    mirror_targets = changed_dirs_set | sidecar_dirty_set
                    if batch.want_sidecar and mirror_targets:
                        from app.services.dl302_strm_parts.sidecar_policy import needs_split_collection

                        sc_account = batch.account_id if batch.account_id > 0 else None
                        with self._stage_db(db) as wdb:
                            sc_args = _resolve_post_ingest_sidecar_args(wdb, mirror_targets)
                            split = bool(sc_args) and needs_split_collection(wdb, sc_account)
                        if sc_args:
                            if db is not None:
                                db.flush()
                            eff_root_dir = batch.root_dir or sc_args["root_dir"] or eff_root_dir
                            sc_res = _run_auto_sidecar(db, sc_account, f"post_ingest:{primary_trigger}", sc_args, split)
                            if isinstance(sc_res, dict):
                                for md in sc_res.get("mirrored_dirs") or ():
                                    nd = _norm_rel_dir(md)
                                    if nd:
                                        changed_dirs_set.add(nd)
                                if sc_res.get("ok") is False:
                                    stage_statuses["sidecar"] = "failed"
                                    stage_errors["sidecar"] = str(
                                        sc_res.get("message") or "; ".join(sc_res.get("errors") or []) or "sidecar mirror failed"
                                    )[:300]
                                else:
                                    sidecar_mirrored = int(sc_res.get("mirrored_files") or 0) > 0
                                    stage_statuses["sidecar"] = "ok"
                            else:
                                stage_statuses["sidecar"] = "ok"
                        else:
                            stage_statuses["sidecar"] = "skipped"
                    else:
                        stage_statuses["sidecar"] = "skipped"
            except Exception as exc:
                stage_statuses["sidecar"] = "failed"
                stage_errors["sidecar"] = str(exc)[:300]
                logger.warning("post_ingest Stage 2 (sidecar) failed key=%s: %s", key_str, exc)
            finally:
                stage_ms["sidecar"] = max(0, int((time.monotonic() - st_mono) * 1000))

            # ------------------------------------------------------------------
            # Stage 3: NFO Backfill (serialized strictly after Stage 2)
            # ------------------------------------------------------------------
            st_mono = time.monotonic()
            with self._lock:
                self._running_stage = "nfo"
            try:
                if _is_cancelled() or strm_busy:
                    stage_statuses["nfo"] = "skipped"
                else:
                    if ctx is not None:
                        ctx.update(stage="nfo", message=f"Stage 3/6 NFO ({key_str})")
                    explicit_nfo_only = batch.want_nfo and (not batch.want_strm) and (not batch.want_sidecar)
                    should_run_nfo = batch.want_nfo and (has_strm_writes or bool(changed_dirs_set) or explicit_nfo_only)
                    if should_run_nfo:
                        from app.services.media_post import nfo as media_nfo

                        nfo_res = media_nfo.run_strm_nfo_backfill_sync(
                            trigger=f"post_ingest:{primary_trigger}",
                            db=db,
                        )
                        if isinstance(nfo_res, dict) and nfo_res.get("skipped"):
                            stage_statuses["nfo"] = "skipped"
                        elif isinstance(nfo_res, dict) and nfo_res.get("ok") is False:
                            stage_statuses["nfo"] = "failed"
                            stage_errors["nfo"] = str(nfo_res.get("message") or "nfo backfill failed")[:300]
                        else:
                            nfo_backfilled = True
                            stage_statuses["nfo"] = "ok"
                    else:
                        stage_statuses["nfo"] = "skipped"
            except Exception as exc:
                stage_statuses["nfo"] = "failed"
                stage_errors["nfo"] = str(exc)[:300]
                logger.warning("post_ingest Stage 3 (nfo) failed key=%s: %s", key_str, exc)
            finally:
                stage_ms["nfo"] = max(0, int((time.monotonic() - st_mono) * 1000))

            # ------------------------------------------------------------------
            # Stage 4: Media Refresh (exactly 1 consolidated refresh per run)
            # ------------------------------------------------------------------
            st_mono = time.monotonic()
            with self._lock:
                self._running_stage = "media_refresh"
            try:
                if _is_cancelled() or strm_busy:
                    stage_statuses["media_refresh"] = "skipped"
                elif batch.want_media_refresh:
                    if ctx is not None:
                        ctx.update(stage="media_refresh", message=f"Stage 4/6 MediaRefresh ({key_str})")
                    st4, media_refreshed, err4 = self._run_stage4_media_refresh(
                        batch,
                        db=db,
                        eff_root_dir=eff_root_dir,
                        changed_dirs_set=changed_dirs_set,
                        removed_dirs_set=removed_dirs_set,
                        removed_strm_paths_list=removed_strm_paths_list,
                        primary_trigger=primary_trigger,
                        strm_stage_status=str(stage_statuses.get("strm") or ""),
                    )
                    stage_statuses["media_refresh"] = st4
                    if err4:
                        stage_errors["media_refresh"] = err4
                else:
                    stage_statuses["media_refresh"] = "skipped"
            except Exception as exc:
                stage_statuses["media_refresh"] = "failed"
                stage_errors["media_refresh"] = str(exc)[:300]
                logger.warning("post_ingest Stage 4 (media_refresh) failed key=%s: %s", key_str, exc)
            finally:
                stage_ms["media_refresh"] = max(0, int((time.monotonic() - st_mono) * 1000))

            # ------------------------------------------------------------------
            # Stage 5: CAS Automation Incremental Queueing
            # ------------------------------------------------------------------
            st_mono = time.monotonic()
            with self._lock:
                self._running_stage = "cas"
            try:
                if _is_cancelled():
                    stage_statuses["cas"] = "skipped"
                elif batch.want_cas and batch.account_id > 0 and (batch.changed_paths or batch.cas_file_paths):
                    if ctx is not None:
                        ctx.update(stage="cas", message=f"Stage 5/7 CAS ({key_str})")
                    from app.services import cas_automation

                    cas_res = cas_automation.enqueue_cas_auto_paths_from_pipeline(
                        int(batch.account_id),
                        dir_paths=batch.changed_paths or None,
                        file_paths=batch.cas_file_paths or None,
                        source=primary_trigger,
                        db=db,
                    )
                    if isinstance(cas_res, dict) and cas_res.get("submitted"):
                        cas_submitted = True
                        stage_statuses["cas"] = "ok"
                    elif isinstance(cas_res, dict) and cas_res.get("requeued"):
                        stage_statuses["cas"] = "ok"
                    else:
                        stage_statuses["cas"] = "skipped"
                else:
                    stage_statuses["cas"] = "skipped"
            except Exception as exc:
                stage_statuses["cas"] = "failed"
                stage_errors["cas"] = str(exc)[:300]
                logger.warning("post_ingest Stage 5 (cas) failed key=%s: %s", key_str, exc)
            finally:
                stage_ms["cas"] = max(0, int((time.monotonic() - st_mono) * 1000))

            # ------------------------------------------------------------------
            # Stage 6: DL2 302 Hot Link Prewarm
            # ------------------------------------------------------------------
            st_mono = time.monotonic()
            with self._lock:
                self._running_stage = "prewarm"
            try:
                if _is_cancelled():
                    stage_statuses["prewarm"] = "skipped"
                elif batch.want_prewarm and prewarm_urls:
                    if ctx is not None:
                        ctx.update(stage="prewarm", message=f"Stage 6/7 Prewarm ({key_str})")
                    from app.services import core_client

                    pw_res = core_client.submit_prewarm(
                        prewarm_urls,
                        sync=True,
                        pacing_seconds=0.45,
                        max_workers=1,
                        trigger=(batch.triggers[-1] if batch.triggers else "post_ingest"),
                        force_in_testing=bool(batch.force_prewarm_in_testing),
                    )
                    if bool(pw_res.get("skipped")):
                        stage_statuses["prewarm"] = "skipped"
                    elif bool(pw_res.get("ok")):
                        prewarm_warmed = int(pw_res.get("warmed") or 0)
                        stage_statuses["prewarm"] = "ok"
                    else:
                        stage_statuses["prewarm"] = "failed"
                        stage_errors["prewarm"] = str(pw_res.get("error") or "prewarm_failed")[:300]
                else:
                    stage_statuses["prewarm"] = "skipped"
            except Exception as exc:
                stage_statuses["prewarm"] = "failed"
                stage_errors["prewarm"] = str(exc)[:300]
                logger.warning("post_ingest Stage 6 (prewarm) failed key=%s: %s", key_str, exc)
            finally:
                stage_ms["prewarm"] = max(0, int((time.monotonic() - st_mono) * 1000))

            # ------------------------------------------------------------------
            # Stage 7: Incremental MediaInfo Preprobe (解耦至独立命名空间 mediainfo_preprobe，绝不堵死 post_ingest 单并发槽)
            # ------------------------------------------------------------------
            st_mono = time.monotonic()
            with self._lock:
                self._running_stage = "mediainfo_preprobe"
            try:
                if ctx is not None:
                    ctx.update(stage="mediainfo_preprobe", message=f"Stage 7/7 MediaInfo Preprobe ({key_str})")
                if (
                    not _is_cancelled()
                    and not strm_busy
                    and batch.want_mediainfo_preprobe
                    and has_strm_writes
                    and (changed_strm_paths_list or changed_dirs_set)
                ):
                    from app.services import mediainfo_sync

                    probe_kw: dict[str, Any] = {
                        "changed_strm_paths": list(changed_strm_paths_list) or None,
                        "changed_dirs": sorted(changed_dirs_set) if changed_dirs_set else None,
                        "changed_count": max(changed_strm_count, len(changed_strm_paths_list)),
                        "strm_root_dir": eff_root_dir,
                        "trigger": f"post_ingest:{primary_trigger}",
                    }
                    probe_sig = inspect.signature(mediainfo_sync.preprobe_recent_strm_items)
                    supports_cancel = "cancel_event" in probe_sig.parameters

                    if db is not None or sync_mode:
                        sync_probe_kw = dict(probe_kw)
                        if supports_cancel:
                            sync_probe_kw["cancel_event"] = _CombinedCancelEvent(
                                getattr(ctx, "cancel_event", None),
                                self._shutdown_event,
                            )
                        probe_res = mediainfo_sync.preprobe_recent_strm_items(db, **sync_probe_kw)
                        if isinstance(probe_res, dict) and probe_res.get("skipped"):
                            stage_statuses["mediainfo_preprobe"] = "skipped"
                        elif isinstance(probe_res, dict) and probe_res.get("ok") is False:
                            stage_statuses["mediainfo_preprobe"] = "failed"
                            stage_errors["mediainfo_preprobe"] = str(
                                probe_res.get("message") or "mediainfo preprobe failed"
                            )[:300]
                        else:
                            mediainfo_preprobed = int((probe_res or {}).get("probed_success") or 0)
                            stage_statuses["mediainfo_preprobe"] = "ok"
                    else:
                        def _run_preprobe_job(job_ctx: Any) -> dict[str, Any]:
                            if self._shutdown_event.is_set() or (job_ctx is not None and job_ctx.cancelled):
                                return {"ok": True, "skipped": True, "reason": "cancelled"}
                            job_probe_kw = dict(probe_kw)
                            if supports_cancel:
                                job_probe_kw["cancel_event"] = _CombinedCancelEvent(
                                    getattr(job_ctx, "cancel_event", None),
                                    self._shutdown_event,
                                )
                            return mediainfo_sync.preprobe_recent_strm_items(None, **job_probe_kw)

                        background_job_manager.submit(
                            "mediainfo_preprobe",
                            _run_preprobe_job,
                            name=f"视频画质音轨预读:{key_str}",
                            max_concurrency=1,
                            stoppable=True,
                            priority="low",
                            namespace_label="视频画质音轨预读",
                        )
                        stage_statuses["mediainfo_preprobe"] = "queued"
                else:
                    stage_statuses["mediainfo_preprobe"] = "skipped"
            except Exception as exc:
                stage_statuses["mediainfo_preprobe"] = "failed"
                stage_errors["mediainfo_preprobe"] = str(exc)[:300]
                logger.warning("post_ingest Stage 7 (mediainfo_preprobe) failed key=%s: %s", key_str, exc)
            finally:
                stage_ms["mediainfo_preprobe"] = max(0, int((time.monotonic() - st_mono) * 1000))

            total_ms = max(0, int((time.monotonic() - started_mono) * 1000))
            finished_iso = _utc_now_iso()
            failed_count = sum(1 for st in stage_statuses.values() if st == "failed")
            run_entry = {
                "run_id": run_id,
                "key": key_str,
                "trigger": primary_trigger,
                "started_at": started_iso,
                "finished_at": finished_iso,
                "duration_ms": total_ms,
                "stages": dict(stage_statuses),
                "errors": dict(stage_errors),
            }
            with self._lock:
                self._running_stage = None
                self._stats["total_runs"] += 1
                self._stats["failed_stages"] += failed_count
                for s in STAGE_ORDER:
                    self._stage_durations_ms[s] += stage_ms[s]
                self._recent_runs.appendleft(run_entry)

            _notify_workflow_ingest_done(primary_trigger, strm_rebuilt, media_refreshed)
            return {
                "ok": failed_count == 0,
                "run_id": run_id,
                "key": key_str,
                "trigger": primary_trigger,
                "duration_ms": total_ms,
                "stages": stage_statuses,
                "errors": stage_errors,
                "strm_rebuilt": strm_rebuilt,
                "scrape_pruned": scrape_pruned,
                "sidecar_mirrored": sidecar_mirrored,
                "nfo_backfilled": nfo_backfilled,
                "media_refreshed": media_refreshed,
                "mediainfo_preprobed": mediainfo_preprobed,
                "cas_submitted": cas_submitted,
                "prewarm_warmed": prewarm_warmed,
            }
        finally:
            with self._lock:
                self._running_stage = None
                self._active_runs = max(0, self._active_runs - 1)
                self._cloud_batches.pop(id(batch), None)
                if self._active_runs == 0:
                    self._idle_event.set()

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            pending = [
                {
                    "key": f"{b.storage_kind}:{b.account_id}",
                    "storage_kind": b.storage_kind,
                    "account_id": b.account_id,
                    "changed_count": len(b.changed_paths) + len(b.changed_dirs),
                    "removed_count": len(b.removed_paths) + len(b.removed_dirs),
                    "triggers": list(b.triggers),
                    "enqueued_at": b.enqueued_at,
                }
                for b in self._pending_batches.values()
            ]
            return {
                "pending_batches": pending,
                "pending_count": len(pending),
                "running_stage": self._running_stage,
                "merged_events": int(self._stats["merged_events"]),
                "total_runs": int(self._stats["total_runs"]),
                "failed_stages": int(self._stats["failed_stages"]),
                "stage_durations_ms": dict(self._stage_durations_ms),
                "recent_runs": list(self._recent_runs),
            }

    def shutdown(self, wait_seconds: float = 5.0) -> None:
        with self._lock:
            self._shutting_down = True
            self._shutdown_event.set()
            self._cloud_batches.clear()
            batches = list(self._pending_batches.values())
            self._pending_batches.clear()
        for b in batches:
            if b.timer is not None:
                try:
                    b.timer.cancel()
                except Exception as exc:
                    logger.debug("cancel post_ingest timer on shutdown failed: %s", exc)
                b.timer = None
        self._idle_event.wait(timeout=max(0.0, float(wait_seconds)))

    def reset_state(self) -> None:
        with self._lock:
            self._shutting_down = False
            self._shutdown_event.clear()
            self._cloud_batches.clear()
            batches = list(self._pending_batches.values())
            self._pending_batches.clear()
            self._running_stage = None
            self._stats = {"merged_events": 0, "total_runs": 0, "failed_stages": 0}
            self._stage_durations_ms = {s: 0 for s in STAGE_ORDER}
            self._recent_runs.clear()
        for b in batches:
            if b.timer is not None:
                try:
                    b.timer.cancel()
                except Exception as exc:
                    logger.debug("cancel post_ingest timer on reset failed: %s", exc)
                b.timer = None


post_ingest_pipeline = PostIngestPipeline()

__all__ = [
    "DEFAULT_DEBOUNCE_SECONDS",
    "PostIngestPipeline",
    "PostIngestRequest",
    "RECENT_RUNS_MAX",
    "STAGE_ORDER",
    "post_ingest_pipeline",
]
