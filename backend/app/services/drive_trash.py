"""F-078 / R2-149 / R2-151 / R2-152:
可审计的网盘文件浏览、分级删除语义（recycle / permanent / unknown）、
永久删除类驱动软删除隔离区（/_回收/<YYYY-MM-DD>/...，保留 30 天可一键还原与到期清理）及原生回收站还原服务。
"""

from __future__ import annotations

import math

from datetime import datetime, timedelta, timezone
import logging
import posixpath
import time
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import humanize_adapter_error
from app.core.settings import get_settings
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.soft_delete_item import SoftDeleteItem
from app.services import operation_logs
from app.services.account_write_coordinator import acquire_account_write, normalize_account_key

logger = logging.getLogger(__name__)

MAX_TRASH_BATCH = 50
SOFT_DELETE_ROOT = "/_回收"
_PROTECTED_ROOT_PATHS = {"/", "/媒体库", "/转存目录", "/冗余", "/来自：分享", SOFT_DELETE_ROOT}

_DEFAULT_DELETE_SEMANTICS: dict[str, str] = {
    "quark": "recycle",
    "uc": "recycle",
    "115": "recycle",
    "cloud189": "permanent",
}
_DEFAULT_SUPPORTS_RECYCLE: dict[str, bool] = {
    "quark": True,
    "uc": True,
    "115": True,
}


