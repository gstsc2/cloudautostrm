"""Snapshot direct children before changing FIDs or replacing directories with files."""
from sqlalchemy import select

from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as File


def snapshot_children(db, account, parent, path):
    if not parent.strip():
        return []
    if db.get_bind().dialect.name != "sqlite":
        from ..lsdir_engine.cache_versions import real_path
        return list(db.execute(select(File.id, real_path(), File.is_dir).where(
            File.account_id == account, File.parent_fid == parent)))
    query = select(File.id, File.full_path, File.is_dir).where(File.account_id == account)
    indexed = list(db.execute(query.where(File.parent_fid == parent)))
    if not indexed:
        return indexed  # Empty snapshots use the existing orphan subtree walk.
    prefix = path.rstrip("/") + "/"
    limit = prefix[:-1] + "0"
    # Read a bounded window of the BINARY path index. Skip the rest of a deep
    # subtree in one seek without issuing a query for every ordinary file.
    children = {row.id: row for row in indexed
                if row.full_path.startswith(prefix) and "/" not in row.full_path[len(prefix):]}
    lower = File.full_path > prefix
    while True:
        rows = db.execute(query.where(lower, File.full_path < limit).order_by(File.full_path).limit(512)).all()
        if not rows:
            break
        for row in rows:
            if "/" not in row.full_path[len(prefix):]:
                children[row.id] = row
        if len(rows) < 512:
            break
        last = rows[-1].full_path
        child, sep, _ = last[len(prefix):].partition("/")
        lower = File.full_path >= prefix + child + "0" if sep else File.full_path > last
    return list(children.values())
