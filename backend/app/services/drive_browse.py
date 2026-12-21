from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.schemas.task_browse import DriveBrowseIn, DriveBrowseItemOut, DriveBrowseOut, DriveBrowsePathOut
import logging
logger = logging.getLogger(__name__)


def resolve_directory_account(db: Session, account_name: str | None, shareurl: str | None) -> DriveAccount:
    from app.services.account_selector import is_in_cooldown
    from app.services.drive_account_roles import get_account_role, is_non_ingest_role

    name = str(account_name or "").strip()
    drive = AdapterRegistry.detect_drive_type(shareurl) if shareurl else None
    if shareurl and not drive:
        raise bad_request("TASK_SHAREURL_INVALID", "无法识别的网盘分享链接")
    stmt = select(DriveAccount).where(DriveAccount.enabled.is_(True))
    if name:
        stmt = stmt.where(DriveAccount.name == name)
    elif drive:
        stmt = stmt.where(DriveAccount.drive_type == drive)
    stmt = stmt.order_by((DriveAccount.runtime_status == "active").desc(),
                         DriveAccount.is_default.desc(), DriveAccount.id.asc())
    for account in db.scalars(stmt):
        if name and account.name != name:
            continue
        if drive and account.drive_type != drive:
            raise bad_request("TASK_SHAREURL_INVALID", f"分享链接与账号「{name}」的网盘不匹配，请更换账号或链接。")
        if is_in_cooldown(account.name):
            if name:
                raise bad_request("DRIVE_ACCOUNT_UNAVAILABLE", f"账号「{name}」正在冷却，请稍后重试或手动更换账号。")
            continue
        if is_non_ingest_role(get_account_role(account)) or account.runtime_status in {"disabled", "inactive", "error"}:
            if name:
                raise bad_request("DRIVE_ACCOUNT_UNAVAILABLE", f"账号「{name}」暂不可用，请检查登录状态和入库权限。")
            continue
        return account
    message = "指定账号不存在或已停用，请重新选择。" if name else "暂无可用的入库账号，请检查网盘账号设置。"
    raise not_found("DRIVE_ACCOUNT_NOT_FOUND", message)


def _bool_is_dir(payload: dict) -> bool:
    if payload.get("is_dir") is not None:
        return bool(payload.get("is_dir"))
    if payload.get("isdir") is not None:
        return str(payload.get("isdir")) in ("1", "true", "True")
    if payload.get("dir") is not None:
        return bool(payload.get("dir"))
    if payload.get("kind") in ("folder", "dir", "directory"):
        return True
    if payload.get("kind") in ("file",):
        return False
    if payload.get("type") in ("folder", "dir"):
        return True
    if payload.get("type") in ("file",):
        return False
    if payload.get("file_type") is not None:
        value = str(payload.get("file_type"))
        if value in ("0", "dir", "folder"):
            return True
        if value in ("1", "file"):
            return False
    return False


def _pick_name(payload: dict) -> str:
    return str(
        payload.get("file_name")
        or payload.get("server_filename")
        or payload.get("fileName")
        or payload.get("name")
        or payload.get("title")
        or payload.get("fid")
        or payload.get("fs_id")
        or ""
    )


def _pick_fid(payload: dict) -> str:
    return str(payload.get("fid") or payload.get("fs_id") or payload.get("file_id") or payload.get("id") or payload.get("fileId") or "")


def _pick_updated_at(payload: dict):
    return payload.get("updated_at") or payload.get("update_time") or payload.get("mtime") or payload.get("modified_at")


def _pick_size(payload: dict) -> int | None:
    if payload.get("size") is None:
        return None
    try:
        return int(payload.get("size"))
    except (TypeError, ValueError) as _exc:
        logger.debug("handled exception at services/drive_browse.py:132: %s", _exc)
        return None


def _pick_children_count(payload: dict) -> int | None:
    for key in ("include_items", "children_count", "child_count", "count", "total"):
        if payload.get(key) is None:
            continue
        try:
            return int(payload.get(key))
        except (TypeError, ValueError) as _exc:
            logger.debug("handled exception at services/drive_browse.py:142: %s", _exc)
            continue
    return None


def resolve_directory_adapter(db: Session, account: DriveAccount, *, manager: DatabaseAccountManager | None = None):
    """目录路径和缓存均属于指定账号，不能使用转存任务的故障回落。"""
    name, drive = account.name, account.drive_type
    generation = (account.id, account.credential_epoch)
    manager = manager or DatabaseAccountManager(db)
    adapter = manager.get_adapter(name)
    if (manager.account_generations.get(name) != generation
            or getattr(adapter, "account_name", None) != name or getattr(adapter, "DRIVE_TYPE", None) != drive
            or getattr(adapter, "account_id", account.id) != account.id):
        raise bad_request("DRIVE_ACCOUNT_UNAVAILABLE", f"账号「{name}」信息不匹配，请刷新账号列表后重试。")
    if not adapter.is_active:
        try:
            ready = adapter.init()
        except Exception as exc:
            raise bad_request("DRIVE_ACCOUNT_INIT_FAILED", f"账号「{name}」登录失败，请检查网络或重新登录。") from exc
        if not ready or not adapter.is_active:
            raise bad_request("DRIVE_ACCOUNT_INIT_FAILED", f"账号「{name}」登录已失效，请重新登录。")
    from app.services.ingest_account_guard import IngestAccountError, recheck_bound_account

    try:
        recheck_bound_account(db, adapter, name, drive, generation)
    except IngestAccountError as exc:
        raise bad_request("DRIVE_ACCOUNT_UNAVAILABLE", str(exc)) from exc
    return adapter


def drive_response_ok(response):
    return (isinstance(response, dict) and str(response.get("code")) in {"0", "200"}
            and str(response.get("status", 200)) in {"0", "200"}
            and response.get("success") is not False and response.get("ok") is not False
            and not response.get("error"))