def compute_left_days(purge_after: Any, now_utc: Any) -> int:
    """R2-154：剩余天数用「向上取整」。

    刚删除时 purge_after - now 是 29 天 23:59:5x，向下取整会显示「还剩 29 天」，
    与用户刚设置的 30 天保留期对不上；向上取整后首日显示 30，符合直觉。
    """
    delta = (purge_after - now_utc).total_seconds()
    return max(0, math.ceil(delta / 86400))


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso_z(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def get_adapter_delete_semantics(adapter: Any, drive_type: str = "") -> str:
    """R2-149 / R2-151: 解析适配器声明的删除语义（recycle / permanent / unknown）。"""
    raw = str(getattr(adapter, "delete_semantics", "") or "").strip().lower()
    if raw in ("recycle", "permanent", "unknown"):
        return raw
    dt = str(drive_type or getattr(adapter, "DRIVE_TYPE", "") or "").strip().lower()
    return _DEFAULT_DELETE_SEMANTICS.get(dt, "unknown")


def get_adapter_supports_recycle(adapter: Any, drive_type: str = "") -> bool:
    """R2-149: 适配器是否原生支持面板内回收站列表/还原（不靠捕获 NotImplementedError 猜测）。"""
    flag = getattr(adapter, "supports_recycle", None)
    if isinstance(flag, bool):
        return flag
    dt = str(drive_type or getattr(adapter, "DRIVE_TYPE", "") or "").strip().lower()
    return bool(_DEFAULT_SUPPORTS_RECYCLE.get(dt, False))


def get_drive_safe_trash_capability(drive_type: str) -> tuple[bool, str, bool]:
    """B-08: 判断网盘驱动是否具备可恢复删除能力（原生回收站 recycle，或支持移入 /_回收 软删隔离区）。"""
    key = str(drive_type or "").strip().lower()
    if key == "189":
        key = "cloud189"
    adapter_cls = AdapterFactory.ADAPTER_MAP.get(key)
    semantics = (
        get_adapter_delete_semantics(adapter_cls, key)
        if adapter_cls is not None
        else _DEFAULT_DELETE_SEMANTICS.get(key, "unknown")
    )
    supports_move = AdapterFactory.supports_move(key)
    can_safe = (semantics == "recycle") or (semantics == "permanent" and supports_move)
    return can_safe, semantics, supports_move


def get_soft_delete_keep_days(account: DriveAccount | None = None) -> int:
    """R2-152: 读取软删除保留天数（优先账号 config_json.soft_delete_keep_days，缺省读 settings 默认 30 天）。"""
    if account is not None:
        try:
            cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
            val = cfg.get("soft_delete_keep_days") if isinstance(cfg, dict) else None
            if val is not None and str(val).strip() != "":
                return max(1, min(365, int(val)))
        except Exception as exc:
            logger.debug("解析账号软删除保留天数失败 account_id=%s: %s", getattr(account, "id", None), exc)
    try:
        return max(1, min(365, int(get_settings().soft_delete_keep_days or 30)))
    except Exception:
        return 30


def _is_soft_delete_enabled(adapter: Any, semantics: str) -> bool:
    return semantics == "permanent" and bool(getattr(adapter, "supports_move", False))


def _validate_trash_path(raw: str | None) -> str:
    """R2-86: 严禁路径穿越段（..）或空字节，在 normpath 折叠之前拦截并返回 400。"""
    text = str(raw or "").strip()
    if not text:
        raise bad_request("DRIVE_TRASH_INVALID_PATH", "路径不能为空")
    if "\x00" in text:
        raise bad_request("DRIVE_TRASH_INVALID_PATH", "非法路径：包含空字节")
    slash_text = text.replace("\\", "/")
    segments = [seg for seg in slash_text.split("/") if seg]
    if any(seg == ".." for seg in segments):
        raise bad_request("DRIVE_TRASH_INVALID_PATH", f"非法路径：禁止包含路径穿越段 ({text})")
    return _norm_path(slash_text)


def _norm_path(raw: str | None) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return "/"
    norm = posixpath.normpath("/" + text.lstrip("/"))
    return "/" if norm in (".", "/") else norm


def _is_protected_path(path: str | None, *, extra_protected_roots: set[str] | frozenset[str] | None = None) -> bool:
    if not path:
        return False
    norm = _norm_path(path)
    if norm in _PROTECTED_ROOT_PATHS:
        return True
    if extra_protected_roots:
        norm_low = norm.lower()
        for r in extra_protected_roots:
            r_norm = _norm_path(r)
            if r_norm != "/" and norm_low == r_norm.lower():
                return True
    return False


def _load_account_and_adapter(
    db: Session,
    account_id: int,
    *,
    adapter_override: Any = None,
) -> tuple[DriveAccount, Any]:
    account = db.get(DriveAccount, int(account_id))
    if account is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
    if adapter_override is not None:
        return account, adapter_override
    if not bool(account.enabled):
        raise bad_request("DRIVE_ACCOUNT_DISABLED", f"账号「{account.name}」已停用")
    cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
    adapter = AdapterFactory.create_adapter(
        account.drive_type,
        cookie=account.cookie or "",
        config=cfg,
        account_name=str(account.name or ""),
    )
    if adapter is None:
        raise bad_request("DRIVE_ADAPTER_UNSUPPORTED", f"不支持的网盘类型：{account.drive_type}")
    try:
        if not getattr(adapter, "is_active", False):
            ok = adapter.init()
            if ok is False:
                raise RuntimeError(getattr(adapter, "last_init_error", None) or "账号认证初始化失败")
    except Exception as exc:
        raise bad_request("DRIVE_ACCOUNT_INIT_FAILED", f"网盘账号初始化失败：{humanize_adapter_error(exc)}")
    return account, adapter


def _ensure_remote_dir_fid(adapter: Any, dir_path: str, fid_cache: dict[str, str] | None = None) -> str:
    """逐级确保网盘目录存在并返回目录 fid（支持 Cloud189 等 mkdir(path) 或 ensure_dir_path）。"""
    norm = _norm_path(dir_path)
    if norm == "/":
        return "0"
    cache = fid_cache if fid_cache is not None else {}
    if norm in cache:
        return cache[norm]
    from app.services.monitor_organize import applier

    fid = str(applier.ensure_dir_path(adapter, norm, cache, create=True) or "").strip()
    if fid:
        cache[norm] = fid
        return fid
    if hasattr(adapter, "mkdir"):
        res = adapter.mkdir(norm) or {}
        data = res.get("data") if isinstance(res, dict) else None
        if isinstance(data, dict):
            fid = str(data.get("fid") or data.get("id") or data.get("fileId") or "").strip()
            if fid:
                cache[norm] = fid
                return fid
    raise RuntimeError(f"无法创建或定位网盘目录：{norm}")


def _list_dir_names(adapter: Any, dir_fid: str) -> set[str]:
    names: set[str] = set()
    try:
        listing = adapter.ls_dir(dir_fid) or {}
        raw_items = ((listing.get("data") or {}).get("list")) or []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            n = str(raw.get("file_name") or raw.get("server_filename") or raw.get("fileName") or raw.get("name") or "").strip()
            if n:
                names.add(n)
    except Exception as exc:
        logger.debug("列举目录名称用于重名检测失败 fid=%s: %s", dir_fid, exc)
    return names


def _dedup_name(name: str, fid: str, existing_names: set[str], *, is_dir: bool = False) -> str:
    """R2-152: 同名已存在时追加 `__<fid前8>` 后缀，绝不覆盖。"""
    if name not in existing_names:
        return name
    tag = str(fid or "item")[:8]
    if is_dir or "." not in name:
        candidate = f"{name}__{tag}"
    else:
        stem, ext = posixpath.splitext(name)
        candidate = f"{stem}__{tag}{ext}"
    return candidate


def list_drive_account_files(
    db: Session,
    *,
    account_id: int,
    path: str = "/",
    fid: str | None = None,
    use_cache: bool = False,
    adapter_override: Any = None,
) -> dict[str, Any]:
    """浏览指定网盘账号的目录内容（优先实时 ls_dir，可选读取 lsdir 缓存）。"""
    account = db.get(DriveAccount, int(account_id))
    if account is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")

    norm_p = _norm_path(path)
    from app.extensions.runtime.drive_op import PRIORITY_INTERACTIVE, drive_op_priority
    from app.services.lsdir_engine.profiles import get_drive_scan_profile

    prof = get_drive_scan_profile(account.drive_type)
    if use_cache and not fid:
        from app.services.file_manager import _cache_rows_for_dir

        cached_items, _ = _cache_rows_for_dir(db, int(account.id), norm_p, drive_type=str(account.drive_type or ""))
        return {
            "ok": True,
            "account_id": int(account.id),
            "account_name": account.name,
            "drive_type": account.drive_type,
            "path": norm_p,
            "source": "cache",
            "browse_profile": prof.to_browse_summary(),
            "items": [
                {
                    "fid": str(it.get("fid") or ""),
                    "name": str(it.get("name") or ""),
                    "path": str(it.get("path") or ""),
                    "is_dir": bool(it.get("is_dir")),
                    "size": int(it.get("size") or 0),
                    "updated_at": it.get("updated_at"),
                }
                for it in cached_items[:500]
            ],
        }

    account, adapter = _load_account_and_adapter(db, account_id, adapter_override=adapter_override)
    semantics = get_adapter_delete_semantics(adapter, account.drive_type)
    supports_recycle = get_adapter_supports_recycle(adapter, account.drive_type)
    dir_fid = str(fid or "").strip()
    if not dir_fid:
        if norm_p == "/":
            dir_fid = "0"
        elif prof.dir_id_mode == "path":
            dir_fid = norm_p
        else:
            cached_dir = db.execute(
                select(DriveAccountLsdirCache.fid).where(
                    DriveAccountLsdirCache.account_id == int(account.id),
                    DriveAccountLsdirCache.full_path == norm_p,
                    DriveAccountLsdirCache.is_dir.is_(True),
                )
            ).scalars().first()
            if cached_dir:
                dir_fid = str(cached_dir)
            elif hasattr(adapter, "get_fids"):
                try:
                    found = adapter.get_fids([norm_p]) or []
                    if found and isinstance(found[0], dict):
                        dir_fid = str(found[0].get("fid") or found[0].get("file_id") or "")
                except Exception as exc:
                    logger.debug("list_drive_account_files get_fids fallback path=%s: %s", norm_p, exc)
                    dir_fid = ""
            if not dir_fid:
                from app.services.monitor_organize import applier

                dir_fid = str(applier.ensure_dir_path(adapter, norm_p, {}, create=False) or "")
            if not dir_fid:
                raise not_found("DRIVE_DIR_NOT_FOUND", f"未找到目录：{norm_p}")

    try:
        db.commit()
    except Exception as exc:
        logger.debug("list_drive_account_files pre-commit rollback: %s", exc)
        db.rollback()

    browse_cap = max(100, int(prof.browse_max_items or 1000))
    with drive_op_priority(PRIORITY_INTERACTIVE):
        listing = adapter.ls_dir(dir_fid, max_items=browse_cap) or {}
    raw_items = ((listing.get("data") or {}).get("list")) or []
    items: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        item_fid = str(raw.get("fid") or raw.get("fs_id") or raw.get("file_id") or raw.get("id") or "").strip()
        name = str(raw.get("file_name") or raw.get("server_filename") or raw.get("fileName") or raw.get("name") or "").strip()
        if not item_fid or not name:
            continue
        is_dir = bool(raw.get("dir") or raw.get("is_dir") or str(raw.get("isdir") or "") in ("1", "true", "True"))
        full_path = posixpath.join(norm_p, name) if norm_p != "/" else f"/{name}"
        try:
            size = int(raw.get("size") or 0)
        except Exception:
            size = 0
        items.append(
            {
                "fid": item_fid,
                "name": name,
                "path": full_path,
                "is_dir": is_dir,
                "size": size,
                "updated_at": raw.get("updated_at") or raw.get("update_time") or raw.get("mtime"),
            }
        )
    items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return {
        "ok": True,
        "account_id": int(account.id),
        "account_name": account.name,
        "drive_type": account.drive_type,
        "delete_semantics": semantics,
        "supports_recycle": supports_recycle,
        "soft_delete_enabled": _is_soft_delete_enabled(adapter, semantics),
        "keep_days": get_soft_delete_keep_days(account),
        "path": norm_p,
        "dir_fid": dir_fid,
        "source": "live",
        "items": items,
    }


def list_drive_account_files_short_session(
    *,
    account_id: int,
    path: str = "/",
    fid: str | None = None,
    use_cache: bool = False,
) -> dict[str, Any]:
    """M-5: 短会话包装供 `/api/drive-accounts/{account_id}/files` 调用，避免持 Depends(get_db) 跨网盘 I/O。"""
    from app.db.session import SessionLocal
    from app.extensions.runtime.drive_op import PRIORITY_INTERACTIVE, drive_op_priority
    from app.services.lsdir_engine.profiles import get_drive_scan_profile

    norm_p = _norm_path(path)
    with SessionLocal() as db:
        account = db.get(DriveAccount, int(account_id))
        if account is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
        prof = get_drive_scan_profile(account.drive_type)
        acc_id = int(account.id)
        acc_name = str(account.name or "")
        acc_drive_type = str(account.drive_type or "")
        if use_cache and not fid:
            from app.services.file_manager import _cache_rows_for_dir

            cached_items, _ = _cache_rows_for_dir(db, acc_id, norm_p, drive_type=acc_drive_type)
            return {
                "ok": True,
                "account_id": acc_id,
                "account_name": acc_name,
                "drive_type": acc_drive_type,
                "path": norm_p,
                "source": "cache",
                "browse_profile": prof.to_browse_summary(),
                "items": [
                    {
                        "fid": str(it.get("fid") or ""),
                        "name": str(it.get("name") or ""),
                        "path": str(it.get("path") or ""),
                        "is_dir": bool(it.get("is_dir")),
                        "size": int(it.get("size") or 0),
                        "updated_at": it.get("updated_at"),
                    }
                    for it in cached_items[:500]
                ],
            }

        account, adapter = _load_account_and_adapter(db, account_id)
        semantics = get_adapter_delete_semantics(adapter, acc_drive_type)
        supports_recycle = get_adapter_supports_recycle(adapter, acc_drive_type)
        soft_del_enabled = _is_soft_delete_enabled(adapter, semantics)
        keep_days = get_soft_delete_keep_days(account)
        dir_fid = str(fid or "").strip()
        if not dir_fid:
            if norm_p == "/":
                dir_fid = "0"
            elif prof.dir_id_mode == "path":
                dir_fid = norm_p
            else:
                cached_dir = db.execute(
                    select(DriveAccountLsdirCache.fid).where(
                        DriveAccountLsdirCache.account_id == acc_id,
                        DriveAccountLsdirCache.full_path == norm_p,
                        DriveAccountLsdirCache.is_dir.is_(True),
                    )
                ).scalars().first()
                if cached_dir:
                    dir_fid = str(cached_dir)

    # DB 连接已释放，安全执行网盘寻址与列目录 I/O
    if not dir_fid:
        if hasattr(adapter, "get_fids"):
            try:
                found = adapter.get_fids([norm_p]) or []
                if found and isinstance(found[0], dict):
                    dir_fid = str(found[0].get("fid") or found[0].get("file_id") or "")
            except Exception as exc:
                logger.debug("list_drive_account_files_short_session get_fids fallback path=%s: %s", norm_p, exc)
                dir_fid = ""
        if not dir_fid:
            from app.services.monitor_organize import applier

            dir_fid = str(applier.ensure_dir_path(adapter, norm_p, {}, create=False) or "")
        if not dir_fid:
            raise not_found("DRIVE_DIR_NOT_FOUND", f"未找到目录：{norm_p}")

    browse_cap = max(100, int(prof.browse_max_items or 1000))
    with drive_op_priority(PRIORITY_INTERACTIVE):
        listing = adapter.ls_dir(dir_fid, max_items=browse_cap) or {}
    raw_items = ((listing.get("data") or {}).get("list")) or []
    items: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        item_fid = str(raw.get("fid") or raw.get("fs_id") or raw.get("file_id") or raw.get("id") or "").strip()
        name = str(raw.get("file_name") or raw.get("server_filename") or raw.get("fileName") or raw.get("name") or "").strip()
        if not item_fid or not name:
            continue
        is_dir = bool(raw.get("dir") or raw.get("is_dir") or str(raw.get("isdir") or "") in ("1", "true", "True"))
        full_path = posixpath.join(norm_p, name) if norm_p != "/" else f"/{name}"
        try:
            size = int(raw.get("size") or 0)
        except Exception as exc:
            logger.debug("list_drive_account_files_short_session parse size skipped: %s", exc)
            size = 0
        items.append(
            {
                "fid": item_fid,
                "name": name,
                "path": full_path,
                "is_dir": is_dir,
                "size": size,
                "updated_at": raw.get("updated_at") or raw.get("update_time") or raw.get("mtime"),
            }
        )
    items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return {
        "ok": True,
        "account_id": acc_id,
        "account_name": acc_name,
        "drive_type": acc_drive_type,
        "delete_semantics": semantics,
        "supports_recycle": supports_recycle,
        "soft_delete_enabled": soft_del_enabled,
        "keep_days": keep_days,
        "path": norm_p,
        "dir_fid": dir_fid,
        "source": "live",
        "browse_profile": prof.to_browse_summary(),
        "items": items,
    }


def _clean_lsdir_cache(db: Session, account_id: int, fid_list: list[str], targets: list[dict[str, Any]]) -> None:
    from app.services.drive_account_lsdir_cache import _escape_like

    try:
        if fid_list:
            db.execute(
                delete(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.fid.in_(fid_list),
                )
            )
        for t in targets:
            raw_path = t.get("path") or t.get("full_path")
            if t.get("is_dir") and raw_path:
                p = _norm_path(raw_path)
                escaped_p = _escape_like(p)
                db.execute(
                    delete(DriveAccountLsdirCache).where(
                        DriveAccountLsdirCache.account_id == int(account_id),
                        DriveAccountLsdirCache.full_path.like(f"{escaped_p}/%", escape="\\"),
                    )
                )
        db.commit()
    except Exception as exc:
        logger.warning("清理 lsdir 缓存失败 account_id=%s: %s", account_id, exc)
        db.rollback()


def _lock_paths_from_targets(targets: list[dict[str, Any]], *, include_soft_root: bool = False) -> list[str]:
    paths: list[str] = []
    for t in targets:
        raw_p = str(t.get("path") or "").strip()
        if raw_p:
            norm_p = _norm_path(raw_p)
            parent = posixpath.dirname(norm_p) or "/"
            paths.append(parent)
    if include_soft_root:
        paths.append(SOFT_DELETE_ROOT)
    deduped = list(dict.fromkeys(paths))
    return deduped or ["/"]


def trash_drive_files(
    db: Session,
    *,
    account_id: int,
    fids: list[str] | None = None,
    paths: list[str] | None = None,
    dry_run: bool = True,
    confirm: bool = False,
    permanent: bool = False,
    deleted_by: str = "",
    reason: str = "",
    trigger: str = "manual",
    adapter_override: Any = None,
    sync_strm_delete: bool = True,
    require_safe_trash: bool = False,
    path_hints: dict[str, str] | None = None,
) -> dict[str, Any]:
    """F-078 / R2-151 / R2-152: 按驱动删除语义安全删除网盘文件。

    - `recycle`（夸克/UC/115）：调用原生删除进网盘回收站；
    - `permanent`（天翼云盘）：默认启用软删除（R2-152），move 至 `/_回收/<YYYY-MM-DD>/...` 并写 `soft_delete_items`，
      保留 30 天可一键还原；显式传 `permanent=True` 或驱动不支持移动时走真删（R2-151）并返回「永久删除，不可恢复」文案；
    - `unknown`：按不可恢复对待并明确提示。
    """
    raw_fids = [str(x or "").strip() for x in (fids or []) if str(x or "").strip()]
    raw_paths = [_validate_trash_path(x) for x in (paths or []) if str(x or "").strip()]
    if not raw_fids and not raw_paths:
        raise bad_request("DRIVE_TRASH_EMPTY", "请至少指定一个文件 fid 或路径")

    from app.services.monitor_organize.redundant import get_effective_custom_redundant_root_for_account

    custom_redundant_root = get_effective_custom_redundant_root_for_account(db, account_id)
    extra_protected: set[str] = {custom_redundant_root} if custom_redundant_root else set()

    for p in raw_paths:
        if _is_protected_path(p, extra_protected_roots=extra_protected):
            raise bad_request("DRIVE_TRASH_PROTECTED_PATH", f"安全限制：禁止删除受保护根目录 {p}")

    account, adapter = _load_account_and_adapter(db, account_id, adapter_override=adapter_override)
    semantics = get_adapter_delete_semantics(adapter, account.drive_type)
    soft_delete_available = _is_soft_delete_enabled(adapter, semantics)
    use_soft_delete = (not bool(permanent)) and soft_delete_available
    if require_safe_trash and not (semantics == "recycle" or use_soft_delete):
        raise bad_request(
            "DRIVE_TRASH_UNSUPPORTED",
            f"安全拦截：当前网盘（{account.drive_type}，删除语义={semantics}）不支持回收站或软删隔离区，拒绝静默永久物理删除",
        )
    keep_days = get_soft_delete_keep_days(account)

    targets: list[dict[str, Any]] = []
    seen_fids: set[str] = set()
    unresolved_paths: list[str] = []

    # 1. 解析 paths → fid
    if raw_paths:
        cache_rows = {
            str(r.full_path): r
            for r in db.scalars(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account.id),
                    DriveAccountLsdirCache.full_path.in_(raw_paths),
                )
            ).all()
        }
        missing_paths: list[str] = []
        for p in raw_paths:
            row = cache_rows.get(p)
            if row is not None and row.fid:
                fid_s = str(row.fid).strip()
                if fid_s not in seen_fids:
                    seen_fids.add(fid_s)
                    targets.append(
                        {
                            "fid": fid_s,
                            "path": str(row.full_path),
                            "name": str(row.name or posixpath.basename(p)),
                            "is_dir": bool(row.is_dir),
                            "size": int(row.size or 0),
                        }
                    )
            else:
                missing_paths.append(p)

        if missing_paths:
            try:
                db.commit()
            except Exception as exc:
                logger.debug("trash_drive_files pre-resolve rollback: %s", exc)
                db.rollback()
            resolved_by_adapter: dict[str, str] = {}
            if hasattr(adapter, "get_fids"):
                try:
                    resp_list = adapter.get_fids(missing_paths) or []
                    for item in resp_list:
                        if not isinstance(item, dict):
                            continue
                        fp = _norm_path(item.get("file_path") or item.get("path") or "")
                        fid_v = str(item.get("fid") or item.get("file_id") or "").strip()
                        if fp and fid_v:
                            resolved_by_adapter[fp] = fid_v
                except Exception as exc:
                    logger.warning("drive_trash get_fids failed: %s", exc)
            for p in missing_paths:
                fid_v = resolved_by_adapter.get(p)
                if fid_v and fid_v not in seen_fids:
                    seen_fids.add(fid_v)
                    targets.append(
                        {
                            "fid": fid_v,
                            "path": p,
                            "name": posixpath.basename(p),
                            "is_dir": False,
                            "size": 0,
                        }
                    )
                else:
                    unresolved_paths.append(p)

    # 2. 补充直接传入的 fids
    if raw_fids:
        validated_hints: dict[str, str] = {}
        if isinstance(path_hints, dict):
            for hk, hv in path_hints.items():
                hk_s = str(hk or "").strip()
                hv_s = str(hv or "").strip()
                if hk_s and hv_s:
                    validated_hints[hk_s] = _validate_trash_path(hv_s)
        cache_by_fid = {
            str(r.fid): r
            for r in db.scalars(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account.id),
                    DriveAccountLsdirCache.fid.in_(raw_fids),
                )
            ).all()
        }
        for fid_s in raw_fids:
            if fid_s in ("0", "root"):
                raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "安全限制：禁止删除网盘根目录")
            if fid_s in seen_fids:
                continue
            row = cache_by_fid.get(fid_s)
            hint_path = validated_hints.get(fid_s, "")
            eff_path = str(row.full_path) if row is not None else hint_path
            if eff_path and _is_protected_path(eff_path, extra_protected_roots=extra_protected):
                raise bad_request("DRIVE_TRASH_PROTECTED_PATH", f"安全限制：禁止删除受保护根目录 {eff_path}")
            eff_name = (
                str(row.name)
                if row is not None
                else (posixpath.basename(hint_path) if hint_path else fid_s)
            )
            seen_fids.add(fid_s)
            targets.append(
                {
                    "fid": fid_s,
                    "path": eff_path,
                    "name": eff_name,
                    "is_dir": bool(row.is_dir) if row is not None else False,
                    "size": int(row.size or 0) if row is not None else 0,
                }
            )

    if len(targets) > MAX_TRASH_BATCH:
        raise bad_request(
            "DRIVE_TRASH_LIMIT_EXCEEDED",
            f"单次最多允许删除 {MAX_TRASH_BATCH} 项（当前 {len(targets)} 项），请分批操作",
        )

    if dry_run:
        if use_soft_delete:
            preview_msg = (
                f"[预览] 将把 {len(targets)} 个项目移入「{account.name}」软删隔离区 {SOFT_DELETE_ROOT}"
                f"（保留 {keep_days} 天，可在回收站页签还原，未实际删除）"
            )
        elif semantics == "permanent":
            preview_msg = f"[预览] 将永久删除「{account.name}」上的 {len(targets)} 个项目（该网盘开放接口不进回收站，无法恢复）"
        elif semantics == "unknown":
            preview_msg = f"[预览] 将永久删除「{account.name}」上的 {len(targets)} 个项目（该网盘删除语义未确认，按不可恢复对待）"
        else:
            preview_msg = f"[预览] 将把 {len(targets)} 个项目移入「{account.name}」回收站（未实际删除）"
        return {
            "ok": True,
            "dry_run": True,
            "account_id": int(account.id),
            "account_name": account.name,
            "drive_type": account.drive_type,
            "delete_semantics": semantics,
            "soft_delete_available": soft_delete_available,
            "will_soft_delete": use_soft_delete,
            "keep_days": keep_days,
            "count": len(targets),
            "max_batch": MAX_TRASH_BATCH,
            "targets": targets,
            "unresolved_paths": unresolved_paths,
            "message": preview_msg,
        }

    if not confirm:
        raise bad_request(
            "DRIVE_TRASH_CONFIRM_REQUIRED",
            "执行真实删除必须显式传入 confirm=true（建议先 dry_run=true 预览确认）",
        )

    if not targets:
        return {
            "ok": False,
            "dry_run": False,
            "account_id": int(account.id),
            "account_name": account.name,
            "drive_type": account.drive_type,
            "delete_semantics": semantics,
            "soft_deleted": False,
            "count": 0,
            "trashed_count": 0,
            "targets": [],
            "unresolved_paths": unresolved_paths,
            "message": "未解析到任何可删除的网盘文件",
        }

    # 释放事务后发起网盘 API 调用
    try:
        db.commit()
    except Exception as exc:
        logger.debug("trash_drive_files pre-exec rollback: %s", exc)
        db.rollback()

    fid_list = [t["fid"] for t in targets]
    names_preview = "、".join(t["name"] for t in targets[:3])
    if len(targets) > 3:
        names_preview += f" 等 {len(targets)} 项"

    # ---------------- R2-152 分支：永久删除类驱动默认走软删除（move 到 /_回收/<YYYY-MM-DD>/...）
    if use_soft_delete:
        now_utc = _utcnow()
        date_str = now_utc.strftime("%Y-%m-%d")
        purge_after = now_utc + timedelta(days=keep_days)
        dir_fid_cache: dict[str, str] = {}
        dst_paths: list[str] = []
        created_rows: list[SoftDeleteItem] = []

        with acquire_account_write(
            normalize_account_key(account.name),
            paths=_lock_paths_from_targets(targets, include_soft_root=True),
            owner="drive_trash",
            wait_seconds=15.0,
        ):
            try:
                for t in targets:
                    src_path = _norm_path(t.get("path") or f"/{t['name']}")
                    parent_dir = posixpath.dirname(src_path)
                    parent_leaf = posixpath.basename(parent_dir.rstrip("/")) if parent_dir and parent_dir != "/" else ""
                    if parent_leaf:
                        dst_dir = f"{SOFT_DELETE_ROOT}/{date_str}/{parent_leaf}"
                    else:
                        dst_dir = f"{SOFT_DELETE_ROOT}/{date_str}"
                    dst_dir_fid = _ensure_remote_dir_fid(adapter, dst_dir, dir_fid_cache)
                    existing_names = _list_dir_names(adapter, dst_dir_fid)
                    orig_name = str(t.get("name") or posixpath.basename(src_path) or t["fid"])
                    final_name = _dedup_name(orig_name, t["fid"], existing_names, is_dir=bool(t.get("is_dir")))

                    if final_name != orig_name and hasattr(adapter, "rename"):
                        try:
                            adapter.rename(t["fid"], final_name)
                        except Exception as ren_exc:
                            logger.warning("软删除重名重命名失败 fid=%s -> %s: %s", t["fid"], final_name, ren_exc)

                    move_resp = adapter.move_files([t["fid"]], dst_dir_fid)
                    if isinstance(move_resp, dict) and move_resp.get("code") not in (None, 0, "0"):
                        raise RuntimeError(str(move_resp.get("message") or move_resp.get("msg") or f"move code={move_resp.get('code')}"))

                    dst_path = f"{dst_dir}/{final_name}"
                    dst_paths.append(dst_path)
                    row = SoftDeleteItem(
                        account_id=int(account.id),
                        account_name=str(account.name or "")[:128],
                        drive_type=str(account.drive_type or "")[:32],
                        src_path=src_path[:512],
                        dst_path=dst_path[:512],
                        fid=str(t["fid"])[:128],
                        size=int(t.get("size") or 0),
                        is_dir=bool(t.get("is_dir")),
                        deleted_at=now_utc,
                        deleted_by=str(deleted_by or trigger)[:128],
                        reason=str(reason or "")[:255] or None,
                        purge_after=purge_after,
                    )
                    db.add(row)
                    # P2-2 (M-24): 每次网盘 move_files 成功后立即提交台账，防止后续项失败 rollback 丢失已移入 /_回收 的记录
                    db.flush()
                    db.commit()
                    created_rows.append(row)
                record_ids = [int(r.id) for r in created_rows]
            except Exception as exc:
                db.rollback()
                partial_record_ids = [int(r.id) for r in created_rows if getattr(r, "id", None) is not None]
                if created_rows:
                    partial_fids = [str(r.fid) for r in created_rows if getattr(r, "fid", None)]
                    partial_targets = [
                        {"fid": str(r.fid), "path": str(r.src_path), "is_dir": bool(r.is_dir)}
                        for r in created_rows
                    ]
                    try:
                        _clean_lsdir_cache(db, int(account.id), partial_fids, partial_targets)
                    except Exception as clean_exc:
                        logger.warning(
                            "软删除中途异常后补清部分 lsdir 缓存失败 account_id=%s err=%s",
                            account.id,
                            clean_exc,
                        )
                err_msg = humanize_adapter_error(exc)
                operation_logs.write_operation_log(
                    None,
                    module="drive_trash",
                    action="trash",
                    status="failed",
                    trigger=trigger,
                    target_type="drive_account",
                    target_id=str(account.id),
                    target_name=account.name,
                    summary=f"软删除失败（{account.name}，{len(fid_list)} 项）：{err_msg}",
                    error_message=err_msg,
                    detail={
                        "fids": fid_list,
                        "targets": targets,
                        "delete_semantics": semantics,
                        "soft_deleted": bool(partial_record_ids),
                        "partial_record_ids": partial_record_ids,
                    },
                    entries=[("ERROR", "soft_delete", err_msg)],
                )
                raise bad_request("DRIVE_TRASH_FAILED", f"软删除移入隔离区失败：{err_msg}")

            _clean_lsdir_cache(db, int(account.id), fid_list, targets)
        summary_text = (
            f"已软删除 {len(targets)} 项至「{account.name}」隔离区 {dst_paths[0] if len(dst_paths) == 1 else SOFT_DELETE_ROOT}"
            f"（保留 {keep_days} 天，可在回收站页签还原）：{names_preview}"
        )
        operation_logs.write_operation_log(
            None,
            module="drive_trash",
            action="trash",
            status="success",
            trigger=trigger,
            target_type="drive_account",
            target_id=str(account.id),
            target_name=account.name,
            summary=summary_text,
            detail={
                "fids": fid_list,
                "targets": targets,
                "delete_semantics": semantics,
                "soft_deleted": True,
                "dst_paths": dst_paths,
                "record_ids": record_ids,
                "keep_days": keep_days,
                "unresolved_paths": unresolved_paths,
            },
            entries=[("INFO", "soft_delete", summary_text)],
        )
        strm_sync_res: dict[str, Any] | None = None
        if sync_strm_delete and targets:
            from app.services.dl302_strm_parts.delete_sync import apply_instant_cloud_delete_strm_sync

            strm_sync_res = apply_instant_cloud_delete_strm_sync(
                db,
                account=account,
                deleted_items=targets,
                trigger=f"drive_trash.soft_delete.{trigger}",
            )
            if isinstance(strm_sync_res, dict) and strm_sync_res.get("needs_full_rebuild"):
                try:
                    from app.services.dl302_strm_parts.jobs import submit_strm_rebuild_job

                    submit_strm_rebuild_job(db, trigger=f"drive_trash.soft_delete.{trigger}")
                except Exception as rb_exc:
                    logger.warning("drive_trash soft_delete deferred strm rebuild failed: %s", rb_exc)
        return {
            "ok": True,
            "dry_run": False,
            "soft_deleted": True,
            "source": "soft_delete",
            "delete_semantics": semantics,
            "dst_path": dst_paths[0] if dst_paths else "",
            "dst_paths": dst_paths,
            "record_ids": record_ids,
            "keep_days": keep_days,
            "account_id": int(account.id),
            "account_name": account.name,
            "drive_type": account.drive_type,
            "count": len(targets),
            "trashed_count": len(targets),
            "targets": targets,
            "unresolved_paths": unresolved_paths,
            "strm_sync": strm_sync_res,
            "message": summary_text,
        }

    # ---------------- 原生删除分支（recycle 移入网盘回收站；permanent/unknown 永久删除）
    if not hasattr(adapter, "delete"):
        raise bad_request("DRIVE_TRASH_UNSUPPORTED", f"当前网盘类型（{account.drive_type}）暂不支持删除接口")

    is_permanent = semantics in ("permanent", "unknown")
    log_stage = "permanent_delete" if is_permanent else "recycle_delete"

    with acquire_account_write(
        normalize_account_key(account.name),
        paths=_lock_paths_from_targets(targets),
        owner="drive_trash",
        wait_seconds=15.0,
    ):
        try:
            resp = adapter.delete(fid_list)
        except Exception as exc:
            err_msg = humanize_adapter_error(exc)
            op_verb = "永久删除" if is_permanent else "移入回收站"
            operation_logs.write_operation_log(
                None,
                module="drive_trash",
                action="trash",
                status="failed",
                trigger=trigger,
                target_type="drive_account",
                target_id=str(account.id),
                target_name=account.name,
                summary=f"{op_verb}失败（{account.name}，{len(fid_list)} 项）：{err_msg}",
                error_message=err_msg,
                detail={"fids": fid_list, "targets": targets, "delete_semantics": semantics},
                entries=[("ERROR", log_stage, err_msg)],
            )
            raise bad_request("DRIVE_TRASH_FAILED", f"{op_verb}失败：{err_msg}")

        if isinstance(resp, dict) and resp.get("code") not in (None, 0, "0"):
            err_msg = str(resp.get("message") or resp.get("msg") or f"code={resp.get('code')}")
            op_verb = "永久删除" if is_permanent else "移入回收站"
            operation_logs.write_operation_log(
                None,
                module="drive_trash",
                action="trash",
                status="failed",
                trigger=trigger,
                target_type="drive_account",
                target_id=str(account.id),
                target_name=account.name,
                summary=f"{op_verb}被网盘拒绝（{account.name}）：{err_msg}",
                error_message=err_msg,
                detail={"fids": fid_list, "targets": targets, "delete_semantics": semantics},
                entries=[("ERROR", log_stage, err_msg)],
            )
            raise bad_request("DRIVE_TRASH_FAILED", f"{op_verb}失败：{err_msg}")

        _clean_lsdir_cache(db, int(account.id), fid_list, targets)

    if semantics == "permanent":
        summary_text = f"已永久删除 {len(targets)} 项（该网盘开放接口不进回收站，无法恢复）：{names_preview}"
    elif semantics == "unknown":
        summary_text = f"已永久删除 {len(targets)} 项（该网盘删除语义未确认，按不可恢复对待）：{names_preview}"
    else:
        summary_text = f"已将 {len(targets)} 项移入「{account.name}」回收站：{names_preview}"

    operation_logs.write_operation_log(
        None,
        module="drive_trash",
        action="trash",
        status="success",
        trigger=trigger,
        target_type="drive_account",
        target_id=str(account.id),
        target_name=account.name,
        summary=summary_text,
        detail={
            "fids": fid_list,
            "targets": targets,
            "delete_semantics": semantics,
            "soft_deleted": False,
            "stage": log_stage,
            "unresolved_paths": unresolved_paths,
        },
        entries=[("WARNING" if is_permanent else "INFO", log_stage, summary_text)],
    )

    strm_sync_res_native: dict[str, Any] | None = None
    if sync_strm_delete and targets:
        from app.services.dl302_strm_parts.delete_sync import apply_instant_cloud_delete_strm_sync

        strm_sync_res_native = apply_instant_cloud_delete_strm_sync(
            db,
            account=account,
            deleted_items=targets,
            trigger=f"drive_trash.{log_stage}.{trigger}",
        )
        if isinstance(strm_sync_res_native, dict) and strm_sync_res_native.get("needs_full_rebuild"):
            try:
                from app.services.dl302_strm_parts.jobs import submit_strm_rebuild_job

                submit_strm_rebuild_job(db, trigger=f"drive_trash.{log_stage}.{trigger}")
            except Exception as rb_exc:
                logger.warning("drive_trash native deferred strm rebuild failed: %s", rb_exc)

    return {
        "ok": True,
        "dry_run": False,
        "soft_deleted": False,
        "source": "permanent" if is_permanent else "native",
        "delete_semantics": semantics,
        "account_id": int(account.id),
        "account_name": account.name,
        "drive_type": account.drive_type,
        "count": len(targets),
        "trashed_count": len(targets),
        "targets": targets,
        "unresolved_paths": unresolved_paths,
        "strm_sync": strm_sync_res_native,
        "message": summary_text,
    }


