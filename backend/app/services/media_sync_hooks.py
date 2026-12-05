"""v2.40.0: 媒体库四层状态（云盘 / lsdir_cache / 本地 STRM / Emby·Plex·飞牛）统一联动钩子。

解决正向同步断层：
- 文件管理（重命名/删除）、整理记录（手动整理/三档删除）、追剧直接转存至媒体库后，
  统一异步触发：清理失效 StrmScrapeItem 索引 → 增量更新/清理 .strm → 通知 Emby/Plex/飞牛定向刷库。
- 严格通过 background_job_manager + 独立短会话异步执行，不阻塞 HTTP 响应与 SQLite 写锁。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db.session import session_scope
from app.models.strm_scrape import StrmScrapeItem
from app.services.background_jobs import background_job_manager
from app.services.dl302_strm import load_effective_strm_config, maybe_auto_generate_dl302_strm
from app.services.media_post.refresh import refresh_all_enabled

logger = logging.getLogger(__name__)


def resolve_strm_root_dir(db: Session) -> Path:
    """统一读取有效 STRM 根目录（经 validate_strm_root_path 二次安全防线校验）。"""
    from app.core.net_safety import validate_strm_root_path

    try:
        cfg = load_effective_strm_config(db)
        raw = str(cfg.get("strm_root_dir") or cfg.get("output_dir") or "/strm").strip() or "/strm"
        validate_strm_root_path(raw)
        return Path(raw)
    except ValueError as exc:
        logger.warning("resolve_strm_root_dir 拦截非法目录并回退 /strm: %s", exc)
        return Path("/strm")
    except Exception as exc:
        logger.debug("resolve_strm_root_dir fallback /strm: %s", exc)
        return Path("/strm")


def prune_dead_strm_scrape_items(db: Session, *, strm_root: Path | None = None) -> int:
    """剔除本地 .strm 文件已不存在的 StrmScrapeItem 刮削索引行。"""
    root = strm_root or resolve_strm_root_dir(db)
    if not root.exists() or not root.is_dir():
        return 0
    rows = db.execute(select(StrmScrapeItem.id, StrmScrapeItem.rel_path)).all()
    dead_ids: list[int] = []
    for item_id, rel_path in rows:
        rel = str(rel_path or "").strip().lstrip("/")
        if not rel:
            dead_ids.append(int(item_id))
            continue
        if not (root / rel).is_file():
            dead_ids.append(int(item_id))
    if not dead_ids:
        return 0
    res = db.execute(delete(StrmScrapeItem).where(StrmScrapeItem.id.in_(dead_ids)))
    return int(res.rowcount or len(dead_ids))


def _derive_refresh_dirs(touched_paths: list[str] | None) -> list[str]:
    dirs: list[str] = []
    seen: set[str] = set()
    for raw in touched_paths or []:
        p = str(raw or "").strip().replace("\\", "/").rstrip("/")
        if not p:
            continue
        # 若路径带扩展名（文件），取父目录用于媒体库定向刷库
        base = p.rsplit("/", 1)[-1]
        cand = p.rsplit("/", 1)[0] if ("." in base and "/" in p) else p
        cand = cand or "/"
        if cand not in seen:
            seen.add(cand)
            dirs.append(cand)
    return dirs[:20]


def _run_sync_pipeline(
    db: Session,
    *,
    storage_kind: str,
    account_id: int | None,
    touched_paths: list[str],
    trigger: str,
    rebuild_strm: bool,
    refresh_media: bool,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": True,
        "trigger": trigger,
        "strm_rebuilt": False,
        "scrape_pruned": 0,
        "media_refreshed": False,
    }
    if rebuild_strm and storage_kind == "cloud":
        try:
            cfg = load_effective_strm_config(db)
            if bool(cfg.get("strm_enabled")) and str(cfg.get("strm_prefix_url") or "").strip():
                # v2.41.4 P0-4: 云端移动/回滚后 lsdir_cache 已被失效，必须先定向回刷变动目录再重建 STRM，
                # 否则旧 .strm 被删、新目录不在缓存里也生成不出新 .strm
                if account_id and touched_paths:
                    refresh_dirs = _derive_refresh_dirs(touched_paths)
                    if refresh_dirs:
                        try:
                            from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths

                            for rdir in refresh_dirs[:6]:
                                refresh_drive_account_lsdir_paths(
                                    int(account_id),
                                    savepath=rdir,
                                    source=f"{trigger}.pre_strm_refresh",
                                    recursive_savepath=False,
                                    allow_static_path_rescan=True,
                                    wait_if_busy=True,
                                    max_wait_seconds=30.0,
                                    trigger_strm=False,
                                )
                        except Exception as ref_exc:
                            logger.warning(
                                "media_sync_hooks pre-strm lsdir refresh failed trigger=%s account_id=%s: %s",
                                trigger,
                                account_id,
                                ref_exc,
                            )
                res = maybe_auto_generate_dl302_strm(db, source=trigger)
                out["strm_rebuilt"] = bool((res or {}).get("ok", True))
        except Exception as exc:
            logger.warning("media_sync_hooks rebuild strm failed trigger=%s account_id=%s: %s", trigger, account_id, exc)
            out["strm_error"] = str(exc)[:200]

    try:
        pruned = prune_dead_strm_scrape_items(db)
        out["scrape_pruned"] = pruned
        if pruned > 0:
            db.commit()
    except Exception as exc:
        logger.debug("media_sync_hooks prune scrape index failed: %s", exc)

    if refresh_media:
        try:
            dirs = _derive_refresh_dirs(touched_paths)
            ref_res = refresh_all_enabled(db, paths=dirs or None, trigger=trigger)
            out["media_refreshed"] = bool((ref_res or {}).get("ok"))
            db.commit()
        except Exception as exc:
            logger.warning("media_sync_hooks refresh media failed trigger=%s: %s", trigger, exc)
            out["media_error"] = str(exc)[:200]

    return out


def sync_after_storage_mutation(
    db: Session,
    *,
    storage_kind: str,
    account_id: int | None = None,
    touched_paths: list[str] | None = None,
    trigger: str = "storage_mutation",
    rebuild_strm: bool = True,
    refresh_media: bool = True,
    run_sync: bool = False,
    allow_in_pytest: bool = False,
) -> dict[str, Any]:
    """存储变更后（重命名/移动/删除/直入媒体库）统一联动 STRM、刮削索引与 Emby 刷库。

    注意：调用方应在主事务 `db.commit()` 完成后再触发本函数，避免后台线程读到未提交快照或撞 SQLite 写锁。
    """
    clean_paths = [str(p or "").strip() for p in (touched_paths or []) if str(p or "").strip()]

    # 先在当前会话轻量清理失效刮削索引，确保立即刷新刮削页不残留死条
    pruned_now = 0
    try:
        pruned_now = prune_dead_strm_scrape_items(db)
        if pruned_now > 0 and not run_sync:
            db.commit()
    except Exception as exc:
        logger.debug("sync_after_storage_mutation inline prune skipped: %s", exc)

    if run_sync:
        res = _run_sync_pipeline(
            db,
            storage_kind=storage_kind,
            account_id=account_id,
            touched_paths=clean_paths,
            trigger=trigger,
            rebuild_strm=rebuild_strm,
            refresh_media=refresh_media,
        )
        res["scrape_pruned"] = int(res.get("scrape_pruned") or 0) + pruned_now
        return res

    # 单测环境默认不启后台异步线程访问外部网络，避免干扰隔离内存库（测试真实 submit 分支时传 allow_in_pytest=True）
    if os.getenv("PYTEST_CURRENT_TEST") and not allow_in_pytest:
        return {"ok": True, "queued": False, "scrape_pruned": pruned_now, "trigger": trigger}

    bind = db.get_bind()

    def _job(_ctx: Any) -> dict[str, Any]:
        with session_scope(bind=bind, auto_commit=False) as wdb:
            return _run_sync_pipeline(
                wdb,
                storage_kind=storage_kind,
                account_id=account_id,
                touched_paths=clean_paths,
                trigger=trigger,
                rebuild_strm=rebuild_strm,
                refresh_media=refresh_media,
            )

    try:
        snap = background_job_manager.submit(
            "media_sync_hook",
            _job,
            name=f"媒体状态同步:{trigger}",
            max_concurrency=1,
        )
        job_id = str((snap or {}).get("job_id") or "")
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
