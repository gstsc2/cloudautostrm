"""v2.49.0: 增量事件 O(1) 直写 / 迁移 / 删除 `.strm` 引擎（旁路 PB 级全库重扫）。

设计要点：
1. 100% 复用 `dl302_strm.py` 的路径规范化、UTF-8 <=240B 安全截断、布局 (`account`/`flat`)、
   `strm_output_subdir`、`?token=` 与 `?fid=&pc=` 锚点渲染规则，产出与全量重建字节一致；
2. 收到 115 生活事件（新增/移动/改名/删除）时，直接 O(Δ) 更新对应 `.strm` 与 Manifest/Hashes 快照，
   无需全表重扫 `DriveAccountLsdirCache`（百万文件大库从数十秒降至 <50ms）；
3. 严守路径安全护栏：全部磁盘读写/删除前必须校验 `Path.resolve()` + `is_path_within(..., strict_child=True)`；
   目录移动/改名时重写新路径 URL（绝不遗留旧路径死链）；
4. 若发生不支持的边界情况，Fail-Closed 返回 `needs_full_rebuild=True` 交回异步全量 Diff。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import logging
import os
from pathlib import Path, PurePosixPath
import posixpath
import threading
from typing import Any, Sequence
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import is_path_within, validate_strm_root_path
from app.core.path_utils import ensure_world_readable_dir, ensure_world_readable_file
from app.models.drive_account import DriveAccount
from app.services.dl302_settings import extract_strm_preserve_scan_root
from app.services.dl302_strm_parts.streaming_writer import scope_scan_output
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.lsdir_engine.cache_versions import match_paths, real_path
from app.services.drive_account_lsdir_cache import _escape_like, _normalize_parent_path, compact_lsdir_cache_fid

logger = logging.getLogger(__name__)

_INCREMENTAL_MANIFEST_LOCK = threading.Lock()


@dataclass(slots=True)
class IncrementalStrmOp:
    """单条增量 STRM 变更操作。"""

    op: str  # "upsert" | "delete" | "move"
    full_path: str
    old_path: str = ""
    is_dir: bool = False
    fid: str = ""
    pick_code: str = ""
    file_size: int = 0
    retiring: tuple[int, str, str] | None = None  # 显式迁移只排除正在回收的 (账号, 路径, FID)
    recheck_cache: bool = False  # 定向扫描差集，区别于用户主动删除的事件
    cache_generation: tuple[int, datetime] | None = None

    @classmethod
    def from_cache(cls, row):
        return cls("upsert", row.full_path, fid=row.fid, pick_code=row.pick_code or "", file_size=row.size or 0,
                   recheck_cache=True, cache_generation=(row.id, row.scanned_at))

    def matches_cache(self, row, drive_type=None, *, path=None):
        if row is None:
            # 直达事件可能先于缓存落库，定向快照中已存在的目标则不能消失。
            return not self.recheck_cache or (not self.fid and self.cache_generation is None)
        if row.is_dir or row.full_path != (path or self.full_path):
            return False
        if row.fid != self.fid and row.fid != compact_lsdir_cache_fid(self.fid, drive_type):
            return False
        if self.cache_generation and self.cache_generation != (row.id, row.scanned_at):
            return False
        return not self.recheck_cache or (self.pick_code, self.file_size) == (row.pick_code or "", row.size or 0)


def _cache_reader(db):
    bind = db.get_bind().engine
    # SQLite WAL 的旧读快照也会标记 in_transaction，不能据此复用差集连接。
    if bind.dialect.name == "sqlite" and bind.url.database in (None, "", ":memory:"):
        bind = db.connection()
    return Session(bind=bind, autoflush=False)


def _local_cache_delete(db, owner, aid, old_path, item):
    """SQLite 独立连接仍可见本事务尚未提交的删除，旧 WAL 读快照则不能证明删除。"""
    from sqlalchemy.exc import OperationalError

    if (not owner or (owner.aid, owner.path) != (aid, old_path) or item.recheck_cache
            or (item.fid and owner.fid != item.fid) or db.get_bind().dialect.name != "sqlite"):
        return False
    conn = db.connection()
    if not conn.connection.driver_connection.in_transaction:
        return False
    try:
        # 零行更新只验证写事务。若有其他连接已提交恢复，SQLite 拒绝升级过期快照。
        conn.exec_driver_sql("UPDATE drive_account_lsdir_cache SET id=id WHERE 0")
    except OperationalError as exc:
        logger.debug("无法确认当前事务已删除旧来源 (%s)", type(exc).__name__)
        return False
    cache = DriveAccountLsdirCache
    return db.scalar(select(cache.id).where(cache.account_id == aid, cache.full_path == old_path)) is None


def _current_target(db, account, item):
    from app.services import dl302_strm as strm

    cache = DriveAccountLsdirCache
    path = strm._normalize_relative_media_path(item.full_path)
    with _cache_reader(db) as fresh:
        row = fresh.execute(select(real_path().label("full_path"), cache.fid, cache.is_dir, cache.id, cache.scanned_at,
                                   cache.pick_code, cache.size).where(
            cache.account_id == account.id, match_paths(fresh, [path]),
        )).one_or_none()
        if (row and not row.is_dir and row.full_path == path and item.op == "upsert"
                and not item.fid and not item.recheck_cache and not item.retiring):
            # 仅有路径的补写事件采用当前锚点，不能用空 FID 覆盖新文件。
            return IncrementalStrmOp.from_cache(row)
        return item if item.matches_cache(row, account.drive_type, path=path) else None


def _restored_since_scan(db, aid, item, installed):
    """写锁内用新事务读两个索引，避免复用生成差集时的可重复读快照。"""
    cache = DriveAccountLsdirCache
    with _cache_reader(db) as fresh:
        live = select(cache.id).where(cache.account_id == aid, cache.is_dir.is_(False))
        query = live.where(match_paths(fresh, [item.full_path]))
        if item.fid:
            same_fid = live.where(cache.fid == item.fid)
            # 同批成功落盘的改名目标不属于后续扫描恢复的文件。
            if item.fid in installed:
                same_fid = same_fid.where(~match_paths(fresh, [installed[item.fid]]))
            query = query.union_all(same_fid)
        return fresh.scalar(query.limit(1)) is not None


def _atomic_write_text(path: Path, text: str, *, stop_at: Path | None = None, expected_identity=...) -> None:
    """P1-R3 (M-15): 短隐藏随机临时文件 + O_NOFOLLOW/O_EXCL + fchmod(0o644) + os.replace 原子写入，杜绝 ENAMETOOLONG 与 umask 077 权限阻断。"""
    ensure_world_readable_dir(path.parent, stop_at=stop_at)
    tmp = path.with_name(f".strmtmp.{uuid.uuid4().hex[:12]}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(tmp), flags, 0o644)
        try:
            ensure_world_readable_file(fd)
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            try:
                os.close(fd)
            except OSError as close_exc:
                logger.debug("incremental_ops close fd on fdopen error skipped path=%s err=%s", tmp, close_exc)
            raise
        with fh:
            fh.write(text)
        if expected_identity is not ...:
            from app.services.dl302_strm_parts.shared_write import target_identity
            if target_identity(path) != expected_identity:
                raise FileExistsError("STRM ownership changed while writing")
        os.replace(tmp, path)
    except BaseException:
        try:
            if tmp.exists() or tmp.is_symlink():
                tmp.unlink()
        except OSError as cleanup_exc:
            logger.debug("incremental_ops cleanup atomic tmp failed path=%s err=%s", tmp, cleanup_exc)
        raise


def _persist_incremental(db, root, mode, upserts, deletes, *, own_transaction):
    """专用会话在互斥区内提交；外部存储变更事务仍由其调用方决定提交或回滚。"""
    from app.db.session import with_db_retry
    from app.services.dl302_strm_parts import manifest_store as store

    def persist(chunk, deleting):
        if deleting:
            store.delete_manifest_entries(db, root_dir=root, mode=mode, rel_paths=chunk)
        else:
            store.upsert_manifest_entries_batch(db, root_dir=root, mode=mode, entries=chunk)
        if own_transaction:
            db.commit()

    for items, deleting in ((upserts, False), (deletes, True)):
        for offset in range(0, len(items), 300):
            chunk = items[offset:offset + 300]
            if own_transaction:
                try:
                    with_db_retry(db, lambda: persist(chunk, deleting), attempts=5, base_delay=0.05,
                                  module="dl302_strm", action="incremental_manifest")
                except Exception:
                    db.rollback()
                    raise
            else:
                persist(chunk, deleting)


def _ext_allowed(full_path: str, allowed_exts: set[str] | None) -> bool:
    if not allowed_exts:
        return True
    ext = posixpath.splitext(str(full_path or "").strip().lower())[1].lstrip(".")
    norm_allowed = {str(e or "").strip().lower().lstrip(".") for e in allowed_exts if str(e or "").strip()}
    return bool(ext and ext in norm_allowed)


def apply_incremental_strm_ops(
    db: Session,
    *,
    account: DriveAccount,
    ops: Sequence[IncrementalStrmOp],
    allow_delete: bool = True,
    trigger: str = "115_life_delta",
    own_transaction: bool = False,
) -> dict[str, Any]:
    """对单账号的增量变更执行 O(Δ) 直写/改名/删除 `.strm` 并原子更新 Manifest + 局部刷新 Emby。"""
    from app.services import dl302_strm as strm

    base_res: dict[str, Any] = {
        "ok": True,
        "applied": False,
        "needs_full_rebuild": False,
        "added": 0,
        "updated": 0,
        "removed": 0,
        "unchanged": 0,
        "skipped": 0,
        "changed_dirs": [],
        "removed_dirs": [],
        "media_refresh_triggered": False,
        "reason": "",
    }
    if not ops:
        base_res["reason"] = "no_ops"
        return base_res

    config = strm.load_effective_strm_config(db)
    if not bool(config.get("strm_enabled", True)):
        base_res["reason"] = "strm_disabled"
        return base_res

    mode = strm._normalize_strm_mode(config.get("strm_mode"))
    root_dir = str(config.get("strm_root_dir") or "").strip()
    prefix_url = str(config.get("strm_prefix_url") or "").strip()
    if not root_dir or not prefix_url:
        base_res["reason"] = "strm_unconfigured"
        return base_res

    try:
        if Path(root_dir).is_symlink() or getattr(Path(root_dir), "is_junction", lambda: False)():
            raise ValueError("symlinked root")
        validate_strm_root_path(root_dir)
    except Exception as exc:
        base_res["ok"] = False
        base_res["reason"] = f"invalid_strm_root: {exc}"
        return base_res

    dl2_drives = config.get("dl2_strm_drives")
    drive_route = strm._drive_route_for(str(account.drive_type or ""), dl2_drives=dl2_drives)
    if mode != "auto" and not drive_route:
        base_res["reason"] = "drive_route_unconfigured"
        return base_res

    sources = strm.list_account_strm_sources(config, account, include_staging=False)
    if not sources:
        base_res["reason"] = "account_has_no_strm_sources"
        return base_res

    layout = str(config.get("strm_layout") or "account").strip().lower()
    if mode == "auto":
        layout = "flat"
    if layout not in {"account", "flat"}:
        layout = "account"
    output_subdir = strm.extract_dl302_strm_output_subdir(account)
    account_dir = strm._sanitize_path_segment(str(account.name or "").strip() or f"account-{account.id}")
    root = Path(root_dir).resolve()
    # 重建期间允许直写并登记变更，对账、清理仍独占根目录。
    root_lock_key = strm._strm_root_lock_key(str(root))
    if not strm._try_enter_incremental_strm_root(root_lock_key):
        base_res["needs_full_rebuild"] = True
        base_res["reason"] = "full_sync_in_progress"
        return base_res
    try:
        from app.services.strm_v2 import entrypoints, publisher
        if publisher.is_strm_v2_enabled(db):
            if strm.is_full_strm_rebuild_active(root_lock_key):
                return dict(base_res, needs_full_rebuild=True, reason="full_sync_in_progress")
            with _INCREMENTAL_MANIFEST_LOCK:
                return entrypoints.incremental(db, config, account, ops, base_res, own_transaction=own_transaction)
        return _apply_incremental_strm_ops_body(
            db, account=account, ops=ops, allow_delete=allow_delete, own_transaction=own_transaction,
            trigger=trigger, base_res=base_res, config=config, mode=mode, root=root,
            sources=sources, layout=layout, output_subdir=output_subdir, account_dir=account_dir)
    finally:
        strm._exit_incremental_strm_root(root_lock_key)


def _apply_incremental_strm_ops_body(
    db: Session,
    *,
    account: DriveAccount,
    ops: Sequence[IncrementalStrmOp],
    allow_delete: bool,
    own_transaction: bool,
    trigger: str,
    base_res: dict[str, Any],
    config: dict[str, Any],
    mode: str,
    root: Path,
    sources: list[Any],
    layout: str,
    output_subdir: str,
    account_dir: str,
) -> dict[str, Any]:
    from app.services import dl302_strm as strm

    ensure_world_readable_dir(root)
    manifest_path = root / f"{strm._MANIFEST_PREFIX}{mode}.json"
    hashes_path = root / f"{strm._HASHES_PREFIX}{mode}.json"
    from app.services.dl302_strm_parts import manifest_store as mstore

    # 解析当前账号自定义排除/软删隔离路径（除显式配置为 STRM 扫描根的路径外）
    preserve = extract_strm_preserve_scan_root(account)
    explicit_scan_bases = {str(s.scan_base_path or "").strip() for s in sources}
    extra_excluded: list[str] = ["/_回收"]
    try:
        raw_cfg = json.loads(account.config_json) if account.config_json else {}
        if isinstance(raw_cfg, dict):
            for k in ("default_transfer_dir", "transfer_dir", "offline_dir"):
                val = str(raw_cfg.get(k) or "").strip()
                if val and val != "/" and _normalize_parent_path(val) not in explicit_scan_bases:
                    extra_excluded.append(_normalize_parent_path(val))
    except (ValueError, TypeError) as exc:
        logger.debug("incremental_ops ignore invalid account config_json acc=%s err=%s", account.id, exc)

    def _is_excluded_media(raw_p: str) -> bool:
        norm_p = _normalize_parent_path(raw_p)
        for ex in extra_excluded:
            if norm_p == ex or norm_p.startswith(ex + "/"):
                return True
        return False

    def _safe_rel_key(raw_key: str) -> str | None:
        clean_parts = [p for p in PurePosixPath(str(raw_key).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
        if not clean_parts:
            return None
        return str(PurePosixPath(*strm._safe_strm_path_parts(clean_parts)))

    from app.services.dl302_strm_parts.ownership import Ownership

    owners = Ownership(db, config, account)

    def _resolve_file_entry(path, **kwargs):
        return owners.project(account, path, **kwargs)

    def _resolve_sidecar_rel_path(raw_full_path: str) -> str | None:
        """v2.57.4 (M-01): 映射非视频伴随字幕/NFO/海报在本地 STRM 根下的安全相对路径。"""
        from app.services.dl302_strm_parts.sidecar_mirror import _has_sidecar_candidate_ext

        if (
            not raw_full_path
            or strm._is_internal_legacy_casx_path(raw_full_path)
            or strm.is_staging_path(raw_full_path)
            or _is_excluded_media(raw_full_path)
        ):
            return None
        fname = posixpath.basename(str(raw_full_path).replace("\\", "/"))
        if not _has_sidecar_candidate_ext(fname):
            return None
        norm_full = strm._normalize_relative_media_path(raw_full_path)
        for src in sources:
            rel_media = strm._to_relative_media_path(norm_full, src.scan_base_path)
            out_rel = strm._normalize_strm_output_relative_path(rel_media)
            if not rel_media or not out_rel:
                continue
            scoped_rel = scope_scan_output(output_subdir, src.scan_base_path, out_rel, preserve)
            output_key = scoped_rel if layout == "flat" else strm._join_relative_output(account_dir, scoped_rel)
            safe_rel = _safe_rel_key(output_key)
            if safe_rel:
                return safe_rel
        return None

    def _resolve_sidecar_parent_dir(raw_full_path: str) -> str | None:
        """v2.50.0 (M-07): 识别非视频但属于伴随字幕/NFO/海报的增量文件变动，映射出其本地 STRM 相对目录以触发伴随镜像。"""
        safe_rel = _resolve_sidecar_rel_path(raw_full_path)
        if not safe_rel:
            return None
        return posixpath.dirname(safe_rel).strip("/") or "."

    def _resolve_dir_prefix(raw_dir_path: str) -> str | None:
        if not raw_dir_path or strm.is_staging_path(raw_dir_path):
            return None
        norm_dir = strm._normalize_relative_media_path(raw_dir_path)
        for src in sources:
            rel_dir = strm._to_relative_media_path(norm_dir, src.scan_base_path)
            if not rel_dir:
                continue
            scoped = scope_scan_output(output_subdir, src.scan_base_path, rel_dir, preserve)
            output_key = scoped if layout == "flat" else strm._join_relative_output(account_dir, scoped)
            safe_dir = _safe_rel_key(output_key)
            if safe_dir:
                return safe_dir
        return None

    def _iter_cached_files_under_dir(dir_path: str) -> list[IncrementalStrmOp]:
        norm_d = _normalize_parent_path(dir_path)
        like_prefix = f"{_escape_like(norm_d)}/%" if norm_d != "/" else "/%"
        rows = db.execute(
            select(
                real_path().label("full_path"), DriveAccountLsdirCache.fid, DriveAccountLsdirCache.pick_code,
                DriveAccountLsdirCache.size,
                DriveAccountLsdirCache.id,
                DriveAccountLsdirCache.scanned_at,
            ).where(
                DriveAccountLsdirCache.account_id == int(account.id),
                DriveAccountLsdirCache.is_dir.is_(False),
                real_path().like(like_prefix, escape="\\"),
            )
        ).all()
        return [IncrementalStrmOp.from_cache(row) for row in rows if row.full_path.strip()]

    changed_dirs: set[str] = set()
    removed_dirs: set[str] = set()
    sidecar_dirty_dirs: set[str] = set()
    changed_strm_paths: list[str] = []
    prewarm_urls: list[str] = []
    added = 0
    updated = 0
    removed = 0
    removed_sidecars = 0
    removed_rels: list[str] = []
    unchanged = 0
    skipped = 0

    with _INCREMENTAL_MANIFEST_LOCK:
        # v2.66.0: 废除 60-150MB 全文件 JSON 重写，增量事件按 O(Δ) 读写 `strm_manifest_entries`；
        # 若 Wave 2 旧清单迁移尚未完成（GAP-09），仅只读回退旧 JSON 哈希做去重参考，绝不重刷全文件 JSON。
        legacy_manifest_ro, legacy_hashes_ro = set(), {}
        if mstore.is_legacy_manifest_pending_migration(root, mode):
            _, legacy_manifest_ro, legacy_hashes_ro = mstore.load_manifest_for_writer(
                root=root, norm_mode=mode, manifest_path=manifest_path, hashes_path=hashes_path)
        root_key = root.as_posix()
        pending_db_upserts: dict[str, tuple[str, str, int | None]] = {}
        pending_db_deletes: list[str] = []

        switches = {}
        incoming = {}
        installed = {}
        sidecar_moves = []
        moved = {}
        removals = {}
        delete_keys = set()
        delete_prefixes = set()

        def _stage(entry, source):
            # 多个来源投影到同一输出时沿用全量优先级；若新事件将前序路径改名/替换为新路径，后者按事件时序胜出。
            previous = incoming.get(entry.rel)
            if previous is None or entry.rank <= previous[1].rank or (
                source.old_path and getattr(previous[1], "path", None) == source.old_path
            ):
                incoming[entry.rel] = (source, entry)

        def _write_one(item, entry, *, selected=False, old_path=None):
            nonlocal added, updated, unchanged, skipped, needs_full_rebuild
            from app.services.dl302_strm_parts.shared_write import install

            winner = entry if selected else owners.winner(entry.rel, entry, excluded=item.retiring)
            if not winner:
                skipped += 1
                base_res.update(ok=False, reason="strm_write_failed")
                return False
            safe_rel = winner.rel
            with strm.rebuild_journal.path_lock(safe_rel):
                # 共享输出可能由其他来源胜出。锁内用新快照复核投影（含未嵌入 URL 的 FID）及删除接替者。
                if owners.shared:
                    with _cache_reader(db) as fresh:
                        # 删除接替者只是预选。重新加载有效账号与优先级，原路径若已恢复也参与仲裁。
                        if selected:
                            live = Ownership(fresh, config, account)
                            latest = live.winner(safe_rel)
                            if _local_cache_delete(db, latest, account.id, old_path, item):
                                latest = live.winner(safe_rel, excluded=(latest.aid, latest.path, latest.fid))
                        else:
                            latest = owners.winner(safe_rel, entry, excluded=item.retiring, reader=fresh)
                    if latest != winner:
                        skipped += 1
                        needs_full_rebuild = True
                        base_res.update(ok=False, reason="stale_cache")
                        return False
                # 其他账号胜出的普通补写不安装本账号的目标。涉及改名或删除时仍须验证原批。
                if not selected and (winner is entry or item.recheck_cache or removals or moved or delete_prefixes):
                    current = _current_target(db, account, item)
                    if current is not None and current is not item and winner is entry:
                        winner = _resolve_file_entry(current.full_path, fid=current.fid, pick_code=current.pick_code,
                                                     file_size=current.file_size)
                    if current is None or not winner or winner.rel != safe_rel:
                        skipped += 1
                        base_res.update(ok=False, reason="stale_cache")
                        return False
                result = install(db, root, mode, winner, legacy_hashes_ro, pending_db_upserts,
                                 switches, _atomic_write_text, force=bool(item.retiring and winner.aid == entry.aid),
                                 prefix_url=config["strm_prefix_url"],
                                 old_path=old_path or (item.retiring[1] if item.retiring else None))
            if result == "conflict":
                skipped += 1
                base_res.update(ok=False, reason="strm_ownership_conflict")
                return False
            if result == "failed":
                base_res.update(ok=False, reason="strm_write_failed")
                return False
            if item.fid and winner.aid == account.id and winner.path == item.full_path:
                installed[item.fid] = winner.path
            if result == "unchanged":
                if winner.aid == entry.aid:
                    unchanged += 1
                else:
                    skipped += 1
                return True
            if result == "updated":
                updated += 1
            else:
                added += 1
            if len(changed_strm_paths) < 64:
                changed_strm_paths.append(safe_rel)
            if len(prewarm_urls) < 2048:
                prewarm_urls.append(winner.url)
            changed_dirs.add(posixpath.dirname(safe_rel).strip("/") or ".")
            return True

        def _delete_one(safe_rel: str, index) -> None:
            nonlocal removed, removed_sidecars, skipped
            from app.services.dl302_strm_parts.orphan_cleanup import delete_managed

            with strm.rebuild_journal.path_lock(safe_rel):
                if safe_rel in removals:
                    item, entry = removals[safe_rel]
                    if item.recheck_cache and _restored_since_scan(db, entry.aid, item, installed):
                        skipped += 1
                        return
                status, rem_sc = delete_managed(root, safe_rel, index)
                if status in ("delete_failed", "protected_skip"):
                    base_res["ok"] = False
                    return
                if strm.is_full_strm_rebuild_active(root_key):
                    strm.record_strm_deleted_during_full_rebuild(safe_rel, root_key=root_key)
            pending_db_upserts.pop(safe_rel, None)
            pending_db_deletes.append(safe_rel)
            if status == "deleted":
                removed += 1
                removed_sidecars += int(rem_sc or 0)
                removed_rels.append(safe_rel)
                pdir = posixpath.dirname(safe_rel).strip("/")
                removed_dirs.add(pdir or ".")

        def _delete_dir_prefix(dir_prefix: str) -> None:
            from app.services.dl302_strm_parts.shared_write import output_path, directory_entry_matches
            from app.services.dl302_strm_parts.manifest_paths import legacy_prefixes

            target = output_path(root, dir_prefix)
            if not target or ".trash" in target.parts:
                return
            pref = dir_prefix.strip("/") + "/"
            strm.rebuild_journal.record_directory_delete(root_key, pref)
            quarantine = legacy_prefixes(db, root, mode)
            hashes = {}
            mstore.pop_manifest_entries_by_prefix(
                db, root_dir=root, mode=mode, dir_prefix=dir_prefix, account_id=account.id, pop=False, hashes=hashes)
            for rel in hashes.keys() | legacy_manifest_ro:
                if rel.startswith(pref) and rel[:750] not in quarantine and directory_entry_matches(
                        root, rel, hashes.get(rel), account.id, config):
                    delete_keys.add(rel)

        def _remove_entry(item, entry):
            nonlocal skipped, needs_full_rebuild
            from app.services.dl302_strm_parts.shared_write import can_remove

            owner = can_remove(db, root, mode, entry, token=config.get("dl2_url_token"), fid=item.fid)
            if owner is False or (owner is None and owners.shared and len(owners.accounts) > 1):
                needs_full_rebuild = True
                skipped += 1
                return
            if not owners.shared:
                delete_keys.add(entry.rel)
                return
            successor = owners.winner(entry.rel, excluded=(entry.aid, entry.path, item.fid))
            if successor:
                skipped += 1
                if item.recheck_cache and _restored_since_scan(db, entry.aid, item, installed):
                    return
                if mode != "auto" and (owner is None or db.scalar(select(DriveAccountLsdirCache.id).where(
                        DriveAccountLsdirCache.account_id == entry.aid, match_paths(db, [entry.path])))):
                    # Unattributed legacy URL or out-of-order delete. Keep the file until reconciliation.
                    needs_full_rebuild = True
                    return
                _write_one(item, successor, selected=True, old_path=entry.path)
                return
            from app.services.dl302_strm_parts.prune_safety import uncertain_replica
            if uncertain_replica(owners, entry.aid, entry.rel):
                needs_full_rebuild = True
                skipped += 1
                return
            if owners.protection_only and owners.winner(entry.rel, skip_account=entry.aid, protection_only=True):
                skipped += 1
                return
            delete_keys.add(entry.rel)

        def _safe_non_symlink_path(rel_posix: str) -> Path | None:
            rel_parts = [p for p in PurePosixPath(rel_posix).parts if p not in ("", "/", ".")]
            if not rel_parts or ".." in rel_parts or any(p.casefold() == ".trash" for p in rel_parts):
                return None
            cur = root
            for seg in rel_parts[:-1]:
                cur = cur / seg
                try:
                    if cur.is_symlink():
                        return None
                except OSError as exc:
                    logger.debug("O(1) 伴随父目录软链检查失败 path=%s err=%s", cur, exc)
                    return None
            raw_p = root.joinpath(*rel_parts)
            try:
                if raw_p.is_symlink():
                    return None
            except OSError as exc:
                logger.debug("O(1) 伴随文件软链检查失败 path=%s err=%s", raw_p, exc)
                return None
            resolved_p = raw_p.resolve()
            if not is_path_within(resolved_p, root, strict_child=True):
                return None
            return resolved_p

        def _relocate_local_sidecar(old_sc_rel: str | None, new_sc_rel: str | None) -> None:
            """M-01: 伴随字幕/.nfo 云端移动后，若本地已有镜像则原地搬迁至新目录（零流量），否则依赖 sidecar_dirty_dirs 异步补齐。"""
            import shutil

            old_p = _safe_non_symlink_path(old_sc_rel) if old_sc_rel else None
            new_p = _safe_non_symlink_path(new_sc_rel) if new_sc_rel else None
            if old_p is not None and old_p.is_file():
                try:
                    if new_p is not None and new_p != old_p:
                        ensure_world_readable_dir(new_p.parent, stop_at=root)
                        if not new_p.exists():
                            if layout == "flat":
                                shutil.copy2(str(old_p), str(new_p))
                            else:
                                shutil.move(str(old_p), str(new_p))
                            ensure_world_readable_file(new_p)
                        elif layout != "flat":
                            old_p.unlink()
                        new_dir_rel = posixpath.dirname(str(new_sc_rel or "")).strip("/") or "."
                        changed_dirs.add(new_dir_rel)
                    elif new_p is None and layout != "flat":
                        old_p.unlink()
                except OSError as exc:
                    base_res.update(ok=False, reason="strm_write_failed")
                    logger.warning("O(1) 增量搬迁本地伴随文件失败 old=%s new=%s err=%s", old_sc_rel, new_sc_rel, exc)

        needs_full_rebuild = False

        for item in ops:
            op_kind = str(item.op or "").strip().lower()
            if op_kind == "upsert":
                if item.is_dir:
                    sub_files = _iter_cached_files_under_dir(item.full_path)
                    if not sub_files:
                        skipped += 1
                    for child in sub_files:
                        entry = _resolve_file_entry(child.full_path, fid=child.fid, pick_code=child.pick_code,
                                                    file_size=child.file_size)
                        if entry:
                            _stage(entry, child)
                        else:
                            sc_dir = _resolve_sidecar_parent_dir(child.full_path)
                            if sc_dir:
                                sidecar_dirty_dirs.add(sc_dir)
                else:
                    row_sz = int(getattr(item, "file_size", 0) or 0)
                    entry = _resolve_file_entry(item.full_path, fid=item.fid, pick_code=item.pick_code, file_size=row_sz)
                    if entry:
                        _stage(entry, item)
                    else:
                        sc_dir = _resolve_sidecar_parent_dir(item.full_path)
                        if sc_dir:
                            sidecar_dirty_dirs.add(sc_dir)
                        else:
                            skipped += 1
            elif op_kind == "delete":
                if not allow_delete:
                    skipped += 1
                    continue
                if item.is_dir:
                    # B-1: flat 融合布局禁止按公共目录前缀整棵清删（可能混有夸克/天翼等其他网盘 .strm），交全量 Diff 安全对账
                    if layout == "flat":
                        needs_full_rebuild = True
                        skipped += 1
                        continue
                    dpref = _resolve_dir_prefix(item.full_path)
                    if dpref:
                        delete_prefixes.add(dpref)
                    else:
                        skipped += 1
                else:
                    entry = _resolve_file_entry(item.full_path, deleting=True)
                    if entry:
                        removals[entry.rel] = (item, entry)
                    else:
                        skipped += 1
            elif op_kind == "move":
                # M-01: 单文件非视频伴随（外挂字幕/.nfo 等）移动时，同步本地镜像并标脏目标目录触发补齐
                old_entry_video = None
                new_entry_video = None
                if not item.is_dir:
                    if item.old_path:
                        old_entry_video = _resolve_file_entry(item.old_path, deleting=True)
                    if item.full_path:
                        row_sz = int(getattr(item, "file_size", 0) or 0)
                        new_entry_video = _resolve_file_entry(
                            item.full_path,
                            fid=item.fid,
                            pick_code=item.pick_code,
                            file_size=row_sz,
                        )
                    if old_entry_video is None and new_entry_video is None:
                        old_sc_rel = _resolve_sidecar_rel_path(item.old_path) if item.old_path else None
                        new_sc_rel = _resolve_sidecar_rel_path(item.full_path) if item.full_path else None
                        if old_sc_rel or new_sc_rel:
                            sidecar_moves.append((item, old_sc_rel, new_sc_rel))
                            if new_sc_rel:
                                sc_dir = posixpath.dirname(new_sc_rel).strip("/") or "."
                                sidecar_dirty_dirs.add(sc_dir)
                                changed_dirs.add(sc_dir)
                        else:
                            skipped += 1
                        continue
                    if new_entry_video:
                        if old_entry_video and old_entry_video.rel != new_entry_video.rel:
                            prev_old = incoming.get(old_entry_video.rel)
                            if prev_old is not None and getattr(prev_old[1], "path", None) == item.old_path:
                                incoming.pop(old_entry_video.rel, None)
                            moved.setdefault(new_entry_video.rel, []).append((item, old_entry_video))
                        _stage(new_entry_video, item)
                    elif old_entry_video and not new_entry_video:
                        if allow_delete:
                            removals[old_entry_video.rel] = (item, old_entry_video)
                        else:
                            needs_full_rebuild = True
                            skipped += 1
                    continue
                if layout == "flat":
                    needs_full_rebuild = True
                    continue
                files = _iter_cached_files_under_dir(item.full_path)
                if not files:
                    needs_full_rebuild = True
                    continue
                for child in files:
                    entry = _resolve_file_entry(child.full_path, fid=child.fid, pick_code=child.pick_code,
                                                file_size=child.file_size)
                    if entry:
                        _stage(entry, child)
                if allow_delete and files and base_res["ok"] and item.old_path:
                    old_pref, new_pref = _resolve_dir_prefix(item.old_path), _resolve_dir_prefix(item.full_path)
                    if old_pref and new_pref and not (new_pref + "/").startswith(old_pref + "/"):
                        delete_prefixes.add(old_pref)

        # 所有目标（含目录展开与移动）已投影。只有没有新来源的输出键才允许进入删除流程。
        from app.services.dl302_strm_parts.orphan_cleanup import clean_parents, grouped_paths

        for rel, (item, entry) in incoming.items():
            if _write_one(item, entry):
                for old_item, old_entry in moved.get(rel, ()):
                    removals[old_entry.rel] = (old_item, old_entry)
        # 改名也可能拆成独立的 upsert/delete。所有目标和接替来源安装成功后才可动旧文件。
        for rel, (item, entry) in removals.items():
            if not base_res["ok"]:
                break
            if rel not in incoming:
                _remove_entry(item, entry)
        for item, old_sc_rel, new_sc_rel in sidecar_moves:
            if not base_res["ok"]:
                break
            if new_sc_rel and _current_target(db, account, item) is None:
                base_res.update(ok=False, reason="stale_cache")
                break
            _relocate_local_sidecar(old_sc_rel, new_sc_rel)
        if base_res["ok"]:
            for prefix in delete_prefixes:
                _delete_dir_prefix(prefix)
        else:
            delete_keys.clear()
        parents = set()
        for index, group in grouped_paths(delete_keys - incoming.keys()):
            for rel in group:
                _delete_one(rel, index)
            parents.add(index.parent)
        clean_parents(parents, root)
        _persist_incremental(db, root, mode, list(pending_db_upserts.values()), pending_db_deletes,
                             own_transaction=own_transaction)

    # v2.55.0: O(Δ) 同步清理已删 .strm 对应的 StrmScrapeItem 索引，保持 NFO 刮削列表零幽灵残条
    if removed_rels:
        try:
            from sqlalchemy import delete as sa_delete
            from app.models.strm_scrape import StrmScrapeItem

            for start_idx in range(0, len(removed_rels), 300):
                chunk = removed_rels[start_idx : start_idx + 300]
                db.execute(sa_delete(StrmScrapeItem).where(StrmScrapeItem.rel_path.in_(chunk)))
                if own_transaction:
                    db.commit()
            db.flush()
        except Exception as scrape_exc:
            if own_transaction:
                db.rollback()
            logger.debug("O(1) 增量删 STRM 同步清理 StrmScrapeItem 跳过 err=%s", scrape_exc)

    # v2.50.0 P0 / v2.60.0 (M-10) / Issue #15: 统一汇入 PostIngestPipeline，并透传 changed_strm_paths 与 removed_strm_paths 供 Emby 精准删条目
    # The envelope already invalidates the two transfer endpoints. A third owner
    # needs its own notification after the manifest transaction commits.
    for op in ops:
        if op.retiring:
            switches.pop(account.id, None)
            switches.pop(op.retiring[0], None)
    if switches:
        from app.services.storage_mutation_cache import schedule_owner_invalidation
        schedule_owner_invalidation(db, switches)
    post_hooks = {} if any(op.retiring for op in ops) else strm._dispatch_strm_phase3_post_hooks(
        config=config,
        root_dir=str(root),
        stats={
            "changed_dirs": sorted(changed_dirs),
            "removed_dirs": sorted(removed_dirs),
            "removed_strm_paths": list(removed_rels),
            "sidecar_dirty_dirs": sorted(sidecar_dirty_dirs),
            "changed_strm_paths": changed_strm_paths,
            "added_files": added,
            "updated_files": updated,
            "prewarm_urls": prewarm_urls,
        },
        trigger=trigger, sync_safe=bool(base_res["ok"] and not needs_full_rebuild),
        account_id=int(account.id),
    )
    media_refreshed = bool(post_hooks.get("media_refresh_triggered"))
    sidecar_mirrored = bool(post_hooks.get("sidecar_mirror_triggered"))

    base_res.update(
        {
            "applied": bool(base_res["ok"]),
            "needs_full_rebuild": bool(needs_full_rebuild),
            "added": added,
            "updated": updated,
            "removed": removed,
            "removed_sidecars": removed_sidecars,
            "unchanged": unchanged,
            "skipped": skipped,
            "changed_dirs": sorted(changed_dirs),
            "removed_dirs": sorted(removed_dirs),
            "removed_strm_paths": list(removed_rels),
            "sidecar_dirty_dirs": sorted(sidecar_dirty_dirs),
            "media_refresh_triggered": media_refreshed,
            "sidecar_mirror_triggered": sidecar_mirrored,
        }
    )
    return base_res


def preview_strm_hits_for_cloud_targets(
    db: Session,
    *,
    account_id: int,
    items: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """v3.3.1 (INV-52 / ROI-2): O(1) 预览待删云盘文件/目录将联动清理的本地 `.strm` 集合（零 rglob、含 flat 副本扣减）。"""
    from sqlalchemy import func, or_
    from app.models.strm_manifest_entry import StrmManifestEntry
    from app.services import dl302_strm as strm
    from app.services.dl302_strm_parts import manifest_store as mstore
    from app.services.dl302_strm_parts.flat_guard import flat_other_replica_exists

    empty = {"ok": True, "strm_files": [], "strm_file_count": 0, "strm_rel_paths": []}
    if not items or not account_id:
        return empty
    account = db.get(DriveAccount, int(account_id))
    if account is None:
        return empty
    config = strm.load_effective_strm_config(db, create_if_missing=False)
    if not bool(config.get("strm_enabled", True)):
        return empty
    root_dir = str(config.get("strm_root_dir") or "").strip()
    if not root_dir or Path(root_dir).is_symlink() or getattr(Path(root_dir), "is_junction", lambda: False)():
        return empty
    sources = strm.list_account_strm_sources(config, account, include_staging=False)
    if not sources:
        return empty

    mode = strm._normalize_strm_mode(config.get("strm_mode"))
    layout = str(config.get("strm_layout") or "account").strip().lower()
    if mode == "auto":
        layout = "flat"
    if layout not in {"account", "flat"}:
        layout = "account"
    output_subdir = strm.extract_dl302_strm_output_subdir(account)
    account_dir = strm._sanitize_path_segment(str(account.name or "").strip() or f"account-{account.id}")
    root = Path(root_dir).resolve()
    root_key = mstore.compute_strm_root_key(root)
    legacy_pending = mstore.is_legacy_manifest_pending_migration(root, mode)
    legacy_manifest_ro = set(strm._load_manifest(root / f"{strm._MANIFEST_PREFIX}{mode}.json")) if legacy_pending else set()

    def _safe_rel(raw_key: str) -> str | None:
        parts = [p for p in PurePosixPath(str(raw_key).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
        return str(PurePosixPath(*strm._safe_strm_path_parts(parts))) if parts else None

    preserve = extract_strm_preserve_scan_root(account)
    file_hash_to_rel: dict[str, str] = {}
    dir_prefixes: list[str] = []
    seen_dirs: set[str] = set()
    for it in items:
        raw_p = str(it.get("path") or it.get("target_path") or it.get("origin_path") or "").strip()
        if not raw_p or strm._is_internal_legacy_casx_path(raw_p) or strm.is_staging_path(raw_p):
            continue
        norm_full = strm._normalize_relative_media_path(raw_p)
        if bool(it.get("is_dir")):
            for src in sources:
                rel_dir = strm._to_relative_media_path(norm_full, src.scan_base_path)
                if not rel_dir:
                    continue
                scoped = scope_scan_output(output_subdir, src.scan_base_path, rel_dir, preserve)
                out_key = scoped if layout == "flat" else strm._join_relative_output(account_dir, scoped)
                sdir = _safe_rel(out_key)
                if sdir and sdir not in seen_dirs:
                    seen_dirs.add(sdir)
                    dir_prefixes.append(sdir)
            continue
        for src in sources:
            if not _ext_allowed(norm_full, src.allowed_exts) or norm_full.lower().endswith(".cas"):
                continue
            rel_media = strm._to_relative_media_path(norm_full, src.scan_base_path)
            out_rel = strm._normalize_strm_output_relative_path(rel_media)
            if not rel_media or not out_rel:
                continue
            strm_rel = strm._media_path_to_strm_relative_path(out_rel)
            scoped = scope_scan_output(output_subdir, src.scan_base_path, strm_rel, preserve)
            out_key = scoped if layout == "flat" else strm._join_relative_output(account_dir, scoped)
            srel = _safe_rel(out_key)
            if srel:
                file_hash_to_rel[mstore.compute_rel_path_hash(srel)] = srel
                break

    matched_rels: list[str] = []
    matched_set: set[str] = set()
    extra_count = 0

    def _keep_rel(rel_p: str) -> bool:
        if layout == "flat" and flat_other_replica_exists(
            db, account=account, config=config, output_subdir=output_subdir, rel_strm_path=rel_p, ext_allowed_fn=_ext_allowed
        ):
            return False
        return True

    if file_hash_to_rel:
        hashes = list(file_hash_to_rel.keys())
        found_hashes: set[str] = set()
        for idx in range(0, len(hashes), 500):
            rows = db.execute(
                select(StrmManifestEntry.rel_path_hash, mstore.effective_manifest_rel_path(StrmManifestEntry)).where(
                    StrmManifestEntry.root_key == root_key,
                    StrmManifestEntry.mode == mode,
                    StrmManifestEntry.rel_path_hash.in_(hashes[idx : idx + 500]),
                )
            ).all()
            for rhash, rpath in rows:
                found_hashes.add(str(rhash))
                rel_s = str(rpath or file_hash_to_rel.get(str(rhash), "")).strip()
                if rel_s and rel_s not in matched_set and _keep_rel(rel_s):
                    matched_set.add(rel_s)
                    matched_rels.append(rel_s)
        if legacy_manifest_ro:
            for rhash, srel in file_hash_to_rel.items():
                if rhash not in found_hashes and srel in legacy_manifest_ro and srel not in matched_set and _keep_rel(srel):
                    matched_set.add(srel)
                    matched_rels.append(srel)

    acc_cond = or_(StrmManifestEntry.account_id == int(account.id), StrmManifestEntry.account_id.is_(None))
    for dpref in dir_prefixes:
        clean_pref = dpref.strip("/")
        if not clean_pref:
            continue
        like_pat = f"{_escape_like(clean_pref)}/%"
        base_where = (
            StrmManifestEntry.root_key == root_key,
            StrmManifestEntry.mode == mode,
            acc_cond,
            mstore.effective_manifest_rel_path(StrmManifestEntry).like(like_pat, escape="\\"),
        )
        cnt = int(db.execute(select(func.count(StrmManifestEntry.id)).where(*base_where)).scalar() or 0)
        sample_limit = 500 if layout == "flat" else max(0, 50 - len(matched_rels))
        rows = db.execute(select(mstore.effective_manifest_rel_path(StrmManifestEntry)).where(*base_where).limit(sample_limit)).scalars().all() if sample_limit > 0 else []
        if layout == "flat":
            kept = [str(r) for r in rows if str(r) and str(r) not in matched_set and _keep_rel(str(r))]
            for r in kept:
                matched_set.add(r)
                matched_rels.append(r)
            if cnt > len(rows):
                extra_count += max(0, cnt - len(rows))
        else:
            new_from_rows = 0
            for r in rows:
                rs = str(r or "").strip()
                if rs and rs not in matched_set:
                    matched_set.add(rs)
                    matched_rels.append(rs)
                    new_from_rows += 1
            extra_count += max(0, cnt - new_from_rows)
        if legacy_manifest_ro:
            pref_slash = f"{clean_pref}/"
            for lr in legacy_manifest_ro:
                if lr.startswith(pref_slash) and lr not in matched_set and _keep_rel(lr):
                    matched_set.add(lr)
                    matched_rels.append(lr)

    total_count = len(matched_rels) + extra_count
    samples = matched_rels[:50]
    return {
        "ok": True,
        "strm_files": [str(root / Path(*PurePosixPath(r).parts)) for r in samples],
        "strm_file_count": total_count,
        "strm_rel_paths": samples,
    }
