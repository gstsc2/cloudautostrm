"""按父目录复用孤儿清理索引，路径授权始终在实际删除前独立检查。"""
from __future__ import annotations

from collections import Counter, defaultdict
import logging
from pathlib import Path, PurePosixPath
from typing import Literal

from app.core.net_safety import is_path_within

logger = logging.getLogger(__name__)
DeleteStatus = Literal["deleted", "already_missing", "delete_failed", "protected_skip"]


def _linked(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _prefixes(stem: str):
    for i, char in enumerate(stem):
        if char in ".- ":
            yield stem[:i]


class DirectoryIndex:
    """只缓存当前父目录。字幕归最长匹配的 STRM 文件名，版本计数随删除递减。"""

    def __init__(self):
        self.parent = None
        self.loaded = False
        self.names = set()
        self.stems = Counter()
        self.versions = Counter()
        self.subtitles = defaultdict(list)

    def _load(self, parent):
        from app.services.dl302_strm import _SIDECAR_SUBTITLE_EXTS, _VIDEO_EXTS

        self.loaded = True
        self.parent = parent
        subtitles = []
        try:
            for path in parent.iterdir():
                self.names.add(path.name.lower())
                sfx = path.suffix.lower()
                if sfx == ".strm" or sfx in _VIDEO_EXTS:
                    stem = path.stem.lower()
                    self.stems[stem] += 1
                    self.versions.update(_prefixes(stem))
                elif sfx in _SIDECAR_SUBTITLE_EXTS:
                    subtitles.append(path)
        except OSError as exc:
            logger.debug("列举 STRM 伴随文件失败 dir=%s err=%s", parent, exc)
            self.parent = None
            return
        for path in subtitles:
            # 只登记最长的点分前缀，短文件名不会抢走长文件名的字幕。
            stem = path.stem.lower()
            while stem:
                if stem in self.stems:
                    self.subtitles[stem].append(path)
                    break
                stem = stem.rpartition(".")[0]

    def remove_sidecars(self, target: Path, root: Path) -> int:
        from app.services.dl302_strm import _SIDECAR_IMAGE_EXTS

        stem = target.stem
        key = stem.lower()
        if self.parent != target.parent or not self.stems[key]:
            return 0
        self.stems[key] -= 1
        self.versions.subtract(_prefixes(key))
        if self.stems[key]:
            return 0
        candidates = self.subtitles.pop(key, [])
        candidates.extend((target.with_name(f"{stem}-mediainfo.json"), target.with_name(f"{stem}.nfo")))
        if not self.versions[key]:
            for suffix in ("-thumb", "-poster", "-fanart", "-backdrop", "-banner", "-landscape",
                           "-clearlogo", "-clearart", "-logo", "-disc", "-cover", ""):
                candidates.extend(target.with_name(f"{stem}{suffix}{ext}") for ext in _SIDECAR_IMAGE_EXTS)
        removed = 0
        for path in candidates:
            if path.name.lower() not in self.names:
                continue
            try:
                if path.is_file() and not _linked(path) and is_path_within(path.resolve(), root, strict_child=True):
                    path.unlink()
                    removed += 1
            except OSError as exc:
                logger.debug("清理 STRM 同名 sidecar 失败 path=%s err=%s", path, exc)
        return removed


def clean_parents(parents, root: Path) -> None:
    """先收集并去重所有祖先。只尝试删除空目录，不推断剩余文件的归属。"""
    base = root.resolve()
    pending = set()
    for current in parents:
        if current is None or base not in current.parents:
            continue
        while current != base and current not in pending:
            pending.add(current)
            current = current.parent
    for current in sorted(pending, key=lambda p: len(p.parts), reverse=True):
        try:
            if not _linked(current) and current.resolve() == current:
                current.rmdir()
        except OSError as exc:
            logger.debug("清理空 STRM 目录跳过 path=%s err=%s", current, exc)


def _clean_parents(current, resolved_root):
    clean_parents([current], resolved_root)
    return 0


def grouped_paths(paths):
    from itertools import groupby
    import posixpath

    for _, group in groupby(sorted(paths, key=posixpath.dirname), key=posixpath.dirname):
        yield DirectoryIndex(), group


def delete_managed(root: Path, relative: str, index: DirectoryIndex | None = None) -> tuple[DeleteStatus, int]:
    rel = PurePosixPath(str(relative or "").replace("\\", "/"))
    if (rel.is_absolute() or rel.suffix.lower() != ".strm"
            or any(p.casefold() in {"..", ".trash"} or ":" in p or "\x00" in p for p in rel.parts)):
        return "protected_skip", 0
    try:
        if _linked(root):
            return "protected_skip", 0
        base = root.resolve()
        parent = base
        for segment in rel.parts[:-1]:
            parent /= segment
            if _linked(parent):
                return "protected_skip", 0
        if parent.resolve() != parent:
            return "protected_skip", 0
        target = parent / rel.name
        if target.is_symlink():
            target.unlink()  # 仅移除叶子链接，绝不追随或清理其伴随文件
            return "deleted", 0
        if _linked(target) or not is_path_within(target.resolve(), base, strict_child=True):
            return "protected_skip", 0
        target.lstat()
        siblings = index or DirectoryIndex()
        if not siblings.loaded:
            siblings._load(parent)
        if parent.resolve() != parent or _linked(parent) or _linked(target):
            return "protected_skip", 0
        target.unlink()
    except FileNotFoundError:
        return "already_missing", 0
    except OSError as exc:
        logger.warning("删除 STRM 失败，保留清单待重试 path=%s err=%s", relative, exc)
        return "delete_failed", 0
    removed = siblings.remove_sidecars(target, base)
    if index is None:
        _clean_parents(parent, base)
    return "deleted", removed
