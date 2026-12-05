"""v2.26.0 / A 方案：作品级删除管线（网盘 ↔ `.strm` ↔ 刮削产物 ↔ 容器记录 ↔ Emby）。

背景（用户 2026-11-30 提出）：
- 在 Emby 里删条目，`.strm` 还在本地 → 下一次工作流会把它重新扫回 Emby（「删了又复活」）；
- 云盘上的源文件永远不会被删，容器里的监控/缓存/识别记录也全留着。

本管线按「一次调用、五层清干净」执行：

1. **网盘**：调 `drive_trash.trash_drive_files()`，按驱动语义安全删除——
   夸克/UC/115 进网盘回收站；天翼（permanent）默认走软删除进 `/_回收/<日期>/…`（30 天可还原），
   只有显式 `permanent=True` 才真删。
2. **缓存**：定向刷新该账号的 lsdir 缓存（只刷新受影响目录的父级）。
3. **`.strm`**：`rebuild_dl302_strm()` 全量重建 + 孤儿 prune（R2-52 机制）。
4. **刮削产物**：把该作品目录下的 `.nfo` / `poster.jpg` / `-thumb.jpg` / `-mediainfo.json` 一并清掉，
   并删除空目录。
5. **容器记录**：清 `drive_account_lsdir_cache` 里该作品下的行、`monitor_file_records` 里对应的指纹记录。
6. **Emby**：触发该作品路径的库刷新（Emby 自行移除条目与元数据）。

安全红线（写进实现）：
- 只允许作品级路径（至少两级，如 `/媒体库/电视剧/综艺/后会友期 (2026)`），拒绝根目录、`/_回收`、账户根；
- `dry_run` 默认 True，预览给「将删多少文件/多大体积/将清多少条记录」；
- 任何一步失败都写 `operation_logs`，不静默；网盘删除失败立即中止，后续步骤不做；
- 幂等：作品已不存在时返回 `already_absent=True`，不报错。
"""

from __future__ import annotations

import logging
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_post import ExternalMediaTarget
from app.models.monitor_file_record import MonitorFileRecord
from app.services import drive_trash, operation_logs
from app.services.account_resolver import resolve_write_adapter
from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
from app.services.dl302_strm import load_effective_strm_config, rebuild_dl302_strm
from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths
from app.services.media_post import refresh as media_refresh

logger = logging.getLogger(__name__)

PROTECTED_SEGMENTS = {"/", "/_回收", "/.", "/.."}
SIDECAR_SUFFIXES = (".nfo", ".jpg", ".jpeg", ".png", "-mediainfo.json", ".mediainfo.json")
VIDEO_EXTS = {
    ".mp4", ".mkv", ".mov", ".m4v", ".avi", ".ts", ".rmvb", ".flv", ".wmv",
    ".webm", ".mpg", ".mpeg", ".iso", ".strm", ".m2ts", ".vob", ".mts",
}


def detect_scope(path: str) -> str:
    """`work` = 整部作品（目录）；`episode` = 单集/单文件（最后一节是视频文件）。"""
    last = _norm(path).rsplit("/", 1)[-1]
    return "episode" if Path(last).suffix.lower() in VIDEO_EXTS else "work"


def _norm(path: str) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    if not text.startswith("/"):
        text = "/" + text
    return text.rstrip("/") or "/"


def _validate_work_path(work_path: str) -> str:
    p = _norm(work_path)
    if p in PROTECTED_SEGMENTS or p.startswith("/_回收"):
        raise bad_request("LIBRARY_DELETE_PROTECTED_PATH", f"安全限制：不允许删除受保护路径 {p}")
    parts = [x for x in p.split("/") if x]
    if "_回收" in parts:
        raise bad_request("LIBRARY_DELETE_PROTECTED_PATH", f"安全限制：不允许删除软删除隔离区内的路径 {p}")
    if detect_scope(p) == "episode":
        if len(parts) < 3:
            raise bad_request(
                "LIBRARY_DELETE_INVALID_PATH",
                f"单集路径至少三级（如 /媒体库/电视剧/未分类/作品名/Season 01/x.mkv），收到 {p}",
            )
    elif len(parts) < 2:
        raise bad_request(
            "LIBRARY_DELETE_INVALID_PATH",
            f"只支持作品级路径（至少两级，如 /媒体库/电视剧/未分类/作品名）或单集路径，收到 {p}",
        )
    return p


