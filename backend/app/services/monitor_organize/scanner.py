"""扫描器：递归 ls_dir 遍历监控目录，用 (size, updated_at) 指纹判断文件是否新增/变化。

约定：
- 只认视频扩展名（默认白名单，可在监控源上覆盖）；
- 指纹比对以 (source_id, fid) 为唯一键，fid 变=新文件，fid 不变但 size/updated_at 变=文件被替换；
- 扫描只读网盘，不产生任何写操作。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import os
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.settings import get_settings
from app.extensions.runtime.drama_executor import _get_fid, _get_name, _get_updated_at, _is_dir
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_source import MonitorSource

logger = logging.getLogger(__name__)

# 与站点既有的视频扩展名白名单保持一致（drama/guessit 那一套常用格式）
DEFAULT_VIDEO_EXTS: tuple[str, ...] = (
    ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv",
    ".rmvb", ".rm", ".webm", ".mpg", ".mpeg", ".iso", ".m4v",
)

# F-061: 离线磁力下载未完成临时后缀黑名单与常见 BT 杂文件忽略项
INCOMPLETE_SUFFIXES: tuple[str, ...] = (
    ".td", ".!qb", ".!ut", ".part", ".downloading", ".tmp",
    ".bt.td", ".xltd", ".aria2", ".cfg", ".torrent", ".bc!", ".___",
)
OFFLINE_BT_IGNORE_DIRS: frozenset[str] = frozenset({"sample", "samples", "extras", "featurettes"})
BLURAY_DVD_DISC_DIRS: frozenset[str] = frozenset({"bdmv", "video_ts", "certificate"})
OFFLINE_BT_IGNORE_TOKENS: tuple[str, ...] = ("sample", "readme", "广告", ".exe", ".url", ".lnk")

# 安全阀：避免一次扫描把网盘或本地根拖爆（F-088：目录上限支持 MONITOR_MAX_WALK_DIRS 配置）
MAX_WALK_FILES = 5000


def _default_max_walk_dirs() -> int:
    try:
        raw = getattr(get_settings(), "monitor_max_walk_dirs", 2000)
        return max(100, int(raw or 2000))
    except (TypeError, ValueError):
        return 2000


@dataclass(slots=True)
class ScannedFile:
    """网盘里扫到的一个视频文件（还没落库）。"""

    fid: str
    name: str
    rel_path: str
    parent_rel: str
    size: int
    updated_at: str

    @property
    def fingerprint(self) -> str:
        return f"{self.size}:{self.updated_at}"


@dataclass(slots=True)
class ScanOutcome:
    """一次扫描的 diff 结果。"""

    new_files: list[MonitorFileRecord] = field(default_factory=list)
    changed_files: list[MonitorFileRecord] = field(default_factory=list)
    unchanged: int = 0
    evicted: int = 0
    scanned_files: int = 0
    dirs_scanned: int = 0
    truncated: bool = False
    max_walk_dirs: int = 2000
    errors: list[str] = field(default_factory=list)
    # 本次扫描「看到的全部记录」（含未变化的）：计划表要以它为准，
    # 否则上次留成 needs_confirm 的文件下一次会从计划里凭空消失
    seen: list[MonitorFileRecord] = field(default_factory=list)

    @property
    def todo(self) -> list[MonitorFileRecord]:
        """待处理（新增 + 有变化）的记录，按相对路径排序保证计划表稳定。"""
        return sorted(self.new_files + self.changed_files, key=lambda r: r.rel_path)


def normalize_exts(raw: str | None) -> tuple[str, ...]:
    """把监控源上逗号分隔的扩展名配置解析成小写元组。"""
    if not raw:
        return DEFAULT_VIDEO_EXTS
    parts = []
    for piece in str(raw).replace(";", ",").replace(" ", ",").split(","):
        piece = piece.strip().lower()
        if not piece:
            continue
        if not piece.startswith("."):
            piece = "." + piece
        parts.append(piece)
    return tuple(parts) or DEFAULT_VIDEO_EXTS


def normalize_keywords(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(piece.strip().lower() for piece in str(raw).replace(";", ",").split(",") if piece.strip())


def is_incomplete_name(name: str) -> bool:
    """F-061: 判定是否为离线/BT 尚未下载完成的临时文件名。"""
    lower = str(name or "").strip().lower()
    return any(lower.endswith(sfx) for sfx in INCOMPLETE_SUFFIXES)


def is_offline_bt_junk(name: str, rel_dir: str = "") -> bool:
    """F-061: 离线磁力源默认忽略 sample/ 目录与常见广告/说明文件。"""
    dir_parts = {p.strip().lower() for p in str(rel_dir or "").replace("\\", "/").split("/") if p.strip()}
    if dir_parts & OFFLINE_BT_IGNORE_DIRS:
        return True
    lower = str(name or "").strip().lower()
    return any(tok in lower for tok in OFFLINE_BT_IGNORE_TOKENS)


def is_video_name(name: str, exts: tuple[str, ...]) -> bool:
    lower = name.lower()
    if is_incomplete_name(lower):
        return False
    return any(lower.endswith(ext) for ext in exts)


def _get_size(payload: dict[str, Any]) -> int:
    for key in ("size", "file_size", "fileSize", "bytes"):
        value = payload.get(key)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            logger.debug("scanner size int coerce skipped for %r: %s", value, exc)
            continue
    return 0


def _join_rel(parent: str, name: str) -> str:
    if not parent:
        return name
    return f"{parent.rstrip('/')}/{name}"


def extract_dir_fid(adapter: Any, dir_path: str) -> str | None:
    """用适配器原语 get_fids 把路径解析成 fid（只读）。"""
    try:
        items = adapter.get_fids([dir_path]) or []
    except Exception as exc:  # 网盘异常不应该炸掉整个扫描
        logger.warning("get_fids 失败 path=%s err=%s", dir_path, exc)
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        path = item.get("file_path") or item.get("path")
        fid = item.get("fid")
        if fid and (path == dir_path or path is None):
            return str(fid)
    for item in items:
        if isinstance(item, dict) and item.get("fid"):
            return str(item["fid"])
    return None


def list_children(adapter: Any, pdir_fid: str) -> list[dict[str, Any]]:
    """ls_dir 的统一取数口（不同适配器返回结构一致，都在 data.list）。"""
    response = adapter.ls_dir(pdir_fid, max_items=0) or {}
    if not isinstance(response, dict):
        return []
    data = response.get("data") or {}
    if not isinstance(data, dict):
        return []
    raw = data.get("list") or []
    return [item for item in raw if isinstance(item, dict)]


def walk_videos(
    adapter: Any,
    root_fid: str,
    *,
    recursive: bool = True,
    exts: tuple[str, ...] = DEFAULT_VIDEO_EXTS,
    exclude_keywords: tuple[str, ...] = (),
    offline_mode: bool = False,
    max_dirs: int | None = None,
    max_files: int = MAX_WALK_FILES,
) -> tuple[list[ScannedFile], int, list[str]]:
    """广度优先遍历目录树，返回 (视频文件列表, 扫过的目录数, 错误列表)。"""
    limit_dirs = max(1, int(max_dirs)) if max_dirs is not None else _default_max_walk_dirs()
    files: list[ScannedFile] = []
    errors: list[str] = []
    queue: list[tuple[str, str]] = [("", root_fid)]
    dirs_scanned = 0

    while queue and dirs_scanned < limit_dirs:
        rel_dir, dir_fid = queue.pop(0)
        dirs_scanned += 1
        try:
            children = list_children(adapter, dir_fid)
        except Exception as exc:
            message = f"ls_dir 失败 dir={rel_dir or '/'} fid={dir_fid}: {exc}"
            logger.warning(message)
            errors.append(message)
            continue

        # v2.39.11 真蓝光/DVD 原盘目录保护：若当前目录下存在 BDMV 或 VIDEO_TS，整棵原盘目录跳过，严禁拆散内部 00001.m2ts/.vob
        child_dir_names = {_get_name(c).strip().lower() for c in children if _is_dir(c) and _get_name(c).strip()}
        if child_dir_names & {"bdmv", "video_ts"}:
            logger.info("检测到蓝光/DVD 原盘结构目录（BDMV/VIDEO_TS），整棵跳过防拆毁 dir=%s", rel_dir or "/")
            continue

        for item in children:
            name = _get_name(item).strip()
            if not name:
                continue
            if _is_dir(item):
                if not recursive:
                    continue
                if name.lower() in BLURAY_DVD_DISC_DIRS:
                    continue
                if offline_mode and name.lower() in OFFLINE_BT_IGNORE_DIRS:
                    continue
                child_fid = _get_fid(item)
                if child_fid:
                    queue.append((_join_rel(rel_dir, name), child_fid))
                continue

            if not is_video_name(name, exts):
                continue
            if exclude_keywords and any(word in name.lower() for word in exclude_keywords):
                continue
            if offline_mode and is_offline_bt_junk(name, rel_dir):
                continue

            size = _get_size(item)
            if offline_mode and size <= 0:
                continue

            fid = _get_fid(item)
            if not fid:
                continue

            files.append(
                ScannedFile(
                    fid=str(fid),
                    name=name,
                    rel_path=_join_rel(rel_dir, name),
                    parent_rel=rel_dir,
                    size=size,
                    updated_at=str(_get_updated_at(item) or ""),
                )
            )
            if len(files) >= max_files:
                errors.append(f"文件数量超过上限 {max_files}，本次扫描提前结束")
                return files, dirs_scanned, errors

    if queue and dirs_scanned >= limit_dirs:
        errors.append(f"目录数量超过上限 {limit_dirs}，本次扫描提前结束")

    return files, dirs_scanned, errors


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _mtime_text(path: str) -> str:
    try:
        return datetime.fromtimestamp(os.stat(path).st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except OSError as exc:
        logger.debug("scanner stat mtime skipped for %s: %s", path, exc)
        return ""


def walk_local_videos(
    root_path: str,
    *,
    recursive: bool = True,
    exts: tuple[str, ...] = DEFAULT_VIDEO_EXTS,
    exclude_keywords: tuple[str, ...] = (),
    max_dirs: int | None = None,
    max_files: int = MAX_WALK_FILES,
) -> tuple[list[ScannedFile], int, list[str]]:
    """os.walk 遍历本地目录，返回 (视频文件列表, 扫过的目录数, 错误列表)。

    本地模式下 fid 直接用文件的容器内绝对路径（LocalAdapter 把路径当 fid），
    rel_path / parent_rel 仍是「相对监控根目录」的形式，与网盘模式完全一致。
    """
    limit_dirs = max(1, int(max_dirs)) if max_dirs is not None else _default_max_walk_dirs()
    files: list[ScannedFile] = []
    errors: list[str] = []
    root = os.path.abspath(str(root_path or "").strip())
    dirs_scanned = 0

    for current, dirnames, filenames in os.walk(root):
        if not recursive:
            dirnames[:] = []
        else:
            # v2.41.4: 对齐云盘 walk_videos 原盘保护 —— 若当前目录含 BDMV / VIDEO_TS，整棵跳过防拆散 m2ts/vob
            lower_dirs = {str(d).strip().lower() for d in dirnames if str(d).strip()}
            if lower_dirs & {"bdmv", "video_ts"}:
                logger.info("本地扫描检测到蓝光/DVD 原盘目录（BDMV/VIDEO_TS），整棵跳过防拆毁 dir=%s", current)
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if str(d).strip().lower() not in BLURAY_DVD_DISC_DIRS]
        dirnames.sort()
        dirs_scanned += 1
        if dirs_scanned > limit_dirs:
            errors.append(f"目录数量超过上限 {limit_dirs}，本次扫描提前结束")
            break

        rel_dir = os.path.relpath(current, root).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""

        for name in sorted(filenames):
            if not is_video_name(name, exts):
                continue
            if exclude_keywords and any(word in name.lower() for word in exclude_keywords):
                continue
            full = os.path.join(current, name)
            try:
                size = int(os.path.getsize(full))
            except OSError as exc:  # 扫描期间文件被删/无权限：记一条错误继续
                errors.append(f"stat 失败 path={full}: {exc}")
                continue
            files.append(
                ScannedFile(
                    fid=full,
                    name=name,
                    rel_path=_join_rel(rel_dir, name),
                    parent_rel=rel_dir,
                    size=size,
                    updated_at=_mtime_text(full),
                )
            )
            if len(files) >= max_files:
                errors.append(f"文件数量超过上限 {max_files}，本次扫描提前结束")
                return files, dirs_scanned, errors

    return files, dirs_scanned, errors


def is_local_source(source: MonitorSource) -> bool:
    """监控源是不是本地目录源（老数据没有该列时按网盘源处理）。"""
    return (getattr(source, "source_type", "account") or "account").strip().lower() == "local"


def scan_source(
    db: Session,
    source: MonitorSource,
    adapter: Any,
    *,
    root_fid: str | None = None,
) -> ScanOutcome:
    """扫描一个监控源：不动网盘，只对比指纹并更新本地记录。

    - 新 fid → 插入记录（status=pending）
    - 老 fid 但 size/updated_at 变了 → 更新记录并把 status 重置为 pending
    - 老 fid 且没变 → 只刷新 scanned_at

    `source_type=local` 时走 `walk_local_videos`（os.walk），adapter 形参不再参与读取。
    """
    limit_dirs = _default_max_walk_dirs()
    outcome = ScanOutcome(max_walk_dirs=limit_dirs)

    offline_mode = (getattr(source, "source_type", "account") or "account").strip().lower() == "offline"
    if is_local_source(source):
        root_path = str(source.dir_path or "").strip()
        if not root_path or not os.path.isdir(root_path):
            outcome.errors.append(f"本地监控目录不存在：{root_path}")
            return outcome
        files, dirs_scanned, errors = walk_local_videos(
            root_path,
            recursive=bool(source.recursive),
            exts=normalize_exts(source.video_exts),
            exclude_keywords=normalize_keywords(source.exclude_keywords),
            max_dirs=limit_dirs,
        )
    else:
        if not root_fid:
            root_fid = extract_dir_fid(adapter, source.dir_path)
        if not root_fid:
            outcome.errors.append(f"无法解析监控目录 fid：{source.dir_path}")
            return outcome
        files, dirs_scanned, errors = walk_videos(
            adapter,
            root_fid,
            recursive=bool(source.recursive),
            exts=normalize_exts(source.video_exts),
            exclude_keywords=normalize_keywords(source.exclude_keywords),
            offline_mode=offline_mode,
            max_dirs=limit_dirs,
        )
    outcome.dirs_scanned = dirs_scanned
    outcome.errors.extend(errors)
    outcome.scanned_files = len(files)
    outcome.truncated = any("超过上限" in str(e) for e in errors) or (dirs_scanned > limit_dirs)

    existing = {
        record.fid: record
        for record in db.scalars(select(MonitorFileRecord).where(MonitorFileRecord.source_id == source.id))
    }

    now = _now()
    for item in files:
        record = existing.get(item.fid)
        if record is None:
            record = MonitorFileRecord(
                source_id=source.id,
                fid=item.fid,
                name=item.name,
                rel_path=item.rel_path,
                parent_rel=item.parent_rel,
                size=item.size,
                updated_at_raw=item.updated_at,
                fingerprint=item.fingerprint,
                stable_scans=0,
                status="pending",
                first_seen_at=now,
                scanned_at=now,
            )
            db.add(record)
            outcome.new_files.append(record)
            outcome.seen.append(record)
            continue

        changed = record.size != item.size or (record.updated_at_raw or "") != item.updated_at
        # v2.42.1 (Major-1): 若历史 status="applied" 的文件被移走后又回流源目录（dest_path != 当前源路径），
        # 直接重置为 pending 重新识别整理，而不在文件移走后误删 applied 台账
        reentered = False
        if not changed and str(record.status or "").strip().lower() == "applied":
            dest_norm = str(record.dest_path or "").strip().replace("\\", "/").rstrip("/")
            cur_full = (
                os.path.join(str(source.dir_path or "").strip(), item.rel_path).replace("\\", "/").rstrip("/")
                if is_local_source(source)
                else f"{str(source.dir_path or '').strip().replace(chr(92), '/').rstrip('/')}/{item.rel_path.lstrip('/')}"
            )
            if dest_norm and dest_norm != cur_full:
                reentered = True
        record.name = item.name
        record.rel_path = item.rel_path
        record.parent_rel = item.parent_rel
        record.size = item.size
        record.updated_at_raw = item.updated_at
        record.fingerprint = item.fingerprint
        record.scanned_at = now
        if changed or reentered:
            # 文件被替换/重传、仍在下载增长或从目标库回流源目录：清零停稳计数并重新识别
            record.stable_scans = 0
            record.status = "pending"
            record.identified_json = None
            record.plan_json = None
            record.last_error = None
            outcome.changed_files.append(record)
        else:
            record.stable_scans = int(getattr(record, "stable_scans", 0) or 0) + 1
            outcome.unchanged += 1
        outcome.seen.append(record)

    # v2.42.1 (Major-1): 仅当本次目录扫描完整无误时，驱逐源目录中已消失的非 applied 记录
    # （保留 status="applied" 已入库台账供按集判重与漂移对账使用）
    if not outcome.errors and not outcome.truncated:
        seen_fids = {item.fid for item in files}
        for old_fid, old_rec in existing.items():
            if old_fid not in seen_fids and str(old_rec.status or "").strip().lower() != "applied":
                db.delete(old_rec)
                outcome.evicted += 1

    db.flush()
    return outcome


__all__ = [
    "DEFAULT_VIDEO_EXTS",
    "ScanOutcome",
    "ScannedFile",
    "extract_dir_fid",
    "is_local_source",
    "is_video_name",
    "list_children",
    "normalize_exts",
    "normalize_keywords",
    "scan_source",
    "walk_local_videos",
    "walk_videos",
]
