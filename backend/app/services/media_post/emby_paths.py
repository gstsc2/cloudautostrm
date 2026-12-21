"""Local paths are the only authority for creating temporary parents."""
from pathlib import Path
import logging
import os

from app.core.path_utils import create_media_directory

from app.core.net_safety import is_path_within

logger = logging.getLogger(__name__)


def missing_local(root_dir, raw):
    if not root_dir or not raw:
        return None
    try:
        base = Path(root_dir)
        path = Path(raw)
        if ".." in path.parts or any(part.casefold() == ".trash" for part in path.parts) or not base.is_dir():
            return None
        root = base.resolve(strict=True)
        if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in [base, *base.parents]):
            return None
        if not path.is_absolute():
            path = base / path
        rel = path.relative_to(base)
        cur = root
        for seg in rel.parts:
            if (os.name == "nt" and ":" in seg) or "\\" in seg:
                return None
            cur = cur / seg
            if cur.is_symlink() or getattr(cur, "is_junction", lambda: False)():
                return None
        if not is_path_within(cur.resolve(), root, strict_child=True):
            return None
        try:
            cur.lstat()
        except FileNotFoundError:
            return cur
    except (OSError, ValueError, RuntimeError) as exc:
        logger.debug("Emby local path unverifiable (%s)", type(exc).__name__)
    return None


def retry_missing_parent(root_dir, raw, request):
    path = missing_local(root_dir, raw)
    if not path:
        return None
    root = Path(root_dir).resolve(strict=True)
    created = []
    try:
        cur = root
        for seg in path.parent.relative_to(root).parts:
            cur = cur / seg
            if not missing_local(root, path):
                return None
            try:
                created_stat = create_media_directory(cur, stop_at=root)
            except FileExistsError:
                if not cur.is_dir() or cur.is_symlink() or getattr(cur, "is_junction", lambda: False)():
                    return None
            else:
                created.append((cur, created_stat))
        if created and missing_local(root, path):
            return request()
    finally:
        for directory, original in reversed(created):
            try:
                if (not directory.is_symlink() and directory.resolve() == directory
                        and is_path_within(directory.resolve(), root, strict_child=True)
                        and os.path.samestat(directory.lstat(), original)):
                    directory.rmdir()
            except OSError as exc:
                logger.debug("Preserving changed Emby directory (%s)", type(exc).__name__)
    return None
