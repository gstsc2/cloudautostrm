"""v2.61.0 Batch A3: Shell 侧开放驱动代理服务（Core → Shell 内部回调通道）。

设计约束：
1. 独立有界高优线程池（`max_workers=8`，`thread_name_prefix="drive-provider"`），确保播放冷直链回源
   绝不被后台扫盘/整理线程池饿死；
2. 严格短会话隔离：每次调用在短 `session_scope(auto_commit=False)` 内只读查询 `DriveAccount` 并解析配置，
   **立即关闭释放 DB 会话后**再创建适配器执行云盘网络 I/O（全程零持 DB 锁）；
3. 最小凭据暴露：绝不向 Core 返回账号明文 Cookie、Refresh Token 或代理账密；全部异常文本强制脱敏。
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import functools
import logging
import threading
from typing import Any, Callable, TypeVar

from app.core.errors import ApiError
from app.core.net_safety import mask_secrets
from app.db.session import session_scope
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.drive_op import (
    PRIORITY_BACKGROUND,
    PRIORITY_INTERACTIVE,
    PRIORITY_PLAYBACK,
    drive_op_priority,
)
from app.models.drive_account import DriveAccount
from app.services.lsdir_engine.profiles import get_drive_scan_profile

logger = logging.getLogger(__name__)

T = TypeVar("T")

_POOL_LOCK = threading.Lock()
_DRIVE_PROVIDER_POOL: ThreadPoolExecutor | None = None
_ADAPTER_INIT_LOCKS_GUARD = threading.Lock()
_ADAPTER_INIT_LOCKS: dict[int, threading.Lock] = {}
_SECRET_CONFIG_KEYWORDS = ("cookie", "token", "secret", "pass", "auth", "proxy", "key")


@dataclass(frozen=True)
class _DriveAccountSnapshot:
    account_id: int
    drive_type: str
    account_name: str
    runtime_cookie: str
    runtime_config: dict[str, Any]
    raw_cookie: str = ""


def _get_adapter_init_lock(account_id: int) -> threading.Lock:
    aid = int(account_id)
    with _ADAPTER_INIT_LOCKS_GUARD:
        lock = _ADAPTER_INIT_LOCKS.get(aid)
        if lock is None:
            if len(_ADAPTER_INIT_LOCKS) > 512:
                _ADAPTER_INIT_LOCKS.clear()
            lock = threading.Lock()
            _ADAPTER_INIT_LOCKS[aid] = lock
        return lock


def _get_drive_provider_pool() -> ThreadPoolExecutor:
    global _DRIVE_PROVIDER_POOL
    with _POOL_LOCK:
        if _DRIVE_PROVIDER_POOL is None:
            _DRIVE_PROVIDER_POOL = ThreadPoolExecutor(
                max_workers=8,
                thread_name_prefix="drive-provider",
            )
        return _DRIVE_PROVIDER_POOL


async def run_in_drive_provider_pool(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """在专用高优驱动线程池中异步执行无状态驱动操作。"""
    loop = asyncio.get_running_loop()
    bound = functools.partial(fn, *args, **kwargs)
    return await loop.run_in_executor(_get_drive_provider_pool(), bound)


def shutdown_drive_provider_pool(*, wait: bool = False) -> None:
    """应用停机时优雅释放驱动代理线程池。"""
    global _DRIVE_PROVIDER_POOL
    with _POOL_LOCK:
        pool = _DRIVE_PROVIDER_POOL
        _DRIVE_PROVIDER_POOL = None
    if pool is not None:
        try:
            pool.shutdown(wait=wait, cancel_futures=True)
        except TypeError:
            pool.shutdown(wait=wait)


def _coerce_priority(priority: int | str | None) -> int:
    if isinstance(priority, int) and not isinstance(priority, bool):
        return priority
    text = str(priority or "playback").strip().lower()
    if text in {"background", "bg", "low"}:
        return PRIORITY_BACKGROUND
    if text in {"interactive", "normal"}:
        return PRIORITY_INTERACTIVE
    return PRIORITY_PLAYBACK


def _normalize_drive_path(raw: str) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text or text == "/":
        return "/"
    parts = [seg for seg in text.split("/") if seg and seg != "."]
    if any(seg == ".." for seg in parts):
        raise ApiError(
            code="VALIDATION_ERROR",
            message="路径包含非法的上级目录引用（..）",
            http_status=400,
        )
    return "/" + "/".join(parts) if parts else "/"


def _load_account_snapshot(
    account_id: int,
    *,
    db_override_fn: Callable[[], Any] | None = None,
) -> _DriveAccountSnapshot:
    """严格短会话只读加载账号快照，返回前立即关闭/归还 DB 会话。"""

    def _extract(db: Any) -> _DriveAccountSnapshot:
        acc = db.get(DriveAccount, int(account_id))
        if acc is None:
            raise ApiError(
                code="DRIVE_ACCOUNT_NOT_FOUND",
                message=f"指定的网盘账号不存在（account_id={int(account_id)}）",
                http_status=404,
            )
        if not bool(getattr(acc, "enabled", False)):
            raise ApiError(
                code="DRIVE_ACCOUNT_DISABLED",
                message=f"网盘账号已停用（account_id={int(account_id)}）",
                http_status=400,
            )
        drive_type = str(getattr(acc, "drive_type", "") or "").strip().lower()
        account_name = str(getattr(acc, "name", "") or "").strip()
        raw_cfg_json = getattr(acc, "config_json", None)
        raw_cookie = getattr(acc, "cookie", None)
        runtime_config = AdapterRegistry.parse_config_json(drive_type, raw_cfg_json, raw_cookie)
        runtime_cookie = AdapterRegistry.serialize_config(drive_type, runtime_config)
        return _DriveAccountSnapshot(
            account_id=int(acc.id),
            drive_type=drive_type,
            account_name=account_name,
            runtime_cookie=str(runtime_cookie or ""),
            runtime_config=dict(runtime_config or {}),
            raw_cookie=str(raw_cookie or ""),
        )

    if callable(db_override_fn):
        res = db_override_fn()
        if hasattr(res, "__next__"):
            try:
                test_db = next(res)
                return _extract(test_db)
            finally:
                next(res, None)
        return _extract(res)

    with session_scope(auto_commit=False) as db:
        return _extract(db)


def _create_adapter(snap: _DriveAccountSnapshot) -> Any:
    adapter = AdapterFactory.create_adapter(
        snap.drive_type,
        snap.runtime_cookie,
        config=dict(snap.runtime_config),
        account_name=snap.account_name,
    )
    if adapter is None:
        raise ApiError(
            code="INTERNAL_ERROR",
            message=f"未能创建网盘驱动实例（drive_type={snap.drive_type}）",
            http_status=502,
        )
    init_fn = getattr(adapter, "init", None)
    if not getattr(adapter, "is_active", False) and callable(init_fn):
        with _get_adapter_init_lock(snap.account_id):
            if not getattr(adapter, "is_active", False):
                init_ok = init_fn()
                if init_ok is False:
                    raise ApiError(
                        code="INTERNAL_ERROR",
                        message=f"网盘驱动初始化失败（drive_type={snap.drive_type}）",
                        http_status=502,
                    )
    return adapter


def _collect_secret_fragments(raw_val: str, out: list[str]) -> None:
    text = str(raw_val or "").strip()
    if len(text) >= 6:
        out.append(text)
    if ";" in text or "=" in text:
        for seg in text.split(";"):
            part = seg.strip()
            if len(part) >= 6:
                out.append(part)
            if "=" in part:
                _k, val = part.split("=", 1)
                val_clean = val.strip()
                if len(val_clean) >= 6:
                    out.append(val_clean)


def _sanitize_error_message(exc: BaseException, snap: _DriveAccountSnapshot | None = None) -> str:
    text = str(exc or exc.__class__.__name__)
    if snap is not None:
        secrets: list[str] = []
        if snap.raw_cookie:
            _collect_secret_fragments(snap.raw_cookie, secrets)
        if snap.runtime_cookie:
            _collect_secret_fragments(snap.runtime_cookie, secrets)
        for k, v in (snap.runtime_config or {}).items():
            kl = str(k or "").lower()
            if any(kw in kl for kw in _SECRET_CONFIG_KEYWORDS):
                _collect_secret_fragments(str(v or ""), secrets)
        for sec in sorted(set(secrets), key=len, reverse=True):
            if sec in text:
                text = text.replace(sec, "***")
    return mask_secrets(text)[:240]


def _normalize_headers_dict(raw_headers: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(raw_headers, dict):
        for k, v in raw_headers.items():
            ks = str(k or "").strip()
            if ks:
                out[ks] = str(v or "")
    elif isinstance(raw_headers, (list, tuple)):
        for pair in raw_headers:
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                ks = str(pair[0] or "").strip()
                if ks:
                    out[ks] = str(pair[1] or "")
    return out


def _get_root_fid(drive_type: str) -> str:
    try:
        prof = get_drive_scan_profile(drive_type)
        rf = str(getattr(prof, "root_fid", "") or "").strip()
        if rf:
            return rf
    except Exception as exc:
        logger.debug("drive_provider get_drive_scan_profile fallback drive_type=%s err=%s", drive_type, exc)
    return "0"


def _root_fid_candidates(drive_type: str, root_fid: str) -> set[str]:
    cands = {s for s in (str(root_fid or "").strip(),) if s}
    dt = str(drive_type or "").strip().lower()
    if dt in {"cloud189", "189"}:
        cands.update({"-11", "0", "/"})
    elif dt in {"aliyun", "ali"}:
        cands.update({"root", "/"})
    elif dt in {"baidu", "cloud139", "139", "local"}:
        cands.add("/")
    return cands


def _extract_fid_from_get_fids(raw: Any, target_path: str) -> str:
    norm_target = _normalize_drive_path(target_path)
    items: list[Any] = []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        if isinstance(raw.get("data"), list):
            items = raw["data"]
        elif isinstance(raw.get("list"), list):
            items = raw["list"]
        else:
            items = [raw]
    fallback = ""
    for item in items:
        if not isinstance(item, dict):
            continue
        fid = str(item.get("fid") or item.get("file_id") or item.get("id") or "").strip()
        if not fid:
            continue
        fp = str(item.get("file_path") or item.get("path") or "").strip()
        if fp:
            try:
                if _normalize_drive_path(fp) == norm_target:
                    return fid
            except ApiError as exc:
                logger.debug("drive_provider ignore malformed fid path fp=%s err=%s", fp, exc)
            continue
        if not fallback:
            fallback = fid
    return fallback


def provider_download_by_fid(
    account_id: int,
    fid: str,
    *,
    mode: str = "info",
    user_agent: str = "",
    file_size: int = 0,
    pickcode: str = "",
    download_api: str = "",
    quality: str = "",
    allow_raw_fallback: bool = True,
    priority: int | str = "playback",
    db_override_fn: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """根据账号与 fid 获取云盘下载直链及上游头（释放 DB 后执行网盘 I/O）。"""
    clean_fid = str(fid or "").strip()
    if not clean_fid:
        raise ApiError(code="VALIDATION_ERROR", message="fid 不能为空", http_status=400)

    snap = _load_account_snapshot(account_id, db_override_fn=db_override_fn)
    prio = _coerce_priority(priority)
    req_mode = str(mode or "info").strip().lower()

    try:
        with drive_op_priority(prio):
            adapter = _create_adapter(snap)
            raw_url = ""
            headers: dict[str, str] = {}
            out_mode = ""
            out_quality = ""
            out_size = int(file_size or 0)
            out_api_source = ""

            use_info = (req_mode == "info" and hasattr(adapter, "get_download_info_by_fid")) or (
                not hasattr(adapter, "get_download_url_by_fid") and hasattr(adapter, "get_download_info_by_fid")
            )
            if use_info:
                if snap.drive_type == "quark" or download_api or quality:
                    try:
                        info = adapter.get_download_info_by_fid(
                            clean_fid,
                            user_agent=user_agent,
                            download_api=download_api,
                            quality=quality,
                            allow_raw_fallback=allow_raw_fallback,
                        )
                    except TypeError:
                        info = adapter.get_download_info_by_fid(clean_fid, user_agent=user_agent)
                else:
                    try:
                        info = adapter.get_download_info_by_fid(clean_fid, user_agent=user_agent)
                    except TypeError:
                        info = adapter.get_download_info_by_fid(clean_fid)
                if isinstance(info, dict):
                    raw_url = str(info.get("url") or "").strip()
                    headers = _normalize_headers_dict(info.get("headers"))
                    out_mode = str(info.get("mode") or "").strip().lower()
                    out_quality = str(info.get("quality") or "").strip()
                    out_api_source = str(info.get("api_source") or "").strip()
                    if out_api_source == "tv_streaming" or ".m3u8" in raw_url.lower():
                        out_size = 0 if ".m3u8" in raw_url.lower() else int(info.get("size") or 0)
                    else:
                        out_size = int(info.get("size") or file_size or 0)
            elif hasattr(adapter, "get_download_url_by_fid"):
                if snap.drive_type in {"cloud189", "189"} and int(file_size or 0) > 0:
                    try:
                        raw_url = str(
                            adapter.get_download_url_by_fid(
                                clean_fid,
                                user_agent=user_agent,
                                file_size=int(file_size),
                            )
                            or ""
                        ).strip()
                    except TypeError:
                        raw_url = str(adapter.get_download_url_by_fid(clean_fid, user_agent=user_agent) or "").strip()
                elif snap.drive_type in {"cloud115", "115"} and str(pickcode or "").strip():
                    try:
                        raw_url = str(
                            adapter.get_download_url_by_fid(
                                clean_fid,
                                user_agent=user_agent,
                                pickcode=str(pickcode).strip(),
                            )
                            or ""
                        ).strip()
                    except TypeError:
                        raw_url = str(adapter.get_download_url_by_fid(clean_fid, user_agent=user_agent) or "").strip()
                else:
                    try:
                        raw_url = str(adapter.get_download_url_by_fid(clean_fid, user_agent=user_agent) or "").strip()
                    except TypeError:
                        raw_url = str(adapter.get_download_url_by_fid(clean_fid) or "").strip()
            else:
                raise ApiError(
                    code="VALIDATION_ERROR",
                    message=f"网盘驱动 {snap.drive_type} 不支持按 fid 获取直链",
                    http_status=400,
                )
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(
            code="INTERNAL_ERROR",
            message=f"获取网盘直链失败：{_sanitize_error_message(exc, snap)}",
            http_status=502,
        ) from exc

    if not raw_url:
        raise ApiError(
            code="FILE_MANAGER_PATH_NOT_FOUND",
            message="未能获取到有效的网盘下载直链",
            http_status=404,
        )

    return {
        "ok": True,
        "url": raw_url,
        "headers": headers,
        "mode": out_mode,
        "quality": out_quality,
        "file_size": int(out_size or 0),
        "api_source": out_api_source,
    }


def provider_resolve_by_path(
    account_id: int,
    path: str,
    *,
    user_agent: str = "",
    download_api: str = "",
    quality: str = "",
    allow_raw_fallback: bool = True,
    priority: int | str = "playback",
    db_override_fn: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """根据账号与云盘路径解析直链（释放 DB 后执行网盘 I/O）。"""
    norm_path = _normalize_drive_path(path)
    if norm_path == "/":
        raise ApiError(code="VALIDATION_ERROR", message="文件路径不能为根目录 /", http_status=400)

    snap = _load_account_snapshot(account_id, db_override_fn=db_override_fn)
    prio = _coerce_priority(priority)

    try:
        with drive_op_priority(prio):
            adapter = _create_adapter(snap)
            resolve_fn = getattr(adapter, "resolve_download_by_path", None)
            if not callable(resolve_fn):
                raise ApiError(
                    code="VALIDATION_ERROR",
                    message=f"网盘驱动 {snap.drive_type} 不支持按路径解析直链",
                    http_status=400,
                )
            if snap.drive_type == "quark" or download_api or quality:
                try:
                    result = resolve_fn(
                        norm_path,
                        user_agent=user_agent,
                        download_api=download_api,
                        quality=quality,
                        allow_raw_fallback=allow_raw_fallback,
                    )
                except TypeError:
                    result = resolve_fn(norm_path, user_agent=user_agent)
            else:
                try:
                    result = resolve_fn(norm_path, user_agent=user_agent)
                except TypeError:
                    result = resolve_fn(norm_path)
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(
            code="INTERNAL_ERROR",
            message=f"按路径解析网盘直链失败：{_sanitize_error_message(exc, snap)}",
            http_status=502,
        ) from exc

    if not isinstance(result, dict) or not str(result.get("url") or "").strip():
        raise ApiError(
            code="FILE_MANAGER_PATH_NOT_FOUND",
            message=f"未能按路径解析到有效直链：{norm_path}",
            http_status=404,
        )

    raw_url = str(result.get("url") or "").strip()
    out_fid = str(result.get("fid") or result.get("file_id") or "").strip()
    out_headers = _normalize_headers_dict(result.get("headers"))
    out_mode = str(result.get("mode") or "").strip().lower()
    out_quality = str(result.get("quality") or "").strip()
    api_source = str(result.get("api_source") or "").strip()
    if api_source == "tv_streaming" or ".m3u8" in raw_url.lower():
        out_size = 0 if ".m3u8" in raw_url.lower() else int(result.get("size") or 0)
    else:
        out_size = int(result.get("size") or result.get("file_size") or 0)

    return {
        "ok": True,
        "url": raw_url,
        "fid": out_fid,
        "headers": out_headers,
        "mode": out_mode,
        "quality": out_quality,
        "size": int(out_size or 0),
    }


def provider_ensure_dir(
    account_id: int,
    dir_path: str,
    *,
    create_if_missing: bool = True,
    db_override_fn: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """定位或创建云盘目录（非根路径定位失败显式报错，严禁静默落根目录）。"""
    norm_path = _normalize_drive_path(dir_path)
    snap = _load_account_snapshot(account_id, db_override_fn=db_override_fn)
    root_fid = _get_root_fid(snap.drive_type)

    if norm_path == "/":
        return {"ok": True, "fid": root_fid, "dir_path": "/"}

    try:
        with drive_op_priority(PRIORITY_INTERACTIVE):
            adapter = _create_adapter(snap)
            if create_if_missing:
                mkdir_fn = getattr(adapter, "mkdir", None)
                if callable(mkdir_fn):
                    mkdir_fn(norm_path)
            get_fids_fn = getattr(adapter, "get_fids", None)
            if not callable(get_fids_fn):
                raise ApiError(
                    code="VALIDATION_ERROR",
                    message=f"网盘驱动 {snap.drive_type} 不支持按路径查询目录 ID",
                    http_status=400,
                )
            fids_res = get_fids_fn([norm_path])
            fid = _extract_fid_from_get_fids(fids_res, norm_path)
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(
            code="INTERNAL_ERROR",
            message=f"定位或创建云盘目录失败：{_sanitize_error_message(exc, snap)}",
            http_status=502,
        ) from exc

    root_fids = _root_fid_candidates(snap.drive_type, root_fid)
    if not fid or fid in root_fids:
        raise ApiError(
            code="FILE_MANAGER_PATH_NOT_FOUND",
            message=f"非根云盘目录定位失败，拒绝回落根目录：{norm_path}",
            http_status=404,
        )

    return {
        "ok": True,
        "fid": fid,
        "dir_path": norm_path,
    }


def _extract_list_entries(raw: Any) -> list[dict[str, Any]]:
    raw_items: list[Any] = []
    if isinstance(raw, list):
        raw_items = raw
    elif isinstance(raw, dict):
        code = raw.get("code")
        if code not in (None, 0, "0"):
            err_msg = str(raw.get("message") or raw.get("msg") or f"lsdir failed code={code}")
            raise RuntimeError(err_msg)
        data = raw.get("data")
        if isinstance(data, dict) and isinstance(data.get("list"), list):
            raw_items = data["list"]
        elif isinstance(data, list):
            raw_items = data
        elif isinstance(raw.get("list"), list):
            raw_items = raw["list"]
        elif isinstance(raw.get("items"), list):
            raw_items = raw["items"]

    normalized: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        fid = str(item.get("fid") or item.get("file_id") or item.get("id") or "").strip()
        name = str(item.get("file_name") or item.get("name") or "").strip()
        if not name and not fid:
            continue
        if "is_dir" in item:
            is_dir = bool(item.get("is_dir"))
        elif "dir" in item:
            is_dir = bool(item.get("dir"))
        else:
            is_dir = str(item.get("type") or "").strip().lower() in {"dir", "folder"}
        try:
            size = int(item.get("size") or item.get("file_size") or 0)
        except (TypeError, ValueError):
            size = 0
        try:
            mtime = int(
                item.get("mtime")
                or item.get("updated_at")
                or item.get("l_updated_at")
                or item.get("last_modified")
                or 0
            )
        except (TypeError, ValueError):
            mtime = 0
        normalized.append(
            {
                "fid": fid,
                "name": name,
                "size": max(0, size),
                "is_dir": is_dir,
                "mtime": max(0, mtime),
                "pick_code": str(item.get("pick_code") or item.get("pc") or ""),
                "md5": str(item.get("md5") or ""),
                "sha1": str(item.get("sha1") or ""),
            }
        )
    return normalized


def provider_list_dir(
    account_id: int,
    path: str = "/",
    *,
    fid: str = "",
    db_override_fn: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """列举云盘目录条目并返回标准归一化字段（释放 DB 后执行网盘 I/O）。"""
    clean_fid = str(fid or "").strip()
    norm_path = _normalize_drive_path(path or "/")
    snap = _load_account_snapshot(account_id, db_override_fn=db_override_fn)
    root_fid = _get_root_fid(snap.drive_type)

    try:
        with drive_op_priority(PRIORITY_INTERACTIVE):
            adapter = _create_adapter(snap)
            target_fid = clean_fid
            if not target_fid:
                if norm_path == "/":
                    target_fid = root_fid
                else:
                    get_fids_fn = getattr(adapter, "get_fids", None)
                    if not callable(get_fids_fn):
                        raise ApiError(
                            code="VALIDATION_ERROR",
                            message=f"网盘驱动 {snap.drive_type} 不支持按路径定位目录",
                            http_status=400,
                        )
                    target_fid = _extract_fid_from_get_fids(get_fids_fn([norm_path]), norm_path)
                    root_fids = _root_fid_candidates(snap.drive_type, root_fid)
                    if not target_fid or target_fid in root_fids:
                        raise ApiError(
                            code="FILE_MANAGER_PATH_NOT_FOUND",
                            message=f"目录不存在：{norm_path}",
                            http_status=404,
                        )
            ls_fn = getattr(adapter, "ls_dir", None) or getattr(adapter, "lsdir", None)
            if not callable(ls_fn):
                raise ApiError(
                    code="VALIDATION_ERROR",
                    message=f"网盘驱动 {snap.drive_type} 不支持列举目录",
                    http_status=400,
                )
            raw = ls_fn(target_fid)
            items = _extract_list_entries(raw)
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(
            code="INTERNAL_ERROR",
            message=f"列举云盘目录失败：{_sanitize_error_message(exc, snap)}",
            http_status=502,
        ) from exc

    return {
        "ok": True,
        "items": items,
    }
