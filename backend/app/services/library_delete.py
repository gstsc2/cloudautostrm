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
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.path_utils import escape_like as _escape_like
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_post import ExternalMediaTarget
from app.models.monitor_file_record import MonitorFileRecord
from app.services import drive_trash, operation_logs
from app.services.account_resolver import resolve_write_adapter
from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
from app.services.dl302_strm import load_effective_strm_config
from app.core.net_safety import scrub_sensitive_text
from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths
from app.services.media_post import refresh as media_refresh

logger = logging.getLogger(__name__)

PROTECTED_SEGMENTS = {"/", "/_回收", "/.", "/.."}
SIDECAR_SUFFIXES = (".nfo", ".jpg", ".jpeg", ".png", "-mediainfo.json", ".mediainfo.json")
from app.services.media_parser.types import VIDEO_EXTS as _MP_VIDEO_EXTS

VIDEO_EXTS = _MP_VIDEO_EXTS | frozenset({".strm"})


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


def _url_path_segments(first_line: str) -> list[str]:
    """提取 .strm 首行 URL 的解码后路径段列表（剥离 scheme/host/query，按 `/` 切段）。"""
    from urllib.parse import urlsplit

    raw = str(first_line or "").strip()
    if not raw:
        return []
    parsed = urlsplit(raw)
    path_text = unquote(parsed.path or raw)
    return [seg for seg in path_text.replace("\\", "/").split("/") if seg]


def _segments_contain_subseq(haystack: list[str], needles: list[str]) -> bool:
    """按完整路径段连续子序列匹配，防止 '沙丘' 误命中 '沙丘2'。"""
    if not needles or len(needles) > len(haystack):
        return False
    n_len = len(needles)
    for i in range(len(haystack) - n_len + 1):
        if haystack[i : i + n_len] == needles:
            return True
    return False


_GENERIC_SUBDIR_NAMES: frozenset[str] = frozenset(
    {
        "specials",
        "extras",
        "featurettes",
        "trailers",
        "bdmv",
        "stream",
        "video_ts",
        "certificate",
        "subs",
        "subtitles",
        "samples",
        "sample",
        "ova",
        "oad",
        "sp",
        "剧场版",
        "特典",
        "花絮",
        "番外",
    }
)
_SEASON_DIR_RE = re.compile(r"^(?:season|s)\s*\d+$", re.I)
_CN_SEASON_DIR_RE = re.compile(r"^第\s*[0-9一二三四五六七八九十百]+\s*季$")
_YEAR_DIR_RE = re.compile(r"^(?:19|20)\d{2}$")


def _is_generic_media_subdir(name: str) -> bool:
    """判断是否为 Season 01 / Specials / BDMV 等通用子目录名，禁止其走单段兜底匹配。"""
    low = str(name or "").strip().lower()
    if not low:
        return True
    if low in _GENERIC_SUBDIR_NAMES:
        return True
    if _SEASON_DIR_RE.match(low) or _CN_SEASON_DIR_RE.match(low) or _YEAR_DIR_RE.match(low):
        return True
    return False


def _strip_dl_route_prefix(segs: list[str]) -> list[str]:
    """剥离 /dl/<drive>/ 或 /dl2/<drive>/ 路由前缀，得到网盘内容路径段。"""
    if len(segs) >= 2 and segs[0].lower() in ("dl", "dl2"):
        return segs[2:]
    return segs


def _find_strm_dirs(root: Path, work_path: str) -> list[Path]:
    """作品口径：按完整路径段边界定位作品目录（严格防止跨剧误中 Season 01 与 '沙丘' 误中 '沙丘2'）。"""
    if not root.exists():
        return []
    parts = [seg for seg in _norm(work_path).strip("/").split("/") if seg]
    if not parts:
        return []
    needles = parts[-2:]
    work_name = parts[-1]
    allow_single_fallback = not _is_generic_media_subdir(work_name)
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
            segs = _url_path_segments(first)
            matched = _segments_contain_subseq(segs, needles)
            if not matched and allow_single_fallback:
                if len(parts) == 1:
                    matched = work_name in segs[:-1]
                else:
                    rel_segs = _strip_dl_route_prefix(segs)
                    # 兼容剥离扫描基准目录（如 /媒体库/沙丘 -> /dl2/quark/沙丘/沙丘.mkv）：仅认首段目录名命中
                    matched = len(rel_segs) >= 2 and rel_segs[0] == work_name
            if matched:
                parent = p.parent
                if parent not in hits:
                    hits.append(parent)
    except OSError as exc:  # pragma: no cover - 目录不可读时只记日志
        logger.warning("扫描 STRM 目录失败 root=%s err=%s", root, exc)
    return hits


