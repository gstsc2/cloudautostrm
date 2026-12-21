"""v3.1.0 ([P0-1] / [P0-7] / UX31-INV-6): 媒体库健康巡检命名规则与跨剧/跨号隔离 MediaInfo 查找辅助。"""

from __future__ import annotations

from collections import defaultdict
from itertools import chain
import os
from pathlib import Path
import posixpath
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.services.media_parser.types import VIDEO_EXTS as _VIDEO_EXTS

_POSTER_EXACT_NAMES = {"poster.jpg", "folder.jpg", "fanart.jpg"}

# 剧集规范：支持 S00/S01/S1E01..E1050 及连号 E01-E02 / E01E02，不限制扩展名只为 mkv/mp4（动态对齐 _VIDEO_EXTS）
_TV_STEM_NAMING_RE = re.compile(
    r"^.+[\s._\-][Ss]\d{1,2}[Ee]\d{1,4}(?:(?:[-–~]|[Ee])\d{1,4})?(?:[\s._\-].*)?$"
    r"|^[Ss]\d{1,2}[Ee]\d{1,4}(?:(?:[-–~]|[Ee])\d{1,4})?(?:[\s._\-].*)?$",
    re.IGNORECASE,
)
# 电影规范：支持点号/下划线/短横线年份 (.2024.) 或中英文括号年份 ((2024) / （2024）)；裸空格无括号（如 `某电影 2024.mkv`）不合规
_MOVIE_STEM_YEAR_RE = re.compile(
    r"(?:^.+[._\-](?:19|20)\d{2}(?:[._\-\s]|$)|^.+[\s._\-]?[\(\（](?:19|20)\d{2}[\)\）](?:[\s._\-]|$))",
    re.IGNORECASE,
)
_PARENT_DIR_YEAR_RE = re.compile(r"[\(\（](?:19|20)\d{2}[\)\）]")


def _norm_posix_local(path: str) -> str:
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        return "/"
    if not raw.startswith("/"):
        raw = "/" + raw
    norm = posixpath.normpath(raw)
    if norm in ("", "."):
        return "/"
    return norm


def is_valid_video_naming(filename: str, media_kind: str, *, full_path: str = "") -> bool:
    """校验视频命名是否符合媒体库规范（覆盖括号年份、百集番剧与全部 _VIDEO_EXTS 视频封装）。"""
    stem, ext = posixpath.splitext(str(filename or "").strip())
    if ext.lower() not in _VIDEO_EXTS or not stem:
        return False
    if media_kind == "tv":
        return bool(_TV_STEM_NAMING_RE.match(stem))
    if _MOVIE_STEM_YEAR_RE.match(stem):
        return True
    if full_path:
        parent_name = posixpath.basename(posixpath.dirname(_norm_posix_local(full_path)))
        if parent_name and _PARENT_DIR_YEAR_RE.search(parent_name):
            return True
    return False


def normalize_library_root(root: str) -> str:
    raw = str(root or "").strip().replace("\\", "/")
    parts = [part for part in raw.split("/") if part]
    if not raw or any(part in (".", "..") or ":" in part or "\0" in part for part in parts):
        raise ValueError("请选择有效的媒体库目录")
    return "/" + "/".join(parts)


def local_scope_path(strm_root: Path, root: str) -> Path:
    base = strm_root.resolve()
    scope = base / normalize_library_root(root).lstrip("/")
    if scope.resolve() != scope or not scope.is_relative_to(base):
        raise ValueError("媒体库目录不能通过链接指向其他位置")
    return scope


class LibraryScope:
    """把用户选择的目录同时解释为缓存查询范围和受限的 STRM 子树。"""

    def __init__(self, db: Session, config: dict[str, Any], root: str) -> None:
        from app.services.dl302_strm import _sanitize_path_segment
        from app.services.organize_records_query import DRIVE_TYPE_LABELS

        self.root = normalize_library_root(root)
        self.names: dict[int, str] = {}
        self.types: dict[int, str] = {}
        self.account_dirs: dict[str, set[int]] = defaultdict(set)
        self.drive_dirs: dict[str, str] = {}
        by_account = str(config.get("strm_layout") or "account").lower() == "account"
        for aid, name, drive_type in db.execute(select(DriveAccount.id, DriveAccount.name, DriveAccount.drive_type)):
            self.names[aid] = name or f"account-{aid}"
            self.types[aid] = drive_type.lower()
            if by_account:
                directory = _sanitize_path_segment(self.names[aid])
                if ":" not in directory and "\0" not in directory:
                    self.account_dirs[directory].add(aid)
        if by_account:
            for code, label in DRIVE_TYPE_LABELS.items():
                for alias in (code, label, label.removesuffix("网盘").removesuffix("云盘")):
                    self.drive_dirs[alias] = code
        self.directories = self.account_dirs.keys() | self.drive_dirs.keys()
        first, _, rest = self.root.lstrip("/").partition("/")
        self.drive = first if first in self.directories else ""
        self.cloud_root = "/" + rest if self.drive else self.root
        self.account_ids = self.account_dirs.get(self.drive, set())
        self.drive_type = "" if self.account_ids else self.drive_dirs.get(self.drive, "")
        if self.drive_type:
            self.account_ids = {aid for aid, code in self.types.items() if code == self.drive_type}

    def local_roots(self, base: Path) -> list[str]:
        if self.root == "/" or self.drive:
            return [self.root]
        return [self.root] + [
            f"/{directory}{self.root}" for directory in sorted(self.directories)
            if (base / directory / self.root.lstrip("/")).is_dir()
        ]

    def prefixes_for(self, aid: int, cached_type: str | None) -> tuple[str, ...]:
        if self.drive:
            return (self.drive,)
        code = self.types.get(aid) or str(cached_type or "").lower()
        return tuple(
            [name for name, ids in self.account_dirs.items() if aid in ids]
            + [name for name, dt in self.drive_dirs.items() if dt == code and name not in self.account_dirs]
        )