def directory_items(response):
    data = response.get("data") if isinstance(response, dict) else None
    items = data.get("list") if isinstance(data, dict) else None
    if not drive_response_ok(response) or not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise bad_request("DRIVE_ACCOUNT_UNAVAILABLE", "读取网盘目录失败，请检查登录状态和目录权限后重试。")
    return items


def browse_drive_directory(db: Session, payload: DriveBrowseIn) -> DriveBrowseOut:
    resolved_account = resolve_directory_account(db, payload.account_name, payload.shareurl)
    account_name, drive_type = resolved_account.name, resolved_account.drive_type
    if drive_type in {"quark", "uc"}:
        parsed_cfg = AdapterRegistry.parse_config_json(drive_type, resolved_account.config_json, resolved_account.cookie)
        if not str(parsed_cfg.get("cookie") or "").strip():
            raise bad_request(
                "DRIVE_ACCOUNT_COOKIE_MISSING",
                f"账号「{account_name}」仅完成 TV 扫码，缺少网页 Cookie，请在「网盘账号」重新扫码认证或补填浏览器 Cookie。",
            )
    adapter = resolve_directory_adapter(db, resolved_account)

    dir_path = str(payload.dir_path or "").strip() or "/"
    is_fid_mode = ("/" not in dir_path) and (dir_path not in ("/", "0"))
    normalized_path = re.sub(r"/+", "/", dir_path)
    if not normalized_path.startswith("/") and not is_fid_mode:
        normalized_path = "/" + normalized_path
    normalized_path = normalized_path.rstrip("/")

    from app.extensions.runtime.drive_op import PRIORITY_INTERACTIVE, drive_op_priority
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services.lsdir_engine.profiles import get_drive_scan_profile

    prof = get_drive_scan_profile(drive_type)
    paths: list[DriveBrowsePathOut] = []
    if dir_path in ("/", "0"):
        pdir_fid = str(prof.root_fid or "0")
    elif is_fid_mode:
        pdir_fid = dir_path
    else:
        segments = [s for s in normalized_path.split("/") if s]
        accum_paths = ["/" + "/".join(segments[: i + 1]) for i in range(len(segments))] if segments else []
        fid_map: dict[str, str] = {}
        # v2.49.0: 先用本地缓存批量命中路径与祖先 fid（O(depth) 索引查询，避免每次选目录触发两次 get_fids 网络往返）
        if accum_paths:
            if prof.dir_id_mode == "path":
                for ap in accum_paths:
                    fid_map[ap] = ap
            else:
                cached_rows = db.execute(
                    select(DriveAccountLsdirCache.full_path, DriveAccountLsdirCache.fid).where(
                        DriveAccountLsdirCache.account_id == int(resolved_account.id),
                        DriveAccountLsdirCache.full_path.in_(accum_paths),
                        DriveAccountLsdirCache.is_dir.is_(True),
                    )
                ).all()
                for fp, cfid in cached_rows:
                    if fp and cfid:
                        fid_map[str(fp)] = str(cfid)

        pdir_fid = fid_map.get(normalized_path)
        missing_paths = [ap for ap in accum_paths if ap not in fid_map]
        if missing_paths:
            with drive_op_priority(PRIORITY_INTERACTIVE):
                fid_arr = adapter.get_fids(missing_paths) or []
            for item in fid_arr:
                if not isinstance(item, dict):
                    continue
                item_path = item.get("file_path") or item.get("path") or item.get("filePath")
                fid = item.get("fid")
                if item_path and fid:
                    fid_map[str(item_path)] = str(fid)
            pdir_fid = fid_map.get(normalized_path)
            if not pdir_fid and fid_arr and isinstance(fid_arr[-1], dict) and fid_arr[-1].get("fid"):
                pdir_fid = str(fid_arr[-1].get("fid"))

        for i, name in enumerate(segments):
            fid = fid_map.get(accum_paths[i])
            if fid:
                paths.append(DriveBrowsePathOut(fid=fid, name=name))

    if not pdir_fid:
        return DriveBrowseOut(
            account_name=account_name,
            drive_type=drive_type,
            dir_path=dir_path,
            exists=False,
            pdir_fid=None,
            items=[],
            paths=paths,
        )

    eff_max_items = min(int(payload.max_items or prof.browse_max_items), max(100, int(prof.browse_max_items)))
    with drive_op_priority(PRIORITY_INTERACTIVE):
        listing = adapter.ls_dir(str(pdir_fid), max_items=eff_max_items)
    if isinstance(listing, dict) and str(listing.get("code")) in {"31001", "401"}:
        raise bad_request(
            "DRIVE_ACCOUNT_COOKIE_MISSING",
            f"账号「{account_name}」网盘登录态失效或缺少有效 Cookie（code={listing.get('code')}），请重新登录或补填浏览器 Cookie。",
        )
    raw_items = directory_items(listing)
    items: list[DriveBrowseItemOut] = []
    for raw in raw_items[: payload.max_items]:
        fid = _pick_fid(raw)
        name = _pick_name(raw)
        if not fid or not name:
            continue
        is_dir = _bool_is_dir(raw)
        items.append(
            DriveBrowseItemOut(
                fid=fid,
                name=name,
                is_dir=is_dir,
                updated_at=_pick_updated_at(raw),
                size=_pick_size(raw),
                include_items=_pick_children_count(raw) if is_dir else None,
                file_name=name,
                dir=is_dir,
            )
        )
    return DriveBrowseOut(
        account_name=account_name,
        drive_type=drive_type,
        dir_path=dir_path,
        exists=True,
        pdir_fid=str(pdir_fid),
        items=items,
        paths=paths,
    )
