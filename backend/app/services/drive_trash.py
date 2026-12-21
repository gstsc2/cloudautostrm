"""F-078 / R2-149 / R2-151 / R2-152:
可审计的网盘文件浏览、分级删除语义（recycle / permanent / unknown）、
直接删除不可恢复的驱动使用软删除隔离区（/_回收/<YYYY-MM-DD>/...），仅支持彻底删除的驱动可到期清理。
"""

from __future__ import annotations

import math

from datetime import datetime, timedelta, timezone
import logging

from app.services.drive_account_lsdir_cache import compact_lsdir_cache_fid
from app.services.delete_protection import live_cache_fid
import posixpath
import time
from typing import Any

from sqlalchemy import delete, select, update
from app.db.session import after_session_commit, session_scope, sqlite_session_holds_write_lock
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import humanize_adapter_error, scrub_sensitive_text
from app.services import trash_verification as verify
from app.core.settings import get_settings
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.soft_delete_item import SoftDeleteItem
from app.services import drive_trash_ledger as ledger, operation_logs
from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
from app.services.backup_restore_parts.generational_state import assert_external_writes_enabled
from app.services.lsdir_engine.profiles import get_drive_scan_profile

logger = logging.getLogger(__name__)

MAX_TRASH_BATCH = 50
SOFT_DELETE_ROOT = "/_回收"
_PROTECTED_ROOT_PATHS = {"/", "/媒体库", "/转存目录", "/冗余", "/来自：分享", SOFT_DELETE_ROOT}

_DEFAULT_DELETE_SEMANTICS: dict[str, str] = {"quark": "recycle", "uc": "recycle", "115": "recycle", "cloud189": "permanent"}
_DEFAULT_SUPPORTS_RECYCLE: dict[str, bool] = {"quark": True, "uc": True, "115": True}


def _purge_block_reason(drive_type: str, adapter: Any = None) -> str:
    dt = drive_type.strip().lower()
    if dt == "guangya":
        return "光鸭云盘为防误删已禁用接口彻底删除，请按需在光鸭云盘 App 中手动清理 /_回收 目录"
    if adapter is None:
        adapter = AdapterFactory.get_adapter_class(dt, include_plugins=True)
    if getattr(adapter, "supports_permanent_delete", True) is False:
        return "该网盘已禁用接口彻底删除，请按需在网盘 App 中手动清理 /_回收 目录"
    return ""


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
    adapter_cls = AdapterFactory.get_adapter_class(key, include_plugins=True)
    semantics = (
        get_adapter_delete_semantics(adapter_cls, key)
        if adapter_cls is not None
        else _DEFAULT_DELETE_SEMANTICS.get(key, "unknown")
    )
    supports_move = AdapterFactory.supports_move(key)
    can_safe = (semantics == "recycle") or (semantics == "permanent" and supports_move and bool(getattr(adapter_cls, "supports_soft_delete", True)))
    return can_safe, semantics, supports_move


def get_soft_delete_keep_days(account: DriveAccount | None = None) -> int:
    cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie) if account else {}
    return AdapterRegistry.retention_days(cfg, "soft_delete_keep_days", get_settings().soft_delete_keep_days)


def _is_soft_delete_enabled(adapter: Any, semantics: str) -> bool:
    return semantics == "permanent" and bool(getattr(adapter, "supports_move", False)) and bool(getattr(adapter, "supports_soft_delete", True))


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
    return _adapter_for_account(account, adapter_override)


