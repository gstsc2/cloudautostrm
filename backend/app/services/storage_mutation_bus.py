"""全站统一 `StorageMutationEvent` 局部刷库总线。

串联确定性链路：
  StorageMutationEvent -> CacheScheduler -> DB Incremental STRM -> PostIngestPipeline(Sidecar + NFO + MediaInfo + Targeted MediaRefresh)
同时预留标准订阅点（`register_mutation_subscriber`），供第 8 棒 `v3.1.0` `115 post_ingest_mirror` 无侵入接入。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from app.core.net_safety import scrub_sensitive_text
import posixpath
import threading
from typing import Any, Callable

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# 全站变动源权威台账（INV-31 覆盖校验真相源）
ALL_STORAGE_MUTATION_SOURCES: tuple[str, ...] = (
    "monitor_organize:cloud",
    "monitor_organize:local",
    "manual_organize:cloud",
    "manual_organize:local",
    "manual_scrape",
    "drama:direct_save",
    "drama:run_all",
    "drama:delete_then_resave",
    "drama:linked_pipeline",
    "sync_executor:transfer",
    "sync_executor:delete_source",
    "offline_download:linked",
    "offline_download:unmatched",
    "static_library_probe",
    "drive_trash:trash",
    "drive_trash:restore",
    "drive_trash:purge",
    "variety_renumber",
    "file_manager:cloud_rename",
    "file_manager:local_rename",
    "file_manager:delete",
    "file_manager:mkdir",
    "library_delete", "library_dedup:execute",
    "library_migrate",
    "library_repair",
    "strm:orphan_reconcile",
)


@dataclass(slots=True)
class StorageMutationEvent:
    """全站统一存储变动事件契约。"""

    account_id: int = 0
    drive_type: str = ""
    ops: list[str] = field(default_factory=list)  # create | move | rename | delete
    paths: list[str] = field(default_factory=list)
    strm_rel_paths: list[str] = field(default_factory=list)
    source: str = ""
    storage_kind: str = "cloud"  # cloud | local
    account_name: str = ""
    write_through_done: bool = False
    flush_cache_first: bool = False
    refresh_media: bool = True
    rebuild_strm: bool = True
    wake_monitor: bool = False
    debounce_seconds: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


MutationSubscriber = Callable[[StorageMutationEvent, dict[str, Any]], Any]

_BUS_LOCK = threading.Lock()
_SUBSCRIBERS: dict[str, MutationSubscriber] = {}
_BUS_STATS: dict[str, Any] = {
    "events_emitted": 0,
    "by_source": {},
    "subscriber_errors": 0,
}


def register_mutation_subscriber(name: str, callback: MutationSubscriber) -> None:
    """注册总线扩展订阅者（例如 v3.1.0 `post_ingest_mirror`）。"""
    key = str(name or "").strip()
    if not key or not callable(callback):
        raise ValueError("subscriber name and callable callback are required")
    with _BUS_LOCK:
        _SUBSCRIBERS[key] = callback


def unregister_mutation_subscriber(name: str) -> bool:
    key = str(name or "").strip()
    with _BUS_LOCK:
        return _SUBSCRIBERS.pop(key, None) is not None


def list_mutation_subscribers() -> list[str]:
    with _BUS_LOCK:
        return sorted(_SUBSCRIBERS.keys())


def get_mutation_bus_stats() -> dict[str, Any]:
    with _BUS_LOCK:
        return {
            "events_emitted": int(_BUS_STATS["events_emitted"]),
            "by_source": dict(_BUS_STATS["by_source"]),
            "subscriber_errors": int(_BUS_STATS["subscriber_errors"]),
            "subscribers": sorted(_SUBSCRIBERS.keys()),
            "registered_source_count": len(ALL_STORAGE_MUTATION_SOURCES),
        }


def reset_mutation_bus_state(*, clear_subscribers: bool = False) -> None:
    with _BUS_LOCK:
        _BUS_STATS["events_emitted"] = 0
        _BUS_STATS["by_source"] = {}
        _BUS_STATS["subscriber_errors"] = 0
        if clear_subscribers:
            _SUBSCRIBERS.clear()


def _derive_changed_dirs(paths: list[str], strm_rel_paths: list[str]) -> list[str]:
    dirs: list[str] = []
    seen: set[str] = set()
    for raw in strm_rel_paths or ():
        clean = str(raw or "").strip().replace("\\", "/").strip("/")
        if not clean:
            continue
        pdir = posixpath.dirname(clean).strip("/") or "."
        if pdir not in seen:
            seen.add(pdir)
            dirs.append(pdir)
    for raw in paths or ():
        clean = str(raw or "").strip().replace("\\", "/").rstrip("/")
        if not clean:
            continue
        base = clean.rsplit("/", 1)[-1]
        cand = clean.rsplit("/", 1)[0] if ("." in base and "/" in clean) else clean
        cand = cand or "/"
        if cand not in seen:
            seen.add(cand)
            dirs.append(cand)
    return dirs[:64]


def _normalize_ops(raw_ops: list[str]) -> list[str]:
    valid = {"create", "move", "rename", "delete"}
    out: list[str] = []
    for op in raw_ops or ():
        low = str(op or "").strip().lower()
        if low in valid:
            out.append(low)
    return out or ["create"]


def emit_storage_mutation_event(
    event: StorageMutationEvent,
    *,
    db: Session | None = None,
) -> dict[str, Any]:
    """统一发射存储变动事件：CacheScheduler -> DB Incremental STRM -> PostIngestPipeline -> Subscribers。"""
    source = str(event.source or "unknown").strip() or "unknown"
    storage_kind = str(event.storage_kind or "cloud").strip().lower() or "cloud"
    ops = _normalize_ops(list(event.ops or []))
    paths = [str(p).strip() for p in (event.paths or []) if str(p or "").strip()]
    strm_rels = [str(p).strip().replace("\\", "/").lstrip("/") for p in (event.strm_rel_paths or []) if str(p or "").strip()]
    acc_id = int(event.account_id or 0)

    with _BUS_LOCK:
        _BUS_STATS["events_emitted"] += 1
        by_src = _BUS_STATS["by_source"]
        by_src[source] = int(by_src.get(source, 0)) + 1
        subs_snapshot = list(_SUBSCRIBERS.items())

    outcome: dict[str, Any] = {
        "ok": True,
        "source": source,
        "storage_kind": storage_kind,
        "account_id": acc_id,
        "ops": ops,
        "paths": paths,
        "strm_rel_paths": strm_rels,
        "cache_notified": False,
        "cache_flushed": False,
        "pipeline_scheduled": False,
        "subscribers_notified": [],
    }

    # Stage 1: CacheScheduler 记账与按需同步刷脏目录
    if storage_kind == "cloud" and (acc_id > 0 or event.account_name):
        try:
            from app.services.cache_freshness_coordinator import flush_dirty_dirs_now, notify_mutation

            acc_stub = {
                "id": acc_id,
                "name": str(event.account_name or ""),
                "drive_type": str(event.drive_type or ""),
            }
            notify_mutation(
                acc_stub,
                paths or ["/"],
                write_through_done=bool(event.write_through_done),
                invalidate_adapter_cache=True,
                debounce_seconds=float(event.debounce_seconds) if event.debounce_seconds is not None else 6.0,
                source=source,
                wake_monitor=bool(event.wake_monitor),
            )
            outcome["cache_notified"] = True
            if event.flush_cache_first and not event.write_through_done and acc_id > 0:
                flushed = flush_dirty_dirs_now(acc_id, source=source)
                from app.services.cache_freshness_coordinator import has_pending_dirty_dirs
                outcome["cache_flushed"] = bool(flushed) and not has_pending_dirty_dirs(acc_id)
                outcome["ok"] = outcome["cache_flushed"]
        except Exception as exc:
            outcome["ok"] = False
            logger.warning("storage_mutation_bus cache stage failed source=%s err=%s", source, scrub_sensitive_text(str(exc)))

    # Stage 2 & 3: PostIngestPipeline（含 DB Incremental STRM + Sidecar + NFO + MediaInfo + Targeted MediaRefresh）
    # v2.66.0 (WP2-C3): changed_dirs 严禁由原始本地/云盘绝对路径填充（专供 /strm 相对子目录使用，仅由 strm_rel_paths 推导）
    strm_changed_dirs = _derive_changed_dirs([], strm_rels)
    if (event.rebuild_strm or event.refresh_media) and (paths or strm_rels or acc_id > 0):
        try:
            touched = list(paths)
            is_delete_only = set(ops) == {"delete"}
            removed = touched if is_delete_only else list((event.metadata or {}).get("removed_paths") or ())
            if not removed and len(ops) == len(touched) and "delete" in ops:
                removed = [p for p, op in zip(touched, ops) if op == "delete"]
            if not removed and set(ops) & {"move", "rename"} and len(touched) == 2:
                removed = touched[:1]
            rel_ops = ops if len(ops) == len(strm_rels) else []
            removed_rels = strm_rels if is_delete_only else [p for p, op in zip(strm_rels, rel_ops) if op == "delete"]
            changed_rels = [p for p in strm_rels if p not in removed_rels]
            want_strm = bool(event.rebuild_strm and storage_kind == "cloud")
            want_refresh = bool(event.refresh_media)
            if db is not None:
                from app.services.media_sync_hooks import sync_after_storage_mutation

                receipt = sync_after_storage_mutation(
                    db,
                    storage_kind=storage_kind,
                    account_id=(acc_id if storage_kind == "cloud" and acc_id > 0 else None),
                    touched_paths=[p for p in touched if p not in removed],
                    removed_paths=removed,
                    changed_strm_paths=changed_rels,
                    removed_strm_paths=removed_rels,
                    trigger=source,
                    rebuild_strm=want_strm,
                    refresh_media=want_refresh,
                )
            else:
                from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

                receipt = post_ingest_pipeline.enqueue(
                    PostIngestRequest(
                        account_id=(acc_id if storage_kind == "cloud" and acc_id > 0 else None),
                        storage_kind=storage_kind,
                        changed_paths=[p for p in touched if p not in removed],
                        removed_paths=removed,
                        changed_dirs=[] if is_delete_only else strm_changed_dirs,
                        removed_dirs=strm_changed_dirs if is_delete_only else [],
                        changed_strm_paths=changed_rels,
                        removed_strm_paths=removed_rels,
                        trigger=source,
                        want_strm=want_strm,
                        want_sidecar=want_strm,
                        want_nfo=want_strm,
                        want_media_refresh=want_refresh,
                        want_cas=False,
                        want_prewarm=want_strm,
                    )
                )
            if isinstance(receipt, dict) and receipt.get("ok") is False:
                outcome["ok"] = False
            else:
                outcome["pipeline_scheduled"] = not isinstance(receipt, dict) or receipt.get("queued", True)
        except Exception as exc:
            outcome["ok"] = False
            logger.warning("storage_mutation_bus post_ingest stage failed source=%s err=%s", source, scrub_sensitive_text(str(exc)))

    # Stage 4: 扩展订阅点（异常隔离，预留给 v3.1.0 post_ingest_mirror 等）
    for sub_name, sub_fn in subs_snapshot:
        try:
            sub_fn(event, outcome)
            outcome["subscribers_notified"].append(sub_name)
        except Exception as exc:
            with _BUS_LOCK:
                _BUS_STATS["subscriber_errors"] += 1
            outcome["ok"] = False
            logger.warning("storage_mutation_bus subscriber=%s failed source=%s err=%s", sub_name, source, scrub_sensitive_text(str(exc)))

    _ = db
    return outcome


def emit_trash_event(db, account, targets, original):
    from app.services.delete_protection import retire_sources
    from app.services.storage_mutation_retirement import checkpoint_recycle
    metadata = retire_sources(db, account.id, targets, original)
    checkpoint_recycle(db, account.id, targets)
    from app.db.session import after_session_commit
    kwargs = dict(source="drive_trash:trash", ops=["delete"], metadata=metadata,
                  paths=metadata["removed_paths"], account_id=account.id, account_name=account.name,
                  drive_type=account.drive_type, write_through_done=True, rebuild_strm=False, refresh_media=False)
    after_session_commit(db, lambda: emit_simple_mutation(**kwargs))
    return metadata


def capture_moves(db, account_id, items, key="origin_path"):
    from app.services.delete_protection import snapshot_sources
    return snapshot_sources(db, account_id, [{"path": item.get(key)} for item in items])


def retire_moves(db, account_id, moves, snapshot, key="origin_path"):
    from app.services.delete_protection import retire_sources
    items = [dict(path=m.get(key), fid=m.get("fid")) for m in moves]
    return retire_sources(db, account_id, items, snapshot)


def emit_simple_mutation(
    *,
    source: str,
    ops: list[str],
    paths: list[str] | None = None,
    strm_rel_paths: list[str] | None = None,
    account_id: int = 0,
    account_name: str = "",
    drive_type: str = "",
    storage_kind: str = "cloud",
    write_through_done: bool = False,
    flush_cache_first: bool = False,
    refresh_media: bool = True,
    rebuild_strm: bool = True,
    wake_monitor: bool = False,
    metadata: dict[str, Any] | None = None,
    db: Any = None,
) -> dict[str, Any]:
    """轻量快捷发射器（供各业务写入口单行接入 StorageMutationEvent 总线）。"""
    metadata = dict(metadata or {})
    if set(ops) & {"rename", "move", "delete"} and not metadata.get("removed_sources") and not (
            metadata.get("source_fid") and metadata.get("source_version")):
        metadata["replica_cleanup"] = "source_identity_missing"
    return emit_storage_mutation_event(
        StorageMutationEvent(
            account_id=int(account_id or 0),
            account_name=str(account_name or ""),
            drive_type=str(drive_type or ""),
            ops=list(ops or ["create"]),
            paths=list(paths or []),
            strm_rel_paths=list(strm_rel_paths or []),
            source=source,
            storage_kind=storage_kind,
            write_through_done=bool(write_through_done),
            flush_cache_first=bool(flush_cache_first),
            refresh_media=bool(refresh_media),
            rebuild_strm=bool(rebuild_strm),
            wake_monitor=bool(wake_monitor),
            metadata=dict(metadata or {}),
        ),
        db=db,
    )


__all__ = [
    "ALL_STORAGE_MUTATION_SOURCES",
    "StorageMutationEvent",
    "emit_simple_mutation",
    "emit_storage_mutation_event",
    "get_mutation_bus_stats",
    "list_mutation_subscribers",
    "register_mutation_subscriber",
    "reset_mutation_bus_state",
    "unregister_mutation_subscriber",
]
