"""原生同步收尾：目标快照与缓存就绪后，整批处理已提交的源端删除。"""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import logging
import posixpath
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.core.net_safety import scrub_sensitive_text
from app.db.session import SessionLocal
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.sync_file_snapshot import SyncFileSnapshot
from app.services.storage_mutation_bus import emit_simple_mutation

logger = logging.getLogger(__name__)
_DELETE = "sync_executor:delete_source"


def _write_snapshots(db, task_id, target_root, items):
    """增量 upsert，不清空上轮已删源或本轮未参与重试的目标快照。"""
    now = time.time()
    target_root = "/" + target_root.strip("/")
    rows = [
        dict(sync_task_id=task_id, side="target", rel_path=posixpath.relpath(item.dst_path, target_root),
             is_dir=False, size=getattr(item, "target_size", item.size), modified_at=now, hash=None)
        for item in items if item.status == "done"
    ]
    if not rows:
        return
    table = SyncFileSnapshot.__table__
    fields = ("is_dir", "size", "modified_at", "hash")
    if db.get_bind().dialect.name == "mysql":
        stmt = mysql_insert(table)
        stmt = stmt.on_duplicate_key_update(**{k: stmt.inserted[k] for k in fields})
    else:
        stmt = sqlite_insert(table)
        stmt = stmt.on_conflict_do_update(
            index_elements=["sync_task_id", "side", "rel_path"], set_={k: stmt.excluded[k] for k in fields},
        )
    db.execute(stmt, rows)


def _targets_visible(account_id: int, files: list[str]) -> bool:
    """云端列表可能短暂滞后。用独立会话确认 flat_guard 能读到已提交的目标副本。"""
    cache = DriveAccountLsdirCache
    with SessionLocal() as db:
        for start in range(0, len(files), 500):
            paths = files[start:start + 500]
            visible = db.scalars(select(cache.full_path).where(
                cache.account_id == account_id, cache.is_dir.is_(False), cache.full_path.in_(paths),
            ))
            if set(paths).difference(visible):
                return False
    return True


def _removed_outputs(account_id, paths):
    from app.models.drive_account import DriveAccount
    from app.services.dl302_strm import load_effective_strm_config
    from app.services.dl302_strm_parts.ownership import Ownership
    from app.services.media_post.emby_paths import missing_local

    with SessionLocal() as db:
        account = db.get(DriveAccount, account_id)
        cfg = load_effective_strm_config(db, create_if_missing=False)
        if not account or not cfg.get("strm_enabled") or not cfg.get("strm_root_dir"):
            return []
        owners = Ownership(db, cfg, account)
        outputs = (owners.project(account, p, deleting=True) for p in paths)
        return sorted({item.rel for item in outputs if item and missing_local(cfg["strm_root_dir"], item.rel)})


