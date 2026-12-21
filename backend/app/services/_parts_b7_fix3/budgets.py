"""Low-cost probes run before allocating whole-library maps."""
import logging

from sqlalchemy import select

from app.db import memory_profile
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache

MAX_ROWS = 50_000
MAX_MANIFEST_BYTES = 16 * 1024 * 1024


def library_guard(db, index_id):
    if memory_profile._current()[1]["resolved_tier"] == "eco":
        return "当前使用 eco 低内存档"
    # Limit the scan even on a multi-million row catalog. Count all non-directory
    # rows as an upper bound since source roots and extension rules can overlap.
    for query in (select(index_id), select(Cache.id).where(Cache.is_dir.is_(False))):
        if db.scalar(query.offset(MAX_ROWS).limit(1)) is not None:
            return f"索引或候选文件缓存超过 {MAX_ROWS:,} 条"
    return ""


def check_manifest(path):
    try:
        return path.stat().st_size <= MAX_MANIFEST_BYTES
    except FileNotFoundError:
        return True
    except OSError as exc:
        logging.getLogger(__name__).warning("STRM 清单不可读: %s", exc)
        return False


def strm_guard(db, config=None):
    from pathlib import Path
    from app.models.strm_manifest_entry import StrmManifestEntry
    from app.services import dl302_strm as strm

    reason = library_guard(db, StrmManifestEntry.id)
    if reason or config is None:
        return reason
    mode = strm._normalize_strm_mode(config.get("strm_mode") or "auto")
    path = Path(config.get("strm_root_dir") or "/strm") / f"{strm._MANIFEST_PREFIX}{mode}.json"
    if not check_manifest(path):
        return "旧清单过大或无法读取"
    # Legacy manifests are JSON arrays of path strings. Count entries without
    # loading a potentially huge Python list of tiny strings.
    try:
        if path.is_file() and not path.is_symlink():
            import json
            decoder = json.JSONDecoder()
            with path.open("rb") as source:
                contents = source.read(MAX_MANIFEST_BYTES + 1)
            if len(contents) > MAX_MANIFEST_BYTES:
                return "旧清单过大，请按目录分批处理"
            raw = contents.decode("utf-8")
            pos, count = 0, 0
            while pos < len(raw):
                if raw[pos] in " [\r\n\t,":
                    pos += 1
                    continue
                if raw[pos] == "]":
                    break
                if raw[pos] != '"':
                    return "旧清单格式无效"
                _, pos = decoder.raw_decode(raw, pos)
                count += 1
                if count > MAX_ROWS:
                    return f"旧清单超过 {MAX_ROWS:,} 条"
    except (OSError, ValueError):
        return "无法读取旧清单"
    return ""


def refuse(reason):
    from app.core.errors import bad_request
    raise bad_request("LIBRARY_REPAIR_LIMIT_EXCEEDED", reason + "，请缩小范围，按目录分批处理或逐层浏览磁盘。")


def check_rows(count):
    if count > MAX_ROWS:
        refuse(f"文件或目录数量超过 {MAX_ROWS:,} 条")


def directory_entries(path):
    import os
    from itertools import islice

    with os.scandir(path) as entries:
        rows = list(islice(entries, MAX_ROWS + 1))
    check_rows(len(rows))
    return rows


def iter_strm_files(root):
    """Keep only the pending directories, never sort a whole volume into memory."""
    import os
    from pathlib import Path
    from app.core.net_safety import is_path_within

    resolved = root.resolve()
    stack = [resolved]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.name.startswith(".") or entry.is_symlink():
                            continue
                        directory = entry.is_dir(follow_symlinks=False)
                        if not directory and not (entry.name.lower().endswith(".strm") and entry.is_file(follow_symlinks=False)):
                            continue
                        path = Path(entry.path).resolve()
                    except OSError as exc:
                        logging.getLogger(__name__).debug("跳过不可读条目 %s: %s", entry.path, exc)
                        continue
                    if not is_path_within(path, resolved, strict_child=True):
                        continue
                    if directory:
                        check_rows(len(stack) + 1)
                        stack.append(path)
                    else:
                        yield path, path.relative_to(resolved).as_posix()
        except OSError as exc:
            logging.getLogger(__name__).debug("跳过不可读目录 %s: %s", current, exc)