def get_adapter_supports_native_recycle_view(adapter: Any, drive_type: str | None = None) -> bool:
    """D-51 / v2.37.12: 判断驱动是否支持在面板中查看网盘官方原生回收站（含 115/quark/uc 及支持 recycle_list+recycle_clean 的 cloud189）。"""
    if get_adapter_supports_recycle(adapter, drive_type):
        return True
    if adapter is not None and hasattr(adapter, "recycle_list") and bool(getattr(adapter, "supports_recycle_clean", False)):
        return True
    dt = str(drive_type or getattr(adapter, "DRIVE_TYPE", "") or "").strip().lower()
    return dt in ("cloud189", "115")


def list_drive_trash(
    db: Session,
    *,
    account_id: int,
    page: int = 1,
    size: int = 30,
    scope: str = "auto",
    adapter_override: Any = None,
) -> dict[str, Any]:
    """F-078 / R2-149 / R2-151 / R2-152 / D-51: 按能力位与视图范围（auto / soft_delete / native）查询原生回收站或软删除隔离区。"""
    account, adapter = _load_account_and_adapter(db, account_id, adapter_override=adapter_override)
    semantics = get_adapter_delete_semantics(adapter, account.drive_type)
    supports_recycle = get_adapter_supports_recycle(adapter, account.drive_type)
    soft_delete_avail = _is_soft_delete_enabled(adapter, semantics)
    native_recycle_avail = get_adapter_supports_native_recycle_view(adapter, account.drive_type)
    cleanable_native = bool(getattr(adapter, "supports_recycle_clean", False) and hasattr(adapter, "recycle_clean"))
    req_scope = str(scope or "auto").strip().lower()
    if req_scope not in ("auto", "soft_delete", "native"):
        req_scope = "auto"
    p = max(1, int(page))
    ps = max(1, min(100, int(size)))

    # 1. 原生回收站视图（quark / uc / 115 默认；cloud189 显式 scope=native 时只读查看 + 显式彻底清空，不覆盖 /_回收 软删隔离区）
    if (req_scope == "native" and native_recycle_avail and hasattr(adapter, "recycle_list")) or (
        req_scope == "auto" and supports_recycle
    ):
        try:
            db.commit()
        except Exception as exc:
            logger.debug("list_drive_trash pre-native rollback: %s", exc)
            db.rollback()
        try:
            raw_list = adapter.recycle_list(page=p, size=ps)
        except Exception as exc:
            raise bad_request("DRIVE_TRASH_LIST_FAILED", f"获取回收站列表失败：{humanize_adapter_error(exc)}")

        items: list[dict[str, Any]] = []
        for raw in raw_list or []:
            if not isinstance(raw, dict):
                continue
            record_id = str(raw.get("record_id") or raw.get("id") or raw.get("fid") or "").strip()
            if not record_id:
                continue
            items.append(
                {
                    "record_id": record_id,
                    "fid": str(raw.get("fid") or record_id),
                    "name": str(raw.get("file_name") or raw.get("name") or record_id),
                    "src_path": str(raw.get("path_str") or raw.get("src_path") or "") or None,
                    "is_dir": bool(raw.get("dir") or raw.get("is_dir") or raw.get("file_type") == 0),
                    "size": int(raw.get("size") or 0),
                    "deleted_at": (
                        raw.get("deleted_at")
                        or raw.get("last_op_time")
                        or raw.get("operate_at")
                        or raw.get("updated_at")
                        or raw.get("dtime")
                    ),
                    "left_days": raw.get("left_days") or raw.get("remain_days"),
                }
            )
        restorable = bool(supports_recycle)
        msg = (
            f"共 {len(items)} 项回收站记录"
            if restorable
            else f"官方原生回收站共 {len(items)} 项（仅支持查看与彻底清空，清空后永久不可恢复；如需还原请前往官方客户端）"
        )
        return {
            "ok": True,
            "supported": True,
            "source": "native",
            "delete_semantics": semantics,
            "supports_recycle": supports_recycle,
            "restorable": restorable,
            "cleanable": cleanable_native,
            "native_recycle_available": native_recycle_avail,
            "soft_delete_available": soft_delete_avail,
            "account_id": int(account.id),
            "account_name": account.name,
            "drive_type": account.drive_type,
            "page": p,
            "size": ps,
            "items": items,
            "message": msg,
        }

    # 2. 永久删除类驱动（如天翼云盘）启用 R2-152 软删除隔离区
    if soft_delete_avail and req_scope in ("auto", "soft_delete"):
        now_utc = _utcnow()
        rows = list(
            db.scalars(
                select(SoftDeleteItem)
                .where(
                    SoftDeleteItem.account_id == int(account.id),
                    SoftDeleteItem.restored_at.is_(None),
                    SoftDeleteItem.purged_at.is_(None),
                )
                .order_by(SoftDeleteItem.deleted_at.desc(), SoftDeleteItem.id.desc())
                .offset((p - 1) * ps)
                .limit(ps)
            ).all()
        )
        soft_items: list[dict[str, Any]] = []
        for r in rows:
            pa = r.purge_after
            if pa.tzinfo is None:
                pa = pa.replace(tzinfo=timezone.utc)
            left_days = compute_left_days(pa, now_utc)
            soft_items.append(
                {
                    "record_id": str(r.id),
                    "id": int(r.id),
                    "fid": str(r.fid),
                    "name": posixpath.basename(str(r.src_path or r.dst_path or r.fid)),
                    "src_path": str(r.src_path or ""),
                    "dst_path": str(r.dst_path or ""),
                    "is_dir": bool(r.is_dir),
                    "size": int(r.size or 0),
                    "deleted_at": _iso_z(r.deleted_at),
                    "deleted_by": str(r.deleted_by or ""),
                    "reason": r.reason,
                    "purge_after": _iso_z(r.purge_after),
                    "left_days": left_days,
                }
            )
        return {
            "ok": True,
            "supported": True,
            "source": "soft_delete",
            "delete_semantics": semantics,
            "supports_recycle": False,
            "restorable": True,
            "cleanable": False,
            "native_recycle_available": native_recycle_avail,
            "soft_delete_available": True,
            "keep_days": get_soft_delete_keep_days(account),
            "account_id": int(account.id),
            "account_name": account.name,
            "drive_type": account.drive_type,
            "page": p,
            "size": ps,
            "items": soft_items,
            "message": f"软删隔离区共 {len(soft_items)} 项（原生删除不可恢复，面板已保护至 {SOFT_DELETE_ROOT}）",
        }

    # 3. 其余驱动暂不支持面板查看/还原回收站
    return {
        "ok": True,
        "supported": False,
        "source": "unsupported",
        "delete_semantics": semantics,
        "supports_recycle": False,
        "restorable": False,
        "cleanable": False,
        "native_recycle_available": False,
        "soft_delete_available": False,
        "account_id": int(account.id),
        "account_name": account.name,
        "drive_type": account.drive_type,
        "page": p,
        "size": ps,
        "items": [],
        "message": "该网盘暂不支持在面板内查看/还原回收站，请到网盘 App 或官网操作",
    }


