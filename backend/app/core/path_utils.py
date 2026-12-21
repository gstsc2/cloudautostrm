"""通用路径规范化、共享媒体卷权限保护与 SQL LIKE 转义公共工具（位于 app/core，禁止反向依赖 services/extensions/api）。"""

from __future__ import annotations

from contextlib import contextmanager
import errno
import hashlib
import logging
import os
import secrets
import shutil
from pathlib import Path
import stat

logger = logging.getLogger(__name__)
_UNSUPPORTED_CHMOD = {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}

MEDIA_DIR_MODE = 0o755
MEDIA_FILE_MODE = 0o644
_DATABASE_SUFFIXES = tuple(ext + suffix for ext in (".db", ".sqlite", ".sqlite3")
                           for suffix in ("", "-wal", "-shm", "-journal"))


def escape_like(text: str | None) -> str:
    """统一转义 SQL LIKE 通配符（`\\` / `%` / `_`），配合 `.like(..., escape="\\\\")` 使用。"""
    return str(text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def normalize_parent_path(parent_path: str | None) -> str:
    """规范化云盘 POSIX 目录/文件路径为前导 `/`、无连续 `//` 且无尾部 `/`（根路径保留 `/`）。"""
    text = str(parent_path or "").strip() or "/"
    if not text.startswith("/"):
        text = "/" + text
    while "//" in text:
        text = text.replace("//", "/")
    if text != "/":
        text = text.rstrip("/")
    return text or "/"


def is_media_staging_name(name: str) -> bool:
    lower = name.lower()
    return (lower == ".tmp" or ".sync_tmp_" in lower
            or lower.startswith((".mediatmp.", ".strmtmp.", ".replace_bak_")))


def _private_file(path: Path) -> bool:
    name = path.name.lower()
    return (name in {"secrets.json", "config", ".env"}
            or name.startswith(("config.", "secrets.", ".env."))
            or name.endswith(_DATABASE_SUFFIXES)
            or path.suffix.lower() in {".key", ".pem"})


def _checked_media_path(path: Path | str, *, stop_at: Path | str | None = None) -> Path:
    if ".." in Path(path).parts:
        raise PermissionError(f"媒体路径不能包含上级目录: {path}")
    target = Path(os.path.abspath(path))
    if target.is_symlink() or (hasattr(target, "is_junction") and target.is_junction()):
        raise PermissionError(f"媒体路径不能经过符号链接: {target}")
    if stop_at is None:
        # Trust the existing mount prefix, leaving missing components lexical.
        boundary = target.parent
        while not boundary.exists() and boundary != boundary.parent:
            boundary = boundary.parent
    else:
        boundary = Path(os.path.abspath(stop_at))
    root = boundary.resolve()
    if target.is_relative_to(boundary):
        target = root / target.relative_to(boundary)
    elif not target.is_relative_to(root):
        raise PermissionError(f"媒体目录超出授权范围: {target}")
    for component in (target, *target.parents):
        if component == root:
            break
        if component.is_symlink() or (hasattr(component, "is_junction") and component.is_junction()):
            raise PermissionError(f"媒体路径不能经过符号链接: {component}")
    return target


def create_media_directory(path: Path, *, stop_at: Path) -> os.stat_result:
    """Create one directory exclusively. Never change permissions on an existing parent."""
    target = _checked_media_path(path, stop_at=stop_at)
    target.mkdir(mode=MEDIA_DIR_MODE)
    st = target.lstat()
    if not stat.S_ISDIR(st.st_mode) or getattr(target, "is_junction", lambda: False)():
        raise PermissionError(f"非普通媒体目录: {target}")
    if os.name != "nt" and st.st_mode & MEDIA_DIR_MODE != MEDIA_DIR_MODE:
        _add_media_permissions(target, st, MEDIA_DIR_MODE)
    return st


def ensure_world_readable_dir(
    path: Path | str,
    *,
    mode: int = MEDIA_DIR_MODE,
    stop_at: Path | str | None = None,
) -> None:
    """Repair an inclusive media root. Without a root only create parents and repair the leaf."""
    target = _checked_media_path(path, stop_at=stop_at)
    root = Path(stop_at).resolve() if stop_at is not None else target
    while not root.parent.exists() and root.parent != root:
        root = root.parent
    private_roots = {Path(__file__).resolve().parents[2] / "data"}
    if os.environ.get("APP_DATA_DIR"):
        private_roots.add(Path(os.environ["APP_DATA_DIR"]).resolve())
    directory = root
    for part in ("", *target.relative_to(root).parts):
        directory = directory / part
        if directory in private_roots or directory.parent == directory:
            raise PermissionError(f"禁止更改私有数据目录或文件系统根目录权限: {directory}")
        directory.mkdir(exist_ok=True)
        st = directory.lstat()
        if not stat.S_ISDIR(st.st_mode) or directory.is_symlink():
            raise PermissionError(f"非普通媒体目录: {directory}")
        if os.name == "nt":
            os.chmod(directory, mode)
        elif st.st_mode & mode != mode:
            _add_media_permissions(directory, st, mode)


def ensure_local_sync_root(root: Path) -> None:
    """Keep the data parent private even on the first sync in a fresh container."""
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    ensure_world_readable_dir(root, stop_at=root)


def _chmod_media_fd(fd: int, mode: int, st: os.stat_result | None = None) -> None:
    try:
        os.fchmod(fd, mode)
    except OSError as exc:
        # 私有文件收紧权限时不能降级。共享卷仍由实际的打开、写入操作裁决权限。
        if mode & 0o077 == 0 or exc.errno not in _UNSUPPORTED_CHMOD | {errno.EPERM, errno.EACCES}:
            raise
        if st is None:
            st = os.fstat(fd)
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            raise
        if exc.errno not in _UNSUPPORTED_CHMOD and (not hasattr(os, "geteuid") or st.st_uid == os.geteuid()):
            raise
        logger.debug("共享媒体卷不允许调整权限，保留现有权限（错误号 %s）", exc.errno)


def _add_media_permissions(path: Path, expected: os.stat_result, mode: int) -> None:
    # Pin the inode and check it against lstat before changing permissions.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if stat.S_ISDIR(expected.st_mode):
        flags |= os.O_DIRECTORY
    fd = os.open(path, flags)
    try:
        actual = os.fstat(fd)
        if not os.path.samestat(actual, expected):
            raise PermissionError(f"媒体路径已变更: {path}")
        _chmod_media_fd(fd, stat.S_IMODE(actual.st_mode) | mode, actual)
    finally:
        os.close(fd)


def ensure_world_readable_file(
    fd_or_path: int | Path | str,
    *,
    mode: int = MEDIA_FILE_MODE,
    stop_at: Path | str | None = None,
) -> None:
    """Grant read access to a regular media output, preserving existing group write bits."""
    if isinstance(fd_or_path, int):
        if hasattr(os, "fchmod"):
            _chmod_media_fd(fd_or_path, mode)
        return
    path = Path(fd_or_path)
    path = _checked_media_path(path, stop_at=stop_at)
    if _private_file(path):
        return
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        return
    if os.name == "nt":
        os.chmod(path, mode)
    elif st.st_mode & mode != mode:
        _add_media_permissions(path, st, mode)


def _media_sha256(path: Path, expected: os.stat_result) -> str:
    """Hash a pinned regular file and reject changes to the handle or directory entry."""
    def check(actual):
        if (not stat.S_ISREG(actual.st_mode) or not os.path.samestat(actual, expected)
                or actual.st_size != expected.st_size or actual.st_mtime_ns != expected.st_mtime_ns):
            raise OSError("核对期间文件已变化，已保留源文件")

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    digest = hashlib.sha256()
    fd = os.open(path, flags)
    try:
        check(os.fstat(fd))
        remaining = expected.st_size
        while remaining:
            chunk = os.read(fd, min(remaining, 1024 * 1024))
            if not chunk:
                raise OSError("读取文件不完整，已保留源文件")
            digest.update(chunk)
            remaining -= len(chunk)
        check(os.fstat(fd))
        check(path.lstat())
    finally:
        os.close(fd)
    return digest.hexdigest()


def media_identity(path: Path | str, *, symlink: bool = False, with_sha256: bool = False) -> dict:
    """只取目录项本身的身份。没有可靠文件编号时不能据此删除。"""
    target = Path(path)
    if not target.is_absolute() or ".." in target.parts:
        raise ValueError("请使用完整的文件路径")
    st = target.lstat()
    expected = stat.S_ISLNK if symlink else stat.S_ISREG
    if not expected(st.st_mode) or getattr(target, "is_junction", lambda: False)():
        raise ValueError("文件类型已改变，已保留文件")
    identity = {"path": target.as_posix(), "st_dev": st.st_dev, "st_ino": st.st_ino,
                "size": st.st_size, "mtime_ns": st.st_mtime_ns, "symlink": symlink}
    if with_sha256 and not symlink:
        identity["sha256"] = _media_sha256(target, st)
    return identity


def matches_media_identity(path: Path | str, saved: object, *, symlink: bool = False) -> bool:
    fields = ("st_dev", "st_ino", "size", "mtime_ns")
    if (not isinstance(saved, dict) or not saved.get("st_ino") or saved.get("symlink") is not symlink
            or any(type(saved.get(key)) is not int for key in fields)):
        return False
    try:
        return media_identity(path, symlink=symlink, with_sha256="sha256" in saved) == saved
    except (OSError, ValueError) as exc:
        logger.debug("无法核对本地文件，已保留：%s", exc)
        return False


def verify_media_symlink(link: Path, source: Path) -> None:
    """仅允许指向指定普通文件的软链接。绝不通过链接调整源文件权限。"""
    from app.core.net_safety import validate_local_organize_path

    validate_local_organize_path(str(link.parent), field_name="target_dir")
    validate_local_organize_path(str(source), field_name="origin_path")
    _checked_media_path(source, stop_at=source.anchor)
    _checked_media_path(link.parent, stop_at=link.anchor)
    if not link.is_symlink():
        raise PermissionError("目标已不是软链接，已保留文件")
    actual = link.readlink()
    if (_private_file(source) or not source.is_file() or not actual.is_absolute() or actual.is_symlink()
            or link.resolve(strict=True) != source.resolve(strict=True)):
        raise PermissionError("软链接没有指向所选的原文件，已停止整理")


def create_media_symlink(source: Path, link: Path, *, stop_at=None) -> dict:
    from app.core.net_safety import validate_local_organize_path

    validate_local_organize_path(str(source), field_name="origin_path")
    validate_local_organize_path(str(link), field_name="target_path")
    _checked_media_path(source, stop_at=source.anchor)
    _checked_media_path(link, stop_at=stop_at or link.anchor)
    if not source.is_absolute() or not link.is_absolute() or _private_file(source) or not source.is_file():
        raise PermissionError("只能为允许目录内的普通文件创建软链接")
    try:
        os.symlink(source, link)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            raise PermissionError("当前账户没有创建软链接的权限，请检查系统设置") from exc
        raise
    created = media_identity(link, symlink=True)
    try:
        verify_media_symlink(link, source)
        return created
    except Exception:
        if matches_media_identity(link, created, symlink=True):
            link.unlink()
        raise


def copy_media_no_replace(source: Path, target: Path, *, stop_at=None) -> dict:
    """先完整写入同目录临时文件，再用独占方式发布，保留原修改时间。"""
    published = {}
    with source.open("rb") as src:
        original = os.fstat(src.fileno())
        with media_output(target, stop_at=stop_at, exclusive=True, published=published, timestamps=(
                original.st_atime_ns, original.st_mtime_ns)) as dst:
            shutil.copyfileobj(src, dst)
    return published


def verify_published_media(published: dict, *, require_digest: bool = False) -> None:
    """Recheck the exact publication after acquiring the source deletion lock."""
    if (not published.get("path") or (require_digest and not published.get("sha256"))
            or not matches_media_identity(published["path"], published)):
        raise OSError("复制后目标文件身份已变化，已保留源文件")


def _publish_exclusive(tmp: Path, target: Path) -> None:
    try:
        os.link(tmp, target)
        return
    except OSError as exc:
        if (exc.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM, errno.EXDEV, errno.EMLINK}
                and getattr(exc, "winerror", None) not in {1, 50}):
            raise
    if os.name == "nt":
        os.rename(tmp, target)  # Windows rename always rejects an existing target.
        return
    import ctypes
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOTSUP, "文件系统不支持独占发布，已保留源文件")
    if rename(-100, os.fsencode(tmp), -100, os.fsencode(target), 1) != 0:  # AT_FDCWD, RENAME_NOREPLACE
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target)


