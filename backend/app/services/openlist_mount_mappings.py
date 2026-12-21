"""OpenList 删源任务发现。映射只证明目录归属，不授予删盘权限。"""

from dataclasses import dataclass
from urllib.parse import unquote

from sqlalchemy import select
from sqlalchemy.orm import raiseload

from app.db.config_store import read_config_raw
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.models.drive_account import DriveAccount
from app.models.sync_task import SyncTask
from app.services.drama_cross_drive import restricted_role

MAPPINGS_KEY = "openlist_mount_mappings"


def strict_path(value):
    if not isinstance(value, str) or not value.startswith("/") or "//" in value:
        return ""
    path = value.removesuffix("/")
    if not path or "\\" in path or unquote(path) != path or any(ord(c) < 32 for c in path):
        return ""
    if any(not s.strip() or s != s.strip() or s in (".", "..") for s in path[1:].split("/")):
        return ""
    return path


def within(path, root):
    path, root = path.casefold(), root.casefold()
    return bool(root and path and (path == root or path.startswith(root + "/")))


def _suffix(path, root):
    # casefold 可能改变字符数，按段截取并保留原文件名。
    return "/".join(path.split("/")[root.count("/") + 1:])


@dataclass(frozen=True)
class Mount:
    prefix: str
    account_id: int
    root: str


def load_mounts(db):
    raw = read_config_raw(db, MAPPINGS_KEY, strict=True)
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("挂载映射应为列表")
    mounts = []
    for row in raw:
        if not isinstance(row, dict):
            raise ValueError("挂载映射缺少目录和账号")
        prefix = strict_path(row.get("openlist_mount_prefix"))
        root = strict_path(row.get("cloud_root_path"))
        aid = row.get("account_id")
        if not prefix or not root or type(aid) is not int or aid <= 0:
            raise ValueError("挂载目录或账号无效")
        if any(within(prefix, m.prefix) or within(m.prefix, prefix) for m in mounts):
            raise ValueError("挂载目录重复或重叠，无法确定归属")
        mounts.append(Mount(prefix, aid, root))
    if not mounts:
        return ()
    # 使用账号探测结果，判重读事务内不发起网络请求。禁用或失联后立即停止发现。
    accounts = db.scalars(select(DriveAccount).where(
        DriveAccount.id.in_({m.account_id for m in mounts}), DriveAccount.enabled.is_(True),
        DriveAccount.runtime_status.is_(None) | DriveAccount.runtime_status.in_(("", "active")),
        DriveAccount.probe_fail_count == 0,
        DriveAccount.drive_type.in_(tuple(AdapterFactory.ADAPTER_MAP)),
    ).execution_options(populate_existing=True))
    valid = {a.id for a in accounts if a.name.strip() and not restricted_role(a)}
    return tuple(m for m in mounts if m.account_id in valid)


def resolve_mount(mounts, value):
    path = strict_path(value)
    for m in mounts:
        if within(path, m.prefix):
            suffix = _suffix(path, m.prefix)
            return m.account_id, m.root + ("/" + suffix if suffix else "")
    return None


def valid_source_task(task):
    if not strict_path(task.source_path) or task.source_account_id is not None or task.target_account_id is not None:
        return False
    if task.target_type == "openlist":
        return bool(strict_path(task.target_path))
    return task.target_type == "local" and bool(strict_path("/" + str(task.target_path or "").lstrip("/")))


def discover_sources(db, requested_ids, savepath):
    save = strict_path(savepath)
    if not requested_ids or not save or not (mounts := load_mounts(db)):
        return
    tasks = db.scalars(select(SyncTask).options(raiseload("*")).where(
        SyncTask.enabled.is_(True), SyncTask.source_type == "openlist",
        SyncTask.source_account_id.is_(None), SyncTask.mode == "one_way",
    ))
    for task in tasks:
        if not valid_source_task(task):
            continue
        mapped = resolve_mount(mounts, task.source_path)
        if not mapped or mapped[0] not in requested_ids:
            continue
        cloud = mapped[1]
        if within(save, cloud) or within(cloud, save):
            yield task, _suffix(save, cloud) if within(save, cloud) else ""


def snapshot_in_scope(task, rel, prefix):
    if task.source_type != "openlist":
        return True
    if not isinstance(rel, str) or not strict_path("/" + rel) or rel.endswith("/"):
        return False
    return not prefix or rel.casefold().startswith(prefix.casefold() + "/")
