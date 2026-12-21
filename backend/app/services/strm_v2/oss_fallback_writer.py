"""开源版只负责已投影的文件。沿用 CheckpointQueue.deliver，不维护第二份清单或删除流程。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from itertools import groupby
import logging
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat

from app.core.net_safety import is_path_within
from app.core.path_utils import ensure_world_readable_dir, ensure_world_readable_file
from app.services.dl302_strm_parts.shared_write import output_path

from .contracts import ApplyBatchPayload, BatchAck, StrmProjectionItem, validate_relative_path

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_BINARY = getattr(os, "O_BINARY", 0)
logger = logging.getLogger(__name__)


def _target(root: Path, rel: str) -> Path:
    validate_relative_path(rel)
    path = output_path(root, rel)
    if path is None or not is_path_within(path.resolve(), root, strict_child=True):
        raise PermissionError("输出路径超出指定目录或经过链接")
    return path


@contextmanager
def _parent(root: Path, parent: Path) -> Iterator[int | None]:
    """逐级打开目录，Linux 下后续的读、写、替换和清理均相对同一个目录句柄。"""
    missing = set()
    ancestor = parent
    while ancestor != root and not ancestor.exists():
        missing.add(ancestor)
        ancestor = ancestor.parent
    ensure_world_readable_dir(parent, stop_at=root, mode=0o755)
    if os.name == "nt":
        yield None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        current = root
        for part in parent.relative_to(root).parts:
            current /= part
            if current in missing:
                os.fsync(fd)
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
        os.fsync(fd)
    finally:
        os.close(fd)


def _finish_link(path: Path, parent_fd: int | None, before: os.stat_result) -> None:
    """首次发布在 link 和 unlink 之间断电，只移除同目录、同一文件的保留临时名。"""
    with os.scandir(parent_fd if parent_fd is not None else path.parent) as entries:
        for entry in entries:
            node = entry.name if parent_fd is not None else entry.path
            if (re.fullmatch(r"\.strmtmp\.[a-f0-9]{12}", entry.name)
                    and os.path.samestat(before, os.stat(node, dir_fd=parent_fd, follow_symlinks=False))):
                os.unlink(node, dir_fd=parent_fd)
                return
    raise PermissionError("目标文件还有其他链接，已保留")


def _read(path: Path, parent_fd: int | None, desired: bytes) -> bytes | None:
    name = path if parent_fd is None else path.name
    try:
        before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        logger.debug("目标文件尚未创建")
        return None
    if not stat.S_ISREG(before.st_mode):
        raise PermissionError("不能替换链接或特殊文件")
    fd = os.open(name, os.O_RDONLY | _NOFOLLOW | _BINARY | getattr(os, "O_NONBLOCK", 0), dir_fd=parent_fd)
    try:
        if not os.path.samestat(before, os.fstat(fd)):
            raise PermissionError("文件在检查期间发生变化")
        with os.fdopen(fd, "rb", closefd=False) as source:
            data = source.read(8193)
        if data == desired and before.st_nlink == 1 and os.name != "nt" and before.st_mode & 0o644 != 0o644:
            ensure_world_readable_file(fd, mode=0o644)
    finally:
        os.close(fd)
    if before.st_nlink == 2 and data == desired:
        _finish_link(path, parent_fd, before)
    elif before.st_nlink != 1:
        raise PermissionError("目标文件还有其他链接，已保留")
    return data


def _publish(root: Path, item: StrmProjectionItem, previous: StrmProjectionItem | None, parent_fd: int | None) -> bool:
    path = _target(root, item.rel_path)
    desired = item.strm_content.encode()
    old = _read(path, parent_fd, desired)
    if old == desired:
        return False
    if old is not None and (previous is None or old != previous.strm_content.encode()):
        raise PermissionError("文件不在原清单中或已被修改，已保留")
    name = path if parent_fd is None else path.name
    tmp = path.with_name(f".strmtmp.{secrets.token_hex(6)}")
    staging = tmp if parent_fd is None else tmp.name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _BINARY
    fd = os.open(staging, flags, 0o644, dir_fd=parent_fd)
    try:
        try:
            ensure_world_readable_file(fd, mode=0o644)
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(desired)
                stream.flush()
                os.fsync(fd)
        finally:
            os.close(fd)
        if _target(root, item.rel_path) != path or _read(path, parent_fd, desired) != old:
            raise PermissionError("写入期间目标发生变化，已保留原文件")
        if old is None:
            # 不覆盖检查后由用户新建的文件。
            os.link(staging, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        else:
            os.replace(staging, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        return True
    finally:
        try:
            os.unlink(staging, dir_fd=parent_fd)
        except FileNotFoundError:
            if old is None:
                raise


def _latest(items: tuple[StrmProjectionItem, ...]) -> dict[tuple[int, str], StrmProjectionItem]:
    sources = {}
    for item in items:
        if item.op == "delete" and item.strm_content:
            raise ValueError("删除记录不得包含播放地址")
        key = item.account_id, item.source_id
        last = sources.get(key)
        if last is not None and item.source_epoch == last.source_epoch and item != last:
            raise ValueError("同一文件版本的投影不一致")
        if last is None or item.source_epoch > last.source_epoch:
            sources[key] = item
    return sources


class OssFallbackWriter:
    """调用方提供既有清单的只读查询。没有归属证明时只新建或跳过一致内容。"""

    def __init__(self, root: Path, *, previous: Callable[[str], StrmProjectionItem | None] | None = None,
                 record: Callable[[StrmProjectionItem], None] | None = None, candidates=None):
        root = Path(root).absolute()
        if any(p.is_symlink() or getattr(p, "is_junction", lambda: False)() for p in (root, *root.parents)):
            raise PermissionError("媒体根目录不能经过链接")
        self.root = root.resolve(strict=True)
        if not self.root.is_dir() or self.root == self.root.parent:
            raise ValueError("请指定已挂载的媒体目录")
        self.previous = previous
        self.record = record
        # Production uses a disk-backed candidate index. A standalone writer retains
        # the same election semantics across successive batches in its lifetime.
        self._local = {} if candidates is None else None
        self.candidates = candidates or (lambda rel: self._local.get(rel, {}).values())
        self._owners = {}

    def _winner(self, rel, incoming, previous):
        if previous is not None and (previous.rel_path != rel or previous.op != "upsert"):
            raise ValueError("清单与目标文件不匹配")
        prior = list(self.candidates(rel))
        if previous is not None and not prior and self._local is not None and rel not in self._local:
            prior.append(previous)
        latest = _latest((*prior, *incoming.values()))
        active = [item for item in latest.values() if item.op == "upsert"]
        winner = min(active, key=StrmProjectionItem.rank_key, default=None)
        return latest, winner

    def apply_batch(self, payload: ApplyBatchPayload) -> BatchAck:
        sources = _latest(payload.items)
        candidates = {}
        for key, item in sources.items():
            _target(self.root, item.rel_path)
            candidates.setdefault(item.rel_path, {})[key] = item
        changed = []
        accepted = 0
        paths = sorted(candidates, key=lambda name: str(PurePosixPath(name).parent))
        for parent, group in groupby(paths, key=lambda name: str(PurePosixPath(name).parent)):
            wrote = False
            with _parent(self.root, self.root / parent) as fd:
                for rel in group:
                    previous = self.previous(rel) if self.previous else self._owners.get(rel)
                    latest, item = self._winner(rel, candidates[rel], previous)
                    if item is not None:
                        wrote |= _publish(self.root, item, previous, fd)
                        if self.record:
                            self.record(item)
                        elif not self.previous:
                            self._owners[rel] = item
                    # An inactive output stays protected until independent point verification.
                    accepted += int(item != previous)
                    if self._local is not None:
                        self._local[rel] = latest
            if wrote:
                changed.append(parent)
        return BatchAck(batch_id=payload.batch_id, durable=True, committed_dirs=tuple(changed),
                        accepted=accepted, ignored=len(payload.items) - accepted)