def _find_strm_files(root: Path, file_path: str) -> list[Path]:
    """单集口径：按含父目录上下文的规范化路径尾段匹配（严禁仅凭裸文件名跨剧误删）。"""
    if not root.exists():
        return []
    path_segs = [seg for seg in _norm(file_path).strip("/").split("/") if seg]
    if not path_segs:
        return []
    # 至少保留末 2~3 段（如 作品/Season 01/S01E01.mkv），若仅 1 段则兜底 1 段
    tail_segs = path_segs[-3:] if len(path_segs) >= 3 else path_segs[-2:]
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
            segs = _url_path_segments(first)
            if len(segs) >= len(tail_segs) and segs[-len(tail_segs) :] == tail_segs:
                hits.append(p)
    except OSError as exc:  # pragma: no cover
        logger.warning("扫描 STRM 目录失败 root=%s err=%s", root, exc)
    return hits


def _cleanup_episode_sidecars(strm_files: list[Path], *, strm_root: Path | None = None) -> dict[str, int]:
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
    if emptied:  # 单集删掉后整季空了 → 仅当作品目录满足全部安全护栏时再清作品层产物
        extra = _cleanup_work_level(emptied, strm_root=strm_root)
        removed_files += extra["removed_files"]
        removed_dirs += extra["removed_dirs"]
    return {"removed_files": removed_files, "removed_dirs": removed_dirs}


def _cleanup_work_level(season_dirs: list[Path], *, strm_root: Path | None = None) -> dict[str, int]:
    """季目录清完后清理作品级产物；必须同时满足 3 条硬条件（严格子目录 / 无剩余子目录 / 无剩余媒体文件）。"""
    from app.core.net_safety import is_path_within

    removed_files = 0
    removed_dirs = 0
    if strm_root is None:
        return {"removed_files": 0, "removed_dirs": 0}
    resolved_root = strm_root.resolve()
    for work_dir in {d.parent for d in season_dirs}:
        if not work_dir.exists() or not work_dir.is_dir():
            continue
        # 硬条件 1：严禁触碰 strm_root 本身或其外部（保护 .dl302_strm_manifest_*.json 等根文件）
        if not is_path_within(work_dir, resolved_root, strict_child=True):
            continue
        try:
            children = list(work_dir.iterdir())
        except OSError as exc:
            logger.warning("读取作品目录失败 dir=%s err=%s", work_dir, exc)
            continue
        # 硬条件 2：若作品目录下仍有其他子目录（例如还有 Season 02），绝不删除 tvshow.nfo / poster.jpg
        if any(ch.is_dir() for ch in children):
            continue
        # 硬条件 3：若作品目录下仍有任何 .strm 或视频文件，绝不清作品级产物
        if any(ch.is_file() and (ch.suffix.lower() == ".strm" or ch.suffix.lower() in VIDEO_EXTS) for ch in children):
            continue
        for p in sorted(children):
            if not p.is_file():
                continue
            if p.name.startswith((".dl302_strm_manifest_", ".dl302_strm_hashes_")):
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


def _cleanup_sidecars(dirs: list[Path], *, strm_root: Path | None = None) -> dict[str, int]:
    """P0-R2: 清理作品目录刮削产物；强校验严格位于 strm_root 之内并跳过 .dl302_strm_manifest_* 清单文件。"""
    from app.core.net_safety import is_path_within

    if strm_root is None:
        return {"removed_files": 0, "removed_dirs": 0}
    resolved_root = strm_root.resolve()
    removed_files = 0
    removed_dirs = 0
    for d in dirs:
        if not d.exists() or not d.is_dir():
            continue
        if not is_path_within(d, resolved_root, strict_child=True):
            continue
        for p in sorted(d.iterdir()):
            if not p.is_file():
                continue
            if p.suffix == ".strm" or p.name.startswith((".dl302_strm_manifest_", ".dl302_strm_hashes_")):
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
    from app.models.monitor_source import MonitorSource

    _ = work_name
    acc = db.get(DriveAccount, int(account_id)) if account_id else None
    source_ids: list[int] = []
    if acc is not None and acc.name:
        source_ids = [
            int(sid)
            for sid in db.execute(
                select(MonitorSource.id).where(MonitorSource.account_name == acc.name)
            ).scalars().all()
        ]

    if detect_scope(work_path) == "episode":
        cache_res = db.execute(
            delete(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.full_path == work_path,
            )
        )
        rec_res = None
        if fid and source_ids:
            rec_res = db.execute(
                delete(MonitorFileRecord).where(
                    MonitorFileRecord.source_id.in_(source_ids),
                    MonitorFileRecord.fid == fid,
                )
            )
        elif fid and acc is None:
            rec_res = db.execute(delete(MonitorFileRecord).where(MonitorFileRecord.fid == fid))
        db.commit()
        return {
            "cache_rows": int(getattr(cache_res, "rowcount", 0) or 0),
            "record_rows": int(getattr(rec_res, "rowcount", 0) or 0) if rec_res is not None else 0,
        }

    prefix = _escape_like(work_path.rstrip("/") + "/")
    cache_res = db.execute(
        delete(DriveAccountLsdirCache).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            (DriveAccountLsdirCache.full_path == work_path)
            | (DriveAccountLsdirCache.full_path.like(prefix + "%", escape="\\")),
        )
    )
    rec_res = None
    if source_ids:
        rec_res = db.execute(
            delete(MonitorFileRecord).where(
                MonitorFileRecord.source_id.in_(source_ids),
                (MonitorFileRecord.dest_path == work_path)
                | (MonitorFileRecord.dest_path.like(prefix + "%", escape="\\")),
            )
        )
    db.commit()
    return {
        "cache_rows": int(getattr(cache_res, "rowcount", 0) or 0),
        "record_rows": int(getattr(rec_res, "rowcount", 0) or 0) if rec_res is not None else 0,
    }