def _extract_recycle_record_ids(raw_list: Any) -> set[str]:
    out: set[str] = set()
    for raw in raw_list or []:
        if not isinstance(raw, dict):
            continue
        rid = str(raw.get("record_id") or raw.get("id") or raw.get("fid") or "").strip()
        if rid:
            out.add(rid)
    return out


def restore_drive_trash(
    db: Session,
    *,
    account_id: int,
    record_ids: list[str],
    trigger: str = "manual",
    adapter_override: Any = None,
    sync_strm_delete: bool = True,
    require_safe_trash: bool = False,
) -> dict[str, Any]:
    """F-078 / R2-82 / R2-149 / R2-152: 还原回收站或软删隔离区记录。"""
    clean_ids = list(dict.fromkeys(str(x or "").strip() for x in (record_ids or []) if str(x or "").strip()))
    if not clean_ids:
        raise bad_request("DRIVE_TRASH_RESTORE_EMPTY", "请至少选择一条回收站记录")
    if len(clean_ids) > MAX_TRASH_BATCH:
        raise bad_request("DRIVE_TRASH_LIMIT_EXCEEDED", f"单次最多还原 {MAX_TRASH_BATCH} 条记录")

    account, adapter = _load_account_and_adapter(db, account_id, adapter_override=adapter_override)
    semantics = get_adapter_delete_semantics(adapter, account.drive_type)
    supports_recycle = get_adapter_supports_recycle(adapter, account.drive_type)

    # ---------------- R2-152 软删除还原（反向 move 回 src_path，父目录不存在则重建）
    if not supports_recycle and _is_soft_delete_enabled(adapter, semantics):
        int_ids = [int(x) for x in clean_ids if x.isdigit()]
        rows = list(
            db.scalars(
                select(SoftDeleteItem).where(
                    SoftDeleteItem.account_id == int(account.id),
                    SoftDeleteItem.restored_at.is_(None),
                    SoftDeleteItem.purged_at.is_(None),
                )
            ).all()
        )
        matched_rows: list[SoftDeleteItem] = []
        matched_keys: set[str] = set()
        for r in rows:
            if r.id in int_ids or str(r.id) in clean_ids or str(r.fid) in clean_ids:
                matched_rows.append(r)
                matched_keys.add(str(r.id))
                matched_keys.add(str(r.fid))
        not_found_ids = [rid for rid in clean_ids if rid not in matched_keys]
        if not matched_rows:
            msg = f"「{account.name}」软删隔离区中未找到指定记录，实际还原 0 条"
            return {
                "ok": False,
                "source": "soft_delete",
                "account_id": int(account.id),
                "account_name": account.name,
                "restored_count": 0,
                "requested_count": len(clean_ids),
                "restored_ids": [],
                "not_found_ids": not_found_ids,
                "record_ids": clean_ids,
                "message": msg,
            }

        dir_fid_cache: dict[str, str] = {}
        restored_ids: list[str] = []
        errors: list[str] = []
        now_utc = _utcnow()
        restore_lock_paths = list(
            dict.fromkeys(
                [posixpath.dirname(_norm_path(r.src_path)) or "/" for r in matched_rows if r.src_path]
                + [SOFT_DELETE_ROOT]
            )
        ) or ["/"]
        with acquire_account_write(
            normalize_account_key(account.name),
            paths=restore_lock_paths,
            owner="drive_trash",
            wait_seconds=15.0,
        ):
            for r in matched_rows:
                try:
                    src_path = _norm_path(r.src_path)
                    parent_dir = posixpath.dirname(src_path) or "/"
                    parent_fid = _ensure_remote_dir_fid(adapter, parent_dir, dir_fid_cache)
                    move_resp = adapter.move_files([r.fid], parent_fid)
                    if isinstance(move_resp, dict) and move_resp.get("code") not in (None, 0, "0"):
                        raise RuntimeError(str(move_resp.get("message") or move_resp.get("msg") or f"move code={move_resp.get('code')}"))
                    orig_name = posixpath.basename(src_path)
                    dst_name = posixpath.basename(_norm_path(r.dst_path))
                    if orig_name and dst_name and orig_name != dst_name and hasattr(adapter, "rename"):
                        try:
                            adapter.rename(r.fid, orig_name)
                        except Exception as ren_exc:
                            logger.warning("软删除还原重命名回原名失败 fid=%s -> %s: %s", r.fid, orig_name, ren_exc)
                    r.restored_at = now_utc
                    restored_ids.append(str(r.id))
                except Exception as exc:
                    errors.append(f"id={r.id}: {humanize_adapter_error(exc)}")

            db.commit()
        restored_count = len(restored_ids)
        if restored_count == 0:
            msg = f"「{account.name}」软删还原失败：{'；'.join(errors[:3]) or '未知错误'}"
            op_status, ok = "failed", False
        elif restored_count < len(clean_ids):
            msg = f"已从「{account.name}」软删隔离区还原 {restored_count}/{len(clean_ids)} 条记录"
            op_status, ok = "partial", True
        else:
            msg = f"已从「{account.name}」软删隔离区还原 {restored_count} 条记录至原路径"
            op_status, ok = "success", True

        operation_logs.write_operation_log(
            None,
            module="drive_trash",
            action="restore",
            status=op_status,
            trigger=trigger,
            target_type="drive_account",
            target_id=str(account.id),
            target_name=account.name,
            summary=msg,
            error_message="；".join(errors[:3]) if errors else None,
            detail={
                "source": "soft_delete",
                "record_ids": clean_ids,
                "restored_ids": restored_ids,
                "not_found_ids": not_found_ids,
                "errors": errors[:5],
            },
            entries=[("INFO" if ok else "ERROR", "soft_delete_restore", msg)],
        )
        if restored_count > 0:
            from app.services.cache_freshness_coordinator import notify_mutation

            notify_mutation(
                account,
                restore_lock_paths,
                write_through_done=False,
                invalidate_adapter_cache=True,
                source="drive_trash:restore_soft_delete",
            )
        return {
            "ok": ok,
            "source": "soft_delete",
            "account_id": int(account.id),
            "account_name": account.name,
            "restored_count": restored_count,
            "requested_count": len(clean_ids),
            "restored_ids": restored_ids,
            "not_found_ids": not_found_ids,
            "record_ids": clean_ids,
            "message": msg,
        }

    # ---------------- 不支持还原的驱动（R2-149）
    if not supports_recycle:
        raise bad_request(
            "DRIVE_TRASH_RESTORE_UNSUPPORTED",
            f"该网盘（{account.drive_type}）暂不支持在面板内还原回收站，请到网盘 App 或官网操作",
        )

    # ---------------- 原生回收站还原（夸克 / UC，保持 R2-82 核验逻辑不变）
    try:
        db.commit()
    except Exception as exc:
        logger.debug("restore_drive_trash pre-native rollback: %s", exc)
        db.rollback()

    before_ids: set[str] | None = None
    try:
        before_raw = adapter.recycle_list(page=1, size=100)
        if isinstance(before_raw, list):
            before_ids = _extract_recycle_record_ids(before_raw)
    except Exception as exc:
        logger.debug("restore_drive_trash before_list skipped: %s", exc)
        before_ids = None

    not_found_ids = []
    target_ids = list(clean_ids)
    if before_ids is not None:
        target_ids = [rid for rid in clean_ids if rid in before_ids]
        not_found_ids = [rid for rid in clean_ids if rid not in before_ids]
        if not target_ids:
            msg = f"「{account.name}」回收站中未找到指定记录，实际还原 0 条"
            operation_logs.write_operation_log(
                None,
                module="drive_trash",
                action="restore",
                status="failed",
                trigger=trigger,
                target_type="drive_account",
                target_id=str(account.id),
                target_name=account.name,
                summary=msg,
                error_message="回收站中无匹配的 record_id",
                detail={"record_ids": clean_ids, "not_found_ids": not_found_ids},
            )
            return {
                "ok": False,
                "source": "native",
                "account_id": int(account.id),
                "account_name": account.name,
                "restored_count": 0,
                "requested_count": len(clean_ids),
                "restored_ids": [],
                "not_found_ids": not_found_ids,
                "record_ids": clean_ids,
                "message": msg,
            }

    with acquire_account_write(
        normalize_account_key(account.name),
        paths="/",
        owner="drive_trash",
        wait_seconds=15.0,
    ):
        try:
            resp = adapter.recycle_restore(target_ids)
        except NotImplementedError as exc:
            raise bad_request("DRIVE_TRASH_RESTORE_UNSUPPORTED", str(exc))
        except Exception as exc:
            err_msg = humanize_adapter_error(exc)
            operation_logs.write_operation_log(
                None,
                module="drive_trash",
                action="restore",
                status="failed",
                trigger=trigger,
                target_type="drive_account",
                target_id=str(account.id),
                target_name=account.name,
                summary=f"从「{account.name}」回收站还原失败：{err_msg}",
                error_message=err_msg,
                detail={"record_ids": target_ids},
            )
            raise bad_request("DRIVE_TRASH_RESTORE_FAILED", f"回收站还原失败：{err_msg}")

    if isinstance(resp, dict) and (
        resp.get("code") not in (None, 0, "0")
        or resp.get("status") not in (None, 200, "200")
    ):
        err_msg = str(resp.get("message") or resp.get("msg") or resp.get("error") or f"status={resp.get('status')} code={resp.get('code')}")
        operation_logs.write_operation_log(
            None,
            module="drive_trash",
            action="restore",
            status="failed",
            trigger=trigger,
            target_type="drive_account",
            target_id=str(account.id),
            target_name=account.name,
            summary=f"从「{account.name}」回收站还原被拒：{err_msg}",
            error_message=err_msg,
            detail={"record_ids": target_ids},
        )
        raise bad_request("DRIVE_TRASH_RESTORE_FAILED", f"回收站还原失败：{err_msg}")

    resp_data = resp.get("data") if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else {}
    async_task_id = str(resp_data.get("task_id") or (resp.get("task_id") if isinstance(resp, dict) else "") or "").strip()
    async_pending = bool(async_task_id) and (resp_data.get("finish") is False or bool(resp_data.get("pending")))

    restored_ids = list(target_ids)
    if before_ids is not None:
        try:
            after_raw = adapter.recycle_list(page=1, size=100)
            if isinstance(after_raw, list):
                after_ids = _extract_recycle_record_ids(after_raw)
                restored_ids = [rid for rid in target_ids if rid not in after_ids]
        except Exception as exc:
            logger.debug("restore_drive_trash after_list skipped: %s", exc)

    restored_count = len(restored_ids)
    if restored_count == 0 and async_pending:
        msg = f"已向「{account.name}」提交还原任务（task_id={async_task_id}，云端异步处理中），请数秒后刷新确认"
        operation_logs.write_operation_log(
            None,
            module="drive_trash",
            action="restore",
            status="pending",
            trigger=trigger,
            target_type="drive_account",
            target_id=str(account.id),
            target_name=account.name,
            summary=msg,
            detail={"record_ids": target_ids, "task_id": async_task_id, "pending": True},
        )
        return {
            "ok": True,
            "pending": True,
            "task_id": async_task_id,
            "source": "native",
            "account_id": int(account.id),
            "account_name": account.name,
            "restored_count": 0,
            "requested_count": len(clean_ids),
            "restored_ids": [],
            "not_found_ids": not_found_ids,
            "record_ids": clean_ids,
            "message": msg,
        }
    if restored_count == 0:
        msg = f"「{account.name}」回收站还原未生效，实际还原 0 条（记录仍在回收站中）"
        op_status = "failed"
        ok = False
    elif restored_count < len(clean_ids):
        msg = f"已从「{account.name}」回收站还原 {restored_count}/{len(clean_ids)} 条记录（{len(clean_ids) - restored_count} 条未找到或未生效）"
        op_status = "partial"
        ok = True
    else:
        msg = f"已从「{account.name}」回收站还原 {restored_count} 条记录"
        op_status = "success"
        ok = True

    operation_logs.write_operation_log(
        None,
        module="drive_trash",
        action="restore",
        status=op_status,
        trigger=trigger,
        target_type="drive_account",
        target_id=str(account.id),
        target_name=account.name,
        summary=msg,
        detail={
            "source": "native",
            "record_ids": clean_ids,
            "restored_ids": restored_ids,
            "not_found_ids": not_found_ids,
            "restored_count": restored_count,
        },
    )
    if restored_count > 0:
        from app.services.cache_freshness_coordinator import notify_mutation
        from app.services.dl302_settings import extract_dl302_cache_base_paths

        native_restore_paths = extract_dl302_cache_base_paths(account) or ["/"]
        notify_mutation(
            account,
            native_restore_paths,
            write_through_done=False,
            invalidate_adapter_cache=True,
            source="drive_trash:restore_native",
        )
    return {
        "ok": ok,
        "source": "native",
        "account_id": int(account.id),
        "account_name": account.name,
        "restored_count": restored_count,
        "requested_count": len(clean_ids),
        "restored_ids": restored_ids,
        "not_found_ids": not_found_ids,
        "record_ids": clean_ids,
        "message": msg,
    }