def _visible_directory(name: str) -> bool:
    low = name.strip().lower()
    return bool(low and ":" not in low and low not in {"cas", "fast_strm", "@eadir", "#recycle", "$recycle.bin"}
                and not low.startswith((".", "_artifacts", "_cloudautostrm")))


def _safe_directory(path: Path) -> bool:
    return (_visible_directory(path.name) and path.is_dir() and not path.is_symlink()
            and not (hasattr(os.path, "isjunction") and os.path.isjunction(path)))


def _contains_strm(path: Path) -> bool:
    for parent, dirs, files in os.walk(path):
        if any(name.lower().endswith(".strm") and not (Path(parent) / name).is_symlink() for name in files):
            return True
        dirs[:] = [name for name in dirs if _safe_directory(Path(parent) / name)]
    return False


def managed_media_roots(db: Session) -> set[str]:
    """只认明确设置的媒体库或 STRM 扫描目录，不将下载缓存路径当作媒体库。"""
    from app.services.dl302_settings import (
        DL302_ACCOUNT_DEFAULT_LIBRARY_ROOT_KEY, DL302_ACCOUNT_STRM_SCAN_PATH_KEY,
        _load_drive_account_config, normalize_account_posix_paths,
    )

    managed: set[str] = set()
    for account in db.scalars(select(DriveAccount)):
        data = _load_drive_account_config(account)
        for key in (DL302_ACCOUNT_DEFAULT_LIBRARY_ROOT_KEY, DL302_ACCOUNT_STRM_SCAN_PATH_KEY):
            for path in normalize_account_posix_paths(data.get(key)):
                name = path.strip("/").split("/", 1)[0]
                if _visible_directory(name):
                    managed.add(name)
    return managed