@dataclass
class NativeSyncBatch:
    task_id: int
    source: Any
    target: Any
    fake_ext: str
    trashed_source_items: list[dict[str, Any]] = field(default_factory=list)
    skip_media_kinds: frozenset[str] = frozenset()
    pending: dict = field(default_factory=dict)
    requested: int = 0

    def _stage(self, db, items):
        from app.services.storage_mutation_envelope import stage_envelope

        pending = {}
        _write_snapshots(db, self.task_id, self.target.path, items)
        for item in items:
            if not (src := getattr(item, "retirement", None)) or item.status != "done":
                continue
            try:
                key = sha256(f"sync:{item.execution_id}:{item.dst_path}".encode()).hexdigest()
                row = stage_envelope(db, operation_id=key, source_kind="native_sync", account_id=self.source.account_id,
                    target_account_id=self.target.account_id, removed=src, created=dict(path=item.dst_path,
                        fid=item.target_fid, size=item.target_size, sync_task_id=self.task_id))
                if row is not None:
                    pending[key] = src
            except (ValueError, KeyError, TypeError) as exc:
                logger.warning("同步单项缺少有效回收凭据，保留源文件 task=%s (%s)", self.task_id, type(exc).__name__)
        return pending

    def process(self):
        from app.services.storage_mutation_envelope import resume_envelope

        for key, src in self.pending.items():
            with SessionLocal() as db:
                if resume_envelope(db, key) in {"source_retired", "completed"}:
                    self.trashed_source_items.append(src)

    def report(self, stats, log):
        done = len(self.trashed_source_items)
        stats["source_deleted_files"] = done
        if self.requested > done:
            stats["failed_files"] += self.requested - done
            log.line(f"目标或播放链接未完成核验，有 {self.requested - done} 个文件未确认回收，请核对网盘源文件和目标文件。")


    def finish(self, executor, items, log) -> None:
        if not any(item.status == "done" for item in items):
            return
        try:
            self.requested = sum(bool(getattr(i, "retirement", None)) for i in items)
            self.pending = executor._write_with_session(lambda db: self._stage(db, items)) or {}
        except Exception as exc:
            log.line(f"WARN: 目标快照写入失败 err={scrub_sensitive_text(str(exc))}")
            self.pending.clear()
        try:
            options = {"batch": self} if self.pending else {}
            if self.skip_media_kinds:
                options["skip_media_kinds"] = self.skip_media_kinds
            executor._trigger_post_sync_lsdir_refresh(target=self.target, items=items, log=log, **options)
        except Exception as exc:
            log.line(f"WARN: 同步后目录刷新失败 err={scrub_sensitive_text(str(exc))}")

    def sync_deletes(self, refreshed_ok: bool) -> bool:
        if not self.trashed_source_items:
            return bool(self.pending)
        source = self.source
        paths = [it.get("path") or it.get("full_path") for it in self.trashed_source_items]
        emit_simple_mutation(
            source=_DELETE, account_id=source.account_id, account_name=source.account_name,
            drive_type=source.drive_type, paths=paths, ops=["delete"], rebuild_strm=False, refresh_media=False,
            write_through_done=True, wake_monitor=False,
        )
        from app.services.cache_freshness_coordinator import notify_mutation
        from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline
        parents = sorted({posixpath.dirname(p) or "/" for p in paths if p})
        if parents:
            # Stage 1 drains these paths before STRM generation. Source failures stay off the target path.
            notify_mutation(dict(id=source.account_id, name=source.account_name, drive_type=source.drive_type),
                            parents, source=_DELETE, write_through_done=False, wake_monitor=False)
            # Wave 2C may already have unlinked the source before the pipeline sees it.
            removed = _removed_outputs(source.account_id, paths)
            post_ingest_pipeline.enqueue(PostIngestRequest(
                removed_strm_paths=removed, removed_dirs=sorted({posixpath.dirname(p) for p in removed} - {""}),
                account_id=source.account_id, storage_kind="cloud", removed_paths=paths, trigger=_DELETE,
                want_strm=True, want_media_refresh=True, want_nfo=False, want_sidecar=False, want_cas=False,
                want_prewarm=False, skip_media_kinds=self.skip_media_kinds))
        return True


def after_target_refresh(target, directories, files, refreshed_ok, batch: NativeSyncBatch | None) -> bool:
    """复用总线的缓存失效与监控唤醒，保留执行器原有的 CAS/伴随后置入库。"""
    if batch is not None and refreshed_ok:
        try:
            refreshed_ok = _targets_visible(target.account_id, files)
        except Exception as exc:
            logger.warning("同步目标缓存校验失败，转交后置管线 task=%s err=%s", batch.task_id, scrub_sensitive_text(str(exc)))
            refreshed_ok = False
    if batch and refreshed_ok:
        batch.process()
    emit_simple_mutation(
        source="sync_executor:transfer", ops=["create"], paths=directories, metadata={"copied_paths": files},
        account_id=target.account_id, account_name=target.account_name, drive_type=target.drive_type,
        write_through_done=refreshed_ok, wake_monitor=True, rebuild_strm=False, refresh_media=False,
    )
    if batch is not None:
        try:
            return batch.sync_deletes(refreshed_ok)
        except Exception:
            logger.exception("同步删源 STRM 批量清理失败，转交后置管线 task=%s", batch.task_id)
    return False
