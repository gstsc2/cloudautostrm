"""v2.40.0: 媒体库四层状态（云盘 / lsdir_cache / 本地 STRM / Emby·Plex·飞牛）统一联动钩子。

解决正向同步断层：
- 文件管理（重命名/删除）、整理记录（手动整理/三档删除）、追剧直接转存至媒体库后，
  统一异步触发：清理失效 StrmScrapeItem 索引 → 增量更新/清理 .strm → 通知 Emby/Plex/飞牛定向刷库。
- 严格通过 background_job_manager + 独立短会话异步执行，不阻塞 HTTP 响应与 SQLite 写锁。
"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import nullcontext
import logging
import os
from pathlib import Path, PurePosixPath
import posixpath
import stat
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models.strm_scrape import StrmScrapeItem
from app.services.dl302_strm import load_effective_strm_config

if TYPE_CHECKING:
    from app.services.post_ingest_pipeline import PostIngestRequest

logger = logging.getLogger(__name__)


def resolve_strm_root_dir(db: Session) -> Path:
    """统一读取有效 STRM 根目录（经 validate_strm_root_path 二次安全防线校验）。"""
    from app.core.net_safety import validate_strm_root_path

    try:
        cfg = load_effective_strm_config(db, create_if_missing=False)
        raw = str(cfg.get("strm_root_dir") or cfg.get("output_dir") or "/strm").strip() or "/strm"
        validate_strm_root_path(raw)
        return Path(raw)
    except ValueError as exc:
        logger.warning("resolve_strm_root_dir 拦截非法目录并回退 /strm: %s", exc)
        return Path("/strm")
    except Exception as exc:
        logger.debug("resolve_strm_root_dir fallback /strm: %s", exc)
        return Path("/strm")


def _scrape_rows(db: Session, candidates: Iterable[str] | None):
    stmt = select(StrmScrapeItem.id, StrmScrapeItem.rel_path)
    if candidates is None:
        yield from db.execute(stmt.execution_options(yield_per=500))
        return
    if isinstance(candidates, (str, bytes)):
        return
    paths = sorted({p for p in candidates if isinstance(p, str) and p.strip()
                    and not Path(p).anchor and ".." not in Path(p).parts})
    for i in range(0, len(paths), 500):
        batch = set(paths[i:i + 500])
        for row in db.execute(stmt.where(StrmScrapeItem.rel_path.in_(batch))):
            if row.rel_path in batch:  # MySQL 不区分大小写时仍须精确命中。
                yield row


def prune_dead_strm_scrape_items(
    db: Session, *, strm_root: Path | None = None,
    candidate_rel_paths: Iterable[str] | None = None, force: bool = False,
) -> int:
    """仅清理确认缺失的索引。force 只允许绕过全量缺失比例限制。"""
    root = Path(strm_root) if strm_root is not None else resolve_strm_root_dir(db)
    full_scan = candidate_rel_paths is None
    if not root.is_dir():
        return 0

    dead_ids: list[int] = []
    total = 0
    try:
        if full_scan and next(root.iterdir(), None) is None:
            logger.warning("STRM 根目录为空，可能已断开挂载，跳过索引清理")
            return 0

        for item_id, rel_path in _scrape_rows(db, candidate_rel_paths):
            total += 1
            rel = Path(str(rel_path or "").strip().lstrip("/"))
            if not rel.parts or rel.anchor or ".." in rel.parts:
                continue
            try:
                exists = stat.S_ISREG((root / rel).stat().st_mode)
            except (FileNotFoundError, NotADirectoryError):
                exists = False
            if not exists:
                dead_ids.append(item_id)
        if full_scan and dead_ids and next(root.iterdir(), None) is None:
            logger.warning("扫描期间 STRM 根目录变为空，跳过索引清理")
            return 0
    except OSError as exc:
        logger.warning("无法确认 STRM 挂载状态，跳过索引清理（错误号 %s）", exc.errno)
        return 0

    if full_scan and not force and total >= 20 and len(dead_ids) > total * 0.20:
        logger.warning("STRM 文件缺失比例超过 20%%（%d/%d），跳过索引清理", len(dead_ids), total)
        return 0

    deleted = 0
    for i in range(0, len(dead_ids), 500):
        res = db.execute(delete(StrmScrapeItem).where(StrmScrapeItem.id.in_(dead_ids[i:i + 500])))
        deleted += res.rowcount
    return deleted


def _directory_hits(db: Session, account_id: int, path: str) -> Iterable[str]:
    """Expand a truncated directory preview only within its account and mapped manifest prefix."""
    from app.models.drive_account import DriveAccount
    from app.models.strm_manifest_entry import StrmManifestEntry as Entry
    from app.services import dl302_strm as strm
    from app.services.dl302_settings import extract_strm_preserve_scan_root
    from app.services.dl302_strm_parts import manifest_store
    from app.services.dl302_strm_parts.flat_guard import flat_other_replica_exists
    from app.services.dl302_strm_parts.incremental_ops import _ext_allowed
    from app.services.dl302_strm_parts.streaming_writer import scope_scan_output

    account = db.get(DriveAccount, account_id)
    if account is None:
        return
    cfg = load_effective_strm_config(db, create_if_missing=False)
    root = Path(cfg["strm_root_dir"])
    mode = cfg["strm_mode"]
    flat = mode == "auto" or cfg["strm_layout"] == "flat"
    subdir = strm.extract_dl302_strm_output_subdir(account)
    prefixes: set[str] = set()
    for src in strm.list_account_strm_sources(cfg, account, include_staging=False):
        rel = strm._to_relative_media_path(path, src.scan_base_path)
        if not rel or not rel.strip("/") or strm.is_staging_path(path) or strm._is_internal_legacy_casx_path(path):
            continue
        scoped = scope_scan_output(subdir, src.scan_base_path, rel, extract_strm_preserve_scan_root(account))
        if not flat:
            name = strm._sanitize_path_segment(str(account.name or "").strip() or f"account-{account_id}")
            scoped = strm._join_relative_output(name, scoped)
        prefixes.add("/".join(strm._safe_strm_path_parts(scoped.strip("/").split("/"))) + "/")
    for prefix in prefixes:
        stmt = select(manifest_store.effective_manifest_rel_path(Entry)).where(
            Entry.root_key == manifest_store.compute_strm_root_key(root), Entry.mode == mode,
            (Entry.account_id == account_id) | Entry.account_id.is_(None),
            manifest_store.effective_manifest_rel_path(Entry).startswith(prefix, autoescape=True),
        )
        paths = db.scalars(stmt).all()
        if manifest_store.is_legacy_manifest_pending_migration(root, mode):
            paths.extend(strm._load_manifest(root / f"{strm._MANIFEST_PREFIX}{mode}.json"))
        for candidate in paths:
            if candidate.startswith(prefix) and not (flat and flat_other_replica_exists(
                db, account=account, config=cfg, output_subdir=subdir,
                rel_strm_path=candidate, ext_allowed_fn=_ext_allowed,
            )):
                yield candidate


def preview_cloud_strm_paths(db: Session, account_id: int, items: list[dict[str, Any]]) -> list[str]:
    """Preview accepts 50 sample paths. Batch files separately from potentially large directories."""
    from app.services.core_client import preview_strm_hits_for_cloud_targets

    if not account_id or not items:
        return []
    files = [item for item in items if not item.get("is_dir")]
    batches = [files[i:i + 50] for i in range(0, len(files), 50)]
    batches.extend([item] for item in items if item.get("is_dir"))
    hits: list[str] = []
    try:
        for batch in batches:
            result = preview_strm_hits_for_cloud_targets(db, account_id=account_id, items=batch)
            sample = result.get("strm_rel_paths") or []
            hits.extend(sample)
            if batch[0].get("is_dir") and int(result.get("strm_file_count") or 0) > len(sample):
                hits.extend(_directory_hits(db, account_id, batch[0]["path"]))
    except Exception as exc:
        logger.warning("Cloud STRM preview failed account=%s: %s", account_id, exc)
    return list(dict.fromkeys(hits))


def _prepare_refresh_paths(db: Session, req: PostIngestRequest) -> None:
    def mapped(paths: list[str]) -> list[str]:
        from app.services.media_parser.types import VIDEO_EXTS_WITH_CAS

        items = [{"path": p, "is_dir": PurePosixPath(p).suffix.lower() not in VIDEO_EXTS_WITH_CAS} for p in paths]
        return preview_cloud_strm_paths(db, int(req.account_id or 0), items)

    if req.storage_kind == "cloud" and not req.want_strm:
        # PostIngest otherwise falls back to refresh_all_enabled with the original cloud paths.
        changed, removed = req.changed_paths, req.removed_paths
        req.changed_paths, req.removed_paths = [], []
        if req.want_media_refresh:
            req.changed_dirs = sorted(set(req.changed_dirs) | ({posixpath.dirname(p) for p in mapped(changed)} - {""}))
            if not req.removed_strm_paths:
                req.removed_strm_paths = mapped(removed)
    if req.removed_strm_paths:
        root = str(load_effective_strm_config(db).get("strm_root_dir") or "/strm").replace("\\", "/").rstrip("/")
        paths = set()
        for raw in req.removed_strm_paths:
            rel = str(raw).strip().replace("\\", "/").removeprefix(root + "/")
            if rel.lower().endswith(".strm") and not Path(rel).anchor and ".." not in PurePosixPath(rel).parts:
                paths.add(rel)
        req.removed_strm_paths = sorted(paths)
        req.removed_dirs = sorted({posixpath.dirname(p) for p in paths} - {""})


def sync_after_storage_mutation(
    db: Session | None = None,
    *,
    storage_kind: str,
    account_id: int | None = None,
    touched_paths: list[str] | None = None,
    removed_paths: list[str] | None = None,
    removed_strm_paths: list[str] | None = None,
    changed_strm_paths: list[str] | None = None,
    trigger: str = "storage_mutation",
    rebuild_strm: bool = True,
    refresh_media: bool = True,
    run_sync: bool = False,
    allow_in_pytest: bool = False,
) -> dict[str, Any]:
    """存储变更后（重命名/移动/删除/直入媒体库）统一汇入 PostIngestPipeline 联动 STRM、伴随镜像、NFO 与 Emby 单次刷库。

    支持 `db=None`（短会话改造路由调用）：仅在需要清理失效刮削索引或同步执行时内部自开短 `session_scope()`。
    """
    from app.db.session import session_scope
    from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

    clean_paths = [str(p or "").strip() for p in (touched_paths or []) if str(p or "").strip()]
    # Older short-session routes only provide touched_paths for deletion.
    if removed_paths is None and trigger.replace(":", ".").startswith(("file_manager.delete", "organize_records.delete")):
        removed_paths, clean_paths = clean_paths, []

    # 先轻量清理失效刮削索引，确保立即刷新刮削页不残留死条
    candidates = list(removed_strm_paths or []) + list(changed_strm_paths or [])
    pruned_now = 0
    if db is not None:
        pruned_now = prune_dead_strm_scrape_items(db, candidate_rel_paths=candidates)
        if pruned_now > 0:
            db.flush()
    elif not run_sync:
        try:
            with session_scope() as short_db:
                pruned_now = prune_dead_strm_scrape_items(short_db, candidate_rel_paths=candidates)
        except Exception as exc:
            logger.debug("sync_after_storage_mutation inline prune skipped: %s", exc)
            pruned_now = 0

    req = PostIngestRequest(
        account_id=account_id,
        storage_kind=storage_kind,
        changed_paths=clean_paths,
        removed_paths=[str(p).strip() for p in removed_paths or [] if p and str(p).strip()],
        removed_strm_paths=list(removed_strm_paths or []),
        changed_strm_paths=list(changed_strm_paths or []),
        changed_dirs=sorted({posixpath.dirname(p) for p in changed_strm_paths or []} - {""}),
        trigger=trigger,
        want_strm=bool(rebuild_strm),
        want_sidecar=bool(rebuild_strm),
        want_nfo=bool(rebuild_strm),
        want_media_refresh=bool(refresh_media),
        want_cas=False,
        want_prewarm=bool(rebuild_strm),
    )
    if req.storage_kind == "cloud" and req.want_strm:
        # Rebuild supplies confirmed unlinks. A skipped rebuild must not replay removals as Created.
        req.removed_paths = []
    if req.removed_strm_paths or (storage_kind == "cloud" and not rebuild_strm):
        with nullcontext(db) if db is not None else session_scope() as mapping_db:
            _prepare_refresh_paths(mapping_db, req)
        if not rebuild_strm and storage_kind == "cloud" and not (req.changed_dirs or req.removed_strm_paths):
            return {"ok": True, "queued": False, "scrape_pruned": pruned_now, "trigger": trigger, "skipped": True}

    if run_sync:
        if db is not None:
            res = post_ingest_pipeline.run_sync(req, db=db)
        else:
            with session_scope() as short_db:
                pruned_now = prune_dead_strm_scrape_items(short_db, candidate_rel_paths=candidates)
                res = post_ingest_pipeline.run_sync(req, db=short_db)
        res["scrape_pruned"] = int(res.get("scrape_pruned") or 0) + pruned_now
        return res

    # 单测环境默认不启后台异步线程访问外部网络，避免干扰隔离内存库（测试真实 submit 分支时传 allow_in_pytest=True）
    if os.getenv("PYTEST_CURRENT_TEST") and not allow_in_pytest:
        return {"ok": True, "queued": False, "scrape_pruned": pruned_now, "trigger": trigger}

    try:
        enq = post_ingest_pipeline.enqueue(req)
        if not isinstance(enq, dict) or enq.get("ok") is False or not enq.get("queued"):
            err_msg = str((enq or {}).get("error") or (enq or {}).get("reason") or "post_ingest enqueue rejected")
            return {
                "ok": False,
                "queued": False,
                "error": err_msg[:200],
                "scrape_pruned": pruned_now,
            }
        job_id = str(enq.get("key") or "")
        return {"ok": True, "queued": True, "job_id": job_id, "scrape_pruned": pruned_now}
    except Exception as exc:
        logger.warning("sync_after_storage_mutation submit failed (%s): %s", trigger, exc)
        return {
            "ok": False,
            "queued": False,
            "error": str(exc)[:200],
            "scrape_pruned": pruned_now,
        }


__all__ = [
    "prune_dead_strm_scrape_items",
    "resolve_strm_root_dir",
    "sync_after_storage_mutation",
]