def _cache_stats(db: Session, account_id: int, work_path: str) -> tuple[int, int, str]:
    """返回 (文件数, 总字节, fid)。单集口径只匹配这一行；作品口径匹配整棵子树。"""
    if detect_scope(work_path) == "episode":
        row = db.execute(
            select(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.is_dir.is_(False),
                DriveAccountLsdirCache.full_path == work_path,
            )
        ).scalars().first()
        if row is None:
            return 0, 0, ""
        return 1, int(getattr(row, "size", 0) or 0), str(getattr(row, "fid", "") or "")
    prefix = work_path.rstrip("/") + "/"
    rows = db.execute(
        select(func.count(), func.coalesce(func.sum(DriveAccountLsdirCache.size), 0)).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.is_dir.is_(False),
            (DriveAccountLsdirCache.full_path == work_path)
            | (DriveAccountLsdirCache.full_path.like(prefix + "%")),
        )
    ).one()
    return int(rows[0] or 0), int(rows[1] or 0), ""


def _find_strm_dirs(root: Path, work_path: str) -> list[Path]:
    """按「作品目录名」在 strm 根下找对应目录（不依赖各账号的缓存基路径差异）。"""
    if not root.exists():
        return []
    # 用「父目录 + 作品名」两段做定位。URL 里可能是 percent-encoded 也可能不是
    # （中文原样保留、空格 %20、`&` %26 混着出现），所以两边都解码后再比。
    needles = [seg for seg in work_path.strip("/").split("/")[-2:] if seg]
    if not needles:
        return []
    hits: list[Path] = []
    try:
        for p in root.rglob("*.strm"):
            if not p.is_file():
                continue
            try:
                first = p.read_text(encoding="utf-8", errors="ignore").splitlines()[0]
            except (OSError, IndexError) as exc:
                logger.warning("读取 STRM 首行失败 path=%s err=%s", p, exc)
                continue
            if all(n in unquote(first) for n in needles):
                parent = p.parent
                if parent not in hits:
                    hits.append(parent)
    except OSError as exc:  # pragma: no cover - 目录不可读时只记日志
        logger.warning("扫描 STRM 目录失败 root=%s err=%s", root, exc)
    return hits


def _find_strm_files(root: Path, file_path: str) -> list[Path]:
    """单集口径：按「视频文件名」找对应的 `.strm`（URL 末段就是文件名）。"""
    if not root.exists():
        return []
    name = _norm(file_path).rsplit("/", 1)[-1]
    if not name:
        return []
    hits: list[Path] = []
    try:
        for p in root.rglob("*.strm"):
            if not p.is_file():
                continue
            try:
                first = p.read_text(encoding="utf-8", errors="ignore").splitlines()[0]
            except (OSError, IndexError) as exc:
                logger.warning("读取 STRM 首行失败 path=%s err=%s", p, exc)
                continue
            if unquote(first).rstrip("/").endswith("/" + name):
                hits.append(p)
    except OSError as exc:  # pragma: no cover
        logger.warning("扫描 STRM 目录失败 root=%s err=%s", root, exc)
    return hits


def _cleanup_episode_sidecars(strm_files: list[Path]) -> dict[str, int]:
    """只清这一集的 `.strm` 与同名前缀产物（R2-161 含 `-poster.jpg`/`-thumb.jpg`/`-mediainfo.json`），绝不碰同目录其它集。"""
    removed_files = 0
    removed_dirs = 0
    dirs: set[Path] = set()
    seen_targets: set[Path] = set()
    for f in strm_files:
        stem = f.stem
        candidates: list[Path] = [f]
        if f.parent.exists():
            dot_prefix = f"{stem}."
            dash_prefix = f"{stem}-"
            try:
                for sibling in sorted(f.parent.iterdir()):
                    if sibling == f or not sibling.is_file():
                        continue
                    if sibling.suffix.lower() in VIDEO_EXTS:
                        continue
                    name = sibling.name
                    if name.startswith(dot_prefix) or name.startswith(dash_prefix):
                        candidates.append(sibling)
            except OSError as exc:
                logger.warning("扫描单集产物目录失败 dir=%s err=%s", f.parent, exc)
        for path in candidates:
            if path in seen_targets or not path.is_file():
                continue
            seen_targets.add(path)
            try:
                path.unlink()
                removed_files += 1
            except OSError as exc:
                logger.warning("删除单集产物失败 path=%s err=%s", path, exc)
        dirs.add(f.parent)
    emptied: list[Path] = []
    for d in dirs:
        try:
            if d.exists() and not any(d.iterdir()):
                d.rmdir()
                removed_dirs += 1
                emptied.append(d)
        except OSError as exc:
            logger.warning("清理空目录失败 dir=%s err=%s", d, exc)
    if emptied:  # 单集删掉后整季空了 → 顺手清作品目录这一层
        extra = _cleanup_work_level(emptied)
        removed_files += extra["removed_files"]
        removed_dirs += extra["removed_dirs"]
    return {"removed_files": removed_files, "removed_dirs": removed_dirs}