def _refresh_emby(
    db: Session,
    work_path: str,
    *,
    deleted_strm_paths: list[str] | None = None,
    deleted_dirs: list[str] | None = None,
    strm_root_dir: str | None = None,
) -> list[dict[str, Any]]:
    # v2.66.0 / v3.2.0-r16: 优先以精确已删 .strm 清单联动 DELETE /emby/Items/{id} 与 Deleted 局部目录刷新，
    # 严禁对已删作品发裸云盘路径 Created 刷新或裸调全服 /Library/Refresh。
    clean_wp = str(work_path or "").strip()
    if not clean_wp and not deleted_strm_paths and not deleted_dirs:
        return []
    from app.services.storage_mutation_bus import emit_simple_mutation

    if clean_wp:
        emit_simple_mutation(source="library_delete", ops=["delete"], paths=[clean_wp], rebuild_strm=False, refresh_media=False)
    if deleted_strm_paths or deleted_dirs:
        res = media_refresh.refresh_dirty_dirs_enabled(
            db,
            paths=[],
            deleted_paths=list(deleted_dirs or []),
            deleted_strm_paths=list(deleted_strm_paths or []),
            trigger="post_process",
            strm_root_dir=strm_root_dir,
            source_trigger="library_delete",
        )
        return [
            {
                "target_id": int(t.get("target_id") or 0),
                "name": str(t.get("name") or ""),
                "ok": bool(t.get("ok")),
                "message": str(t.get("message") or "")[:200],
                "emby_deleted_items": int(t.get("emby_deleted_items") or 0),
            }
            for t in (res.get("targets") or [])
            if isinstance(t, dict)
        ]
    results: list[dict[str, Any]] = []
    targets = db.execute(select(ExternalMediaTarget).where(ExternalMediaTarget.enabled.is_(True))).scalars().all()
    for target in targets:
        try:
            outcome = media_refresh.refresh_target(db, target, paths=[clean_wp], trigger="library_delete")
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


def _cleanup_confirmed_strm_sidecars(strm_files: list[Path], strm_root: Path) -> int:
    """仅对本账号已确认删除的 .strm 清理同 stem 伴随产物与空父目录，严禁触碰 .trash 或他号目录。"""
    from app.core.net_safety import is_path_within
    from app.services.dl302_strm_parts.orphan_cleanup import DirectoryIndex, _linked, clean_parents

    if not strm_files or _linked(strm_root) or not strm_root.is_dir():
        return 0
    base = strm_root.resolve()
    by_parent: dict[Path, list[Path]] = {}
    for f in strm_files:
        if f.exists() or _linked(f) or _linked(f.parent) or not f.parent.is_dir():
            continue
        parent = f.parent.resolve()
        if not is_path_within(parent, base, strict_child=True):
            continue
        if any(seg.casefold() == ".trash" for seg in parent.relative_to(base).parts):
            continue
        by_parent.setdefault(parent, []).append(parent / f.name)
    removed_files = 0
    for parent, files in by_parent.items():
        index = DirectoryIndex()
        index._load(parent)
        if index.parent != parent:
            continue
        for target in files:
            key = target.stem.lower()
            if index.stems[key]:
                continue
            index.stems[key] = 1
            removed_files += index.remove_sidecars(target, base)
    if by_parent:
        clean_parents(list(by_parent), base)
    return removed_files


