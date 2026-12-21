"""A path and an ID describe the same selection, never two independent targets."""
import posixpath

from app.core.errors import bad_request


def reject_selection():
    raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "网盘路径、文件编号或类型已改变，已停止整批删除，请重新预览")


def selected_targets(ctx):
    from app.services import drive_trash, trash_verification as verify
    from app.services.delete_protection import live_cache_fid

    by_path, by_fid = ctx["cache_by_path"], ctx["cache_by_fid"]
    targets, paths = {}, {}
    for item in ctx["items"]:
        fid = str(item.get("fid") or "").strip()
        cached = by_fid.get(fid, {})
        path = drive_trash._validate_trash_path(item.get("path") or cached.get("path"))
        if (cached and cached["path"] != path) or (fid.startswith("/") and fid != path):
            reject_selection()
        row = by_path.get(path, {})
        fid = live_cache_fid(fid, path, ctx["drive_type"])
        if not fid:
            reject_selection()
        verify.guard_target(fid, ctx["root_fid"])
        folder = item.get("is_dir", row.get("is_dir", cached.get("is_dir")))
        if (type(folder) is not bool or row.get("fid", fid) != fid or row.get("is_dir", folder) != folder
                or cached.get("is_dir", folder) != folder or paths.setdefault(path, fid) != fid):
            reject_selection()
        target = dict(path=path, fid=fid, is_dir=folder, name=posixpath.basename(path),
                      size=int(row.get("size") or item.get("size") or 0))
        if ctx["drive_type"] == "aliyun":
            target["expected_parent_fid"] = row.get("parent_fid") or cached.get("parent_fid") or item.get("parent_fid")
        if fid.startswith("/"):
            if item.get("size") is not None and row.get("expected_size") not in (None, item["size"]):
                reject_selection()
            target["expected_size"] = item.get("size") if item.get("size") is not None else row.get("expected_size")
            modified = verify.remote_modified(item)
            target["expected_modified"] = row.get("expected_modified") or modified
            if modified and row.get("display_modified") and not verify.same_display_time(modified, row["display_modified"]):
                reject_selection()
        if targets.setdefault(fid, target) != target:
            reject_selection()
    return list(targets.values())


def check_selection(items, targets, drive_type):
    from app.services.delete_protection import live_cache_fid, norm_cloud_path

    resolved = {entry["path"]: entry for entry in targets}
    if len(resolved) != len(targets) or len(resolved) != len({norm_cloud_path(i["path"]) for i in items}):
        reject_selection()
    for item in items:
        path = norm_cloud_path(item["path"])
        target = resolved.get(path)
        fid = str(item.get("fid") or "")
        if (not target or fid.startswith("/") and fid != path
                or fid and live_cache_fid(fid, path, drive_type) != target["fid"]
                or item.get("is_dir") is not None and item["is_dir"] != target["is_dir"]):
            reject_selection()