def _cleanup_work_level(season_dirs: list[Path]) -> dict[str, int]:
    """季目录清完后，再清「作品目录」这一层的产物（poster/fanart/tvshow.nfo…），空了就删。"""
    removed_files = 0
    removed_dirs = 0
    for work_dir in {d.parent for d in season_dirs}:
        if not work_dir.exists():
            continue
        for p in sorted(work_dir.iterdir()):
            if not p.is_file():
                continue
            if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".nfo", ".json"} or p.name.lower().endswith(
                SIDECAR_SUFFIXES
            ):
                try:
                    p.unlink()
                    removed_files += 1
                except OSError as exc:
                    logger.warning("删除作品级产物失败 path=%s err=%s", p, exc)
        try:
            if not any(work_dir.iterdir()):
                work_dir.rmdir()
                removed_dirs += 1
        except OSError as exc:
            logger.warning("清理作品空目录失败 dir=%s err=%s", work_dir, exc)
    return {"removed_files": removed_files, "removed_dirs": removed_dirs}


def _cleanup_sidecars(dirs: list[Path]) -> dict[str, int]:
    removed_files = 0
    removed_dirs = 0
    for d in dirs:
        if not d.exists():
            continue
        for p in sorted(d.iterdir()):
            if not p.is_file():
                continue
            if p.suffix == ".strm":
                continue
            if p.name.lower().endswith(SIDECAR_SUFFIXES) or p.suffix.lower() in {".jpg", ".nfo", ".png", ".json"}:
                try:
                    p.unlink()
                    removed_files += 1
                except OSError as exc:
                    logger.warning("删除刮削产物失败 path=%s err=%s", p, exc)
        try:
            if not any(d.iterdir()):
                d.rmdir()
                removed_dirs += 1
        except OSError as exc:
            logger.warning("清理空目录失败 dir=%s err=%s", d, exc)
    return {"removed_files": removed_files, "removed_dirs": removed_dirs}


def _cleanup_db_rows(
    db: Session, account_id: int, work_path: str, work_name: str, fid: str = ""
) -> dict[str, int]:
    if detect_scope(work_path) == "episode":
        cache_res = db.execute(
            delete(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.full_path == work_path,
            )
        )
        rec_res = (
            db.execute(delete(MonitorFileRecord).where(MonitorFileRecord.fid == fid))
            if fid
            else None
        )
        db.commit()
        return {
            "cache_rows": int(getattr(cache_res, "rowcount", 0) or 0),
            "record_rows": int(getattr(rec_res, "rowcount", 0) or 0) if rec_res is not None else 0,
        }
    prefix = work_path.rstrip("/") + "/"
    cache_res = db.execute(
        delete(DriveAccountLsdirCache).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            (DriveAccountLsdirCache.full_path == work_path)
            | (DriveAccountLsdirCache.full_path.like(prefix + "%")),
        )
    )
    rec_res = db.execute(
        delete(MonitorFileRecord).where(
            (MonitorFileRecord.dest_path.like(prefix + "%"))
            | (MonitorFileRecord.parent_rel.like("%" + work_name + "%"))
        )
    )
    db.commit()
    return {
        "cache_rows": int(getattr(cache_res, "rowcount", 0) or 0),
        "record_rows": int(getattr(rec_res, "rowcount", 0) or 0),
    }