def group_library_roots(
    db: Session, config: dict[str, Any], base: Path, cached: dict[int, set[str]], limit: int,
) -> dict[str, list[dict[str, str]]]:
    scope = LibraryScope(db, config, "/")
    drives: set[str] = set()
    media = {root[1:] for paths in cached.values() for root in paths if _visible_directory(root[1:])}
    managed = managed_media_roots(db)
    if base.is_dir():
        for child in base.iterdir():
            if not _safe_directory(child):
                continue
            if child.name in scope.directories:
                if _contains_strm(child):
                    drives.add(child.name)
                    for sub in child.iterdir():
                        if sub.name not in media and _safe_directory(sub) and _contains_strm(sub):
                            media.add(sub.name)
            elif child.name not in media and _contains_strm(child):
                media.add(child.name)
    aliases = {scope.drive_dirs.get(d) for d in drives if d not in scope.account_dirs}
    for name, ids in scope.account_dirs.items():
        if _visible_directory(name) and any(root[1:] in media for aid in ids for root in cached.get(aid, ())):
            if not any(scope.types[aid] in aliases for aid in ids):
                drives.add(name)
    media -= scope.directories
    remaining = max(0, limit - 1)
    media_names = sorted(media) + sorted(managed - media - scope.directories)
    drive_names = sorted(drives)[:max(0, remaining - min(len(media_names), remaining // 2))]
    return {
        "all": [{"path": "/", "label": "/（全部媒体库）", "badge": "推荐 · 仅读本地缓存", "kind": "all"}],
        "drives": [{"path": "/" + n, "label": "/" + n, "badge": "按网盘", "kind": "drive"} for n in drive_names],
        "media_dirs": [{"path": "/" + n, "label": "/" + n, "badge": "媒体目录", "kind": "media_dir"}
                       for n in media_names[:remaining - len(drive_names)]],
    }


def index_local_strm_tree_scoped(strm_root: Path, *, root: str = "/", roots: list[str] | None = None) -> dict[str, Any]:
    """只遍历所选的互斥子树，索引键始终相对同一个 STRM 根目录。"""
    mediainfo_by_rel_path: dict[str, Path | None] = {}
    local_dir_files: dict[str, set[str]] = defaultdict(set)
    local_work_posters: set[str] = set()
    local_strm_items: list[dict[str, Any]] = []

    strm_root = strm_root.resolve()
    scopes = [local_scope_path(strm_root, sub) for sub in (roots or [root])]
    for dirpath, dirnames, filenames in chain.from_iterable(os.walk(scope) for scope in scopes):
        cur = Path(dirpath)
        dirnames[:] = [
            d for d in dirnames if not d.startswith(".") and not (cur / d).is_symlink()
            and not (hasattr(os.path, "isjunction") and os.path.isjunction(cur / d))
        ]
        try:
            rel_dir = cur.relative_to(strm_root).as_posix()
        except ValueError:
            rel_dir = ""
        norm_rel_dir = "/" + rel_dir.strip("/") if rel_dir and rel_dir != "." else "/"
        dir_low = norm_rel_dir.lower()
        dir_base_low = cur.name.lower()

        for fn in filenames:
            low = fn.lower()
            if low.endswith((".strm", "-mediainfo.json")) and (cur / fn).is_symlink():
                continue
            local_dir_files[dir_low].add(low)
            if low.endswith("-mediainfo.json"):
                stem_key = low[: -len("-mediainfo.json")]
                file_path = cur / fn
                rel_key = f"{dir_low.rstrip('/')}/{stem_key}"
                # 大小写归一后同名的两份文件无法唯一归属。
                mediainfo_by_rel_path[rel_key] = None if rel_key in mediainfo_by_rel_path else file_path
            elif low in _POSTER_EXACT_NAMES or (dir_base_low and low == f"{dir_base_low}.jpg"):
                local_work_posters.add(dir_low)
            elif low.endswith(".strm"):
                local_strm_items.append(
                    {
                        "account_name": "local_strm",
                        "full_path": _norm_posix_local(f"{norm_rel_dir.rstrip('/')}/{fn}"),
                        "name": fn,
                        "size": None,
                        "from_strm": True,
                    }
                )

    return {
        "mediainfo_by_rel_path": mediainfo_by_rel_path,
        "local_dir_files": local_dir_files,
        "local_work_posters": local_work_posters,
        "local_strm_items": local_strm_items,
    }


def build_stem_uniqueness_sets(
    videos: list[dict[str, Any]],
    local_idx: dict[str, Any],
) -> tuple[dict[str, set[tuple[str, str]]], dict[str, set[str]]]:
    """按完整目录记录冲突，避免同名剧集逐条扫描全库的同名文件。"""
    entry_dirs_by_stem: dict[str, set[tuple[str, str]]] = defaultdict(set)
    sidecar_dirs_by_stem: dict[str, set[str]] = defaultdict(set)
    for key, path in (local_idx.get("mediainfo_by_rel_path") or {}).items():
        if path is not None:
            parent, stem = posixpath.split(key)
            sidecar_dirs_by_stem[stem].add(parent)
    owners: dict[tuple[str, str], str] = {}
    for video in videos:
        stem = posixpath.splitext(str(video.get("name") or ""))[0].lower()
        if stem not in sidecar_dirs_by_stem:
            continue
        account = str(video.get("account_id") or video.get("account_name") or "")
        parent = posixpath.dirname(_norm_posix_local(video["full_path"])).lower()
        for directory in local_candidate_dirs(video, parent):
            if directory in sidecar_dirs_by_stem[stem]:
                key = (directory, stem)
                if owners.setdefault(key, account) != account:
                    sidecar_dirs_by_stem[stem].discard(directory)
                else:
                    entry_dirs_by_stem[stem].add((account, directory))
    return entry_dirs_by_stem, sidecar_dirs_by_stem


def local_candidate_dirs(video: dict[str, Any], directory: str) -> list[str]:
    """仅附加已核实的网盘目录。选择扫描范围不等同于配置路径映射。"""
    parent = directory.lower()
    if video.get("from_strm"):
        return [parent]
    account = str(video.get("account_name") or "").strip()
    prefixes = video.get("local_prefixes", (account,) if account and account != "local_strm" else ())
    return [f"/{prefix.lower()}{parent.rstrip('/')}" for prefix in prefixes] + [parent]


def resolve_mediainfo_path(
    video: dict[str, Any],
    local_idx: dict[str, Any],
    *,
    norm_root: str,
    known_accounts: set[str],
    entry_dirs_by_stem: dict[str, set[tuple[str, str]]],
    sidecar_dirs_by_stem: dict[str, set[str]],
) -> Path | None:
    """只按完整相对目录和文件名匹配。没有映射证据时不能省略云端根目录。"""
    fp = _norm_posix_local(str(video.get("full_path") or ""))
    stem = posixpath.splitext(str(video.get("name") or ""))[0].lower()
    if not stem:
        return None
    parent = posixpath.dirname(fp).lower()
    by_rel = local_idx.get("mediainfo_by_rel_path") or {}
    account = str(video.get("account_id") or video.get("account_name") or "")
    for directory in local_candidate_dirs(video, parent):
        hit = by_rel.get(f"{directory.rstrip('/')}/{stem}")
        if hit is None:
            continue
        if stem in sidecar_dirs_by_stem and directory not in sidecar_dirs_by_stem[stem]:
            continue
        if stem in entry_dirs_by_stem and (account, directory) not in entry_dirs_by_stem[stem]:
            continue
        if not video.get("from_strm") and directory == parent:
            if parent.lstrip("/").split("/", 1)[0] in known_accounts:
                return None
        return hit
    return None
