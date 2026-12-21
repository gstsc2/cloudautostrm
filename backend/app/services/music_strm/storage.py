"""Private ownership ledger and atomic music output."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import secrets
import stat

from app.core.net_safety import is_path_within
from app.core.path_utils import ensure_world_readable_dir, ensure_world_readable_file
from app.core.settings import settings
from app.services.backup_restore_parts.generational_state import assert_external_writes_enabled
from app.services.dl302_strm import is_cloudautostrm_owned_strm_url

from .config_store import safe_segment


def checked(root: Path, path: Path) -> Path:
    parts = path.relative_to(root).parts
    if not parts or not all(safe_segment(part) for part in parts):
        raise ValueError("文件路径无效。")
    for component in (path, *path.parents):
        if component.is_symlink() or getattr(component, "is_junction", lambda: False)():
            raise ValueError("目录中存在链接，已保留原文件。")
    if not is_path_within(path.resolve(), root.resolve(), strict_child=True):
        raise ValueError("文件超出音乐目录，已跳过。")
    return path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def owned(root, path, entry, prefix, *, replacing=False):
    if not entry or not checked(root, path).exists():
        return False
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_size != entry.get("bytes") or st.st_size > 30 << 20:
        return False
    with path.open("rb") as stream:
        if not os.path.samestat(st, os.fstat(stream.fileno())):
            return False
        body = stream.read(st.st_size + 1)
    if digest(body) != entry.get("sha256"):
        return False
    if path.suffix.lower() == ".strm":
        text = body.decode("utf-8")
        if replacing:
            # The byte digest binds this exact old address. Never persist its token in the ledger.
            return "/dl2/" in text and is_cloudautostrm_owned_strm_url(text, prefix_url=text.partition("/dl2/")[0])
        return (text.startswith(prefix.rstrip("/") + "/dl2/")
                and is_cloudautostrm_owned_strm_url(text, prefix_url=prefix))
    return path.suffix.lower() in {".jpg", ".png", ".lrc"}


def atomic_write(root: Path, path: Path, data: bytes, *, previous=None, prefix="", private=False):
    assert_external_writes_enabled("音乐同步")
    checked(root, path)
    if private:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
    else:
        ensure_world_readable_dir(path.parent, stop_at=root)
    tmp = checked(root, path.with_name(f".strmtmp.{secrets.token_hex(6)}"))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            ensure_world_readable_file(fd, mode=0o600 if private else 0o644)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        checked(root, tmp)
        checked(root, path)
        if private or owned(root, path, previous, prefix, replacing=True):
            os.replace(tmp, path)
        else:
            # Publish without replacing a local file created while the download was running.
            os.link(tmp, path)
    finally:
        checked(root, tmp).unlink(missing_ok=True)


class Manifest:
    def __init__(self):
        self.root = Path(settings.resolved_app_data_dir)
        self.path = checked(self.root, self.root / "music-strm" / "manifest.json")
        self.records = {}
        if self.path.exists():
            try:
                self.records = json.loads(self.path.read_text(encoding="utf-8"))
            except (ValueError, OSError) as exc:
                raise ValueError("无法读取音乐同步记录，请检查数据目录。") from exc
            if not isinstance(self.records, dict) or not all(isinstance(v, dict) for v in self.records.values()):
                raise ValueError("音乐同步记录损坏，已停止同步。")

    def save(self):
        data = json.dumps(self.records, ensure_ascii=False, separators=(",", ":")).encode()
        atomic_write(self.root, self.path, data, private=True)

    def entries(self, root, source, *, create):
        # Reusing an id after switching accounts or folders must never transfer ownership.
        key = digest(json.dumps([str(root.resolve()), source["id"], source["account_id"],
                                 source["cloud_path"], source["subdir_name"]], ensure_ascii=False).encode())
        return self.records.setdefault(key, {}) if create else self.records.get(key, {})