def _adapter_for_account(account, adapter_override):
    if adapter_override is not None:
        return account, adapter_override
    if not bool(account.enabled):
        raise bad_request("DRIVE_ACCOUNT_DISABLED", f"账号「{account.name}」已停用")
    cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
    adapter = AdapterFactory.create_adapter(
        account.drive_type,
        cookie=account.cookie or "", config=cfg,
        account_name=str(account.name or ""),
        generation=(account.id, account.credential_epoch),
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
        return str(get_drive_scan_profile(getattr(adapter, "DRIVE_TYPE", "")).root_fid or "0")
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
    from app.services.monitor_organize.applier import _list_entries
    items = _list_entries(adapter, dir_fid, strict=True)
    names = {str(i.get("file_name") or i.get("name") or i.get("fileName") or i.get("server_filename")) for i in items}
    return names


def _dedup_name(name: str, fid: str, existing_names: set[str], *, is_dir: bool = False) -> str:
    """R2-152: 同名已存在时追加 `__<fid前8>` 后缀，绝不覆盖。"""
    if name not in existing_names:
        return name
    import hashlib
    tag = str(fid or "item")[:8]
    if "/" in tag or "\\" in tag:
        tag = hashlib.sha256(str(fid).encode()).hexdigest()[:8]
    if is_dir or "." not in name:
        candidate = f"{name}__{tag}"
    else:
        stem, ext = posixpath.splitext(name)
        candidate = f"{stem}__{tag}{ext}"
    if candidate in existing_names:
        raise ValueError("隔离区已存在同名备份，拒绝覆盖")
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
            dir_fid = str(prof.root_fid or "0")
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


    browse_cap = max(100, int(prof.browse_max_items or 1000))
    with drive_op_priority(PRIORITY_INTERACTIVE):
        listing = adapter.ls_dir(dir_fid, max_items=browse_cap) or {}
    raw_items = verify.browse_items(listing)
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
                dir_fid = str(prof.root_fid or "0")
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
    raw_items = verify.browse_items(listing)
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

    drive = db.scalar(select(DriveAccount.drive_type).where(DriveAccount.id == account_id))
    ids = {v for fid in fid_list if fid for v in (fid, compact_lsdir_cache_fid(fid, drive))}
    paths = {_norm_path(p) for t in targets if (p := t.get("path") or t.get("full_path"))}
    table = DriveAccountLsdirCache
    db.execute(delete(table).where(table.account_id == account_id,
        table.fid.in_(ids) | table.full_path.in_(paths)))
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


def _submit_deferred_rebuild(db: Session, result: dict[str, Any] | None, trigger: str) -> None:
    if not isinstance(result, dict) or not result.get("needs_full_rebuild"):
        return
    try:
        from app.services.dl302_strm_parts.jobs import submit_strm_rebuild_job

        submit_strm_rebuild_job(db, trigger=trigger)
    except Exception as exc:
        logger.warning("drive_trash deferred strm rebuild failed trigger=%s err=%s", trigger, exc)


@verify.owned_mutation(allow_native=True)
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
    upgrade_recycle: Any = None, selected_items=None, preview_token: str | None = None,
) -> dict[str, Any]:
    """仅在用户明确要求时允许彻底删除。"""
    raw_fids = [str(x or "").strip() for x in (fids or [])]
    raw_paths = [_validate_trash_path(x) for x in (paths or []) if str(x or "").strip()]
    if not raw_fids and not raw_paths:
        raise bad_request("DRIVE_TRASH_EMPTY", "请至少指定一个文件 fid 或路径")
    if not dry_run:
        assert_external_writes_enabled("网盘删除/移入回收站")

    from app.services.delete_protection import assert_no_protected_delete_conflicts, validate_trash_targets_protected
    if raw_paths:
        assert_no_protected_delete_conflicts(db, storage_kind="cloud", account_id=account_id, paths=raw_paths)

    account, adapter = _load_account_and_adapter(db, account_id, adapter_override=adapter_override)
    if permanent and (reason := _purge_block_reason(account.drive_type, adapter)):
        raise bad_request("DRIVE_TRASH_UNSUPPORTED", reason)
    semantics = get_adapter_delete_semantics(adapter, account.drive_type)
    verify.check_storage_space(account, adapter)
    soft_delete_available = _is_soft_delete_enabled(adapter, semantics)
    use_soft_delete = (not bool(permanent)) and soft_delete_available
    if upgrade_recycle is not None and (not require_safe_trash or permanent or semantics != "recycle"
                                        or not account.enabled or adapter_override is None):
        raise bad_request("DRIVE_TRASH_UNSUPPORTED", "跨账号洗版只能使用旧账号的原生回收站")
    will_permanent = semantics != "recycle" and not use_soft_delete
    blocked = _purge_block_reason(account.drive_type, adapter)
    if will_permanent and blocked:
        raise bad_request("DRIVE_TRASH_UNSUPPORTED", blocked)
    if will_permanent and (require_safe_trash or (not dry_run and permanent is not True)):
        raise bad_request("DRIVE_TRASH_UNSUPPORTED", "此网盘无法安全回收文件，已停止删除")
    keep_days = get_soft_delete_keep_days(account)
    retention = "需手动清理" if blocked else f"保留 {keep_days} 天"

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
                fid_s = live_cache_fid(row.fid, row.full_path, account.drive_type)
                if fid_s not in seen_fids:
                    seen_fids.add(fid_s)
                    targets.append(
                        {
                            "fid": fid_s, "path": str(row.full_path),
                            "expected_parent_fid": row.parent_fid if account.drive_type == "aliyun" else None,
                            "expected_size": row.size, "expected_modified": row.updated_at_remote,
                            "name": str(row.name or posixpath.basename(p)),
                            "is_dir": bool(row.is_dir),
                            "size": int(row.size or 0),
                        }
                    )
            else:
                missing_paths.append(p)

        if missing_paths:
            resolved_by_adapter = {}
            if hasattr(adapter, "get_fids"):
                try:
                    resp_list = adapter.get_fids(missing_paths) or []
                    for item in resp_list:
                        if not isinstance(item, dict):
                            continue
                        fp = _norm_path(item.get("file_path") or item.get("path") or "")
                        fid_v = str(item.get("fid") or item.get("fs_id") or item.get("file_id") or "").strip()
                        if fp and fid_v:
                            resolved_by_adapter[fp] = (fid_v, item.get("dir", item.get("is_dir")), verify.object_identity(item))
                except Exception as exc:
                    logger.warning("drive_trash get_fids failed: %s", scrub_sensitive_text(str(exc)))
            for p in missing_paths:
                fid_v, folder, identity = resolved_by_adapter.get(p, ("", None, {}))
                if permanent and folder is True and not selected_items and not verify._path_based(adapter, fid_v):
                    raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "无法确认原选项是目录，请刷新后重新选择")
                if fid_v and fid_v not in seen_fids:
                    seen_fids.add(fid_v)
                    targets.append(dict(fid=fid_v, path=p, name=posixpath.basename(p), is_dir=folder,
                                        size=identity.get("size", 0), object_identity=identity))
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
            if fid_s in seen_fids:
                continue
            row = cache_by_fid.get(fid_s)
            hint_path = validated_hints.get(fid_s, "")
            if hint_path and row is not None and row.full_path != hint_path:
                row = None
            eff_path = hint_path or (str(row.full_path) if row is not None else "")
            if not eff_path and fid_s.startswith("/"):
                eff_path = _validate_trash_path(fid_s)
            fid_s = live_cache_fid(fid_s, eff_path, account.drive_type)
            if fid_s in seen_fids:
                continue
            eff_name = str(row.name) if row is not None else posixpath.basename(eff_path) or fid_s
            seen_fids.add(fid_s)
            targets.append(
                {
                    "fid": fid_s,
                    "path": eff_path, "expected_size": row.size if row else None,
                    "expected_modified": row.updated_at_remote if row else None, "name": eff_name,
                    "expected_parent_fid": row.parent_fid if row and account.drive_type == "aliyun" else None,
                    "is_dir": bool(row.is_dir) if row is not None else None,
                    "size": int(row.size or 0) if row is not None else 0,
                }
            )
    if trigger == "drama_quality_upgrade":
        for item in targets:
            if item["is_dir"]:
                raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "洗版目标已经变为目录")
            item["is_dir"] = False
    if selected_items is not None:
        from app.services._parts_b7_fix1.cloud import check_selection
        check_selection(selected_items, targets, account.drive_type)
    root = get_drive_scan_profile(account.drive_type).root_fid
    for fid in raw_fids + [item["fid"] for item in targets]:
        verify.guard_target(fid, root)
    if len(targets) > MAX_TRASH_BATCH:
        raise bad_request("DRIVE_TRASH_LIMIT_EXCEEDED",
                          f"单次最多允许删除 {MAX_TRASH_BATCH} 项（当前 {len(targets)} 项），请分批操作")

    validate_trash_targets_protected(db, account_id=int(account.id), targets=targets, adapter=adapter)
    if will_permanent and unresolved_paths:
        raise bad_request("DRIVE_TRASH_PROTECTED_PATH", "无法确认全部彻底删除目标")
    signature = verify.permanent_preview(account, adapter, targets, dry_run=dry_run, token=preview_token) if will_permanent else ""
    if dry_run:
        if use_soft_delete:
            preview_msg = (
                f"[预览] 将把 {len(targets)} 个项目移入「{account.name}」软删隔离区 {SOFT_DELETE_ROOT}"
                f"（{retention}，可在回收站页签还原，未实际删除）"
            )
        elif semantics == "permanent":
            preview_msg = f"[预览] 将彻底删除「{account.name}」上的 {len(targets)} 个项目（该网盘开放接口不进回收站，无法恢复）"
        elif semantics == "unknown":
            preview_msg = f"[预览] 将彻底删除「{account.name}」上的 {len(targets)} 个项目（该网盘删除语义未确认，按不可恢复对待）"
        else:
            preview_msg = f"[预览] 将把 {len(targets)} 个项目移入「{account.name}」回收站（未实际删除）"
        return {
            "ok": True, "dry_run": True, "preview_token": signature or "",
            "account_id": int(account.id),
            "account_name": account.name,
            "drive_type": account.drive_type,
            "delete_semantics": semantics,
            "soft_delete_available": soft_delete_available,
            "will_soft_delete": use_soft_delete, "will_permanent": will_permanent,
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

    from app.services.delete_protection import snapshot_sources, retire_sources
    from app.services.storage_mutation_bus import emit_trash_event
    from app.services.storage_mutation_retirement import begin_recycle
    from app.services._parts_b7_fix1.links import apply_links, cloud_links
    original = snapshot_sources(db, account.id, targets)
    links = cloud_links(db, account.id, targets, sources=original) if sync_strm_delete else []
    # 释放事务后发起网盘 API 调用

    fid_list = [t["fid"] for t in targets]
    names_preview = "、".join(t["name"] for t in targets[:3])
    if len(targets) > 3:
        names_preview += f" 等 {len(targets)} 项"

    # ---------------- R2-152 分支：直接删除不可恢复的驱动默认走软删除（move 到 /_回收/<YYYY-MM-DD>/...）
    owned = db.info.get("owned_delete")
    if use_soft_delete:
        if not owned:
            raise bad_request("DRIVE_TRASH_FAILED", "软删除需要独立的隔离记录事务")
        db.commit()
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
                verify.verify_targets(adapter, targets)
                validate_trash_targets_protected(db, account_id=account.id, targets=targets, adapter=adapter)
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

                    begin_recycle(db, account.id, targets)
                    moved_fid = verify.move_to_trash(adapter, t, final_name, dst_dir, dst_dir_fid)
                    dst_path = f"{dst_dir}/{final_name}"
                    dst_paths.append(dst_path)
                    row = SoftDeleteItem(
                        account_id=int(account.id),
                        account_name=str(account.name or "")[:128],
                        drive_type=str(account.drive_type or "")[:32],
                        src_path=src_path[:512],
                        dst_path=dst_path[:512],
                        fid=compact_lsdir_cache_fid(moved_fid, account.drive_type),
                        size=int(t.get("size") or 0),
                        is_dir=bool(t.get("is_dir")),
                        deleted_at=now_utc,
                        deleted_by=str(deleted_by or trigger)[:128],
                        reason=str(reason or "")[:255] or None,
                        purge_after=purge_after,
                    )
                    db.add(row)
                    if not db.info.get("retiring_operation"):
                        retire_sources(db, account.id, [t], original)
                    # P2-2 (M-24): 每次网盘 move_files 成功后立即提交台账，防止后续项失败 rollback 丢失已移入 /_回收 的记录
                    db.flush()
                    db.commit()
                    created_rows.append(row)
                record_ids = [int(r.id) for r in created_rows]
            except Exception as exc:
                partial_record_ids = [r.id for r in created_rows]
                if created_rows:
                    done = targets[:len(created_rows)]
                    _clean_lsdir_cache(db, account.id, [t["fid"] for t in done], done)
                    sync = apply_links(db, account, done, links)
                    emit_trash_event(db, account, done, original)
                    db.commit()
                    _submit_deferred_rebuild(db, sync, "drive_trash.partial")
                err_msg = scrub_sensitive_text(humanize_adapter_error(exc))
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
                if created_rows:
                    raise verify.PartialTrashError(f"软删除移入隔离区失败：{err_msg}", done) from exc
                raise bad_request("DRIVE_TRASH_FAILED", f"软删除移入隔离区失败：{err_msg}") from exc

            _clean_lsdir_cache(db, int(account.id), fid_list, targets)
            db.commit()
        summary_text = (
            f"已软删除 {len(targets)} 项至「{account.name}」隔离区 {dst_paths[0] if len(dst_paths) == 1 else SOFT_DELETE_ROOT}"
            f"（{retention}，可在回收站页签还原）：{names_preview}"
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
            strm_sync_res = apply_links(db, account, targets, links)
        metadata = emit_trash_event(db, account, targets, original)
        db.commit()
        _submit_deferred_rebuild(db, strm_sync_res, f"drive_trash.soft_delete.{trigger}")
        return {
            "ok": True,
            "dry_run": False,
            "soft_deleted": True, "mutation": metadata,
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

    # ---------------- 原生删除分支（recycle 移入网盘回收站；permanent/unknown 彻底删除）
    if not hasattr(adapter, "delete"):
        raise bad_request("DRIVE_TRASH_UNSUPPORTED", f"当前网盘类型（{account.drive_type}）暂不支持删除接口")

    is_permanent = semantics in ("permanent", "unknown")
    log_stage = "permanent_delete" if is_permanent else "recycle_delete"
    partial = ""

    with acquire_account_write(
        normalize_account_key(account.name),
        paths=_lock_paths_from_targets(targets),
        owner="drive_trash",
        wait_seconds=15.0,
    ):
        if upgrade_recycle is None:
            verify.verify_targets(adapter, targets, permanent=is_permanent)
            validate_trash_targets_protected(db, account_id=account.id, targets=targets, adapter=adapter)
        begin_recycle(db, account.id, targets)
        try:
            if upgrade_recycle is not None:
                resp = upgrade_recycle.locked_delete(db, account, adapter, targets)
            else:
                resp = verify.delete_verified(adapter, targets, permanent=permanent is True and semantics == "permanent")
            verify.checked(resp)
        except verify.PartialTrashError as exc:
            targets, fid_list = list(exc.confirmed), exc.deleted_fids
            partial = str(exc)
        except Exception as exc:
            err_msg = scrub_sensitive_text(humanize_adapter_error(exc))
            op_verb = "彻底删除" if is_permanent else "移入回收站"
            operation_logs.write_operation_log(
                db,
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
            if owned:
                db.commit()
            raise bad_request("DRIVE_TRASH_FAILED", f"{op_verb}失败：{err_msg}")

        _clean_lsdir_cache(db, int(account.id), fid_list, targets)
        if owned:
            db.commit()

    if partial:
        summary_text = f"已确认删除 {len(targets)} 项，{partial}"
    elif semantics == "permanent":
        summary_text = f"已彻底删除 {len(targets)} 项（该网盘开放接口不进回收站，无法恢复）：{names_preview}"
    elif semantics == "unknown":
        summary_text = f"已彻底删除 {len(targets)} 项（该网盘删除语义未确认，按不可恢复对待）：{names_preview}"
    else:
        summary_text = f"已将 {len(targets)} 项移入「{account.name}」回收站：{names_preview}"

    operation_logs.write_operation_log(
        db,
        module="drive_trash",
        action="trash",
        status="partial" if partial else "success",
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
        strm_sync_res_native = apply_links(db, account, targets, links)
    metadata = emit_trash_event(db, account, targets, original)
    if owned:
        db.commit()
    _submit_deferred_rebuild(db, strm_sync_res_native, f"drive_trash.{log_stage}.{trigger}")
    return {
        "ok": not partial, "dry_run": False, "soft_deleted": False, "mutation": metadata,
        "deleted_fids": fid_list, "errors": [partial] if partial else [],
        "source": "permanent" if is_permanent else "native", "delete_semantics": semantics,
        "account_id": int(account.id), "account_name": account.name, "drive_type": account.drive_type,
        "count": len(targets), "trashed_count": len(targets),
        "targets": targets, "unresolved_paths": unresolved_paths, "strm_sync": strm_sync_res_native, "message": summary_text,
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
            verify.check_storage_space(account, adapter)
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
            else f"官方原生回收站共 {len(items)} 项（仅支持查看与彻底清空，清空后不可恢复；如需还原请前往官方客户端）"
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

    # 2. 直接删除不可恢复的驱动（如天翼云盘）启用 R2-152 软删除隔离区
    if soft_delete_avail and req_scope in ("auto", "soft_delete"):
        now_utc = _utcnow()
        rows = list(
            db.scalars(
                ledger.isolated_items(account.id)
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
    assert_external_writes_enabled("回收站还原")
    clean_ids = list(dict.fromkeys(str(x or "").strip() for x in (record_ids or []) if str(x or "").strip()))
    if not clean_ids:
        raise bad_request("DRIVE_TRASH_RESTORE_EMPTY", "请至少选择一条回收站记录")
    if len(clean_ids) > MAX_TRASH_BATCH:
        raise bad_request("DRIVE_TRASH_LIMIT_EXCEEDED", f"单次最多还原 {MAX_TRASH_BATCH} 条记录")

    account, adapter = _load_account_and_adapter(db, account_id, adapter_override=adapter_override)
    semantics = get_adapter_delete_semantics(adapter, account.drive_type)
    supports_recycle = get_adapter_supports_recycle(adapter, account.drive_type)

    verify.check_storage_space(account, adapter)
    # ---------------- R2-152 软删除还原（反向 move 回 src_path，父目录不存在则重建）
    if not supports_recycle and _is_soft_delete_enabled(adapter, semantics):
        int_ids = [int(x) for x in clean_ids if x.isdigit()]
        rows = db.scalars(ledger.isolated_items(account.id))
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
                    from app.services.monitor_organize import applier
                    orig_name = posixpath.basename(src_path)
                    dst_name = posixpath.basename(_norm_path(r.dst_path))
                    handle = live_cache_fid(r.fid, r.dst_path, account.drive_type)
                    moved_path = posixpath.join(parent_dir, dst_name)
                    if moved_path != r.dst_path:
                        receipt = verify.checked(adapter.move_files([handle], parent_fid))
                        handle = applier.derive_moved_fid(handle, moved_path, receipt)
                        r.dst_path, r.fid = moved_path, compact_lsdir_cache_fid(handle, account.drive_type)
                    if orig_name and dst_name and orig_name != dst_name:
                        receipt = verify.checked(adapter.rename(handle, orig_name))
                        handle = applier._derive_renamed_fid(handle, orig_name, receipt.get("data"))
                    r.fid = compact_lsdir_cache_fid(handle, account.drive_type)
                    r.restored_at = now_utc
                    restored_ids.append(str(r.id))
                except Exception as exc:
                    errors.append(f"id={r.id}: {scrub_sensitive_text(humanize_adapter_error(exc))}")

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
            db.commit()
            from app.services.storage_mutation_bus import emit_simple_mutation
            emit_simple_mutation(source="drive_trash:restore", ops=["create"], paths=restore_lock_paths or ["/"], account_id=int(account.id), account_name=str(account.name or ""), drive_type=str(account.drive_type or ""), write_through_done=False, flush_cache_first=True, rebuild_strm=True, refresh_media=True)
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

    before_ids: set[str] | None = None
    before_raw = None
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
            err_msg = scrub_sensitive_text(humanize_adapter_error(exc))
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

    if not verify.accepted(resp):
        err_msg = scrub_sensitive_text(str(resp.get("message") or "未确认还原") if isinstance(resp, dict) else "未确认还原")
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
    verified_restore = False
    if before_ids is not None:
        try:
            after_raw = adapter.recycle_list(page=1, size=100)
            if isinstance(after_raw, list):
                after_ids = _extract_recycle_record_ids(after_raw)
                restored_ids = [rid for rid in target_ids if rid not in after_ids]
                verified_restore = True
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
        if verified_restore:
            ledger.mark_restored(db, account.id, before_raw, restored_ids, adapter)
        db.commit()
        from app.services.dl302_settings import extract_dl302_cache_base_paths
        from app.services.storage_mutation_bus import emit_simple_mutation
        native_restore_paths = extract_dl302_cache_base_paths(account) or ["/"]
        emit_simple_mutation(source="drive_trash:restore", ops=["create"], paths=native_restore_paths, account_id=int(account.id), account_name=str(account.name or ""), drive_type=str(account.drive_type or ""), write_through_done=False, flush_cache_first=True, rebuild_strm=True, refresh_media=True)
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
    assert_external_writes_enabled("清空网盘回收站")

    account, adapter = _load_account_and_adapter(db, account_id, adapter_override=adapter_override)
    if reason := _purge_block_reason(account.drive_type, adapter):
        raise bad_request("DRIVE_TRASH_UNSUPPORTED", reason)
    verify.check_storage_space(account, adapter)
    if not (bool(getattr(adapter, "supports_recycle_clean", False)) and hasattr(adapter, "recycle_clean")):
        raise bad_request("DRIVE_TRASH_UNSUPPORTED", f"网盘 {account.drive_type} 暂不支持通过面板清空官方原生回收站")

    clean_ids: list[str] | None = None
    if record_ids is not None:
        cleaned = [str(x).strip() for x in record_ids if str(x).strip()]
        if not cleaned or len(cleaned) != len(record_ids) or not all(record_ids):
            raise bad_request("DRIVE_TRASH_EMPTY", "请选择有效的回收站记录")
        clean_ids = cleaned

    cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
    recycle_pwd = str(cfg.get("recycle_password") or "").strip() if isinstance(cfg, dict) else ""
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

    if not verify.accepted(resp):
        raise bad_request("DRIVE_TRASH_FAILED", "网盘未确认清空回收站")

    cleaned_cnt = 0
    if isinstance(resp, dict):
        data_obj = resp.get("data")
        if isinstance(data_obj, dict) and data_obj.get("cleaned") is not None:
            try:
                cleaned_cnt = int(data_obj["cleaned"])
            except (TypeError, ValueError) as exc:
                logger.debug("parse native recycle cleaned count failed: %s", scrub_sensitive_text(str(exc)))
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
        logger.debug("clean_drive_native_recycle write op_log failed: %s", scrub_sensitive_text(str(exc)))
        raise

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


def _parse_recycle_keep_days(val: Any = 30) -> int:
    return AdapterRegistry.retention_days({"recycle_keep_days": val}, "recycle_keep_days")


def _notify_purge(db, account_id):
    from app.services.storage_mutation_bus import emit_simple_mutation
    after_session_commit(db, lambda: emit_simple_mutation(
        source="drive_trash:purge", ops=["delete"], paths=["/"], account_id=account_id,
        write_through_done=True, rebuild_strm=False, refresh_media=False))


def _purge_batches(bind, acc_id, now, adapter_override):
    """Keyset read under the account lease. Only acknowledged, unchanged rows may be retired."""
    last_id = 0
    with session_scope(bind=bind, auto_commit=False) as read:
        account = read.get(DriveAccount, acc_id)
    if account is None or not account.enabled:
        raise RuntimeError("软删账号不存在或已禁用")
    get_soft_delete_keep_days(account)
    _, adapter = _adapter_for_account(account, adapter_override)
    while True:
        with acquire_account_write(normalize_account_key(account.name), paths=[SOFT_DELETE_ROOT],
                                   owner="drive_trash", wait_seconds=15.0):
            with session_scope(bind=bind, auto_commit=False) as read:
                stmt = ledger.isolated_items(acc_id).where(SoftDeleteItem.purge_after <= now, SoftDeleteItem.id > last_id)
                batch = list(read.scalars(stmt.order_by(SoftDeleteItem.id).limit(MAX_TRASH_BATCH)))
            if not batch:
                return
            last_id = batch[-1].id
            try:
                purged, unknown = verify.purge_batch(bind, account, adapter, batch, now)
                with session_scope(bind=bind) as writer:
                    for row in batch:
                        if row.purged_at is None and row.restored_at is None:
                            continue
                        receipt = writer.execute(update(SoftDeleteItem).where(
                            SoftDeleteItem.id == row.id, SoftDeleteItem.account_id == acc_id,
                            SoftDeleteItem.fid == row.fid, SoftDeleteItem.dst_path == row.dst_path,
                            SoftDeleteItem.purged_at.is_(None), SoftDeleteItem.restored_at.is_(None)
                        ).values(purged_at=row.purged_at, restored_at=row.restored_at))
                        if receipt.rowcount != 1:
                            raise RuntimeError(f"软删记录已变更 id={row.id}")
                    if purged:
                        _notify_purge(writer, acc_id)
                error = f"{unknown} 项位置未确认，已保留" if unknown else ""
            except Exception as exc:
                purged, unknown, error = 0, len(batch), scrub_sensitive_text(humanize_adapter_error(exc))
        yield purged, unknown, error


def purge_expired_soft_delete_items(
    db: Session | None = None,
    *,
    account_id: int | None = None,
    trigger: str = "scheduler",
    adapter_override: Any = None,
) -> dict[str, Any]:
    """R2-152 / D-44 / v2.37.6:
    1) 仅对允许彻底删除的驱动清理到期的软删除隔离区记录（调用 adapter.delete() 真删）；
    2) 对支持原生回收站清空的驱动（如 115）：若账号开启「定时自动清空回收站（recycle_auto_clean_enabled）」，
       按 `recycle_keep_days`（只清理已满指定天数的条目）调用 `adapter.recycle_clean()` 彻底清空；
       未开启则写入 `skipped_accounts` 提示引导；
    3) 对不支持接口清空原生回收站的驱动显式记录 `skipped_accounts`（reason=supports_recycle=false），杜绝静默成功。
    """
    now_utc = _utcnow()
    now_ts = int(now_utc.timestamp())
    assert_external_writes_enabled("回收站到期清理")
    skipped_accounts: list[dict[str, Any]] = []
    recycle_clean_targets: list[tuple[DriveAccount, Any, str]] = []

    acc_stmt = select(DriveAccount)
    if account_id is not None:
        acc_stmt = acc_stmt.where(DriveAccount.id == int(account_id))
    else:
        acc_stmt = acc_stmt.where(DriveAccount.enabled.is_(True))
    if db is not None and sqlite_session_holds_write_lock(db):
        raise bad_request("DRIVE_TRASH_FAILED", "已有未提交的写事务，未执行清理")
    bind = db.get_bind() if db is not None else None
    bind = getattr(bind, "engine", bind)
    with session_scope(bind=bind, auto_commit=False) as read:
        accounts = list(read.scalars(acc_stmt.order_by(DriveAccount.id.asc())))
        due = ledger.isolated_items(account_id).where(SoftDeleteItem.purge_after <= now_utc)
        expired = set(read.scalars(due.with_only_columns(SoftDeleteItem.account_id).distinct()))
    for acc in accounts:
        dt = str(acc.drive_type or "").strip().lower()
        if dt == "guangya" or acc.id in expired:
            blocked = _purge_block_reason(dt, adapter_override)
            if blocked:
                expired.discard(acc.id)
                skipped_accounts.append({
                    "account_id": int(acc.id), "account": str(acc.name or f"account-{acc.id}"),
                    "drive_type": dt, "reason": "supports_permanent_delete=false", "message": blocked,
                })
                continue
        semantics = get_adapter_delete_semantics(None, dt)
        supports_recycle = get_adapter_supports_recycle(None, dt)
        if dt in ("115", "cloud189"):
            cfg = AdapterRegistry.parse_config_json(acc.drive_type, acc.config_json, acc.cookie)
            auto_clean = _parse_bool_flag(cfg.get("recycle_auto_clean_enabled")) if isinstance(cfg, dict) else False
            if auto_clean:
                keep_days = cfg.get("recycle_keep_days", 30)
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


    if not expired and not recycle_clean_targets:
        if skipped_accounts:
            skipped_names = "、".join(x["account"] for x in skipped_accounts)
            disabled_115 = [x["account"] for x in skipped_accounts if x.get("reason") == "recycle_auto_clean_disabled" and x.get("drive_type") == "115"]
            disabled_189 = [x["account"] for x in skipped_accounts if x.get("reason") == "recycle_auto_clean_disabled" and x.get("drive_type") == "cloud189"]
            unsupported_other = [x["account"] for x in skipped_accounts if x.get("reason") == "supports_recycle=false"]
            hints = list(dict.fromkeys(x["message"] for x in skipped_accounts if x.get("message")))
            if disabled_115:
                hints.append(f"115 账号（{'、'.join(disabled_115)}）未开启「定时自动清空回收站」（可在网盘账号设置中开启）")
            if disabled_189:
                hints.append(f"天翼账号（{'、'.join(disabled_189)}）未开启「定时自动清空原生回收站」（可在网盘账号设置中开启）")
            if unsupported_other:
                hints.append(f"{'、'.join(unsupported_other)} 暂不支持接口清空回收站，需到对应 App 清空")
            msg = f"无可自动清理的到期软删除记录；已跳过 {len(skipped_accounts)} 个账号（{skipped_names}）：{'；'.join(hints)}"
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

    purged_total = 0
    failed_total = 0
    errors: list[str] = []
    touched_account_ids: set[int] = set()
    recycle_cleaned_accounts = 0

    for acc_id in sorted(expired):
        touched_account_ids.add(acc_id)
        try:
            for purged, unknown, error in _purge_batches(bind, acc_id, now_utc, adapter_override):
                purged_total += purged
                failed_total += unknown
                if error:
                    errors.append(f"account_id={acc_id}: {error}")
                    logger.warning("到期软删除核验失败 %s", errors[-1])
        except Exception as exc:
            failed_total += 1
            errors.append(f"account_id={acc_id}: {scrub_sensitive_text(humanize_adapter_error(exc))}")

    for acc, keep_days, recycle_pwd in recycle_clean_targets:
        acc_id = int(acc.id)
        dt_label = "天翼" if str(acc.drive_type or "").lower() == "cloud189" else str(acc.drive_type or "网盘")
        touched_account_ids.add(acc_id)
        try:
            keep_days = _parse_recycle_keep_days(keep_days)
            _account, adapter = _adapter_for_account(acc, adapter_override)
            verify.check_storage_space(acc, adapter)
            if not hasattr(adapter, "recycle_clean"):
                raise RuntimeError("此网盘暂不支持清理回收站")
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
                    except (TypeError, ValueError, OverflowError):
                        dt_val = 0
                    if rid and dt_val > 0 and dt_val <= cutoff_ts:
                        expired_rids.append(rid)
                if len(page_items) < 100:
                    break
            if expired_rids:
                expired_rids = list(dict.fromkeys(expired_rids))
                with acquire_account_write(
                    normalize_account_key(acc.name),
                    paths="/",
                    owner="drive_trash",
                    wait_seconds=15.0,
                ):
                    resp = adapter.recycle_clean(record_ids=expired_rids, password=recycle_pwd)
                if not verify.accepted(resp):
                    raise RuntimeError(str((resp or {}).get("message") or f"清理 {dt_label} 到期回收站条目失败"))
                purged_total += len(expired_rids)
                recycle_cleaned_accounts += 1
        except Exception as exc:
            failed_total += 1
            err_msg = scrub_sensitive_text(f"{dt_label} 回收站({acc.name}): {humanize_adapter_error(exc)}")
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
        for hint in dict.fromkeys(x["message"] for x in skipped_accounts if x.get("message")):
            summary += f"；{hint}"
    with session_scope(bind=bind) as log_db:
        operation_logs.write_operation_log(
            log_db,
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
        if recycle_cleaned_accounts:
            _notify_purge(log_db, int(account_id or 0))
    return {
        "ok": failed_total == 0, "purged": purged_total, "failed": failed_total,
        "accounts": len(touched_account_ids), "recycle_cleaned_accounts": recycle_cleaned_accounts,
        "skipped_accounts": skipped_accounts, "errors": errors[:5], "message": summary,
    }