def _refresh_emby_after_delete(db: Session, path: str, *, strm_files: list[Path], strm_dirs: list[Path], strm_root: Path) -> list[dict[str, Any]]:
    del_strm_abs = [str(p).replace("\\", "/") for p in strm_files if str(p or "").strip()]
    del_dir_abs = [str(d).replace("\\", "/") for d in strm_dirs if str(d or "").strip()]
    return _refresh_emby(db, path, deleted_strm_paths=del_strm_abs or None, deleted_dirs=del_dir_abs or None, strm_root_dir=str(strm_root).replace("\\", "/"))


def _owned_outputs(db, account, cfg, root, path, scope):
    """Only consider projections of this account's exact cached file or subtree."""
    from app.services.dl302_strm_parts.ownership import Ownership
    from app.services.dl302_strm_parts.shared_write import can_remove, output_path
    if not account or not cfg.get("strm_prefix_url") or root.is_symlink() or not root.is_dir():
        return []
    owners = Ownership(db, cfg, account)
    cache = DriveAccountLsdirCache
    where = cache.full_path == path if scope == "episode" else cache.full_path.startswith(path + "/", autoescape=True)
    rows = db.scalars(select(cache).where(cache.account_id == account.id, cache.is_dir.is_(False), where))
    files = []
    for row in rows:
        candidate = owners.project(account, row.full_path, fid=row.fid, deleting=True)
        if not candidate or ".trash" in candidate.rel.split("/"):
            continue
        target = output_path(root, candidate.rel)
        if target and target.is_file() and can_remove(db, root, owners.mode, candidate,
                                                      token=cfg.get("dl2_url_token"), fid=row.fid) is True:
            files.append(target)
    return files


from app.services.trash_verification import owned_mutation


@owned_mutation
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
    strm_cfg = load_effective_strm_config(db, create_if_missing=False)
    strm_root = Path(str(strm_cfg.get("strm_root_dir") or "/strm"))
    strm_files = _owned_outputs(db, account, strm_cfg, strm_root, path, scope)
    strm_dirs = list(dict.fromkeys(p.parent for p in strm_files)) if scope != "episode" else []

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
                permanent=bool(permanent), require_safe_trash=not permanent,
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
                detail={"account": resolved_account, "error": scrub_sensitive_text(str(exc))[:400]},
                error_message=scrub_sensitive_text(str(exc))[:1000],
            )
            db.commit()
            raise

    if not drive_result.get("ok") or not drive_result.get("trashed_count"):
        return dict(preview, ok=False, dry_run=False, already_absent=False, drive=drive_result,
                    message="未确认云盘删除，保留本地媒体及记录")
    already_absent = False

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
            from app.services.drive_account_lsdir_scan import scan_is_complete
            cache_refresh = {"ok": bool(stats and scan_is_complete(stats)), "scanned_dirs": getattr(stats, "scanned_dirs", 0)}
        except Exception as exc:  # 刷新失败不阻断后续清理
            logger.warning("删除后刷新 lsdir 缓存失败 account=%s: %s", account_id, scrub_sensitive_text(str(exc)))
            cache_refresh = {"ok": False, "error": scrub_sensitive_text(str(exc))[:200]}

    # The confirmed delete already ran the account-scoped incremental writer under its root lock.
    # Never launch a global prune or a second, unscoped sidecar pass.
    sync = drive_result.get("strm_sync") or {}
    strm_result = {"ok": bool(sync.get("ok")), "removed_files": int(sync.get("removed") or 0)}
    sidecar = {"removed_files": int(sync.get("removed_sidecars") or 0), "removed_dirs": len(sync.get("removed_dirs") or [])}
    strm_files = [p for p in strm_files if not p.exists() and not p.is_symlink()]
    strm_dirs = [p for p in strm_dirs if not p.exists() and not p.is_symlink()]
    if strm_files and not int(sync.get("removed_sidecars") or 0):
        sidecar["removed_files"] += _cleanup_confirmed_strm_sidecars(strm_files, strm_root)
    db_rows = (
        _cleanup_db_rows(db, account_id, path, work_name, fid=cache_fid)
        if account_id
        else {"cache_rows": 0, "record_rows": 0}
    )
    emby_results = _refresh_emby_after_delete(db, path, strm_files=strm_files, strm_dirs=strm_dirs, strm_root=strm_root) if refresh_emby else []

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
    if account_id:
        from app.services import core_client

        core_client.notify_cas_source_lifecycle_change(
            event="delete",
            account_id=account_id,
            rel_paths=[path],
        )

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
