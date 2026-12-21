"""Preflight local restore archives before reading metadata or writing any member."""
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path
import stat
import zipfile


def validate_member_path(name: str) -> str:
    parts = name.split("/")
    if ("\x00" in name or "\\" in name or ":" in name or len(name) > 1024 or len(parts) > 32
            or any(part in ("", ".", "..") or part.endswith((" ", ".")) for part in parts)):
        raise ValueError("安全限制：归档条目路径非法或包含路径穿越")
    return name


def check_zip_budget(sizes: Iterable[int], *, max_entries: int, max_bytes: int, max_member_bytes: int) -> None:
    """Count every member, including metadata, using uncompressed lengths."""
    remaining = max_bytes
    for count, size in enumerate(sizes, 1):
        if count > max_entries:
            raise ValueError("安全限制：归档成员数过多")
        remaining -= size
        if size < 0 or remaining < 0 or size > max_member_bytes:
            raise ValueError("安全限制：归档解压体积超过上限")


@contextmanager
def bounded_zip(path: Path | str, *, max_entries: int, max_bytes: int, max_member_bytes: int):
    """Use the same open file for preflight and extraction, including ZIP64 archives."""
    with Path(path).open("rb") as fp:
        # ZipFile materializes the entire directory. Use its ZIP64-aware parser first,
        # then check the actual entry count independently of the declared count.
        end = zipfile._EndRecData(fp)
        if not end:
            raise ValueError("归档格式无效")
        if end[zipfile._ECD_ENTRIES_TOTAL] > max_entries or end[zipfile._ECD_SIZE] > 16 << 20:
            raise ValueError("安全限制：归档成员数过多或目录过大")
        with zipfile.ZipFile(fp) as archive:
            check_zip_budget((info.file_size for info in archive.infolist()), max_entries=max_entries,
                             max_bytes=max_bytes, max_member_bytes=max_member_bytes)
            names = set()
            for info in archive.infolist():
                name = validate_member_path(info.orig_filename.removesuffix("/"))
                mode = stat.S_IFMT(info.external_attr >> 16)
                if mode == stat.S_IFLNK:
                    raise ValueError("安全限制：归档包含非法符号链接")
                if mode not in (0, stat.S_IFREG, stat.S_IFDIR) or info.flag_bits & 1:
                    raise ValueError("安全限制：归档包含特殊文件或加密条目")
                if name in names:
                    raise ValueError("安全限制：归档包含重复成员名")
                names.add(name)
            yield archive
