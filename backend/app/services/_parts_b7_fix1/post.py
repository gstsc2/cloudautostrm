"""Read-only views keep absolute destinations out of persisted relative plan fields."""
from pathlib import Path
import posixpath

from app.models.monitor_file_record import MonitorFileRecord


class LocalRefreshPaths(list):
    """Preserve refresh order while distinguishing local moves from generic path refreshes."""

    def __init__(self):
        super().__init__()
        self.sources = set()
        self.destinations = set()

    def classify_plex(self, plugin, results):
        succeeded = {row["local_path"] for row in results if row["ok"]}
        if not self.destinations or not self.destinations.issubset(succeeded):
            return
        roots = {posixpath.normpath(loc["path"].replace("\\", "/"))
                 for library in getattr(plugin, "_libraries", ()) or () for loc in library.get("Location", ())
                 if loc.get("path")}
        for row in results:
            path = posixpath.normpath(row["server_path"].replace("\\", "/"))
            if (not row["ok"] and not row["error"] and row["local_path"] in self.sources
                    and roots and not any(path == root or path.startswith(root.rstrip("/") + "/") for root in roots)):
                row["skipped"] = "source_outside_library"


class SettledItem:
    def __init__(self, item, destination):
        self._item = item
        self.target_dir = destination.parent.as_posix()
        self.target_name = destination.name

    def __getattr__(self, key):
        return getattr(self._item, key)


def settled_items(db, items, root):
    result = []
    for item in items:
        if item.status != "applied":
            result.append(item)
            continue
        landed = getattr(item, "_settled_dest", None)
        if not landed and getattr(item, "file_record_id", None):
            record = db.get(MonitorFileRecord, item.file_record_id)
            if record and record.fid == item.fid and record.status == "applied":
                landed = record.dest_path
        destination = Path(landed) if landed else Path(root) / (item.target_dir or "") / item.target_name
        if not destination.is_absolute() or ".." in destination.parts or not destination.resolve().is_relative_to(Path(root).resolve()):
            raise ValueError("无法确认本地整理落盘目录")
        result.append(SettledItem(item, destination))
    return result