@contextmanager
def media_output(path: Path | str, *, stop_at=None, file_mode=MEDIA_FILE_MODE, dir_mode=MEDIA_DIR_MODE,
                 exclusive=False, timestamps=None, published: dict | None = None):
    """Publish a complete file and optionally bind its identity to the staged handle."""
    target = _checked_media_path(path, stop_at=stop_at)
    private = _private_file(target)
    ensure_world_readable_dir(target.parent, mode=0o700 if private else dir_mode, stop_at=stop_at)
    tmp = target.with_name(f".mediatmp.{secrets.token_hex(6)}")
    stream = tmp.open("xb")
    try:
        with stream:
            yield stream
            stream.flush()
            if hasattr(os, "fchmod"):
                ensure_world_readable_file(stream.fileno(), mode=0o600 if private else file_mode)
            elif not private:
                ensure_world_readable_file(tmp, mode=file_mode, stop_at=stop_at)
            if exclusive or published is not None:
                os.fsync(stream.fileno())
                written = os.fstat(stream.fileno())
        if timestamps is not None:
            if os.utime in os.supports_follow_symlinks:
                os.utime(tmp, ns=timestamps, follow_symlinks=False)
            else:
                os.utime(_checked_media_path(tmp, stop_at=stop_at), ns=timestamps)
        if exclusive or published is not None:
            # Windows finalizes write times at close. Bind the final timestamp before publication.
            staged = media_identity(tmp, with_sha256=True)
            if not written.st_ino or (written.st_dev, written.st_ino, written.st_size) != (
                    staged["st_dev"], staged["st_ino"], staged["size"]):
                raise OSError("暂存文件已被替换，已保留源文件")
            staged["path"] = target.as_posix()
        if exclusive:
            _publish_exclusive(tmp, target)
        else:
            os.replace(tmp, target)
        if exclusive or published is not None:
            verify_published_media(staged, require_digest=True)
            if published is not None:
                published.update(staged)
    finally:
        tmp.unlink(missing_ok=True)


def write_world_readable_bytes(
    path: Path | str,
    data: bytes,
    *,
    stop_at: Path | str | None = None,
    file_mode: int = MEDIA_FILE_MODE,
    dir_mode: int = MEDIA_DIR_MODE,
) -> None:
    with media_output(path, stop_at=stop_at, file_mode=file_mode, dir_mode=dir_mode) as stream:
        stream.write(data)


def write_world_readable_text(path: Path | str, data: str, *, stop_at: Path | str | None = None) -> None:
    write_world_readable_bytes(path, data.encode("utf-8"), stop_at=stop_at)


__all__ = [
    "MEDIA_DIR_MODE", "MEDIA_FILE_MODE", "create_media_directory", "ensure_local_sync_root", "ensure_world_readable_dir", "ensure_world_readable_file",
    "copy_media_no_replace", "create_media_symlink", "media_identity", "matches_media_identity", "verify_media_symlink",
    "escape_like", "is_media_staging_name", "media_output", "normalize_parent_path", "verify_published_media",
    "write_world_readable_bytes", "write_world_readable_text",
]
