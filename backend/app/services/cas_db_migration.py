"""v3.0.0: `dl302.db` 3 表归并主库的双读过渡、写透主库、Wave 2 每 2,000 条分块回填与 0-diff 原子切主引擎。

硬不变量（INV-36）：
1. 只要检测到存量旧 `dl302.db` 且 `dl302_db_migration_state != "done"`：
   - 所有新写入 100% 写透主库（绝不再向旧 `dl302.db` 写任何行）；
   - 所有读查询走「主库优先读 → 未命中时只读回退旧 `dl302.db`（命中后惰性写回主库）」。
2. Wave 2 后台每 `2,000` 条提交 1 事务分块回填（可随时协作中断续跑），完成后执行 3 表行数与抽样校验和 0-diff 核验，
   核验通过后原子将状态切为 `done`、关闭旧库回退并将旧文件归档为 `dl302.db.migrated.bak`。
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any

from sqlalchemy import Row, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.db.session import engine as db_engine, session_scope
from app.models.cas_store import CasHashCache, Dl302CasTask, Dl302CasTaskItem
from app.services.system_config_store import read_config_raw, write_config_raw

logger = logging.getLogger(__name__)

DL302_DB_MIGRATION_STATE_KEY = "dl302_db_migration_state"
DEFAULT_BACKFILL_CHUNK_SIZE = 2000


def compute_file_path_hash(file_path: str) -> str:
    return hashlib.sha256(str(file_path or "").encode("utf-8", errors="ignore")).hexdigest()


def resolve_legacy_dl302_db_path() -> Path:
    override = str(getattr(settings, "dl302_db_path", "") or "").strip()
    if override:
        return Path(override)
    return Path(settings.resolved_app_data_dir) / "dl302.db"


def get_migration_state(db: Session) -> dict[str, Any]:
    raw = read_config_raw(db, DL302_DB_MIGRATION_STATE_KEY)
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        return {"state": raw.strip()}
    return {"state": "pending"}


def set_migration_state(db: Session, state: str, **extra: Any) -> dict[str, Any]:
    cur = get_migration_state(db)
    cur["state"] = str(state)
    cur.update(extra)
    write_config_raw(db, DL302_DB_MIGRATION_STATE_KEY, cur, commit=False)
    return cur


def is_dual_read_active(db: Session, *, legacy_path: Path | None = None) -> bool:
    """判定当前是否处于回填过渡窗口（旧 dl302.db 存在且状态尚未原子切为 done）。"""
    state_obj = get_migration_state(db)
    if str(state_obj.get("state") or "") == "done":
        return False
    lp = legacy_path or resolve_legacy_dl302_db_path()
    return lp.is_file() and not lp.is_symlink()


def _open_legacy_ro(legacy_path: Path) -> sqlite3.Connection:
    uri = f"file:{legacy_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _legacy_table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _clamp_path(db: Session, raw_path: str) -> str:
    """按方言裁剪存储路径长度（MySQL <=750 兼容 utf8mb4，SQLite <=2048），哈希始终基于完整路径。"""
    s = str(raw_path or "")
    try:
        bind = db.get_bind()
        dname = str(getattr(getattr(bind, "dialect", None), "name", "") or "").lower()
    except Exception:
        dname = ""
    limit = 750 if dname in ("mysql", "mariadb") else 2048
    return s[:limit] if len(s) > limit else s


def _is_existing_newer(existing_updated_at: Any, incoming_updated_at: Any) -> bool:
    ex = str(existing_updated_at or "").strip()
    inc = str(incoming_updated_at or "").strip()
    return bool(ex) and (not inc or ex >= inc)


# ---------------------------------------------------------------------------
# 写透主库（100% 写入主库，绝不写旧 dl302.db；并发原子 Savepoint + 冲突重试）
# ---------------------------------------------------------------------------

def _apply_hash_fields(row: CasHashCache, data: dict[str, Any], *, fp_stored: str) -> None:
    row.file_id = str(data.get("file_id") or "")
    row.file_path = fp_stored
    row.file_size = int(data.get("file_size") or 0)
    for k in ("md5", "sha1", "sha256", "pre_sha1", "pre_md5", "slice_md5", "updated_at"):
        setattr(row, k, str(data.get(k) or ""))


def upsert_cas_hash_primary(
    db: Session, *, account_id: int, file_id: str, file_path: str, file_size: int,
    md5: str = "", sha1: str = "", sha256: str = "", pre_sha1: str = "",
    pre_md5: str = "", slice_md5: str = "", updated_at: str = "", preserve_newer: bool = False,
) -> CasHashCache:
    fp_raw = str(file_path or "")
    fp_hash, fp_stored, aid = compute_file_path_hash(fp_raw), _clamp_path(db, fp_raw), int(account_id or 0)
    data = {
        "file_id": file_id, "file_size": file_size, "md5": md5, "sha1": sha1,
        "sha256": sha256, "pre_sha1": pre_sha1, "pre_md5": pre_md5, "slice_md5": slice_md5, "updated_at": updated_at,
    }
    q = select(CasHashCache).where(CasHashCache.account_id == aid, CasHashCache.file_path_hash == fp_hash)
    row = db.execute(q).scalars().first()
    if row is None:
        new_row = CasHashCache(account_id=aid, file_path_hash=fp_hash, file_path=fp_stored)
        _apply_hash_fields(new_row, data, fp_stored=fp_stored)
        try:
            with db.begin_nested():
                db.add(new_row)
                db.flush()
            return new_row
        except IntegrityError:
            row = db.execute(q).scalars().first()
            if row is None:
                raise
    if preserve_newer and _is_existing_newer(row.updated_at, updated_at):
        return row
    _apply_hash_fields(row, data, fp_stored=fp_stored)
    return row


def _apply_task_fields(row: Dl302CasTask, task_data: dict[str, Any]) -> None:
    row.drive_type = str(task_data.get("drive_type") or "")
    row.account = str(task_data.get("account") or "")
    row.base_path = str(task_data.get("base_path") or "")
    row.options_json = str(task_data.get("options_json") or "") if task_data.get("options_json") is not None else None
    row.status = str(task_data.get("status") or "pending")
    row.total_items = int(task_data.get("total_items") or 0)
    row.done_items = int(task_data.get("done_items") or 0)
    row.failed_items = int(task_data.get("failed_items") or 0)
    row.skipped_items = int(task_data.get("skipped_items") or 0)
    row.total_bytes = int(task_data.get("total_bytes") or 0)
    row.done_bytes = int(task_data.get("done_bytes") or 0)
    row.current_item_id = int(task_data.get("current_item_id") or 0)
    row.last_error = str(task_data.get("last_error") or "") if task_data.get("last_error") is not None else None
    row.created_at = str(task_data.get("created_at") or "")
    row.updated_at = str(task_data.get("updated_at") or "")
    row.finished_at = str(task_data.get("finished_at")) if task_data.get("finished_at") is not None else None


def upsert_cas_task_primary(
    db: Session,
    task_data: dict[str, Any],
    *,
    preserve_newer: bool = False,
) -> Dl302CasTask:
    tid = str(task_data.get("task_id") or "").strip()
    inc_upd = str(task_data.get("updated_at") or "")
    row = db.execute(select(Dl302CasTask).where(Dl302CasTask.task_id == tid)).scalars().first()
    if row is None:
        new_row = Dl302CasTask(task_id=tid)
        _apply_task_fields(new_row, task_data)
        try:
            with db.begin_nested():
                db.add(new_row)
                db.flush()
            return new_row
        except IntegrityError:
            row = db.execute(select(Dl302CasTask).where(Dl302CasTask.task_id == tid)).scalars().first()
            if row is None:
                raise
    if preserve_newer and _is_existing_newer(row.updated_at, inc_upd):
        return row
    _apply_task_fields(row, task_data)
    return row


def _apply_task_item_fields(row: Dl302CasTaskItem, item_data: dict[str, Any]) -> None:
    row.file_id = str(item_data.get("file_id") or "")
    row.name = str(item_data.get("name") or "")
    row.file_size = int(item_data.get("file_size") if item_data.get("file_size") is not None else (item_data.get("size") or 0))
    row.status = str(item_data.get("status") or "pending")
    row.stage = str(item_data.get("stage") or "")
    row.stage_done = int(item_data.get("stage_done") or 0)
    row.stage_total = int(item_data.get("stage_total") or 0)
    row.retry_count = int(item_data.get("retry_count") or 0)
    row.last_error = str(item_data.get("last_error") or "") if item_data.get("last_error") is not None else None
    row.error_class = str(item_data.get("error_class") or "")
    row.rapid_drive_types = str(item_data.get("rapid_drive_types") or "")
    row.rapid_detail_json = str(item_data.get("rapid_detail_json") or "") if item_data.get("rapid_detail_json") is not None else None
    row.created_at = str(item_data.get("created_at") or "")
    row.updated_at = str(item_data.get("updated_at") or "")


def upsert_cas_task_item_primary(
    db: Session,
    item_data: dict[str, Any],
    *,
    preserve_newer: bool = False,
) -> Dl302CasTaskItem:
    tid = str(item_data.get("task_id") or "").strip()
    fp = _clamp_path(db, str(item_data.get("file_path") or ""))
    inc_upd = str(item_data.get("updated_at") or "")
    row = db.execute(
        select(Dl302CasTaskItem).where(
            Dl302CasTaskItem.task_id == tid,
            Dl302CasTaskItem.file_path == fp,
        )
    ).scalars().first()
    if row is None:
        new_row = Dl302CasTaskItem(task_id=tid, file_path=fp)
        _apply_task_item_fields(new_row, item_data)
        try:
            with db.begin_nested():
                db.add(new_row)
                db.flush()
            return new_row
        except IntegrityError:
            row = db.execute(
                select(Dl302CasTaskItem).where(
                    Dl302CasTaskItem.task_id == tid,
                    Dl302CasTaskItem.file_path == fp,
                )
            ).scalars().first()
            if row is None:
                raise
    if preserve_newer and _is_existing_newer(row.updated_at, inc_upd):
        return row
    _apply_task_item_fields(row, item_data)
    return row


# ---------------------------------------------------------------------------
# 双读过渡（主库优先 → 未命中只读旧 dl302.db → 命中惰性写回主库）
# ---------------------------------------------------------------------------

def _hash_row_to_dict(row: CasHashCache | Row) -> dict[str, Any]:
    return {
        "account_id": int(row.account_id), "file_id": row.file_id, "file_path": row.file_path,
        "file_size": int(row.file_size or 0), "md5": row.md5, "sha1": row.sha1, "sha256": row.sha256,
        "pre_sha1": row.pre_sha1, "pre_md5": row.pre_md5, "slice_md5": row.slice_md5, "updated_at": row.updated_at,
    }


def _task_row_to_dict(row: Dl302CasTask) -> dict[str, Any]:
    return {
        "id": int(row.id), "task_id": row.task_id, "drive_type": row.drive_type, "account": row.account,
        "base_path": row.base_path, "options_json": row.options_json or "", "status": row.status,
        "total_items": int(row.total_items or 0), "done_items": int(row.done_items or 0),
        "failed_items": int(row.failed_items or 0), "skipped_items": int(row.skipped_items or 0),
        "total_bytes": int(row.total_bytes or 0), "done_bytes": int(row.done_bytes or 0),
        "current_item_id": int(row.current_item_id or 0), "last_error": row.last_error or "",
        "created_at": row.created_at, "updated_at": row.updated_at, "finished_at": row.finished_at,
    }


def _item_row_to_dict(r: Dl302CasTaskItem) -> dict[str, Any]:
    return {
        "id": int(r.id), "task_id": r.task_id, "file_id": r.file_id, "file_path": r.file_path, "name": r.name,
        "size": int(r.file_size or 0), "file_size": int(r.file_size or 0), "status": r.status, "stage": r.stage,
        "stage_done": int(r.stage_done or 0), "stage_total": int(r.stage_total or 0), "retry_count": int(r.retry_count or 0),
        "last_error": r.last_error or "", "error_class": r.error_class or "", "rapid_drive_types": r.rapid_drive_types or "",
        "rapid_detail_json": r.rapid_detail_json or "", "created_at": r.created_at, "updated_at": r.updated_at,
    }


def matches_hash_identity(row: Any, file_id: str, file_size: int | None) -> bool:
    """Check the returned object too, including ORM identity-map and writeback winners."""
    if row is None or not file_id or not file_id.strip():
        return False
    if isinstance(row, dict):
        fid, size = row.get("file_id"), row.get("file_size", row.get("size"))
    else:
        fid, size = row.file_id, row.file_size
    return fid == file_id and (file_size is None or size == int(file_size))


def _commit_lazy_hash_writeback(
    bind: Any, ld: dict[str, Any], *, fallback_aid: int, fallback_fp: str, file_id: str,
    file_size: int | None = None,
) -> dict[str, Any] | None:
    if not matches_hash_identity(ld, file_id, file_size):
        return None
    out = {
        "account_id": int(ld.get("account_id") or fallback_aid),
        "file_id": str(ld.get("file_id") or ""),
        "file_path": str(ld.get("file_path") or fallback_fp),
        "file_size": int(ld.get("file_size", ld.get("size")) or 0),
        "md5": str(ld.get("md5") or ""),
        "sha1": str(ld.get("sha1") or ""),
        "sha256": str(ld.get("sha256") or ""),
        "pre_sha1": str(ld.get("pre_sha1") or ""),
        "pre_md5": str(ld.get("pre_md5") or ""),
        "slice_md5": str(ld.get("slice_md5") or ""),
        "updated_at": str(ld.get("updated_at") or ""),
    }
    try:
        with session_scope(bind=bind, auto_commit=True) as wdb:
            lazy_row = upsert_cas_hash_primary(
                wdb,
                account_id=out["account_id"],
                file_id=out["file_id"],
                file_path=out["file_path"],
                file_size=out["file_size"],
                md5=out["md5"],
                sha1=out["sha1"],
                sha256=out["sha256"],
                pre_sha1=out["pre_sha1"],
                pre_md5=out["pre_md5"],
                slice_md5=out["slice_md5"],
                updated_at=out["updated_at"],
                preserve_newer=True,
            )
            # A newer version at this path can retain its FID but change size.
            return _hash_row_to_dict(lazy_row) if matches_hash_identity(lazy_row, file_id, out["file_size"]) else None
    except Exception as exc:
        logger.debug("lazy hash writeback skipped: %s", exc)
        return out


def read_cas_hash_dual(
    db: Session,
    *,
    account_id: int,
    file_path: str,
    file_id: str = "",
    file_size: int | None = None,
    legacy_path: Path | None = None,
) -> dict[str, Any] | None:
    """主库优先读 cas_hash_cache；若处于回填过渡窗口未命中则只读回退旧 dl302.db 并经独立短事务惰性写回主库。"""
    if not file_id or not file_id.strip():
        return None
    aid = int(account_id or 0)
    fp = str(file_path or "")
    fp_hash = compute_file_path_hash(fp)
    # Read the unique path's columns directly, bypassing retained ORM instances.
    # A different FID on that path must still block fallback to an older legacy row.
    stmt = select(CasHashCache.__table__).where(
        CasHashCache.account_id == aid,
        CasHashCache.file_path_hash == fp_hash,
    )
    if file_size is not None:
        stmt = stmt.where(CasHashCache.file_size == int(file_size))
    hit = db.execute(stmt).first()
    if hit is not None:
        return _hash_row_to_dict(hit) if matches_hash_identity(hit, file_id, file_size) else None

    lp = legacy_path or resolve_legacy_dl302_db_path()
    if not is_dual_read_active(db, legacy_path=lp):
        return None
    try:
        conn = _open_legacy_ro(lp)
        try:
            if not _legacy_table_exists(conn, "cas_hash_cache"):
                return None
            if file_size is not None:
                lrow = conn.execute(
                    "SELECT * FROM cas_hash_cache WHERE account_id = ? AND file_path = ? "
                    "AND file_id = ? COLLATE BINARY AND size = ? LIMIT 1",
                    (aid, fp, file_id, int(file_size)),
                ).fetchone()
            else:
                lrow = conn.execute(
                    "SELECT * FROM cas_hash_cache WHERE account_id = ? AND file_path = ? "
                    "AND file_id = ? COLLATE BINARY ORDER BY id DESC LIMIT 1",
                    (aid, fp, file_id),
                ).fetchone()
            if lrow is None:
                return None
            ld = dict(lrow)
        finally:
            conn.close()
        return _commit_lazy_hash_writeback(
            db.get_bind(), ld, fallback_aid=aid, fallback_fp=fp, file_id=file_id, file_size=file_size)
    except Exception as exc:
        logger.debug("read_cas_hash_dual legacy fallback skipped: %s", exc)
        return None


def read_cas_hash_by_fid_dual(
    db: Session,
    *,
    account_id: int,
    file_id: str,
    file_size: int,
    legacy_path: Path | None = None,
) -> dict[str, Any] | None:
    """按 (account_id, file_id, file_size) 主库优先读，过渡窗口未命中只读回退旧 dl302.db 并惰性写回。"""
    aid = int(account_id or 0)
    fid = str(file_id or "")
    fsize = int(file_size or 0)
    if not fid.strip() or fsize <= 0:
        return None
    hit = db.execute(
        select(CasHashCache).where(
            CasHashCache.account_id == aid,
            CasHashCache.file_id == fid,
            # Keep the indexed predicate, but disambiguate MySQL's collation before LIMIT.
            func.hex(CasHashCache.file_id) == func.hex(fid),
            CasHashCache.file_size == fsize,
        ).order_by(CasHashCache.id.desc()).limit(1)
    ).scalars().first()
    if hit is not None:
        return _hash_row_to_dict(hit) if matches_hash_identity(hit, fid, fsize) else None

    lp = legacy_path or resolve_legacy_dl302_db_path()
    if not is_dual_read_active(db, legacy_path=lp):
        return None
    try:
        conn = _open_legacy_ro(lp)
        try:
            if not _legacy_table_exists(conn, "cas_hash_cache"):
                return None
            lrow = conn.execute(
                "SELECT * FROM cas_hash_cache WHERE account_id = ? AND file_id = ? COLLATE BINARY "
                "AND size = ? ORDER BY id DESC LIMIT 1",
                (aid, fid, fsize),
            ).fetchone()
            if lrow is None:
                return None
            ld = dict(lrow)
        finally:
            conn.close()
        return _commit_lazy_hash_writeback(
            db.get_bind(), ld, fallback_aid=aid, fallback_fp=str(ld.get("file_path") or ""), file_id=fid, file_size=fsize)
    except Exception as exc:
        logger.debug("read_cas_hash_by_fid_dual legacy fallback skipped: %s", exc)
        return None


def read_cas_hashes_cross_account_dual(
    db: Session,
    *,
    file_path: str,
    file_id: str = "",
    file_size: int | None = None,
    limit: int = 10,
    legacy_path: Path | None = None,
) -> list[dict[str, Any]]:
    """跨账号按 (file_id, file_path_hash, [file_size]) 主库优先读，过渡窗口未命中时只读回退旧 dl302.db。"""
    fp = str(file_path or "").strip()
    if not fp or not file_id or not file_id.strip():
        return []
    fp_hash = compute_file_path_hash(fp)
    stmt = select(CasHashCache).where(
        CasHashCache.file_path_hash == fp_hash, CasHashCache.file_id == file_id,
        func.hex(CasHashCache.file_id) == func.hex(file_id))
    if file_size is not None:
        stmt = stmt.where(CasHashCache.file_size == int(file_size))
    rows = db.execute(stmt.order_by(CasHashCache.id.desc()).limit(max(1, int(limit or 10)))).scalars().all()
    if rows:
        return [_hash_row_to_dict(r) for r in rows if matches_hash_identity(r, file_id, file_size)]

    lp = legacy_path or resolve_legacy_dl302_db_path()
    if not is_dual_read_active(db, legacy_path=lp):
        return []
    try:
        conn = _open_legacy_ro(lp)
        try:
            if not _legacy_table_exists(conn, "cas_hash_cache"):
                return []
            if file_size is not None:
                lrows = conn.execute(
                    "SELECT * FROM cas_hash_cache WHERE file_path = ? AND file_id = ? COLLATE BINARY "
                    "AND size = ? ORDER BY id DESC LIMIT ?",
                    (fp, file_id, int(file_size), max(1, int(limit or 10))),
                ).fetchall()
            else:
                lrows = conn.execute(
                    "SELECT * FROM cas_hash_cache WHERE file_path = ? AND file_id = ? COLLATE BINARY ORDER BY id DESC LIMIT ?",
                    (fp, file_id, max(1, int(limit or 10))),
                ).fetchall()
            lds = [dict(r) for r in lrows]
        finally:
            conn.close()
        results = []
        for ld in lds:
            row = _commit_lazy_hash_writeback(
                db.get_bind(), ld, fallback_aid=int(ld.get("account_id") or 0), fallback_fp=fp,
                file_id=file_id, file_size=file_size)
            if row is not None:
                results.append(row)
        return results
    except Exception as exc:
        logger.debug("read_cas_hashes_cross_account_dual legacy fallback skipped: %s", exc)
        return []


def read_cas_task_dual(
    db: Session,
    task_id: str,
    *,
    legacy_path: Path | None = None,
) -> dict[str, Any] | None:
    """主库优先读 dl302_cas_tasks；过渡窗口未命中时只读回退旧 dl302.db 并经独立短事务惰性写回主库。"""
    tid = str(task_id or "").strip()
    hit = db.execute(select(Dl302CasTask).where(Dl302CasTask.task_id == tid)).scalars().first()
    if hit is not None:
        return _task_row_to_dict(hit)

    lp = legacy_path or resolve_legacy_dl302_db_path()
    if not is_dual_read_active(db, legacy_path=lp):
        return None
    try:
        conn = _open_legacy_ro(lp)
        try:
            if not _legacy_table_exists(conn, "dl302_cas_tasks"):
                return None
            lrow = conn.execute("SELECT * FROM dl302_cas_tasks WHERE task_id = ? LIMIT 1", (tid,)).fetchone()
            if lrow is None:
                return None
            ld = dict(lrow)
        finally:
            conn.close()
        try:
            with session_scope(bind=db.get_bind(), auto_commit=True) as wdb:
                lazy = upsert_cas_task_primary(wdb, ld, preserve_newer=True)
                return _task_row_to_dict(lazy)
        except Exception as wb_exc:
            logger.debug("lazy task writeback skipped: %s", wb_exc)
            return ld
    except Exception as exc:
        logger.debug("read_cas_task_dual legacy fallback skipped: %s", exc)
        return None


def read_cas_task_items_dual(
    db: Session,
    task_id: str,
    *,
    legacy_path: Path | None = None,
) -> list[dict[str, Any]]:
    """主库优先读 dl302_cas_task_items；过渡窗口未命中时只读回退旧 dl302.db 并惰性写回主库。"""
    tid = str(task_id or "").strip()
    hits = db.execute(
        select(Dl302CasTaskItem).where(Dl302CasTaskItem.task_id == tid).order_by(Dl302CasTaskItem.id.asc())
    ).scalars().all()
    if hits:
        return [_item_row_to_dict(r) for r in hits]

    lp = legacy_path or resolve_legacy_dl302_db_path()
    if not is_dual_read_active(db, legacy_path=lp):
        return []
    try:
        conn = _open_legacy_ro(lp)
        try:
            if not _legacy_table_exists(conn, "dl302_cas_task_items"):
                return []
            lrows = conn.execute(
                "SELECT * FROM dl302_cas_task_items WHERE task_id = ? ORDER BY id ASC",
                (tid,),
            ).fetchall()
            lds = [dict(r) for r in lrows]
        finally:
            conn.close()
        if not lds:
            return []
        try:
            with session_scope(bind=db.get_bind(), auto_commit=True) as wdb:
                for ld in lds:
                    upsert_cas_task_item_primary(wdb, ld, preserve_newer=True)
        except Exception as wb_exc:
            logger.debug("lazy task items writeback skipped: %s", wb_exc)
        return lds
    except Exception as exc:
        logger.debug("read_cas_task_items_dual legacy fallback skipped: %s", exc)
        return []


# ---------------------------------------------------------------------------
# Wave 2 分块回填（每 2,000 条 1 事务）+ 3 表 0-diff 校验 + 原子切主归档
# ---------------------------------------------------------------------------

def _verify_zero_diff(db: Session, conn: sqlite3.Connection) -> tuple[bool, dict[str, Any]]:
    details: dict[str, Any] = {}
    all_ok = True

    # 1. cas_hash_cache: row count + every sampled key & md5/sha1 checksum match
    if _legacy_table_exists(conn, "cas_hash_cache"):
        leg_cnt = int(conn.execute("SELECT COUNT(*) FROM cas_hash_cache").fetchone()[0])
        pri_cnt = int(db.execute(select(func.count(CasHashCache.id))).scalar() or 0)
        missing = 0
        mismatch = 0
        for row in conn.execute(
            "SELECT account_id, file_path, size, md5, sha1, updated_at FROM cas_hash_cache ORDER BY id ASC LIMIT 200"
        ).fetchall():
            fp_h = compute_file_path_hash(str(row["file_path"] or ""))
            p = db.execute(
                select(CasHashCache).where(
                    CasHashCache.account_id == int(row["account_id"]),
                    CasHashCache.file_path_hash == fp_h,
                )
            ).scalars().first()
            if p is None:
                missing += 1
            elif p.md5 != str(row["md5"] or "") or p.sha1 != str(row["sha1"] or ""):
                # 若过渡窗口内实时写透更新了更新版本哈希（primary.updated_at > legacy.updated_at），视为合法较新值
                leg_upd = str(row["updated_at"] or "").strip()
                pri_upd = str(p.updated_at or "").strip()
                if not (pri_upd and leg_upd and pri_upd > leg_upd):
                    mismatch += 1
        ok_tbl = pri_cnt >= leg_cnt and missing == 0 and mismatch == 0
        details["cas_hash_cache"] = {
            "legacy_count": leg_cnt,
            "primary_count": pri_cnt,
            "missing": missing,
            "mismatch": mismatch,
            "ok": ok_tbl,
        }
        all_ok = all_ok and ok_tbl

    # 2. dl302_cas_tasks
    if _legacy_table_exists(conn, "dl302_cas_tasks"):
        leg_cnt = int(conn.execute("SELECT COUNT(*) FROM dl302_cas_tasks").fetchone()[0])
        pri_cnt = int(db.execute(select(func.count(Dl302CasTask.id))).scalar() or 0)
        missing = 0
        for row in conn.execute("SELECT task_id FROM dl302_cas_tasks ORDER BY id ASC LIMIT 200").fetchall():
            exists = db.execute(
                select(Dl302CasTask.id).where(Dl302CasTask.task_id == str(row["task_id"]))
            ).first()
            if exists is None:
                missing += 1
        ok_tbl = pri_cnt >= leg_cnt and missing == 0
        details["dl302_cas_tasks"] = {"legacy_count": leg_cnt, "primary_count": pri_cnt, "missing": missing, "ok": ok_tbl}
        all_ok = all_ok and ok_tbl

    # 3. dl302_cas_task_items
    if _legacy_table_exists(conn, "dl302_cas_task_items"):
        leg_cnt = int(conn.execute("SELECT COUNT(*) FROM dl302_cas_task_items").fetchone()[0])
        pri_cnt = int(db.execute(select(func.count(Dl302CasTaskItem.id))).scalar() or 0)
        missing = 0
        for row in conn.execute("SELECT task_id, file_path FROM dl302_cas_task_items ORDER BY id ASC LIMIT 200").fetchall():
            exists = db.execute(
                select(Dl302CasTaskItem.id).where(
                    Dl302CasTaskItem.task_id == str(row["task_id"]),
                    Dl302CasTaskItem.file_path == _clamp_path(db, str(row["file_path"] or "")),
                )
            ).first()
            if exists is None:
                missing += 1
        ok_tbl = pri_cnt >= leg_cnt and missing == 0
        details["dl302_cas_task_items"] = {"legacy_count": leg_cnt, "primary_count": pri_cnt, "missing": missing, "ok": ok_tbl}
        all_ok = all_ok and ok_tbl

    return all_ok, details


def _archive_legacy_dl302_db(legacy_path: Path) -> str:
    archived = legacy_path.with_name(f"{legacy_path.name}.migrated.bak")
    os.replace(legacy_path, archived)
    for sidecar in ("-wal", "-shm", "-journal"):
        sp = Path(f"{legacy_path}{sidecar}")
        if sp.exists() and not sp.is_symlink():
            try:
                sp.unlink()
            except OSError as exc:
                logger.debug("cleanup legacy dl302 sidecar skipped path=%s err=%s", sp, exc)
    return str(archived)


def run_wave2_dl302_db_migration(
    *,
    bind: Any = None,
    legacy_path: Path | None = None,
    chunk_size: int = DEFAULT_BACKFILL_CHUNK_SIZE,
    cancel_event: threading.Event | None = None,
    max_chunks: int | None = None,
) -> dict[str, Any]:
    """Wave 2 分块回填旧 dl302.db 3 表至主库；0-diff 校验通过后原子切主并归档 dl302.db.migrated.bak。"""
    eff_bind = bind or db_engine
    lp = legacy_path or resolve_legacy_dl302_db_path()
    eff_chunk = max(1, int(chunk_size or DEFAULT_BACKFILL_CHUNK_SIZE))

    with session_scope(bind=eff_bind) as db:
        st = get_migration_state(db)
        if str(st.get("state") or "") == "done":
            return {"ok": True, "state": "done", "skipped": True}
        if not (lp.is_file() and not lp.is_symlink()):
            set_migration_state(db, "done", reason="no_legacy_dl302_db")
            return {"ok": True, "state": "done", "skipped": True, "reason": "no_legacy_dl302_db"}
        set_migration_state(db, "in_progress")

    chunks_run = 0
    migrated = {"cas_hash_cache": 0, "dl302_cas_tasks": 0, "dl302_cas_task_items": 0}
    cursors = {"cas_hash_cache": 0, "dl302_cas_tasks": 0, "dl302_cas_task_items": 0}
    with session_scope(bind=eff_bind, auto_commit=False) as db:
        st = get_migration_state(db)
        saved_c = st.get("cursors") if isinstance(st.get("cursors"), dict) else {}
        for k in cursors:
            cursors[k] = int(saved_c.get(k) or 0)

    conn = _open_legacy_ro(lp)
    completed_all = True
    try:
        for tbl in ("cas_hash_cache", "dl302_cas_tasks", "dl302_cas_task_items"):
            if not _legacy_table_exists(conn, tbl):
                continue
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    completed_all = False
                    break
                if max_chunks is not None and chunks_run >= max_chunks:
                    completed_all = False
                    break
                rows = conn.execute(
                    f"SELECT * FROM {tbl} WHERE id > ? ORDER BY id ASC LIMIT ?",
                    (cursors[tbl], eff_chunk),
                ).fetchall()
                if not rows:
                    break
                with session_scope(bind=eff_bind) as db:
                    for r in rows:
                        d = dict(r)
                        if tbl == "cas_hash_cache":
                            upsert_cas_hash_primary(
                                db,
                                account_id=int(d.get("account_id") or 0),
                                file_id=str(d.get("file_id") or ""),
                                file_path=str(d.get("file_path") or ""),
                                file_size=int(d.get("size") or 0),
                                md5=str(d.get("md5") or ""),
                                sha1=str(d.get("sha1") or ""),
                                sha256=str(d.get("sha256") or ""),
                                pre_sha1=str(d.get("pre_sha1") or ""),
                                pre_md5=str(d.get("pre_md5") or ""),
                                slice_md5=str(d.get("slice_md5") or ""),
                                updated_at=str(d.get("updated_at") or ""),
                                preserve_newer=True,
                            )
                        elif tbl == "dl302_cas_tasks":
                            upsert_cas_task_primary(db, d, preserve_newer=True)
                        else:
                            upsert_cas_task_item_primary(db, d, preserve_newer=True)
                        cursors[tbl] = int(d.get("id") or cursors[tbl])
                        migrated[tbl] += 1
                    set_migration_state(db, "in_progress", cursors=dict(cursors))
                chunks_run += 1
            if not completed_all:
                break

        if not completed_all:
            return {
                "ok": True,
                "state": "in_progress",
                "chunks_run": chunks_run,
                "migrated": migrated,
                "cursors": cursors,
            }

        with session_scope(bind=eff_bind) as db:
            zero_diff_ok, diff_details = _verify_zero_diff(db, conn)
            if not zero_diff_ok:
                set_migration_state(db, "in_progress", cursors=dict(cursors), diff_error=diff_details)
                return {"ok": False, "state": "in_progress", "diff": diff_details}
            set_migration_state(db, "done", cursors=dict(cursors), verify=diff_details)
    finally:
        conn.close()

    archived_path = _archive_legacy_dl302_db(lp)
    return {
        "ok": True,
        "state": "done",
        "chunks_run": chunks_run,
        "migrated": migrated,
        "archived_path": archived_path,
        "verify": diff_details,
    }


def restore_or_cleanup_legacy_dl302_db(
    *, has_dl302_snapshot: bool, dl302_bytes: bytes | None,
    sqlite_target: Path | None = None, legacy_path: Path | None = None,
) -> bool:
    """R2-M3: 整库恢复兼容旧版（v2.62-v2.66）dl302.sqlite3 与新版（v3.0.0+）主库合并快照。"""
    import json as _json
    import tempfile

    lp = legacy_path or resolve_legacy_dl302_db_path()
    primary_done = False
    if sqlite_target is not None and sqlite_target.is_file():
        try:
            with sqlite3.connect(str(sqlite_target), timeout=5.0) as pconn:
                row = pconn.execute("SELECT config_value FROM system_configs WHERE config_key = ? LIMIT 1", (DL302_DB_MIGRATION_STATE_KEY,)).fetchone()
                if row and row[0]:
                    raw = str(row[0]).strip()
                    parsed = _json.loads(raw) if raw.startswith("{") else {"state": raw}
                    primary_done = str((parsed or {}).get("state") or "") == "done"
        except Exception as exc:
            logger.debug("check restored primary dl302 migration state skipped: %s", exc)

    if has_dl302_snapshot and dl302_bytes and not primary_done:
        lp.parent.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
        with tempfile.TemporaryDirectory() as tmpdir:
            src_p = Path(tmpdir) / "dl302_restore.sqlite3"
            src_p.write_bytes(dl302_bytes)  # media-fs-perm: allowed-private-data
            src_c, dst_c = sqlite3.connect(str(src_p)), sqlite3.connect(str(lp))
            try:
                src_c.backup(dst_c)
            finally:
                dst_c.close()
                src_c.close()
        for sidecar in ("-wal", "-shm", "-journal"):
            sp = Path(f"{lp}{sidecar}")
            if sp.exists() and not sp.is_symlink():
                sp.unlink(missing_ok=True)
        return True
    if not has_dl302_snapshot:
        for cand in (lp, Path(f"{lp}-wal"), Path(f"{lp}-shm"), Path(f"{lp}-journal")):
            if cand.exists() and not cand.is_symlink():
                cand.unlink(missing_ok=True)
    return False