def clean_drive_native_recycle(
    db: Session,
    *,
    account_id: int,
    record_ids: list[str] | None = None,
    confirm: bool = False,
    trigger: str = "manual",
    adapter_override: Any = None,
    sync_strm_delete: bool = True,
    require_safe_trash: bool = False,
) -> dict[str, Any]:
    """D-51 / v2.37.12: 显式确认后彻底清空网盘官方原生回收站（支持单条/批量/全量，不可恢复，仅对声明 supports_recycle_clean 的驱动开放）。"""
    if not confirm:
        raise bad_request("DRIVE_TRASH_CONFIRM_REQUIRED", "彻底清空网盘官方原生回收站不可恢复，必须显式确认（confirm=true）")

    account, adapter = _load_account_and_adapter(db, account_id, adapter_override=adapter_override)
    if not (bool(getattr(adapter, "supports_recycle_clean", False)) and hasattr(adapter, "recycle_clean")):
        raise bad_request("DRIVE_TRASH_UNSUPPORTED", f"网盘 {account.drive_type} 暂不支持通过面板清空官方原生回收站")

    clean_ids: list[str] | None = None
    if record_ids is not None:
        cleaned = [str(x).strip() for x in record_ids if str(x).strip()]
        if not cleaned:
            raise bad_request("DRIVE_TRASH_EMPTY", "请至少指定一条原生回收站记录")
        clean_ids = cleaned

    cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
    recycle_pwd = str(cfg.get("recycle_password") or "").strip() if isinstance(cfg, dict) else ""

    try:
        db.commit()
    except Exception as exc:
        logger.debug("clean_drive_native_recycle pre-clean rollback: %s", exc)
        db.rollback()

    t0 = time.monotonic()
    with acquire_account_write(
        normalize_account_key(account.name),
        paths="/",
        owner="drive_trash",
        wait_seconds=15.0,
    ):
        try:
            resp = adapter.recycle_clean(clean_ids, password=recycle_pwd)
        except Exception as exc:
            raise bad_request("DRIVE_TRASH_FAILED", f"清空官方原生回收站失败：{humanize_adapter_error(exc)}")

    if isinstance(resp, dict) and resp.get("code") not in (None, 0, "0"):
        raise bad_request(
            "DRIVE_TRASH_FAILED",
            str(resp.get("message") or resp.get("msg") or f"清空官方原生回收站失败（code={resp.get('code')}）"),
        )

    cleaned_cnt = 0
    if isinstance(resp, dict):
        data_obj = resp.get("data")
        if isinstance(data_obj, dict) and data_obj.get("cleaned") is not None:
            try:
                cleaned_cnt = int(data_obj["cleaned"])
            except (TypeError, ValueError) as exc:
                logger.debug("parse native recycle cleaned count failed: %s", exc)
        elif clean_ids is not None:
            cleaned_cnt = len(clean_ids)
    msg = str((resp or {}).get("message") or f"已彻底清理官方原生回收站 {cleaned_cnt} 项")
    duration_ms = int((time.monotonic() - t0) * 1000)

    try:
        operation_logs.write_operation_log(
            db,
            module="drive_trash",
            action="native_recycle_clean",
            status="success",
            trigger=trigger,
            target_type="drive_account",
            target_id=str(account.id),
            target_name=account.name,
            summary=msg,
            detail={
                "drive_type": account.drive_type,
                "mode": "all" if clean_ids is None else "selected",
                "requested_count": len(clean_ids) if clean_ids is not None else None,
                "cleaned": cleaned_cnt,
            },
            duration_ms=duration_ms,
        )
        db.commit()
    except Exception as exc:
        logger.debug("clean_drive_native_recycle write op_log failed: %s", exc)
        db.rollback()

    return {
        "ok": True,
        "account_id": int(account.id),
        "account_name": account.name,
        "drive_type": account.drive_type,
        "cleaned": cleaned_cnt,
        "message": msg,
    }