def _refresh_emby(db: Session, work_path: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    targets = db.execute(select(ExternalMediaTarget).where(ExternalMediaTarget.enabled.is_(True))).scalars().all()
    for target in targets:
        try:
            outcome = media_refresh.refresh_target(db, target, trigger="library_delete")
        except Exception as exc:  # pragma: no cover - 外部库异常不影响删除结果
            logger.warning("刷新外部媒体库失败 target=%s err=%s", getattr(target, "id", None), exc)
            outcome = {"ok": False, "message": str(exc)}
        results.append(
            {
                "target_id": int(getattr(target, "id", 0) or 0),
                "name": str(getattr(target, "name", "") or ""),
                "ok": bool(outcome.get("ok")),
                "message": str(outcome.get("message") or "")[:200],
            }
        )
    return results


def delete_work(
    db: Session,
    *,
    work_path: str,
    account_name: str = "",
    dry_run: bool = True,
    permanent: bool = False,
    refresh_emby: bool = True,
    deleted_by: str = "",
    trigger: str = "api",
) -> dict[str, Any]:
    """作品级 / 单集级删除。dry_run 只预览；真删按「网盘 → 缓存 → STRM → 产物 → 记录 → Emby」顺序执行。"""
    path = _validate_work_path(work_path)
    scope = detect_scope(path)
    adapter, resolved_account = resolve_write_adapter(db, account_name)
    account = db.execute(select(DriveAccount).where(DriveAccount.name == resolved_account)).scalars().first()
    account_id = int(getattr(account, "id", 0) or 0)
    account_label = str(getattr(account, "display_name", "") or resolved_account)
    work_name = path.strip("/").split("/")[-1]

    if account_id:
        cache_files, cache_bytes, cache_fid = _cache_stats(db, account_id, path)
    else:
        cache_files, cache_bytes, cache_fid = 0, 0, ""
    strm_cfg = load_effective_strm_config(db)
    strm_root = Path(str(strm_cfg.get("strm_root_dir") or "/strm"))
    if scope == "episode":
        strm_dirs: list[Path] = []
        strm_files = _find_strm_files(strm_root, path)
    else:
        strm_dirs = _find_strm_dirs(strm_root, path)
        strm_files = [p for d in strm_dirs for p in d.rglob("*.strm") if p.is_file()]

    preview = {
        "work_path": path,
        "scope": scope,
        "account_name": resolved_account,
        "account_label": account_label,
        "drive_type": str(getattr(adapter, "drive_type", "") or getattr(account, "drive_type", "") or ""),
        "delete_semantics": drive_trash.get_adapter_delete_semantics(
            adapter, str(getattr(account, "drive_type", "") or "")
        ),
        "cache_files": cache_files,
        "cache_bytes": cache_bytes,
        "strm_dirs": [str(d) for d in strm_dirs],
        "strm_files": len(strm_files),
        "permanent": bool(permanent),
    }

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "already_absent": cache_files == 0 and not strm_files,
            **preview,
            "message": (
                f"预览：将从「{account_label}」删除 {cache_files} 个文件（{cache_bytes / 1024 ** 3:.2f} GiB），"
                + (
                    f"清理 {len(strm_files)} 个 .strm 与同名前缀刮削产物（单集口径，不动同目录其它集）；"
                    if scope == "episode"
                    else f"清理 {len(strm_files)} 个 .strm 与 {len(strm_dirs)} 个刮削目录（整部作品口径）；"
                )
                + ("网盘侧走永久删除（不可恢复）" if permanent else "网盘侧优先进回收站/软删除目录（可还原）")
            ),
        }

    is_local_account = (not account_id) and (
        str(resolved_account or "").strip().lower() == "local"
        or str(getattr(adapter, "drive_type", "") or "").strip().lower() == "local"
    )
    write_account_key = normalize_account_key(resolved_account, is_local=is_local_account)

    drive_result: dict[str, Any] = {}
    with acquire_account_write(
        write_account_key,
        paths=[path],
        owner="library_delete",
        wait_seconds=15.0,
    ):
        try:
            drive_result = drive_trash.trash_drive_files(
                db,
                account_id=account_id,
                paths=[path],
                dry_run=False,
                confirm=True,
                permanent=bool(permanent),
                deleted_by=str(deleted_by or ""),
                reason="library_delete",
                trigger=str(trigger or "api"),
                adapter_override=adapter,
            )
        except Exception as exc:
            operation_logs.write_operation_log(
                db,
                module="library_delete",
                action="delete_work",
                status="failed",
                trigger=str(trigger or "api"),
                target_type="drive_path",
                target_id=path,
                target_name=work_name,
                summary=f"删除失败：{path}",
                detail={"account": resolved_account, "error": str(exc)[:400]},
                error_message=str(exc)[:1000],
            )
            db.commit()
            raise

    already_absent = bool(drive_result.get("already_absent")) or (
        not drive_result.get("trashed_count") and not drive_result.get("soft_deleted_count") and cache_files == 0
    )

    cache_refresh: dict[str, Any] = {"ok": False, "skipped": True}
    if account_id:
        parent = "/" + path.strip("/").rsplit("/", 1)[0] if "/" in path.strip("/") else "/"
        try:
            stats = refresh_drive_account_lsdir_paths(
                account_id,
                savepath=parent,
                relative_dir_paths=[],
                source="library_delete",
                wait_if_busy=True,
                max_wait_seconds=60.0,
                trigger_strm=False,
            )
            cache_refresh = {"ok": True, "scanned_dirs": getattr(stats, "scanned_dirs", 0)}
        except Exception as exc:  # 刷新失败不阻断后续清理
            logger.warning("删除后刷新 lsdir 缓存失败 account=%s: %s", account_id, exc)
            cache_refresh = {"ok": False, "error": str(exc)[:200]}

    strm_result: dict[str, Any] = {"ok": False, "skipped": True}
    try:
        db.expire_all()
        strm_result = rebuild_dl302_strm(db, trigger="library_delete")
        strm_result = {"ok": bool(strm_result.get("ok", True)), **{k: strm_result.get(k) for k in ("total_files", "added_files", "removed_files")}}
    except Exception as exc:
        logger.warning("删除后重建 STRM 失败: %s", exc)
        strm_result = {"ok": False, "error": str(exc)[:200]}

    # 注意：rebuild + prune 之后 `.strm` 已经没了，重新扫目录会扫不到 —— 必须用删除前那份清单
    if scope == "episode":
        sidecar = _cleanup_episode_sidecars(strm_files)
        season_dirs = [f.parent for f in strm_files]
    else:
        season_dirs = strm_dirs
        sidecar = _cleanup_sidecars(season_dirs)
    work_level = _cleanup_work_level(season_dirs)
    sidecar["removed_files"] += work_level["removed_files"]
    sidecar["removed_dirs"] += work_level["removed_dirs"]
    db_rows = (
        _cleanup_db_rows(db, account_id, path, work_name, fid=cache_fid)
        if account_id
        else {"cache_rows": 0, "record_rows": 0}
    )
    emby_results = _refresh_emby(db, path) if refresh_emby else []

    summary = (
        f"已删除{'单集' if scope == 'episode' else '作品'}「{work_name}」（{account_label}）："
        f"网盘 {drive_result.get('trashed_count') or drive_result.get('soft_deleted_count') or 0} 项，"
        f"STRM 清理 {strm_result.get('removed_files') or 0} 个，产物 {sidecar['removed_files']} 个，"
        f"记录 {db_rows['cache_rows'] + db_rows['record_rows']} 行"
    )
    operation_logs.write_operation_log(
        db,
        module="library_delete",
        action="delete_work",
        status="success",
        trigger=str(trigger or "api"),
        target_type="drive_path",
        target_id=path,
        target_name=work_name,
        summary=summary,
        detail={
            "account": resolved_account,
            "scope": scope,
            "permanent": bool(permanent),
            "drive": {k: drive_result.get(k) for k in ("trashed_count", "soft_deleted_count", "message", "dst_paths")},
            "cache_refresh": cache_refresh,
            "strm": strm_result,
            "sidecar": sidecar,
            "db_rows": db_rows,
            "emby": emby_results,
        },
    )
    db.commit()

    return {
        "ok": True,
        "dry_run": False,
        "already_absent": already_absent,
        **preview,
        "drive": drive_result,
        "cache_refresh": cache_refresh,
        "strm": strm_result,
        "sidecar": sidecar,
        "db_rows": db_rows,
        "emby": emby_results,
        "message": summary,
    }


__all__ = ["delete_work"]
