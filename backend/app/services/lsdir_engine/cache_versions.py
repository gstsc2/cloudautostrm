"""Cache projection versions. All conflict comparisons use the effective new values."""

from datetime import datetime, timezone
from hashlib import sha256

from sqlalchemy import case, func, inspect, or_

from app.core.path_utils import escape_like
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache

_FIELDS = ("drive_type", "parent_fid", "fid", "pick_code", "content_hash", "full_path",
           "full_path_overflow", "name", "is_dir", "size", "updated_at_remote", "children_count")


def generation(now: datetime) -> int:
    utc = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return max(1, int(utc.timestamp() * 1_000_000))


def path_fields(path: str, mysql: bool) -> dict:
    # Keep the SQLite BINARY path index intact. MySQL has a 750-character unique key.
    key = path
    if mysql and len(path) > 750:
        name = path.rsplit("/", 1)[-1]
        dot = name.rfind(".")
        extension = name[dot:] if 0 < dot and len(name) - dot <= 255 else ""
        suffix = "~" + sha256(path.encode()).hexdigest()[:16] + extension
        key = path[:750 - len(suffix)] + suffix
    return dict(full_path=key, full_path_overflow=path if len(path) > 750 else None)


def path_key(db, path: str) -> str:
    if len(path) <= 750 or db.get_bind().dialect.name not in ("mysql", "mariadb"):
        return path
    return path_fields(path, mysql=True)["full_path"]


def match_paths(db, paths):
    """Indexed lookup plus the pre-extension MySQL digest key for migrated rows."""
    keys = list(paths)
    if db.get_bind().dialect.name in ("mysql", "mariadb"):
        keys = []
        for path in paths:
            keys.append(path_fields(path, True)["full_path"])
            if len(path) > 750:
                keys.append(path[:685] + "~" + sha256(path.encode()).hexdigest())
    return Cache.full_path.in_(keys)


def descendants(path: str):
    prefix = escape_like(path) + "/%"
    retained = 750 - 17 - 255
    if len(path) < retained:
        return Cache.full_path.like(prefix, escape="\\")
    # Narrow by the retained index prefix before checking the overflow text.
    return (Cache.full_path.like(escape_like(path[:retained]) + "%", escape="\\")
            & real_path().like(prefix, escape="\\"))


def real_path():
    return func.coalesce(func.nullif(Cache.full_path_overflow, ""), Cache.full_path)


def conflict_updates(old, new, *, force_parent: bool, mysql: bool):
    values = {key: new[key] for key in _FIELDS}
    if not force_parent:
        values["parent_fid"] = func.coalesce(old.parent_fid, new.parent_fid)
    for key in ("pick_code", "content_hash"):
        values[key] = func.coalesce(new[key], old[key])

    def changed(key):
        left, right = old[key], values[key]
        if mysql and key in {"full_path", "full_path_overflow", "fid", "pick_code", "content_hash"}:
            left, right = func.hex(left), func.hex(right)
        return left.is_distinct_from(right)

    differs = or_(old.source_epoch == 0, *(changed(key) for key in _FIELDS))
    epoch = case((differs, old.source_epoch + 1), else_=old.source_epoch)
    # MySQL assignments run left-to-right. Compare before replacing any column.
    return dict(source_epoch=epoch, **values, seen_gen=new.seen_gen,
                scanned_at=new.scanned_at, updated_at=new.updated_at)


def stamp_orm(row, seen_gen: int) -> None:
    row.seen_gen = seen_gen
    row.full_path_overflow = row.full_path if len(row.full_path) > 750 else None
    state = inspect(row)
    if not row.source_epoch or any(state.attrs[key].history.has_changes() for key in _FIELDS):
        row.source_epoch = (row.source_epoch or 0) + 1