def _parse_bool_flag(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("1", "true", "yes", "on")


def _parse_recycle_keep_days(val: Any, default: int = 30) -> int:
    if val is None or str(val).strip() == "":
        return default
    try:
        return max(0, min(365, int(float(str(val).strip()))))
    except (TypeError, ValueError):
        return default


def purge_expired_soft_delete_items(
    db: Session,
    *,
    account_id: int | None = None,
    trigger: str = "scheduler",
    adapter_override: Any = None,
) -> dict[str, Any]:
    """R2-152 / D-44 / v2.37.6:
    1) 清理永久删除类驱动（如天翼）到期的软删除隔离区记录（调用 adapter.delete() 真删）；
    2) 对支持原生回收站清空的驱动（如 115）：若账号开启「定时自动清空回收站（recycle_auto_clean_enabled）」，
       按 `recycle_keep_days`（0=全量清空，>0=仅清理删除满 N 天条目）调用 `adapter.recycle_clean()` 彻底清空；
       未开启则写入 `skipped_accounts` 提示引导；
    3) 对不支持接口清空原生回收站的驱动显式记录 `skipped_accounts`（reason=supports_recycle=false），杜绝静默成功。
    """
    now_utc = _utcnow()
    now_ts = int(now_utc.timestamp())
    skipped_accounts: list[dict[str, Any]] = []
    recycle_clean_targets: list[tuple[DriveAccount, int, str]] = []

    acc_stmt = select(DriveAccount)
    if account_id is not None:
        acc_stmt = acc_stmt.where(DriveAccount.id == int(account_id))
    else:
        acc_stmt = acc_stmt.where(DriveAccount.enabled.is_(True))
    for acc in db.scalars(acc_stmt.order_by(DriveAccount.id.asc())).all():
        dt = str(acc.drive_type or "").strip().lower()
        semantics = get_adapter_delete_semantics(None, dt)
        supports_recycle = get_adapter_supports_recycle(None, dt)
        if dt in ("115", "cloud189"):
            cfg = AdapterRegistry.parse_config_json(acc.drive_type, acc.config_json, acc.cookie)
            auto_clean = _parse_bool_flag(cfg.get("recycle_auto_clean_enabled")) if isinstance(cfg, dict) else False
            if auto_clean:
                keep_days = _parse_recycle_keep_days(cfg.get("recycle_keep_days"), default=30) if isinstance(cfg, dict) else 30
                recycle_pwd = str(cfg.get("recycle_password") or "").strip() if isinstance(cfg, dict) else ""
                recycle_clean_targets.append((acc, keep_days, recycle_pwd))
            else:
                skipped_accounts.append(
                    {
                        "account_id": int(acc.id),
                        "account": str(acc.name or f"account-{acc.id}"),
                        "drive_type": dt,
                        "reason": "recycle_auto_clean_disabled",
                    }
                )
        elif not supports_recycle and semantics != "permanent":
            skipped_accounts.append(
                {
                    "account_id": int(acc.id),
                    "account": str(acc.name or f"account-{acc.id}"),
                    "drive_type": dt,
                    "reason": "supports_recycle=false",
                }
            )

    stmt = select(SoftDeleteItem).where(
        SoftDeleteItem.restored_at.is_(None),
        SoftDeleteItem.purged_at.is_(None),
        SoftDeleteItem.purge_after <= now_utc,
    )
    if account_id is not None:
        stmt = stmt.where(SoftDeleteItem.account_id == int(account_id))
    expired = list(db.scalars(stmt.order_by(SoftDeleteItem.account_id.asc(), SoftDeleteItem.id.asc())).all())

    if not expired and not recycle_clean_targets:
        if skipped_accounts:
            skipped_names = "、".join(x["account"] for x in skipped_accounts)
            disabled_115 = [x["account"] for x in skipped_accounts if x.get("reason") == "recycle_auto_clean_disabled" and x.get("drive_type") == "115"]
            disabled_189 = [x["account"] for x in skipped_accounts if x.get("reason") == "recycle_auto_clean_disabled" and x.get("drive_type") == "cloud189"]
            unsupported_other = [x["account"] for x in skipped_accounts if x.get("reason") == "supports_recycle=false"]
            hints: list[str] = []
            if disabled_115:
                hints.append(f"115 账号（{'、'.join(disabled_115)}）未开启「定时自动清空回收站」（可在网盘账号设置中开启）")
            if disabled_189:
                hints.append(f"天翼账号（{'、'.join(disabled_189)}）未开启「定时自动清空原生回收站」（可在网盘账号设置中开启）")
            if unsupported_other:
                hints.append(f"{'、'.join(unsupported_other)} 暂不支持接口清空回收站，需到对应 App 清空")
            msg = f"无到期软删除记录；已跳过 {len(skipped_accounts)} 个账号（{skipped_names}）：{'；'.join(hints)}"
        else:
            msg = "当前无到期的软删除记录"
        return {
            "ok": True,
            "purged": 0,
            "failed": 0,
            "accounts": 0,
            "recycle_cleaned_accounts": 0,
            "skipped_accounts": skipped_accounts,
            "message": msg,
        }

    grouped: dict[int, list[SoftDeleteItem]] = {}
    for row in expired:
        grouped.setdefault(int(row.account_id), []).append(row)

    purged_total = 0
    failed_total = 0
    errors: list[str] = []
    touched_account_ids: set[int] = set()
    recycle_cleaned_accounts = 0

    for acc_id, rows in grouped.items():
        touched_account_ids.add(acc_id)
        try:
            account, adapter = _load_account_and_adapter(db, acc_id, adapter_override=adapter_override)
            fids = [str(r.fid) for r in rows if str(r.fid or "").strip()]
            with acquire_account_write(
                normalize_account_key(account.name),
                paths=[SOFT_DELETE_ROOT],
                owner="drive_trash",
                wait_seconds=15.0,
            ):
                if fids:
                    resp = adapter.delete(fids)
                    if isinstance(resp, dict) and resp.get("code") not in (None, 0, "0"):
                        raise RuntimeError(str(resp.get("message") or resp.get("msg") or f"code={resp.get('code')}"))
                for r in rows:
                    r.purged_at = now_utc
                    purged_total += 1
                db.commit()
        except Exception as exc:
            db.rollback()
            failed_total += len(rows)
            err_msg = f"account_id={acc_id}: {humanize_adapter_error(exc)}"
            errors.append(err_msg)
            logger.warning("到期软删除真删失败 %s", err_msg)

    # v2.37.6 / v2.37.10: 115 与天翼云盘原生回收站定时/手动按保留天数或全量清空
    for acc, keep_days, recycle_pwd in recycle_clean_targets:
        acc_id = int(acc.id)
        dt_label = "天翼" if str(acc.drive_type or "").lower() == "cloud189" else str(acc.drive_type or "网盘")
        touched_account_ids.add(acc_id)
        try:
            _account, adapter = _load_account_and_adapter(db, acc_id, adapter_override=adapter_override)
            if not hasattr(adapter, "recycle_clean"):
                raise RuntimeError("适配器未实现 recycle_clean")
            if keep_days == 0:
                with acquire_account_write(
                    normalize_account_key(acc.name),
                    paths="/",
                    owner="drive_trash",
                    wait_seconds=15.0,
                ):
                    resp = adapter.recycle_clean(record_ids=None, password=recycle_pwd)
                if not isinstance(resp, dict) or resp.get("code") not in (None, 0, "0"):
                    raise RuntimeError(str((resp or {}).get("message") or f"清空 {dt_label} 回收站失败"))
                cleaned_n = (resp.get("data") or {}).get("cleaned") if isinstance(resp.get("data"), dict) else None
                if cleaned_n is None:
                    recycle_cleaned_accounts += 1
                    purged_total += 1
                else:
                    cleaned_int = max(0, int(cleaned_n))
                    purged_total += cleaned_int
                    if cleaned_int > 0:
                        recycle_cleaned_accounts += 1
            else:
                cutoff_ts = now_ts - keep_days * 86400
                expired_rids: list[str] = []
                for page_no in range(1, 21):
                    page_items = adapter.recycle_list(page=page_no, size=100) or []
                    if not page_items:
                        break
                    for it in page_items:
                        if not isinstance(it, dict):
                            continue
                        rid = str(it.get("record_id") or it.get("id") or "").strip()
                        try:
                            dt_val = int(it.get("dtime") or 0)
                        except (TypeError, ValueError):
                            dt_val = 0
                        if rid and dt_val > 0 and dt_val <= cutoff_ts:
                            expired_rids.append(rid)
                    if len(page_items) < 100:
                        break
                if expired_rids:
                    with acquire_account_write(
                        normalize_account_key(acc.name),
                        paths="/",
                        owner="drive_trash",
                        wait_seconds=15.0,
                    ):
                        resp = adapter.recycle_clean(record_ids=expired_rids, password=recycle_pwd)
                    if not isinstance(resp, dict) or resp.get("code") not in (None, 0, "0"):
                        raise RuntimeError(str((resp or {}).get("message") or f"清理 {dt_label} 到期回收站条目失败"))
                    purged_total += len(expired_rids)
                    recycle_cleaned_accounts += 1
        except Exception as exc:
            failed_total += 1
            err_msg = f"{dt_label} 回收站({acc.name}): {humanize_adapter_error(exc)}"
            errors.append(err_msg)
            logger.warning("%s 回收站自动清空失败 %s", dt_label, err_msg)

    status = "success" if failed_total == 0 else ("partial" if purged_total > 0 else "failed")
    summary = f"回收站/软删除过期清理完成：清理 {purged_total} 项 / 失败 {failed_total} 项（涉及 {len(touched_account_ids)} 个账号"
    if recycle_cleaned_accounts > 0:
        summary += f"，含 {recycle_cleaned_accounts} 个原生回收站清理"
    summary += "）"
    if skipped_accounts:
        skipped_names = "、".join(x["account"] for x in skipped_accounts)
        summary += f"；已跳过 {len(skipped_accounts)} 个账号（{skipped_names}）"
    operation_logs.write_operation_log(
        None,
        module="drive_trash",
        action="soft_delete_purge",
        status=status,
        trigger=trigger,
        target_type="soft_delete",
        target_id=str(account_id) if account_id is not None else "all",
        target_name="回收站与软删隔离区",
        summary=summary,
        error_message="；".join(errors[:3]) if errors else None,
        detail={
            "stage": "soft_delete_purge",
            "purged": purged_total,
            "failed": failed_total,
            "accounts": len(touched_account_ids),
            "recycle_cleaned_accounts": recycle_cleaned_accounts,
            "skipped_accounts": skipped_accounts,
            "errors": errors[:5],
        },
        entries=[("INFO" if failed_total == 0 else "WARNING", "soft_delete_purge", summary)],
    )
    return {
        "ok": failed_total == 0,
        "purged": purged_total,
        "failed": failed_total,
        "accounts": len(touched_account_ids),
        "recycle_cleaned_accounts": recycle_cleaned_accounts,
        "skipped_accounts": skipped_accounts,
        "errors": errors[:5],
        "message": summary,
    }
