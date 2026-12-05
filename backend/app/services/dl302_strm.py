from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from urllib.parse import quote, unquote, urlparse

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.strm_sync_state import StrmSyncState
from app.services.dl302_settings import (
    DL302_SUPPORTED_DRIVE_TYPES,
    extract_dl302_strm_scan_base_paths,
    get_or_create_dl302_setting,
    inspect_dl302_account_capability,
    load_dl302_config,
    update_dl302_setting,
)


logger = logging.getLogger(__name__)

_VIDEO_EXTS = {
    ".3g2",
    ".3gp",
    ".asf",
    ".mp4",
    ".mkv",
    ".avi",
    ".divx",
    ".f4v",
    ".flv",
    ".m4v",
    ".m2t",
    ".m2ts",
    ".mk3d",
    ".mov",
    ".mp2ts",
    ".mpeg",
    ".mpg",
    ".mts",
    ".ogm",
    ".ogv",
    ".qt",
    ".rm",
    ".rmvb",
    ".tp",
    ".trp",
    ".ts",
    ".vob",
    ".webm",
    ".wmv",
    ".xvid",
    ".iso"
}
_CAS_EXTS = {".cas"}

DRIVE_TYPE_ROUTE_MAP = {
    "115": "/dl/115",
    "cloud139": "/dl/139",
    "cloud189": "/dl/189",
    "quark": "/dl/quark",
    "uc": "/dl/uc",
    "guangya": "/dl/guangya",
}
_DRIVE_TYPE_ROUTE_MAP = DRIVE_TYPE_ROUTE_MAP

_DL2_DRIVE_TYPE_ROUTE_MAP = {
    "cloud189": "/dl2/189",
    "115": "/dl2/115",
    "cloud139": "/dl2/139",
    "123pan": "/dl2/123",
    "aliyun": "/dl2/aliyun",
    "quark": "/dl2/quark",
    "uc": "/dl2/uc",
    "guangya": "/dl2/guangya",
}


def _strm_cloud189_via_dl2_enabled() -> bool:
    raw = os.getenv("STRM_CLOUD189_VIA_DL2")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() not in {"0", "false", "no", "off"}
    return bool(getattr(settings, "strm_cloud189_via_dl2", True))


def _effective_dl2_strm_drives(config_drives: list[str] | tuple[str, ...] | set[str] | None = None) -> set[str]:
    env_raw = os.getenv("STRM_DL2_DRIVES")
    alias = {"189": "cloud189", "139": "cloud139", "123": "123pan", "ali": "aliyun"}
    if env_raw is not None and env_raw.strip() != "":
        txt = env_raw.strip().lower()
        if txt in {"none", "off", "false", "0"}:
            return set()
        if txt in {"all", "*"}:
            return set(_DL2_DRIVE_TYPE_ROUTE_MAP.keys())
        result = set()
        for item in txt.split(","):
            key = alias.get(item.strip(), item.strip())
            if key in _DL2_DRIVE_TYPE_ROUTE_MAP:
                result.add(key)
        return result
    if config_drives is not None:
        result = {alias.get(str(x).strip().lower(), str(x).strip().lower()) for x in config_drives}
        result &= set(_DL2_DRIVE_TYPE_ROUTE_MAP.keys())
        # 尊重显式环境变量 STRM_CLOUD189_VIA_DL2=0 关闭天翼 /dl2
        if not _strm_cloud189_via_dl2_enabled():
            result.discard("cloud189")
        return result
    return {"cloud189"} if _strm_cloud189_via_dl2_enabled() else set()


def _drive_route_for(
    drive_type: str | None,
    *,
    dl2_drives: list[str] | tuple[str, ...] | set[str] | None = None,
) -> str | None:
    """返回驱动对应的 STRM 路由段；已启用自研 /dl2/ 的网盘（189/115/139/123/aliyun）走自研 /dl2/<drive>。"""
    key = str(drive_type or "").strip()
    effective_dl2 = _effective_dl2_strm_drives(dl2_drives)
    if key in effective_dl2 and key in _DL2_DRIVE_TYPE_ROUTE_MAP:
        return _DL2_DRIVE_TYPE_ROUTE_MAP[key]
    return _DRIVE_TYPE_ROUTE_MAP.get(key)

_MANIFEST_PREFIX = ".dl302_strm_manifest_"
_PATH_SEGMENT_SAFE_CHARS = "-._~"


class StrmSource(tuple):
    __slots__ = ()

    @property
    def scan_base_path(self) -> str:
        return str(self[0])

    @property
    def allowed_exts(self) -> set[str] | None:
        value = self[1]
        return value if value is None else set(value)

    @property
    def use_full_path_for_url(self) -> bool:
        return bool(self[2])


def load_effective_strm_config(db: Session, *, mode: str | None = None) -> dict[str, Any]:
    item = get_or_create_dl302_setting(db)
    config = load_dl302_config(item)
    if mode in {"auto", "independent"}:
        config["strm_mode"] = mode
    return config


def ensure_strm_prefix_url(db: Session, request: Request | None = None, *, persist_if_empty: bool = True) -> str | None:
    item = get_or_create_dl302_setting(db)
    config = load_dl302_config(item)
    prefix = str(config.get("strm_prefix_url") or "").strip() or None
    if prefix or not persist_if_empty or request is None:
        return prefix
    derived = derive_request_prefix_url(request)
    if not derived:
        return None
    update_dl302_setting(db, payload={"strm_prefix_url": derived})
    db.flush()
    return derived


def derive_request_prefix_url(request: Request | None) -> str | None:
    if request is None:
        return None
    proto = str(request.headers.get("x-forwarded-proto") or request.url.scheme or "http").strip() or "http"
    host = str(request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc or "").strip()
    if not host:
        return None
    return f"{proto}://{host}".rstrip("/")


def account_supports_strm_302(account: DriveAccount) -> tuple[bool, str | None]:
    """BUG-036: 判断账号是否具备生成可用 302 STRM 的完整凭据（夸克/UC 缺网页 Cookie 不可参与）。"""
    cap = inspect_dl302_account_capability(account)
    return bool(cap.get("supports_302")), (str(cap.get("unsupported_reason")) if cap.get("unsupported_reason") else None)


def _list_active_dl302_accounts(db: Session) -> list[DriveAccount]:
    strm_drive_types = tuple(DL302_SUPPORTED_DRIVE_TYPES) + ("123pan", "aliyun")
    rows = (
        db.execute(
            select(DriveAccount).where(
                DriveAccount.enabled.is_(True),
                DriveAccount.runtime_status == "active",
                DriveAccount.drive_type.in_(strm_drive_types),
            )
        )
        .scalars()
        .all()
    )
    drive_order = {code: idx for idx, code in enumerate(strm_drive_types)}
    return sorted(
        rows,
        key=lambda item: (
            drive_order.get(str(getattr(item, "drive_type", "") or ""), 999),
            0 if bool(getattr(item, "is_default", False)) else 1,
            str(getattr(item, "name", "") or ""),
            int(getattr(item, "id", 0) or 0),
        ),
    )


def list_strm_source_accounts(db: Session) -> list[DriveAccount]:
    return [row for row in _list_active_dl302_accounts(db) if account_supports_strm_302(row)[0]]


def list_strm_cookie_missing_accounts(db: Session) -> list[dict[str, Any]]:
    skipped: list[dict[str, Any]] = []
    for row in _list_active_dl302_accounts(db):
        supported, reason = account_supports_strm_302(row)
        if not supported:
            skipped.append(
                {
                    "account_id": int(getattr(row, "id", 0) or 0),
                    "name": str(getattr(row, "name", "") or ""),
                    "drive_type": str(getattr(row, "drive_type", "") or ""),
                    "reason": reason or "tv_only_no_cookie",
                }
            )
    return skipped


_DEFAULT_STAGING_DIR_NAMES = {"转存目录", "暂存目录", "staging", "临时转存", "待整理", "_legacy_casx"}


def _is_internal_legacy_casx_path(path: str | None) -> bool:
    normalized = _normalize_posix_dir(path)
    if not normalized or normalized == "/":
        return False
    return any(seg.strip().lower() == "_legacy_casx" for seg in normalized.split("/") if seg.strip())


def is_staging_path(path: str | None, extra_names: list[str] | tuple[str, ...] | set[str] | None = None) -> bool:
    """F-110 死线②：判断网盘路径是否属于暂存/转存目录（默认 include_staging=False 时不生成 .strm）。"""
    normalized = _normalize_posix_dir(path)
    if not normalized or normalized == "/":
        return False
    names = {n.lower() for n in _DEFAULT_STAGING_DIR_NAMES}
    for extra in extra_names or ():
        s = str(extra or "").strip().strip("/").lower()
        if s:
            names.add(s)
    parts = [seg.strip().lower() for seg in normalized.split("/") if seg.strip()]
    return any(seg in names for seg in parts)


def extract_account_media_base_paths(account: DriveAccount) -> list[str]:
    resolved = extract_dl302_strm_scan_base_paths(account)
    paths: list[str] = []
    seen: set[str] = set()
    for item in resolved:
        path = _normalize_posix_dir(item)
        if not path or path in seen:
            continue
        seen.add(path)
        paths.append(path)
    return paths


def list_account_strm_sources(
    config: dict[str, Any],
    account: DriveAccount,
    *,
    include_staging: bool = False,
) -> list[StrmSource]:
    sources: list[StrmSource] = []
    media_base_paths = extract_account_media_base_paths(account)
    if not media_base_paths:
        return sources
    if not include_staging:
        media_base_paths = [p for p in media_base_paths if not is_staging_path(p)]
        if not media_base_paths:
            return sources
    include_cas_root = bool(config.get("strm_include_cas_root_dir"))
    raw_cas_root_dir = str(config.get("cas_root_dir") or "").strip()
    source_priority = str(config.get("strm_source_priority") or "video_first").strip().lower()
    use_full_media_path_for_url = len(media_base_paths) > 1
    for media_base_path in media_base_paths:
        media_video_source = StrmSource((media_base_path, _VIDEO_EXTS - _CAS_EXTS, use_full_media_path_for_url))
        media_cas_source = StrmSource((media_base_path, _CAS_EXTS, use_full_media_path_for_url))
        if source_priority == "cas_first":
            sources.extend([media_cas_source, media_video_source])
        else:
            sources.extend([media_video_source, media_cas_source])
    if include_cas_root and raw_cas_root_dir:
        normalized_cas_root = _normalize_posix_dir(raw_cas_root_dir)
        cas_source = StrmSource((normalized_cas_root, _CAS_EXTS, True))
        if source_priority == "cas_first":
            sources.insert(0, cas_source)
        else:
            sources.append(cas_source)
    return sources


_STREAM_MEDIA_BATCH_SIZE = 5000


def iter_cached_media_items_batched(
    db: Session,
    account_id: int,
    media_base_path: str,
    *,
    allowed_exts: set[str] | None = None,
    since: datetime | None = None,
    batch_size: int = _STREAM_MEDIA_BATCH_SIZE,
    max_items: int | None = None,
):
    """PB 级大库游标分页流式读取媒体缓存（WHERE id > last_id ORDER BY id LIMIT batch_size），
    仅投影 (id, full_path) 两列，避免百万行一次 .all() 加载全部 ORM 对象导致容器 OOM。"""
    base = _normalize_posix_dir(media_base_path)
    eff_batch = max(200, min(20000, int(batch_size or _STREAM_MEDIA_BATCH_SIZE)))
    since_naive = None
    if since is not None:
        since_naive = since.astimezone(timezone.utc).replace(tzinfo=None) if since.tzinfo else since
    last_id = 0
    yielded = 0
    while True:
        stmt = select(DriveAccountLsdirCache.id, DriveAccountLsdirCache.full_path).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.is_dir.is_(False),
            DriveAccountLsdirCache.id > last_id,
        )
        if base != "/":
            stmt = stmt.where(
                (DriveAccountLsdirCache.full_path == base) | (DriveAccountLsdirCache.full_path.like(f"{base}/%"))
            )
        if since_naive is not None:
            stmt = stmt.where(DriveAccountLsdirCache.scanned_at >= since_naive)
        stmt = stmt.order_by(DriveAccountLsdirCache.id.asc()).limit(eff_batch)
        rows = db.execute(stmt).all()
        if not rows:
            break
        for row_id, full_path in rows:
            last_id = int(row_id or 0)
            fp = str(full_path or "")
            if not _is_allowed_media_file_path(fp, allowed_exts):
                continue
            yield fp
            yielded += 1
            if max_items is not None and yielded >= max_items:
                return
        if len(rows) < eff_batch:
            break


def list_cached_media_items(
    db: Session,
    account_id: int,
    media_base_path: str,
    *,
    allowed_exts: set[str] | None = None,
    since: datetime | None = None,
) -> list[DriveAccountLsdirCache]:
    base = _normalize_posix_dir(media_base_path)
    stmt = select(DriveAccountLsdirCache).where(
        DriveAccountLsdirCache.account_id == int(account_id),
        DriveAccountLsdirCache.is_dir.is_(False),
    )
    if base != "/":
        stmt = stmt.where(
            (DriveAccountLsdirCache.full_path == base) | (DriveAccountLsdirCache.full_path.like(f"{base}/%"))
        )
    if since is not None:
        since_naive = since.astimezone(timezone.utc).replace(tzinfo=None) if since.tzinfo else since
        stmt = stmt.where(DriveAccountLsdirCache.scanned_at >= since_naive)
    stmt = stmt.order_by(DriveAccountLsdirCache.full_path.asc())
    rows = db.execute(stmt).scalars().all()
    return [row for row in rows if _is_allowed_media_file_path(str(getattr(row, "full_path", "") or ""), allowed_exts)]


def _append_dl2_url_token(url: str, token: str | None) -> str:
    tok = str(token or "").strip()
    if not tok:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}token={quote(tok, safe='._~-')}"


def _is_cas_file_playable_locally(full_path: str, relative_path: str, cas_root_dir: str) -> bool:
    """Issue 4: 检查 .cas 文件在本地 cas_store 中是否已存在有效多源清单，避免将旧 CASX 哈希侧车静默生成为 404 死链。"""
    from app.services import native_cas

    for cand in (relative_path, full_path):
        c = str(cand or "").strip().lstrip("/")
        if c and native_cas.has_playable_local_cas_manifest(c, cas_root_dir=cas_root_dir):
            return True
    return False


def build_auto_strm_tree(
    db: Session,
    accounts: list[DriveAccount],
    prefix_url: str,
    config: dict[str, Any],
    *,
    since: datetime | None = None,
    include_staging: bool = False,
    stats_out: dict[str, Any] | None = None,
) -> tuple[dict[str, str], int]:
    tree: dict[str, str] = {}
    skipped_accounts = 0
    skipped_unmanaged_cas = 0
    cas_root_dir = str(config.get("cas_root_dir") or "").strip()
    url_token = str(config.get("dl2_url_token") or "").strip()
    breakdown: list[dict[str, Any]] = []
    empty_cache_accounts: list[dict[str, Any]] = []

    for account in accounts:
        scan_base_paths = extract_account_media_base_paths(account)
        sources = list_account_strm_sources(config, account, include_staging=include_staging)
        if not sources:
            skipped_accounts += 1
            breakdown.append(
                {
                    "account_id": int(account.id),
                    "name": str(account.name or ""),
                    "drive_type": str(account.drive_type or ""),
                    "scan_base_paths": scan_base_paths,
                    "cached_items": 0,
                    "generated": 0,
                    "warning": "未配置 STRM 扫描路径或缓存路径",
                }
            )
            continue
        acc_cached_paths: set[str] = set()
        acc_generated = 0
        acc_skipped_cas = 0
        for source in sources:
            for raw_full_path in iter_cached_media_items_batched(
                db,
                int(account.id),
                source.scan_base_path,
                allowed_exts=source.allowed_exts,
                since=since,
            ):
                if _is_internal_legacy_casx_path(raw_full_path):
                    continue
                if not include_staging and is_staging_path(raw_full_path):
                    continue
                full_path = _normalize_relative_media_path(raw_full_path)
                relative_path = _to_relative_media_path(full_path, source.scan_base_path)
                output_relative_path = _normalize_strm_output_relative_path(relative_path)
                if not relative_path or not output_relative_path:
                    continue
                if full_path.lower().endswith(".cas") and not _is_cas_file_playable_locally(full_path, relative_path, cas_root_dir):
                    skipped_unmanaged_cas += 1
                    acc_skipped_cas += 1
                    continue
                acc_cached_paths.add(full_path)
                output_key = _media_path_to_strm_relative_path(output_relative_path)
                if output_key in tree:
                    continue
                url_path = full_path if source.use_full_path_for_url else relative_path
                tree[output_key] = _append_dl2_url_token(render_auto_strm_url(prefix_url, url_path), url_token)
                acc_generated += 1

        warn: str | None = None
        if len(acc_cached_paths) == 0 and since is None:
            if acc_skipped_cas > 0:
                warn = f"扫描路径下有 {acc_skipped_cas} 个未转换的旧版 .cas（本地 cas_store 暂无播放清单），已跳过避免生成 404"
            else:
                warn = f"扫描路径 {', '.join(scan_base_paths)} 下缓存为 0，未参与本次 STRM 生成（请先刷新目录缓存）"
        entry = {
            "account_id": int(account.id),
            "name": str(account.name or ""),
            "drive_type": str(account.drive_type or ""),
            "scan_base_paths": scan_base_paths,
            "cached_items": len(acc_cached_paths),
            "generated": acc_generated,
            "warning": warn,
        }
        breakdown.append(entry)
        if len(acc_cached_paths) == 0 and acc_skipped_cas == 0 and since is None:
            empty_cache_accounts.append(entry)

    if stats_out is not None:
        stats_out["account_breakdown"] = breakdown
        stats_out["empty_cache_accounts"] = empty_cache_accounts
        stats_out["skipped_unmanaged_cas_count"] = skipped_unmanaged_cas
    return tree, skipped_accounts


def build_independent_strm_tree(
    db: Session,
    accounts: list[DriveAccount],
    prefix_url: str,
    config: dict[str, Any],
    *,
    since: datetime | None = None,
    include_staging: bool = False,
    stats_out: dict[str, Any] | None = None,
) -> tuple[dict[str, str], int, int]:
    tree: dict[str, str] = {}
    skipped_accounts = 0
    collisions = 0
    skipped_unmanaged_cas = 0
    cas_root_dir = str(config.get("cas_root_dir") or "").strip()
    url_token = str(config.get("dl2_url_token") or "").strip()
    breakdown: list[dict[str, Any]] = []
    empty_cache_accounts: list[dict[str, Any]] = []

    layout = str(config.get("strm_layout") or "account").strip().lower()
    if layout not in {"account", "flat"}:
        layout = "account"
    dl2_drives = config.get("dl2_strm_drives")
    for account in accounts:
        scan_base_paths = extract_account_media_base_paths(account)
        sources = list_account_strm_sources(config, account, include_staging=include_staging)
        if not sources:
            skipped_accounts += 1
            breakdown.append(
                {
                    "account_id": int(account.id),
                    "name": str(account.name or ""),
                    "drive_type": str(account.drive_type or ""),
                    "scan_base_paths": scan_base_paths,
                    "cached_items": 0,
                    "generated": 0,
                    "warning": "未配置 STRM 扫描路径或缓存路径",
                }
            )
            continue
        drive_route = _drive_route_for(str(account.drive_type or ""), dl2_drives=dl2_drives)
        if not drive_route:
            skipped_accounts += 1
            breakdown.append(
                {
                    "account_id": int(account.id),
                    "name": str(account.name or ""),
                    "drive_type": str(account.drive_type or ""),
                    "scan_base_paths": scan_base_paths,
                    "cached_items": 0,
                    "generated": 0,
                    "warning": f"驱动 {account.drive_type} 未配置直链路由",
                }
            )
            continue
        account_dir = _sanitize_path_segment(str(account.name or "").strip() or f"account-{account.id}")
        acc_cached_paths: set[str] = set()
        acc_generated = 0
        acc_skipped_cas = 0
        for source in sources:
            for raw_full_path in iter_cached_media_items_batched(
                db,
                int(account.id),
                source.scan_base_path,
                allowed_exts=source.allowed_exts,
                since=since,
            ):
                if _is_internal_legacy_casx_path(raw_full_path):
                    continue
                if not include_staging and is_staging_path(raw_full_path):
                    continue
                full_path = _normalize_relative_media_path(raw_full_path)
                relative_path = _to_relative_media_path(full_path, source.scan_base_path)
                output_relative_path = _normalize_strm_output_relative_path(relative_path)
                if not relative_path or not output_relative_path:
                    continue
                if full_path.lower().endswith(".cas") and not _is_cas_file_playable_locally(full_path, relative_path, cas_root_dir):
                    skipped_unmanaged_cas += 1
                    acc_skipped_cas += 1
                    continue
                acc_cached_paths.add(full_path)
                strm_rel = _media_path_to_strm_relative_path(output_relative_path)
                if layout == "flat":
                    output_key = strm_rel
                    # v2.30.0: flat 布局多账号同名文件按优先级去重（高优先级网盘保留唯一 .strm，跳过低优先级重复项，不再在根目录生成 <账号名>/ 幽灵目录）
                    if output_key in tree:
                        collisions += 1
                        logger.debug(
                            "STRM flat 布局去重跳过低优先级重复项: account=%s drive=%s path=%s",
                            account.name,
                            account.drive_type,
                            strm_rel,
                        )
                        continue
                else:
                    output_key = _join_relative_output(account_dir, strm_rel)
                url_path = full_path if source.use_full_path_for_url else relative_path
                tree[output_key] = _append_dl2_url_token(
                    render_account_strm_url(
                        prefix_url,
                        str(account.drive_type),
                        str(account.name),
                        url_path,
                        dl2_drives=dl2_drives,
                    ),
                    url_token,
                )
                acc_generated += 1

        warn: str | None = None
        if len(acc_cached_paths) == 0 and since is None:
            if acc_skipped_cas > 0:
                warn = f"扫描路径下有 {acc_skipped_cas} 个未转换的旧版 .cas（本地 cas_store 暂无播放清单），已跳过避免生成 404"
            else:
                warn = f"扫描路径 {', '.join(scan_base_paths)} 下缓存为 0，未参与本次 STRM 生成（请先刷新目录缓存）"
        entry = {
            "account_id": int(account.id),
            "name": str(account.name or ""),
            "drive_type": str(account.drive_type or ""),
            "scan_base_paths": scan_base_paths,
            "cached_items": len(acc_cached_paths),
            "generated": acc_generated,
            "warning": warn,
        }
        breakdown.append(entry)
        if len(acc_cached_paths) == 0 and acc_skipped_cas == 0 and since is None:
            empty_cache_accounts.append(entry)

    if stats_out is not None:
        stats_out["account_breakdown"] = breakdown
        stats_out["empty_cache_accounts"] = empty_cache_accounts
        stats_out["skipped_unmanaged_cas_count"] = skipped_unmanaged_cas
    return tree, skipped_accounts, collisions


def render_auto_strm_url(prefix_url: str, relative_path: str) -> str:
    normalized = _normalize_relative_media_path(relative_path)
    return _render_path_style_strm_url(prefix_url, "/dl/auto", normalized)


def render_account_strm_url(
    prefix_url: str,
    drive_type: str,
    account_name: str,
    relative_path: str,
    *,
    dl2_drives: list[str] | tuple[str, ...] | set[str] | None = None,
) -> str:
    route = _drive_route_for(str(drive_type or ""), dl2_drives=dl2_drives)
    if not route:
        raise ValueError(f"unsupported drive_type: {drive_type}")
    normalized = _normalize_relative_media_path(relative_path)
    _ = account_name
    return _render_path_style_strm_url(prefix_url, route, normalized)


def rebuild_dl302_strm(
    db: Session,
    *,
    request: Request | None = None,
    trigger: str,
    mode: str | None = None,
    persist_prefix_if_empty: bool = True,
    prune_orphans: bool = True,
    skip_async_nfo_backfill: bool = False,
) -> dict[str, Any]:
    _invalidate_strm_derived_caches()
    config = load_effective_strm_config(db, mode=mode)
    effective_mode = str(config.get("strm_mode") or "auto")
    root_dir = str(config.get("strm_root_dir") or "/strm")
    prefix_url = ensure_strm_prefix_url(db, request, persist_if_empty=persist_prefix_if_empty) or str(config.get("strm_prefix_url") or "").strip()
    if not prefix_url:
        return {
            "ok": False,
            "mode": effective_mode,
            "strm_root_dir": root_dir,
            "generated_files": 0,
            "total_files": 0,
            "generated_dirs": 0,
            "skipped_accounts": 0,
            "message": "STRM 前缀 URL 为空，已跳过生成",
        }

    from app.services import task_heartbeat
    from app.services.write_gate import write_gate

    with write_gate(
        db,
        task=f"STRM 重建（{effective_mode} / {trigger}）",
        module="dl302_strm",
        action=f"rebuild:{trigger}",
        register_heartbeat=False,
        use_heavy_slot=True,
    ), task_heartbeat.start_task(
        f"strm_rebuild:{trigger}:{effective_mode}",
        kind="strm_rebuild",
        module="dl302_strm",
        action=f"rebuild:{effective_mode}",
        name=f"STRM 重建（{effective_mode} / {trigger}）",
        stage="build_tree",
        timeout_seconds=600.0,
    ) as hb:
        accounts = list_strm_source_accounts(db)
        cookie_missing_accounts = list_strm_cookie_missing_accounts(db)
        from app.services.cache_freshness_coordinator import ensure_fresh

        for acc in accounts:
            ensure_fresh(db, acc, "/", intent="strm_sync")
        collisions = 0
        tree_stats: dict[str, Any] = {}
        if effective_mode == "independent":
            tree, path_skipped_accounts, collisions = build_independent_strm_tree(
                db, accounts, prefix_url, config, stats_out=tree_stats
            )
        else:
            effective_mode = "auto"
            tree, path_skipped_accounts = build_auto_strm_tree(
                db, accounts, prefix_url, config, stats_out=tree_stats
            )

        # v2.41.4 P0-1: 跨账号与空缓存孤儿保护 —— 禁止因单个账号短暂探测异常/缓存重建空窗而误删其他账号全量 .strm 及已刮削 NFO/海报
        strm_drive_types = tuple(DL302_SUPPORTED_DRIVE_TYPES) + ("123pan", "aliyun")
        inactive_enabled_accounts = list(
            db.execute(
                select(DriveAccount).where(
                    DriveAccount.enabled.is_(True),
                    DriveAccount.runtime_status != "active",
                    DriveAccount.drive_type.in_(strm_drive_types),
                )
            )
            .scalars()
            .all()
        )
        empty_cache_accounts = list(tree_stats.get("empty_cache_accounts") or [])
        protected_account_names: set[str] = set()
        for acc in inactive_enabled_accounts:
            nm = str(getattr(acc, "name", "") or "").strip()
            if nm:
                protected_account_names.add(nm)
        for item in empty_cache_accounts:
            nm = str(item.get("name") or "").strip()
            if nm:
                protected_account_names.add(nm)
        for item in cookie_missing_accounts:
            nm = str(item.get("name") or "").strip()
            if nm:
                protected_account_names.add(nm)

        effective_prune = bool(prune_orphans)
        prune_predicate = None
        if effective_prune and protected_account_names:
            strm_layout = str(config.get("strm_layout") or "account").strip().lower()
            if effective_mode == "independent" and strm_layout == "account":
                protected_prefixes = {
                    _sanitize_path_segment(nm) for nm in protected_account_names if _sanitize_path_segment(nm)
                }

                def _protect_unavailable_accounts(rel_candidate: str, _cand_path: Path) -> bool:
                    first_seg = str(rel_candidate or "").split("/", 1)[0]
                    return first_seg not in protected_prefixes

                prune_predicate = _protect_unavailable_accounts
                logger.info(
                    "STRM 自动重建已启用跨账号孤儿保护（account 布局） trigger=%s protected_accounts=%s",
                    trigger,
                    sorted(protected_account_names),
                )
            else:
                # flat / auto 布局下多账号共用目录，存在异常/空缓存账号时降级为禁删保护
                effective_prune = False
                logger.warning(
                    "STRM 自动重建检测到异常/空缓存账号（%s），当前布局(%s/%s)已降级为禁删保护防误删他账 .strm",
                    ",".join(sorted(protected_account_names)),
                    effective_mode,
                    strm_layout,
                )

        # R2-65: 落盘写 .strm 文件前先提交/释放当前事务，杜绝磁盘 I/O 期间持有 SQLite 写锁
        try:
            db.commit()
        except Exception:
            db.rollback()

        hb.beat("write_files", progress=f"{len(tree)} 文件")
        total_skipped = int(path_skipped_accounts) + len(cookie_missing_accounts)
        stats = _write_strm_files(
            root_dir=root_dir,
            mode=effective_mode,
            tree=tree,
            prune_orphans=effective_prune,
            prune_predicate=prune_predicate,
        )
    reason: str | None = None
    if cookie_missing_accounts and int(stats["generated_files"]) == 0:
        reason = "tv_only_no_cookie"
    account_breakdown = list(tree_stats.get("account_breakdown") or [])
    empty_cache_accounts = list(tree_stats.get("empty_cache_accounts") or [])
    skipped_unmanaged_cas = int(tree_stats.get("skipped_unmanaged_cas_count") or 0)
    missing_names = "、".join(item["name"] for item in cookie_missing_accounts if item.get("name"))
    extra_parts: list[str] = []
    if collisions:
        extra_parts.append(f"collisions={collisions}")
    if cookie_missing_accounts:
        extra_parts.append(f"跳过缺网页 Cookie 账号 {len(cookie_missing_accounts)} 个（{missing_names}，TV 扫码不支持 302 直链）")
    if empty_cache_accounts:
        empty_names = "、".join(item["name"] for item in empty_cache_accounts if item.get("name"))
        extra_parts.append(f"警告：{empty_names} 目录缓存为 0 未参与本次生成（请先刷新对应账号目录缓存）")
        logger.warning(
            "STRM 重建检测到空缓存账号 trigger=%s accounts=%s",
            trigger,
            [item["name"] for item in empty_cache_accounts],
        )
    if skipped_unmanaged_cas > 0:
        extra_parts.append(
            f"已跳过 {skipped_unmanaged_cas} 个未转换的旧版 .cas（本地 cas_store 暂无播放清单，避免生成 404；可在 CAS 管理执行迁移）"
        )
        logger.warning(
            "STRM 重建跳过未纳管旧版 .cas 文件 trigger=%s count=%s",
            trigger,
            skipped_unmanaged_cas,
        )
    extra_suffix = ("；" + "；".join(extra_parts)) if extra_parts else ""
    result_payload = {
        "ok": True,
        "mode": effective_mode,
        "strm_root_dir": root_dir,
        "generated_files": int(stats["generated_files"]),
        "total_files": int(stats["generated_files"]),
        "generated_dirs": int(stats["generated_dirs"]),
        "added_files": int(stats["added_files"]),
        "updated_files": int(stats["updated_files"]),
        "removed_files": int(stats["removed_files"]),
        "unchanged_files": int(stats["unchanged_files"]),
        "skipped_accounts": total_skipped,
        "collisions": int(collisions),
        "skipped_unmanaged_cas_count": skipped_unmanaged_cas,
        "reason": reason,
        "cookie_missing_accounts": cookie_missing_accounts,
        "empty_cache_accounts": empty_cache_accounts,
        "account_breakdown": account_breakdown,
        "message": (
            f"STRM 增量生成完成 trigger={trigger} mode={effective_mode} "
            f"total={stats['generated_files']} added={stats['added_files']} "
            f"updated={stats['updated_files']} removed={stats['removed_files']} "
            f"unchanged={stats['unchanged_files']}{extra_suffix}"
        ),
    }
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="dl302_strm",
            action=f"rebuild:{effective_mode}",
            status="success",
            trigger=trigger,
            target_type="strm",
            target_name=root_dir,
            summary=result_payload["message"],
            detail={
                "generated_files": result_payload["generated_files"],
                "added_files": result_payload["added_files"],
                "updated_files": result_payload["updated_files"],
                "removed_files": result_payload["removed_files"],
            },
        )
    except Exception as exc:
        logger.debug("记录 STRM 重建操作日志失败 trigger=%s err=%s", trigger, exc)
    # R2-90: 若本次有新增/更新 .strm，后台异步补齐缺失的本地 NFO 与海报封面，避免 Emby 出现灰占位图
    # v2.41.4: 若调用方（如 media_post.pipeline）紧接着会同步执行 nfo 步骤，则跳过异步 backfill 防双线程抢写同一 NFO
    if (not skip_async_nfo_backfill) and (int(stats.get("added_files") or 0) > 0 or int(stats.get("updated_files") or 0) > 0):
        try:
            from app.services.media_post.nfo import trigger_async_strm_nfo_backfill

            trigger_async_strm_nfo_backfill(trigger=f"strm:{trigger}")
        except Exception as exc:
            logger.debug("触发 STRM NFO 后台补齐失败 trigger=%s err=%s", trigger, exc)
    # v2.21 R2-136 ③: .strm 写入完成后异步预热 /dl2/ 真 302 缓存（新增/变更优先，缺省补热未缓存项）
    try:
        from app.services.dl2_redirect import prewarm_dl2_urls_async

        changed_urls = list(stats.get("changed_urls") or [])
        changed_set = set(changed_urls)
        all_urls = list(stats.get("all_urls") or [])
        prewarm_urls = changed_urls + [u for u in all_urls if u not in changed_set]
        if prewarm_urls:
            prewarm_dl2_urls_async(prewarm_urls, trigger=f"rebuild:{trigger}")
    except Exception as prewarm_exc:
        logger.debug("dl2 预热触发跳过 rebuild trigger=%s err=%s", trigger, prewarm_exc)
    return result_payload


_auto_strm_rebuild_lock = threading.Lock()


def maybe_auto_generate_dl302_strm(
    db: Session,
    *,
    source: str,
    prune_orphans: bool = True,
    skip_async_nfo_backfill: bool = False,
) -> dict[str, Any] | None:
    config = load_effective_strm_config(db)
    if not bool(config.get("strm_enabled")):
        return None
    if not str(config.get("strm_prefix_url") or "").strip():
        logger.info("dl302 strm auto generation skipped: missing prefix_url source=%s", source)
        return None
    # R2-65: 单实例互斥，避免后台自动重建与手动同步叠加放大写锁竞争
    with _strm_sync_guard_lock:
        if _active_strm_sync_keys:
            logger.info("dl302 strm auto generation skipped: manual sync active source=%s", source)
            return None
    if not _auto_strm_rebuild_lock.acquire(blocking=False):
        logger.info("dl302 strm auto generation skipped: another rebuild running source=%s", source)
        return None
    try:
        from app.services import task_heartbeat

        with task_heartbeat.heavy_write_slot("dl302_strm", f"auto:{source}"), task_heartbeat.start_task(
            f"strm_auto:{source}",
            kind="strm_rebuild",
            module="dl302_strm",
            action=f"auto:{source}",
            name=f"STRM 自动重建 ({source})",
            stage="rebuild",
            timeout_seconds=180.0,
        ):
            res = rebuild_dl302_strm(
                db,
                trigger=source,
                persist_prefix_if_empty=False,
                prune_orphans=bool(prune_orphans),
                skip_async_nfo_backfill=bool(skip_async_nfo_backfill),
            )
            try:
                db.commit()
            except Exception:
                db.rollback()
            return res
    finally:
        _auto_strm_rebuild_lock.release()


def cleanup_dl302_strm_outputs(*, root_dir: str, mode: str) -> dict[str, int]:
    root = Path(str(root_dir or "").strip() or "/strm")
    manifest_path = root / f"{_MANIFEST_PREFIX}{_normalize_strm_mode(mode)}.json"
    previous_files = _load_manifest(manifest_path)
    removed_files = 0
    for relative_strm_path in previous_files:
        if _delete_managed_file(root, relative_strm_path):
            removed_files += 1
    try:
        if manifest_path.exists():
            manifest_path.unlink()
    except OSError as exc:
        logger.debug("删除 STRM manifest 失败 path=%s err=%s", manifest_path, exc)
    return {
        "removed_files": removed_files,
    }


def get_dl302_strm_summary(db: Session, *, mode: str | None = None) -> dict[str, Any]:
    config = load_effective_strm_config(db, mode=mode)
    effective_mode = str(config.get("strm_mode") or "auto")
    root_dir = str(config.get("strm_root_dir") or "/strm")
    prefix_url = str(config.get("strm_prefix_url") or "").strip()
    accounts = list_strm_source_accounts(db)
    cookie_missing_accounts = list_strm_cookie_missing_accounts(db)
    path_ready_account_count = sum(1 for account in accounts if list_account_strm_sources(config, account))
    generated_files = _load_manifest(Path(root_dir) / f"{_MANIFEST_PREFIX}{effective_mode}.json")
    generated_dirs = {
        str(Path(relative_path).parent)
        for relative_path in generated_files
        if str(Path(relative_path).parent) not in {"", "."}
    }
    return {
        "enabled": bool(config.get("strm_enabled")),
        "mode": "independent" if effective_mode == "independent" else "auto",
        "prefix_ready": bool(prefix_url),
        "root_exists": Path(root_dir).exists(),
        "source_account_count": len(accounts),
        "path_ready_account_count": path_ready_account_count,
        "path_missing_account_count": max(0, len(accounts) - path_ready_account_count),
        "unsupported_account_count": len(cookie_missing_accounts),
        "cookie_missing_accounts": cookie_missing_accounts,
        "generated_file_count": len(generated_files),
        "generated_dir_count": len(generated_dirs),
    }


def _write_strm_files(
    *,
    root_dir: str,
    mode: str,
    tree: dict[str, str],
    prune_orphans: bool = True,
    merge_manifest: bool = False,
    dry_run: bool = False,
    protected_keys: set[str] | None = None,
    prune_predicate: Any = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    from app.core.net_safety import is_path_within

    root = Path(root_dir).resolve()
    if not dry_run:
        root.mkdir(parents=True, exist_ok=True)
    manifest_path = root / f"{_MANIFEST_PREFIX}{_normalize_strm_mode(mode)}.json"
    previous_files = set(_load_manifest(manifest_path))

    generated_dirs: set[str] = set()
    current_manifest: list[str] = []
    added_files = 0
    updated_files = 0
    unchanged_files = 0
    changed_urls: list[str] = []
    all_urls: list[str] = []
    total_tree_items = len(tree)
    processed_tree_items = 0
    for relative_strm_path, url in tree.items():
        processed_tree_items += 1
        clean_parts = [p for p in PurePosixPath(str(relative_strm_path).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
        if not clean_parts:
            continue
        safe_rel = str(PurePosixPath(*clean_parts))
        target = (root / Path(*clean_parts)).resolve()
        if not is_path_within(target, root, strict_child=True):
            logger.warning("跳过越界 STRM 路径：%s", relative_strm_path)
            continue
        desired = str(url)
        all_urls.append(desired)
        existing = _read_managed_file(target)
        if existing is not None and existing == desired:
            unchanged_files += 1
        else:
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(desired, encoding="utf-8")
            changed_urls.append(desired)
            if existing is None:
                added_files += 1
            else:
                updated_files += 1
        current_manifest.append(safe_rel)
        parent_rel = str(Path(safe_rel).parent)
        if parent_rel and parent_rel != ".":
            generated_dirs.add(parent_rel)
        if progress_cb is not None and (processed_tree_items % 50 == 0 or processed_tree_items == total_tree_items):
            try:
                progress_cb(processed_tree_items, total_tree_items, safe_rel)
            except Exception as cb_exc:
                logger.debug("strm write progress_cb error: %s", cb_exc)

    # R2-130: 全量 prune 时合并 manifest 与磁盘实际 .strm 文件，防止曾脱管/残留的死链 .strm 漏删
    disk_strm_files: set[str] = set()
    if prune_orphans and not merge_manifest and root.exists():
        try:
            for p in root.rglob("*.strm"):
                if p.is_file():
                    rel_disk = p.relative_to(root).as_posix()
                    if rel_disk and not rel_disk.startswith(".trash/") and "/.trash/" not in rel_disk:
                        disk_strm_files.add(rel_disk)
        except OSError as exc:
            logger.warning("扫描磁盘 .strm 孤儿候选失败 root=%s err=%s", root, exc)

    # D-41: 过滤受保护集合（其他未选中账号的 .strm）与自定义归属谓词，绝不跨账号误删
    protected_set = set(protected_keys or ())
    raw_orphans = sorted((previous_files | disk_strm_files) - set(current_manifest) - protected_set)
    orphan_candidates: list[str] = []
    protected_skipped = 0
    for rel_candidate in raw_orphans:
        if callable(prune_predicate):
            cand_target = (root / Path(rel_candidate)).resolve()
            if not prune_predicate(rel_candidate, cand_target):
                protected_skipped += 1
                continue
        orphan_candidates.append(rel_candidate)

    removed_files = 0
    removed_sidecars = 0
    pruned_paths: list[str] = []
    if prune_orphans and orphan_candidates:
        if not dry_run and manifest_path.exists():
            try:
                ts = datetime.now().strftime("%Y%m%d%H%M%S")
                backup_manifest = root / f"{manifest_path.name}.bak-{ts}"
                backup_manifest.write_text(manifest_path.read_text(encoding="utf-8"), encoding="utf-8")
            except OSError:
                logger.warning("清理孤儿前备份 manifest 失败", exc_info=True)
        for relative_strm_path in orphan_candidates:
            if dry_run:
                removed_files += 1
                pruned_paths.append(relative_strm_path)
            else:
                del_ok, sidecar_cnt = _delete_managed_file_with_stats(root, relative_strm_path)
                if del_ok:
                    removed_files += 1
                    removed_sidecars += sidecar_cnt
                    pruned_paths.append(relative_strm_path)

    if merge_manifest or not prune_orphans:
        final_manifest = sorted(previous_files | set(current_manifest))
    elif protected_set or callable(prune_predicate):
        # D-41: 按账号子集清理时保留其他账号的历史 manifest 条目，仅移除本次真实清理掉的本账号孤儿
        final_manifest = sorted((previous_files - set(pruned_paths)) | set(current_manifest) | protected_set)
    else:
        final_manifest = sorted(set(current_manifest))

    if not dry_run:
        manifest_path.write_text(json.dumps(final_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "generated_files": len(final_manifest),
        "generated_dirs": len(generated_dirs),
        "added_files": added_files,
        "updated_files": updated_files,
        "removed_files": removed_files,
        "removed_sidecars": removed_sidecars,
        "unchanged_files": unchanged_files,
        "skipped_orphans": (0 if prune_orphans else len(orphan_candidates)) + protected_skipped,
        "pruned_paths": pruned_paths[:50],
        "changed_urls": changed_urls,
        "all_urls": all_urls,
    }


# ---------------------------------------------------------------- F-057: .strm 地址前缀审计与原地批量替换

_STRM_BASE_RE = re.compile(r"^(?P<base>https?://[^/\s]+)(?P<rest>/.*)$")


def _normalize_strm_base(raw: str) -> str:
    text = str(raw or "").strip().rstrip("/")
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("地址前缀必须是有效的 http://host[:port] 或 https://域名 格式")
    return f"{parsed.scheme}://{parsed.netloc}"


def iter_safe_strm_files(root: Path):
    from app.core.net_safety import is_path_within

    if not root.exists() or not root.is_dir():
        return
    resolved_root = root.resolve()
    for path in sorted(resolved_root.rglob("*.strm")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            resolved = path.resolve()
        except OSError as exc:
            logger.debug("解析 .strm 路径失败 path=%s err=%s", path, exc)
            continue
        if not is_path_within(resolved, resolved_root, strict_child=True):
            continue
        yield resolved, resolved.relative_to(resolved_root).as_posix()


_iter_safe_strm_files = iter_safe_strm_files


_AUDIT_MAX_FILES = 20000
_AUDIT_ROUTE_MAX_FILES = 5000
_AUDIT_CACHE_TTL_SEC = 120.0
_audit_cache_lock = threading.Lock()
_audit_cache: dict[str, Any] = {"at": 0.0, "result": None}


def audit_strm_prefixes_cached(*, force: bool = False, max_files: int = _AUDIT_ROUTE_MAX_FILES) -> dict[str, Any]:
    """F-057 / P0-2: 带 TTL 缓存 + Single-Flight 的前缀审计（供 HTTP 路由使用）。
    - 短会话读配置后立即释放 DB 连接，磁盘遍历期间 0 占用连接池；
    - 并发请求由 Single-Flight 锁合并为 1 次磁盘遍历；
    - TTL 内直接复用，仅 force=True 强制重扫。
    """
    from app.db.session import SessionLocal

    now = time.monotonic()
    cached = _audit_cache.get("result")
    if not force and cached is not None and (now - float(_audit_cache.get("at") or 0.0)) < _AUDIT_CACHE_TTL_SEC:
        return cached
    with _audit_cache_lock:
        cached = _audit_cache.get("result")
        now = time.monotonic()
        if not force and cached is not None and (now - float(_audit_cache.get("at") or 0.0)) < _AUDIT_CACHE_TTL_SEC:
            return cached
        with SessionLocal() as short_db:
            config = load_effective_strm_config(short_db)
        result = _audit_strm_prefixes_impl(config, root_dir=None, max_files=max_files)
        _audit_cache["result"] = result
        _audit_cache["at"] = time.monotonic()
        return result


def invalidate_strm_prefix_audit_cache() -> None:
    """前缀迁移/重写或 STRM 重建后丢弃审计缓存。"""
    _audit_cache["result"] = None
    _audit_cache["at"] = 0.0


def audit_strm_prefixes(
    db: Session,
    *,
    root_dir: str | None = None,
    max_files: int = _AUDIT_MAX_FILES,
) -> dict[str, Any]:
    """F-057: 扫描磁盘上现有 .strm 文件的首行地址前缀分布并与当前配置比对。"""
    config = load_effective_strm_config(db)
    return _audit_strm_prefixes_impl(config, root_dir=root_dir, max_files=max_files)


def _audit_strm_prefixes_impl(
    config: dict[str, Any],
    *,
    root_dir: str | None,
    max_files: int,
) -> dict[str, Any]:
    eff_root = Path(str(root_dir or config.get("strm_root_dir") or "/strm").strip() or "/strm")
    configured_raw = str(config.get("strm_prefix_url") or "").strip().rstrip("/")
    configured_base = ""
    if configured_raw:
        try:
            configured_base = _normalize_strm_base(configured_raw)
        except ValueError:
            configured_base = configured_raw

    buckets: dict[str, dict[str, Any]] = {}
    total_files = 0
    invalid_files = 0
    truncated = False
    limit = max(1, int(max_files))
    for fpath, rel in _iter_safe_strm_files(eff_root):
        if total_files >= limit:
            truncated = True
            break
        total_files += 1
        try:
            with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                first_line = fh.readline().strip()
        except OSError:
            invalid_files += 1
            continue
        m = _STRM_BASE_RE.match(first_line)
        if not m:
            invalid_files += 1
            continue
        base = m.group("base")
        entry = buckets.setdefault(base, {"base": base, "count": 0, "sample_paths": []})
        entry["count"] += 1
        if len(entry["sample_paths"]) < 3:
            entry["sample_paths"].append(rel)

    entries = sorted(buckets.values(), key=lambda x: (-int(x["count"]), str(x["base"])))
    mismatch = bool(configured_base and any(e["base"] != configured_base for e in entries))
    return {
        "root_dir": str(eff_root),
        "total_files": total_files,
        "invalid_files": invalid_files,
        "entries": entries,
        "configured_prefix": configured_base or configured_raw,
        "mismatch": mismatch,
        "truncated": truncated,
    }


def rewrite_strm_prefix(
    db: Session,
    *,
    new_prefix: str,
    old_prefix: str | None = None,
    root_dir: str | None = None,
    dry_run: bool = True,
    backup: bool = True,
    apply_to_config: bool = False,
) -> dict[str, Any]:
    """F-057: 原地替换 .strm 首行 scheme://host[:port] 前缀（幂等、不读缓存、不动 manifest）。"""
    new_base = _normalize_strm_base(new_prefix)
    old_base = _normalize_strm_base(old_prefix) if str(old_prefix or "").strip() else None

    config = load_effective_strm_config(db)
    eff_root = Path(str(root_dir or config.get("strm_root_dir") or "/strm").strip() or "/strm")
    if not eff_root.exists() or not eff_root.is_dir():
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "root_dir": str(eff_root),
            "scanned": 0,
            "changed": 0,
            "unchanged": 0,
            "skipped": [],
            "samples": [],
            "backup_path": None,
            "message": f"STRM 目录不存在：{eff_root}",
        }

    planned_changes: list[tuple[Path, str, str, str]] = []
    skipped: list[dict[str, str]] = []
    scanned = 0
    unchanged = 0
    for fpath, rel in _iter_safe_strm_files(eff_root):
        scanned += 1
        try:
            raw_text = fpath.read_text(encoding="utf-8")
        except OSError as exc:
            skipped.append({"path": rel, "reason": f"read_error: {exc}"})
            continue
        if not raw_text.strip():
            skipped.append({"path": rel, "reason": "empty_file"})
            continue
        lines = raw_text.splitlines(keepends=True)
        first = lines[0]
        ending = "\r\n" if first.endswith("\r\n") else ("\n" if first.endswith("\n") else "")
        first_stripped = first.rstrip("\r\n").strip()
        m = _STRM_BASE_RE.match(first_stripped)
        if not m:
            skipped.append({"path": rel, "reason": "invalid_url"})
            continue
        cur_base = m.group("base")
        rest = m.group("rest")
        if old_base and cur_base != old_base:
            unchanged += 1
            continue
        if cur_base == new_base:
            unchanged += 1
            continue
        after_first = f"{new_base}{rest}"
        after_full = after_first + ending + "".join(lines[1:])
        planned_changes.append((fpath, rel, first_stripped, after_first if dry_run else after_full))

    backup_path: str | None = None
    changed = len(planned_changes)
    samples = [
        {"path": rel, "before": before, "after": (after.splitlines()[0] if after else "")}
        for _, rel, before, after in planned_changes[:5]
    ]

    if not dry_run and changed > 0:
        if backup:
            backup_dir = Path(settings.resolved_app_data_dir) / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            zip_file = backup_dir / f"strm-backup-{ts}.zip"
            with zipfile.ZipFile(zip_file, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for fpath, rel, _, _ in planned_changes:
                    zf.write(fpath, arcname=rel)
            backup_path = str(zip_file)

        for fpath, rel, _, new_content in planned_changes:
            try:
                fpath.write_text(new_content, encoding="utf-8")
            except OSError as exc:
                skipped.append({"path": rel, "reason": f"write_error: {exc}"})
                changed -= 1

    if not dry_run and apply_to_config:
        update_dl302_setting(db, payload={"strm_prefix_url": new_base})

    summary = (
        f"{'[预览] ' if dry_run else ''}替换 {changed}/{scanned} 个 .strm 播放地址前缀 → {new_base}"
        + (f"（未变 {unchanged}，跳过 {len(skipped)}）" if unchanged or skipped else "")
    )
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="strm_rewrite",
            action="dry_run" if dry_run else "apply",
            status="success",
            trigger="manual",
            target_type="strm",
            target_name=str(eff_root),
            summary=summary,
            detail={
                "new_prefix": new_base,
                "old_prefix": old_base,
                "scanned": scanned,
                "changed": changed,
                "unchanged": unchanged,
                "skipped_count": len(skipped),
                "backup_path": backup_path,
                "apply_to_config": bool(apply_to_config),
            },
        )
    except Exception:
        logger.warning("写入 strm_rewrite 运行日志失败", exc_info=True)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "root_dir": str(eff_root),
        "new_prefix": new_base,
        "old_prefix": old_base,
        "scanned": scanned,
        "changed": changed,
        "unchanged": unchanged,
        "skipped": skipped[:50],
        "samples": samples,
        "backup_path": backup_path,
        "applied_to_config": bool(not dry_run and apply_to_config),
        "message": summary,
    }


# ---------------------------------------------------------------- F-060: STRM 显式全量/增量同步

_strm_sync_guard_lock = threading.Lock()
_active_strm_sync_keys: set[str] = set()


def _upsert_strm_sync_state(
    db: Session,
    *,
    account_id: int,
    root_dir: str,
    mode: str,
    ok: bool,
    result_payload: dict[str, Any],
    error: str | None = None,
) -> StrmSyncState:
    row = (
        db.execute(
            select(StrmSyncState).where(
                StrmSyncState.account_id == int(account_id),
                StrmSyncState.root_dir == str(root_dir)[:255],
            )
        )
        .scalars()
        .first()
    )
    now = datetime.now(timezone.utc)
    if row is None:
        row = StrmSyncState(account_id=int(account_id), root_dir=str(root_dir)[:255])
        db.add(row)
    row.last_mode = mode
    row.last_result_json = json.dumps(result_payload, ensure_ascii=False, default=str)[:32000]
    row.last_error = str(error)[:2000] if error else None
    if ok:
        if mode == "full":
            row.last_full_at = now
        else:
            row.last_incremental_at = now
    db.flush()
    return row


def get_strm_sync_states(db: Session) -> dict[str, Any]:
    config = load_effective_strm_config(db)
    root_dir = str(config.get("strm_root_dir") or "/strm")
    rows = list(db.execute(select(StrmSyncState).order_by(StrmSyncState.account_id.asc())).scalars().all())
    acc_map = {int(a.id): a.name for a in db.execute(select(DriveAccount)).scalars().all()}
    items: list[dict[str, Any]] = []
    for row in rows:
        parsed: dict[str, Any] = {}
        if row.last_result_json:
            try:
                parsed = json.loads(row.last_result_json)
            except Exception:
                parsed = {}
        items.append(
            {
                "account_id": int(row.account_id),
                "account_name": "全部账号" if int(row.account_id) == 0 else acc_map.get(int(row.account_id), f"账号#{row.account_id}"),
                "root_dir": row.root_dir,
                "last_full_at": row.last_full_at.isoformat() if row.last_full_at else None,
                "last_incremental_at": row.last_incremental_at.isoformat() if row.last_incremental_at else None,
                "last_mode": row.last_mode,
                "last_result": parsed,
                "last_error": row.last_error,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }
        )
    return {
        "root_dir": root_dir,
        "running": bool(_active_strm_sync_keys),
        "states": items,
    }


def _strm_root_lock_key(root_dir: str | None) -> str:
    """规范化 STRM 根目录互斥锁键（按 root_dir 单一互斥，避免全量与子集账号并发写同一目录）。"""
    raw = str(root_dir or "/strm").strip().replace("\\", "/")
    return raw.rstrip("/") or "/"


def run_strm_sync(
    db: Session,
    *,
    request: Request | None = None,
    mode: str = "incremental",
    account_ids: list[int] | None = None,
    dry_run: bool = False,
    prune_orphans: bool = False,
    refresh_first: bool = True,
    include_staging: bool = False,
    trigger: str = "manual",
    request_interval_sec: float | None = None,
    max_concurrency: int | None = None,
    skip_static_if_cached: bool | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
    _lock_preacquired: bool = False,
) -> dict[str, Any]:
    """F-060: 显式全量同步（full，默认不删孤儿）与增量同步（incremental，合并 manifest 绝不删）。"""
    _invalidate_strm_derived_caches()
    sync_mode = "full" if str(mode or "").strip().lower() == "full" else "incremental"
    effective_prune = bool(prune_orphans) if sync_mode == "full" else False
    effective_skip_static = (sync_mode == "incremental") if skip_static_if_cached is None else bool(skip_static_if_cached)
    eff_concurrency = max(1, min(4, int(max_concurrency or 2)))
    started_mono = time.monotonic()

    def _emit_progress(payload: dict[str, Any]) -> None:
        if progress_cb is not None:
            try:
                progress_cb(payload)
            except Exception as cb_exc:
                logger.debug("run_strm_sync progress_cb error: %s", cb_exc)

    config = load_effective_strm_config(db)
    if not bool(config.get("strm_enabled")):
        return {
            "ok": False,
            "mode": sync_mode,
            "reason": "strm_disabled",
            "message": "STRM 未启用，请先开启「开启生成 STRM」并保存",
        }
    root_dir = str(config.get("strm_root_dir") or "/strm")
    prefix_url = ensure_strm_prefix_url(db, request, persist_if_empty=True) or str(config.get("strm_prefix_url") or "").strip()
    if not prefix_url:
        return {
            "ok": False,
            "mode": sync_mode,
            "reason": "no_prefix_url",
            "message": "STRM 前缀 URL 为空，无法同步",
        }

    lock_key = _strm_root_lock_key(root_dir)
    if not _lock_preacquired:
        with _strm_sync_guard_lock:
            if lock_key in _active_strm_sync_keys:
                return {
                    "ok": False,
                    "mode": sync_mode,
                    "reason": "sync_already_running",
                    "message": "已有 STRM 同步任务正在运行，请稍后再试",
                }
            _active_strm_sync_keys.add(lock_key)

    try:
        from app.services import task_heartbeat
        from app.services.write_gate import write_gate

        label = "全量同步" if sync_mode == "full" else "增量同步"
        with task_heartbeat.start_task(
            f"strm_sync:{sync_mode}:{lock_key}",
            kind="strm_sync",
            module="strm_sync",
            action=sync_mode,
            name=f"STRM {label}",
            stage="refresh_cache" if refresh_first else "build_tree",
            timeout_seconds=600.0,
        ) as hb:
            all_accounts = list_strm_source_accounts(db)
            if account_ids:
                id_set = {int(i) for i in account_ids}
                accounts = [a for a in all_accounts if int(a.id) in id_set]
            else:
                accounts = all_accounts

            # R2-21 防撞锁：在刷新缓存（可能另开 SessionLocal）之前提交当前事务
            try:
                db.commit()
            except Exception:
                db.rollback()

            from app.services.drive_account_lsdir_scan import scan_is_complete
            from app.services.drive_account_lsdir_static_state import (
                get_lsdir_checkpoint_summary,
                load_static_scan_state,
            )

            scanned_dirs = 0
            scanned_files = 0
            pending_dirs_total = 0
            refresh_failed_dirs = 0
            cache_refreshed = False
            refresh_errors: list[str] = []
            skipped_static_accounts: list[str] = []
            scan_incomplete = False
            paused_by_user = False
            prune_downgraded_reason: str | None = None

            _emit_progress(
                {
                    "stage": "refresh_cache" if (refresh_first and accounts) else "build_tree",
                    "accounts_total": len(accounts),
                    "accounts_done": 0,
                    "scanned_dirs": 0,
                    "pending_dirs": 0,
                    "cached_items": 0,
                    "message": f"准备同步 {len(accounts)} 个网盘账号...",
                }
            )

            if refresh_first and accounts:
                from app.services.drive_account_lsdir_scan import (
                    extract_dl302_cache_base_paths,
                    extract_dl302_static_cache_base_path,
                    refresh_drive_account_lsdir_paths,
                )

                # 预统计每个账号的既有缓存数（用于判定纯静态库是否已完成首扫、增量模式可安全跳过重扫）
                acc_cache_counts: dict[int, int] = {}
                for acc in accounts:
                    cnt = int(
                        db.execute(
                            select(func.count()).select_from(DriveAccountLsdirCache).where(
                                DriveAccountLsdirCache.account_id == int(acc.id)
                            )
                        ).scalar()
                        or 0
                    )
                    acc_cache_counts[int(acc.id)] = cnt

                progress_lock = threading.Lock()
                per_acc_progress: dict[int, dict[str, Any]] = {}
                accounts_done_count = 0

                def _aggregate_progress(curr_acc_name: str, curr_path: str) -> None:
                    with progress_lock:
                        tot_scanned = sum(int(v.get("scanned_dirs") or 0) for v in per_acc_progress.values())
                        tot_pending = sum(int(v.get("pending_dirs") or 0) for v in per_acc_progress.values())
                        tot_items = sum(int(v.get("cached_items") or 0) for v in per_acc_progress.values())
                        resumed_any = any(bool(v.get("resumed")) for v in per_acc_progress.values())
                        rl_events = sum(int(v.get("rate_limited_events") or 0) for v in per_acc_progress.values())
                        latest_rps = 0.0
                        for v in per_acc_progress.values():
                            if float(v.get("rps") or 0.0) > 0:
                                latest_rps = float(v.get("rps") or 0.0)
                        done_cnt = accounts_done_count
                    denom = max(1, tot_scanned + tot_pending)
                    est_pct = min(85, int(round((tot_scanned / denom) * 85))) if tot_scanned > 0 else 2
                    _emit_progress(
                        {
                            "stage": "refresh_cache",
                            "accounts_total": len(accounts),
                            "accounts_done": done_cnt,
                            "current_account": curr_acc_name,
                            "current_path": curr_path,
                            "scanned_dirs": tot_scanned,
                            "pending_dirs": tot_pending,
                            "cached_items": tot_items,
                            "current_rps": round(latest_rps, 3),
                            "rate_limited_events": rl_events,
                            "resumed_from_checkpoint": resumed_any,
                            "percent": est_pct,
                            "message": f"正在扫盘 [{curr_acc_name}]：{curr_path or '/'}（已扫 {tot_scanned} 目录 / 队列剩 {tot_pending} / 已缓存 {tot_items} 项）",
                        }
                    )

                def _refresh_one_account(acc: DriveAccount) -> dict[str, Any]:
                    nonlocal accounts_done_count
                    acc_id = int(acc.id)
                    acc_name = str(acc.name or f"#{acc_id}")
                    acc_dtype = str(acc.drive_type or "")
                    res_local: dict[str, Any] = {
                        "scanned_dirs": 0,
                        "scanned_files": 0,
                        "pending_dirs": 0,
                        "failed_dirs": 0,
                        "errors": [],
                        "incomplete": False,
                        "refreshed": False,
                        "paused": False,
                        "skipped_static": False,
                    }
                    if cancel_event is not None and cancel_event.is_set():
                        res_local["paused"] = True
                        return res_local

                    dynamic_roots = extract_dl302_cache_base_paths(acc)
                    static_root = extract_dl302_static_cache_base_path(acc)
                    cp_summary = get_lsdir_checkpoint_summary(acc_id, acc_dtype)
                    has_unfinished_cp = cp_summary is not None

                    refresh_roots: list[str] = []
                    allow_static_here = sync_mode == "full" and not effective_skip_static
                    include_static_here = sync_mode == "full" and not effective_skip_static
                    if dynamic_roots:
                        refresh_roots = list(dynamic_roots)
                    elif static_root:
                        static_st = load_static_scan_state(acc_id, acc_dtype) or {}
                        static_done = (
                            str(static_st.get("status") or "").strip().lower() == "completed"
                            and str(static_st.get("static_path") or "").strip() == static_root
                            and acc_cache_counts.get(acc_id, 0) > 0
                            and not has_unfinished_cp
                        )
                        if effective_skip_static and static_done:
                            res_local["skipped_static"] = True
                            with progress_lock:
                                accounts_done_count += 1
                            _emit_progress(
                                {
                                    "stage": "refresh_cache",
                                    "accounts_total": len(accounts),
                                    "accounts_done": accounts_done_count,
                                    "current_account": acc_name,
                                    "message": f"[{acc_name}] 静态归档库（{static_root}）已完成首扫，增量模式跳过重扫直接复用缓存",
                                }
                            )
                            return res_local
                        refresh_roots = [static_root]
                        allow_static_here = True
                        include_static_here = True
                    else:
                        refresh_roots = ["/"]

                    def _on_acc_progress(st_obj: Any, cur_path: str, pending_q: int) -> None:
                        with progress_lock:
                            per_acc_progress[acc_id] = {
                                "scanned_dirs": int(getattr(st_obj, "scanned_dirs", 0) or 0),
                                "pending_dirs": int(pending_q or 0),
                                "cached_items": int(getattr(st_obj, "cached_items", 0) or 0),
                                "rps": float(getattr(st_obj, "final_rps", 0.0) or 0.0),
                                "rate_limited_events": int(getattr(st_obj, "rate_limited_events", 0) or 0),
                                "resumed": bool(getattr(st_obj, "resumed_from_checkpoint", False)),
                            }
                        hb.beat(
                            f"refresh:{acc_name}",
                            progress=f"已扫 {getattr(st_obj, 'scanned_dirs', 0)} / 队列 {pending_q}",
                        )
                        _aggregate_progress(acc_name, cur_path)

                    for r_idx, savepath in enumerate(refresh_roots):
                        if cancel_event is not None and cancel_event.is_set():
                            res_local["paused"] = True
                            break
                        try:
                            st = refresh_drive_account_lsdir_paths(
                                acc_id,
                                savepath=savepath,
                                relative_dir_paths=None,
                                source=f"strm_sync.{sync_mode}",
                                recursive_savepath=True,
                                allow_static_path_rescan=allow_static_here,
                                include_static_base=(include_static_here and r_idx == 0),
                                wait_if_busy=True,
                                max_wait_seconds=60.0,
                                trigger_strm=False,
                                progress_hook=_on_acc_progress,
                                request_interval_sec=request_interval_sec,
                                cancel_event=cancel_event,
                            )
                            res_local["scanned_dirs"] += int(getattr(st, "scanned_dirs", 0) or 0)
                            res_local["scanned_files"] += int(getattr(st, "cached_items", 0) or 0)
                            res_local["pending_dirs"] += int(getattr(st, "pending_dirs", 0) or 0)
                            if bool(getattr(st, "paused", False)):
                                res_local["paused"] = True
                                res_local["incomplete"] = True
                                break
                            fd = int(getattr(st, "failed_dirs", 0) or 0)
                            if fd > 0:
                                res_local["failed_dirs"] += fd
                                res_local["errors"].append(f"{acc_name}({savepath}): {fd} 个子目录刷新失败已跳过")
                            if not scan_is_complete(st, account_id=acc_id, drive_type=acc_dtype):
                                res_local["incomplete"] = True
                            res_local["refreshed"] = True
                        except Exception as exc:
                            res_local["incomplete"] = True
                            res_local["errors"].append(f"{acc_name}({savepath}): {exc}")

                    with progress_lock:
                        accounts_done_count += 1
                    return res_local

                if eff_concurrency > 1 and len(accounts) > 1:
                    with ThreadPoolExecutor(max_workers=min(eff_concurrency, len(accounts)), thread_name_prefix="strm-scan") as pool:
                        futs = {pool.submit(_refresh_one_account, acc): acc for acc in accounts}
                        for fut in as_completed(futs):
                            acc_ref = futs[fut]
                            local = fut.result()
                            scanned_dirs += local["scanned_dirs"]
                            scanned_files += local["scanned_files"]
                            pending_dirs_total += local["pending_dirs"]
                            refresh_failed_dirs += local["failed_dirs"]
                            refresh_errors.extend(local["errors"])
                            if local["incomplete"]:
                                scan_incomplete = True
                            if local["refreshed"]:
                                cache_refreshed = True
                            if local["paused"]:
                                paused_by_user = True
                            if local["skipped_static"]:
                                skipped_static_accounts.append(str(acc_ref.name or acc_ref.id))
                else:
                    for acc in accounts:
                        local = _refresh_one_account(acc)
                        scanned_dirs += local["scanned_dirs"]
                        scanned_files += local["scanned_files"]
                        pending_dirs_total += local["pending_dirs"]
                        refresh_failed_dirs += local["failed_dirs"]
                        refresh_errors.extend(local["errors"])
                        if local["incomplete"]:
                            scan_incomplete = True
                        if local["refreshed"]:
                            cache_refreshed = True
                        if local["paused"]:
                            paused_by_user = True
                            break
                        if local["skipped_static"]:
                            skipped_static_accounts.append(str(acc.name or acc.id))

                # R2-130: 刷新由独立 SessionLocal 提交，此处立即 expire_all() 确保当前事务读到最新差集回收后的缓存
                db.expire_all()

                if paused_by_user or (cancel_event is not None and cancel_event.is_set()):
                    duration_ms = int((time.monotonic() - started_mono) * 1000)
                    pause_msg = (
                        f"已安全暂停并保存扫盘断点（已扫 {scanned_dirs} 目录，待续扫 {pending_dirs_total} 目录，已缓存 {scanned_files} 项），"
                        "未删除任何现有 .strm；下次点击「从断点继续」将接着扫描。"
                    )
                    _emit_progress(
                        {
                            "stage": "paused",
                            "paused": True,
                            "scanned_dirs": scanned_dirs,
                            "pending_dirs": pending_dirs_total,
                            "cached_items": scanned_files,
                            "message": pause_msg,
                        }
                    )
                    return {
                        "ok": True,
                        "paused": True,
                        "mode": sync_mode,
                        "dry_run": bool(dry_run),
                        "root_dir": root_dir,
                        "scanned_dirs": scanned_dirs,
                        "scanned_files": scanned_files,
                        "pending_dirs": pending_dirs_total,
                        "candidates": 0,
                        "added": 0,
                        "updated": 0,
                        "unchanged": 0,
                        "pruned": 0,
                        "duration_ms": duration_ms,
                        "cache_refreshed": cache_refreshed,
                        "message": pause_msg,
                    }

                if refresh_errors and scanned_dirs == 0 and not skipped_static_accounts:
                    err_text = "；".join(refresh_errors[:3])
                    duration_ms = int((time.monotonic() - started_mono) * 1000)
                    fail_payload = {
                        "ok": False,
                        "mode": sync_mode,
                        "dry_run": bool(dry_run),
                        "reason": "cache_refresh_failed",
                        "scanned_dirs": 0,
                        "scanned_files": 0,
                        "candidates": 0,
                        "added": 0,
                        "updated": 0,
                        "unchanged": 0,
                        "pruned": 0,
                        "skipped": [{"path": "", "reason": err_text}],
                        "duration_ms": duration_ms,
                        "cache_refreshed": False,
                        "message": f"STRM {sync_mode} 同步失败（前置缓存刷新异常）：{err_text}",
                    }
                    _upsert_strm_sync_state(
                        db,
                        account_id=0,
                        root_dir=root_dir,
                        mode=sync_mode,
                        ok=False,
                        result_payload=fail_payload,
                        error=err_text,
                    )
                    try:
                        from app.services import operation_logs

                        operation_logs.write_operation_log(
                            db,
                            module="strm_sync",
                            action=sync_mode,
                            status="failed",
                            trigger=trigger,
                            target_type="strm",
                            target_name=root_dir,
                            summary=fail_payload["message"],
                            error_message=err_text,
                            duration_ms=duration_ms,
                        )
                    except Exception as exc:
                        logger.debug("写入 STRM 同步失败操作日志异常 err=%s", exc)
                    return fail_payload

                if not scan_is_complete(refresh_errors=refresh_errors) or refresh_failed_dirs > 0:
                    scan_incomplete = True

            # D-25: 分支外统一校验扫描完整性 —— 未刷新缓存或存在半截扫描时强制禁删孤儿（只增不删），绝不误删存量 STRM
            if effective_prune:
                if not refresh_first and sync_mode == "full":
                    effective_prune = False
                    prune_downgraded_reason = "stale_cache_without_refresh"
                    logger.warning(
                        "STRM full sync 未执行前置刷新（refresh_first=False），强制关闭 prune_orphans 保护存量 STRM"
                    )
                elif scan_incomplete or any(
                    not scan_is_complete(account_id=int(acc.id), drive_type=str(acc.drive_type or ""))
                    for acc in accounts
                ):
                    effective_prune = False
                    prune_downgraded_reason = "partial_refresh_incomplete"
                    logger.warning(
                        "STRM full sync 检测到前置扫盘未完全成功（errors=%d, failed_dirs=%d），强制关闭 prune_orphans 保护存量 STRM",
                        len(refresh_errors),
                        refresh_failed_dirs,
                    )

            hb.beat("build_tree", progress=f"已扫 {scanned_dirs} 目录")
            # 增量模式读取上次增量游标（若尚未做过增量或未传 refresh_first 则取全量候选并 merge manifest，绝不删）
            since_dt: datetime | None = None
            if sync_mode == "incremental":
                state_row = (
                    db.execute(
                        select(StrmSyncState).where(
                            StrmSyncState.account_id == 0,
                            StrmSyncState.root_dir == str(root_dir)[:255],
                        )
                    )
                    .scalars()
                    .first()
                )
                if state_row is not None and state_row.last_incremental_at is not None:
                    since_dt = state_row.last_incremental_at

            effective_mode = str(config.get("strm_mode") or "auto")
            sync_tree_stats: dict[str, Any] = {}
            if effective_mode == "independent":
                tree, _, _ = build_independent_strm_tree(
                    db,
                    accounts,
                    prefix_url,
                    config,
                    since=since_dt,
                    include_staging=bool(include_staging),
                    stats_out=sync_tree_stats,
                )
            else:
                effective_mode = "auto"
                tree, _ = build_auto_strm_tree(
                    db,
                    accounts,
                    prefix_url,
                    config,
                    since=since_dt,
                    include_staging=bool(include_staging),
                    stats_out=sync_tree_stats,
                )

            # D-41: 当按 account_ids 子集同步时，严格隔离 prune 范围，绝不误删其他账号的 .strm
            selected_id_set = {int(a.id) for a in accounts}
            all_id_set = {int(a.id) for a in all_accounts}
            is_account_subset = bool(account_ids) and (selected_id_set != all_id_set)
            protected_keys: set[str] | None = None
            prune_predicate = None
            if is_account_subset:
                other_accounts = [a for a in all_accounts if int(a.id) not in selected_id_set]
                if effective_mode == "independent":
                    other_tree, _, _ = build_independent_strm_tree(
                        db, other_accounts, prefix_url, config, since=None, include_staging=bool(include_staging)
                    )
                else:
                    other_tree, _ = build_auto_strm_tree(
                        db, other_accounts, prefix_url, config, since=None, include_staging=bool(include_staging)
                    )
                protected_keys = {
                    str(PurePosixPath(*[p for p in PurePosixPath(str(k).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]))
                    for k in other_tree.keys()
                }
                if effective_prune:
                    layout = str(config.get("strm_layout") or "account").strip().lower()
                    dl2_drives = config.get("dl2_strm_drives")
                    if effective_mode != "independent":
                        effective_prune = False
                        prune_downgraded_reason = "account_subset_auto_mode"
                        logger.warning(
                            "STRM full sync 按账号子集过滤且处于 auto 模式，无法按账号区分孤儿，已关闭 prune_orphans 保护存量 STRM"
                        )
                    elif layout == "account":
                        allowed_dirs = {
                            _sanitize_path_segment(str(a.name or "").strip() or f"account-{a.id}")
                            for a in accounts
                        }

                        def _account_dir_predicate(rel_path: str, _target: Path, _dirs: set[str] = allowed_dirs) -> bool:
                            top = str(rel_path or "").split("/", 1)[0]
                            return bool(top and top in _dirs)

                        prune_predicate = _account_dir_predicate
                    else:
                        selected_routes = {
                            r
                            for a in accounts
                            for r in (_drive_route_for(str(a.drive_type or ""), dl2_drives=dl2_drives),)
                            if r
                        }
                        other_routes = {
                            r
                            for a in other_accounts
                            for r in (_drive_route_for(str(a.drive_type or ""), dl2_drives=dl2_drives),)
                            if r
                        }
                        exclusive_routes = selected_routes - other_routes
                        if not exclusive_routes:
                            effective_prune = False
                            prune_downgraded_reason = "account_subset_shared_drive_flat"
                            logger.warning(
                                "STRM full sync 按账号子集过滤且同类型网盘存在未选中账号（flat 布局无法区分归属），已关闭 prune_orphans 保护存量 STRM"
                            )
                        else:
                            route_markers = tuple(f"{r.rstrip('/')}/" for r in exclusive_routes)

                            def _flat_route_predicate(_rel_path: str, target: Path, _markers: tuple[str, ...] = route_markers) -> bool:
                                content = _read_managed_file(target)
                                if not content:
                                    return False
                                parsed_path = urlparse(content.strip()).path
                                return any(parsed_path.startswith(m) for m in _markers)

                            prune_predicate = _flat_route_predicate

            hb.beat("write_files", progress=f"{len(tree)} 文件")
            _emit_progress(
                {
                    "stage": "write_files",
                    "write_done": 0,
                    "write_total": len(tree),
                    "percent": 86,
                    "message": f"正在写入本地 .strm 文件（共 {len(tree)} 个候选）...",
                }
            )

            def _on_write_progress(done_cnt: int, tot_cnt: int, rel_file: str) -> None:
                pct = 86 + int(round((done_cnt / max(1, tot_cnt)) * 13))
                _emit_progress(
                    {
                        "stage": "write_files",
                        "write_done": done_cnt,
                        "write_total": tot_cnt,
                        "current_path": rel_file,
                        "percent": min(99, pct),
                        "message": f"正在写入 .strm：{done_cnt}/{tot_cnt}",
                    }
                )

            with write_gate(
                db,
                task=f"STRM {label}",
                module="strm_sync",
                action=sync_mode,
                register_heartbeat=False,
                use_heavy_slot=True,
            ):
                stats = _write_strm_files(
                    root_dir=root_dir,
                    mode=effective_mode,
                    tree=tree,
                    prune_orphans=effective_prune,
                    merge_manifest=(sync_mode == "incremental"),
                    dry_run=bool(dry_run),
                    protected_keys=protected_keys,
                    prune_predicate=prune_predicate,
                    progress_cb=_on_write_progress,
                )
            duration_ms = int((time.monotonic() - started_mono) * 1000)
            orphan_note = (
                f"，本次未刷新缓存已保护禁删（保留 {stats['skipped_orphans']} 个旧 .strm）"
                if prune_downgraded_reason == "stale_cache_without_refresh"
                else (
                    f"，按账号过滤模式已保护其他账号不删（保留 {stats['skipped_orphans']} 个旧 .strm，如需全盘清理请不传 account_ids）"
                    if prune_downgraded_reason in {"account_subset_auto_mode", "account_subset_shared_drive_flat"}
                    else (
                        f"，前置扫盘未完全成功已保护禁删（保留 {stats['skipped_orphans']} 个旧 .strm）"
                        if prune_downgraded_reason
                        else (
                            f"，已跳过 {stats['skipped_orphans']} 个源端不存在的旧 .strm（未删除）"
                            if (sync_mode == "full" and not effective_prune and stats.get("skipped_orphans", 0) > 0)
                            else (f"，清理孤儿 {stats['removed_files']} 个" if stats.get("removed_files", 0) > 0 else "")
                        )
                    )
                )
            )
            sync_account_breakdown = list(sync_tree_stats.get("account_breakdown") or [])
            sync_empty_cache_accounts = list(sync_tree_stats.get("empty_cache_accounts") or [])
            sync_skipped_unmanaged_cas = int(sync_tree_stats.get("skipped_unmanaged_cas_count") or 0)
            warn_notes: list[str] = []
            if sync_empty_cache_accounts:
                empty_names = "、".join(item["name"] for item in sync_empty_cache_accounts if item.get("name"))
                warn_notes.append(f"警告：{empty_names} 目录缓存为 0 未参与本次同步")
                logger.warning(
                    "STRM %s 检测到空缓存账号 accounts=%s",
                    sync_mode,
                    [item["name"] for item in sync_empty_cache_accounts],
                )
            if sync_skipped_unmanaged_cas > 0:
                warn_notes.append(f"已跳过 {sync_skipped_unmanaged_cas} 个未转换旧版 .cas（避免 404）")
            if skipped_static_accounts:
                warn_notes.append(f"静态归档库直接复用已有缓存（未重扫）：{'、'.join(skipped_static_accounts)}")
            warn_suffix = ("；" + "；".join(warn_notes)) if warn_notes else ""
            msg = (
                f"{'[预览] ' if dry_run else ''}STRM {label}完成：候选 {len(tree)}，新增 {stats['added_files']}，"
                f"更新 {stats['updated_files']}，未变 {stats['unchanged_files']}，总计 {stats['generated_files']}{orphan_note}{warn_suffix}"
            )
            result = {
                "ok": True,
                "mode": sync_mode,
                "strm_mode": effective_mode,
                "dry_run": bool(dry_run),
                "prune_orphans": effective_prune,
                "prune_downgraded_reason": prune_downgraded_reason,
                "root_dir": root_dir,
                "scanned_dirs": scanned_dirs,
                "scanned_files": scanned_files,
                "candidates": len(tree),
                "added": int(stats["added_files"]),
                "updated": int(stats["updated_files"]),
                "unchanged": int(stats["unchanged_files"]),
                "pruned": int(stats["removed_files"]),
                "pruned_sidecars": int(stats.get("removed_sidecars", 0)),
                "skipped_orphans": int(stats.get("skipped_orphans", 0)),
                "pruned_paths": stats.get("pruned_paths", []),
                "total_files": int(stats["generated_files"]),
                "skipped": [{"path": "", "reason": err} for err in refresh_errors],
                "skipped_static_accounts": skipped_static_accounts,
                "account_breakdown": sync_account_breakdown,
                "empty_cache_accounts": sync_empty_cache_accounts,
                "skipped_unmanaged_cas_count": sync_skipped_unmanaged_cas,
                "duration_ms": duration_ms,
                "cache_refreshed": cache_refreshed,
                "message": msg,
            }
            if not dry_run:
                _upsert_strm_sync_state(
                    db,
                    account_id=0,
                    root_dir=root_dir,
                    mode=sync_mode,
                    ok=True,
                    result_payload=result,
                )
                for acc in accounts:
                    _upsert_strm_sync_state(
                        db,
                        account_id=int(acc.id),
                        root_dir=root_dir,
                        mode=sync_mode,
                        ok=True,
                        result_payload={
                            "mode": sync_mode,
                            "added": result["added"],
                            "updated": result["updated"],
                            "total_files": result["total_files"],
                        },
                    )
                # v2.21 R2-136 ③: strm sync 完成后异步预热 /dl2/ 真 302 缓存
                try:
                    from app.services.dl2_redirect import prewarm_dl2_urls_async

                    changed_urls = list(stats.get("changed_urls") or [])
                    changed_set = set(changed_urls)
                    all_urls = list(stats.get("all_urls") or [])
                    prewarm_urls = changed_urls + [u for u in all_urls if u not in changed_set]
                    if prewarm_urls:
                        prewarm_dl2_urls_async(prewarm_urls, trigger=f"sync:{sync_mode}")
                except Exception as prewarm_exc:
                    logger.debug("dl2 预热触发跳过 sync mode=%s err=%s", sync_mode, prewarm_exc)
            try:
                from app.services import operation_logs

                operation_logs.write_operation_log(
                    db,
                    module="strm_sync",
                    action=sync_mode,
                    status="success",
                    trigger=trigger,
                    target_type="strm",
                    target_name=root_dir,
                    summary=msg,
                    detail={
                        "mode": sync_mode,
                        "dry_run": bool(dry_run),
                        "prune_orphans": effective_prune,
                        "candidates": len(tree),
                        "added": result["added"],
                        "updated": result["updated"],
                        "unchanged": result["unchanged"],
                        "pruned": result["pruned"],
                        "total_files": result["total_files"],
                    },
                    duration_ms=duration_ms,
                )
            except Exception:
                logger.warning("写入 strm_sync 运行日志失败", exc_info=True)
            return result
    finally:
        with _strm_sync_guard_lock:
            _active_strm_sync_keys.discard(lock_key)


def _load_account_config(account: DriveAccount) -> dict[str, Any]:
    raw = getattr(account, "config_json", None)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        logger.debug("解析账号 config_json 失败 account_id=%s err=%s", getattr(account, "id", None), exc)
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _normalize_posix_dir(value: str) -> str:
    raw = str(value or "").strip().replace("\\", "/")
    parts = [seg for seg in raw.split("/") if seg and seg not in (".", "..")]
    if not parts:
        return "/"
    return "/" + "/".join(parts)


def _normalize_relative_media_path(value: str) -> str:
    text = _normalize_posix_dir(value)
    return text if text.startswith("/") else f"/{text}"


def _render_path_style_strm_url(prefix_url: str, route: str, relative_path: str) -> str:
    encoded_path = _encode_relative_media_path(relative_path)
    return f"{prefix_url.rstrip('/')}{route}{encoded_path}"


def _encode_relative_media_path(value: str) -> str:
    normalized = _normalize_relative_media_path(value)
    return "/".join(_encode_path_segment(segment) for segment in normalized.split("/"))


def _encode_path_segment(segment: str) -> str:
    out: list[str] = []
    for char in str(segment or ""):
        if char.isascii() and (not char.isalnum() and char not in _PATH_SEGMENT_SAFE_CHARS):
            out.append(quote(char, safe=""))
        else:
            out.append(char)
    return "".join(out)


def _to_relative_media_path(full_path: str, media_base_path: str) -> str | None:
    full = _normalize_posix_dir(full_path)
    base = _normalize_posix_dir(media_base_path)
    if base == "/":
        return full
    if full == base:
        return "/"
    if not full.startswith(base + "/"):
        return None
    suffix = full[len(base) :]
    return _normalize_relative_media_path(suffix)


def _is_allowed_media_file_path(path: str, allowed_exts: set[str] | None = None) -> bool:
    suffix = Path(str(path or "")).suffix.lower()
    return suffix in (allowed_exts or (_VIDEO_EXTS | _CAS_EXTS))


def _join_relative_output(prefix: str, relative_media_path: str) -> str:
    normalized = _normalize_relative_media_path(relative_media_path).lstrip("/")
    return str(PurePosixPath(prefix) / normalized)


def _sanitize_path_segment(value: str) -> str:
    text = str(value or "").strip()
    if not text or text in (".", ".."):
        return "unknown"
    return text.replace("/", "_").replace("\\", "_").replace("..", "_")


def _normalize_strm_output_relative_path(relative_media_path: str | None) -> str | None:
    normalized = _normalize_relative_media_path(relative_media_path or "")
    if not normalized:
        return None
    path = PurePosixPath(normalized)
    name = path.name
    if name.lower().endswith(".cas"):
        name = name[:-4]
    if not name:
        return str(path.parent) if str(path.parent) not in {"", "."} else "/"
    parent = str(path.parent)
    if parent in {"", "."}:
        return f"/{name}"
    return str(PurePosixPath(parent) / name)


def _media_path_to_strm_relative_path(relative_media_path: str) -> str:
    normalized = str(relative_media_path or "").strip().lstrip("/")
    if not normalized:
        return "index.strm"
    posix_path = PurePosixPath(normalized)
    parent = posix_path.parent
    suffix = posix_path.suffix.lower()
    stem = posix_path.stem if suffix in _VIDEO_EXTS else posix_path.name
    filename = f"{stem}.strm"
    if str(parent) in {"", "."}:
        return filename
    return str(parent / filename)


def _load_manifest(path: Path) -> list[str]:
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        logger.debug("读取 STRM manifest 失败 path=%s err=%s", path, exc)
        return []
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _normalize_strm_mode(mode: str | None) -> str:
    return "independent" if str(mode or "").strip() == "independent" else "auto"


def _read_managed_file(target: Path) -> str | None:
    try:
        if not target.is_file():
            return None
        return target.read_text(encoding="utf-8")
    except OSError as exc:
        logger.debug("读取 STRM 文件失败 path=%s err=%s", target, exc)
        return None


_SIDECAR_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")
_STRM_DIR_SIDECAR_NAMES = {
    "tvshow.nfo",
    "season.nfo",
    "movie.nfo",
    *(
        f"{stem}{ext}"
        for stem in (
            "poster",
            "fanart",
            "backdrop",
            "banner",
            "landscape",
            "clearlogo",
            "clearart",
            "logo",
            "thumb",
            "disc",
            "folder",
        )
        for ext in _SIDECAR_IMAGE_EXTS
    ),
}
_SIDECAR_ARTWORK_RE = re.compile(
    r"^(?:season(?:\d+|-specials)-(?:poster|banner|thumb|fanart)|.+-(?:thumb|poster|fanart|backdrop|banner|landscape|clearlogo|clearart|logo))\.(?:jpe?g|png|webp)$",
    re.IGNORECASE,
)


def _is_orphan_strm_sidecar_file(path: Path) -> bool:
    """D-42: 识别 Emby/Jellyfin 刮削生成的孤儿元数据与图片 sidecar（不含视频与 .strm）。"""
    if not path.is_file() or path.is_symlink():
        return False
    low = path.name.lower()
    if low in _STRM_DIR_SIDECAR_NAMES or low.endswith("-mediainfo.json") or low.endswith(".nfo"):
        return True
    return bool(_SIDECAR_ARTWORK_RE.match(low))


def _delete_managed_file_with_stats(root: Path, relative_strm_path: str) -> tuple[bool, int]:
    """R2-72 / D-42: 删除孤儿 .strm 时联动清理同名 sidecar（.nfo / -mediainfo.json / -thumb/-poster/-fanart 图片），并在目录无有效媒体仅剩 sidecar 时一并清空空目录。"""
    from app.core.net_safety import is_path_within

    resolved_root = root.resolve()
    target = (resolved_root / Path(str(relative_strm_path or "").strip())).resolve()
    if not is_path_within(target, resolved_root, strict_child=True):
        return False, 0
    try:
        if target.exists():
            target.unlink()
            deleted = True
        else:
            deleted = False
    except OSError as exc:
        logger.debug("删除 STRM 文件失败 path=%s err=%s", target, exc)
        return False, 0

    removed_sidecars = 0
    # 同目录联动清理同名 <stem>-mediainfo.json / <stem>.nfo / <stem>-thumb.jpg / <stem>-poster.jpg / <stem>-fanart.jpg / <stem>.jpg
    stem = target.stem
    if stem:
        same_stem_candidates = [
            target.with_name(f"{stem}-mediainfo.json"),
            target.with_name(f"{stem}.nfo"),
        ]
        for suffix in ("-thumb", "-poster", "-fanart", "-backdrop", ""):
            for ext in _SIDECAR_IMAGE_EXTS:
                same_stem_candidates.append(target.with_name(f"{stem}{suffix}{ext}"))
        for sidecar in same_stem_candidates:
            try:
                if sidecar.exists() and sidecar.is_file() and not sidecar.is_symlink():
                    if is_path_within(sidecar.resolve(), resolved_root, strict_child=True):
                        sidecar.unlink()
                        removed_sidecars += 1
            except OSError as exc:
                logger.debug("清理 STRM 同名 sidecar 失败 path=%s err=%s", sidecar, exc)

    current = target.parent
    while current != resolved_root and current.exists() and is_path_within(current, resolved_root, strict_child=True):
        try:
            children = list(current.iterdir())
        except OSError as exc:
            logger.debug("列举 STRM 目录失败 path=%s err=%s", current, exc)
            break
        # 若目录内无子目录、无 .strm，且仅剩 tvshow.nfo / season.nfo / poster.jpg / fanart.jpg / *-thumb.jpg 等 sidecar，则一并清理
        if children and all(_is_orphan_strm_sidecar_file(ch) for ch in children):
            for ch in children:
                try:
                    ch.unlink()
                    removed_sidecars += 1
                except OSError as exc:
                    logger.debug("清理孤立 STRM sidecar 失败 path=%s err=%s", ch, exc)
        try:
            current.rmdir()
        except OSError as exc:
            logger.debug("清理空 STRM 目录跳过 path=%s err=%s", current, exc)
            break
        current = current.parent
    return deleted, removed_sidecars


def _delete_managed_file(root: Path, relative_strm_path: str) -> bool:
    deleted, _ = _delete_managed_file_with_stats(root, relative_strm_path)
    return deleted


def reconcile_orphan_strm_files(
    db: Session,
    *,
    dry_run: bool = False,
    trigger: str = "manual",
) -> dict[str, Any]:
    """R2-52: 轻量孤儿 .strm 对账——比对缓存清单与磁盘 .strm，孤儿移入 .trash/ 而非硬删。"""
    import shutil

    from app.core.net_safety import is_path_within

    config = load_effective_strm_config(db)
    if not bool(config.get("strm_enabled")):
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "reason": "strm_disabled",
            "expected_count": 0,
            "disk_count": 0,
            "orphan_count": 0,
            "trashed_count": 0,
            "orphans": [],
            "message": "STRM 未启用，跳过对账",
        }

    root_dir = str(config.get("strm_root_dir") or "/strm")
    root = Path(root_dir).resolve()
    if not root.exists() or not root.is_dir():
        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "expected_count": 0,
            "disk_count": 0,
            "orphan_count": 0,
            "trashed_count": 0,
            "orphans": [],
            "message": "STRM 目录不存在，无需对账",
        }

    effective_mode = str(config.get("strm_mode") or "auto")
    prefix_url = str(config.get("strm_prefix_url") or "http://127.0.0.1").strip()
    accounts = list_strm_source_accounts(db)
    if effective_mode == "independent":
        tree, _, _ = build_independent_strm_tree(db, accounts, prefix_url, config)
    else:
        tree, _ = build_auto_strm_tree(db, accounts, prefix_url, config)
    expected_set = {
        str(PurePosixPath(*[p for p in PurePosixPath(str(k).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]))
        for k in tree.keys()
    }

    disk_count = 0
    orphan_count = 0
    orphans: list[str] = []
    trashed_count = 0
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    trash_base = root / ".trash" / ts
    # 流式遍历磁盘 .strm 并即时对账，避免 PB 级大库将几十万路径全部积攒在内存 list 中
    for abs_path, rel_posix in _iter_safe_strm_files(root):
        if rel_posix.startswith(".trash/") or "/.trash/" in rel_posix:
            continue
        disk_count += 1
        if rel_posix in expected_set:
            continue
        orphan_count += 1
        if len(orphans) < 100:
            orphans.append(rel_posix)
        if not dry_run:
            dst = (trash_base / Path(rel_posix)).resolve()
            if is_path_within(dst, trash_base.resolve(), strict_child=True):
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(abs_path), str(dst))
                    trashed_count += 1
                    cur = abs_path.parent
                    while cur != root and cur.exists():
                        try:
                            children = list(cur.iterdir())
                            if children and all(_is_orphan_strm_sidecar_file(ch) for ch in children):
                                for ch in children:
                                    try:
                                        ch.unlink()
                                    except OSError as exc_sc:
                                        logger.debug("清理孤儿 STRM 空目录 sidecar 跳过 path=%s err=%s", ch, exc_sc)
                            cur.rmdir()
                        except OSError as exc:
                            logger.debug("移除孤儿 STRM 空父目录跳过 path=%s err=%s", cur, exc)
                            break
                        cur = cur.parent
                except OSError:
                    logger.warning("移动孤儿 STRM 至回收区失败：%s", rel_posix, exc_info=True)

    summary = (
        f"{'[预览] ' if dry_run else ''}STRM 孤儿对账完成：缓存应有 {len(expected_set)}，磁盘 {disk_count}，"
        f"孤儿 {orphan_count}，已移入 .trash/ {trashed_count}"
    )
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="strm_reconcile",
            action="dry_run" if dry_run else "reconcile",
            status="success",
            trigger=trigger,
            target_type="strm",
            target_name=str(root),
            summary=summary,
            detail={
                "expected_count": len(expected_set),
                "disk_count": disk_count,
                "orphan_count": orphan_count,
                "trashed_count": trashed_count,
                "sample_orphans": orphans[:30],
            },
        )
    except Exception:
        logger.warning("写入 strm_reconcile 运行日志失败", exc_info=True)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "expected_count": len(expected_set),
        "disk_count": disk_count,
        "orphan_count": orphan_count,
        "trashed_count": trashed_count,
        "orphans": orphans[:100],
        "trash_dir": str(trash_base) if trashed_count > 0 else None,
        "message": summary,
    }


# ---------------------------------------------------------------- STRM 目录预览、内容检查与缓存刷新对照

_PREVIEW_TEXT_EXTS = frozenset({".strm", ".nfo", ".json", ".txt", ".srt", ".ass", ".ssa", ".vtt"})
_PREVIEW_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".tbn"})
_PREVIEW_SUB_EXTS = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup"})
_PREVIEW_ROUTE_RE = re.compile(r"^https?://[^/\s]+(/(?:dl2|dl)/[^/\s?]+)", re.I)
_PREVIEW_MAX_DISK_STRM_SCAN = 20000
_PREVIEW_MAX_FILE_BYTES = 65536


def _normalize_preview_rel_path(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text or text in {"/", "."}:
        return ""
    if "\x00" in text or "\\" in text:
        raise ValueError("路径包含非法字符")
    if re.match(r"^[a-zA-Z]:", text):
        raise ValueError("不允许绝对盘符路径")
    parts = [seg for seg in text.split("/") if seg not in {"", "."}]
    for seg in parts:
        if seg == ".." or seg.startswith(".dl302_strm_manifest_"):
            raise ValueError("路径越界或包含受限文件名")
    return "/".join(parts)


def _classify_preview_file_kind(name: str) -> str:
    lower = name.lower()
    ext = Path(lower).suffix
    if ext == ".strm":
        return "strm"
    if ext == ".nfo":
        return "nfo"
    if lower.endswith("-mediainfo.json") or lower.endswith(".mediainfo.json"):
        return "mediainfo"
    if ext in _PREVIEW_IMAGE_EXTS:
        return "image"
    if ext in _PREVIEW_SUB_EXTS:
        return "subtitle"
    if ext in {".json", ".txt"}:
        return "sidecar"
    return "other"


def _extract_route_tag(url: str) -> str:
    m = _PREVIEW_ROUTE_RE.match(str(url or "").strip())
    return m.group(1) if m else ""


def _iso_dt(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        return val.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(val)


def _iso_mtime(ts: float | None) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (OSError, OverflowError, ValueError) as exc:
        logger.debug("格式化文件 mtime 失败 ts=%r err=%s", ts, exc)
        return None


def _build_breadcrumbs(rel_dir: str) -> list[dict[str, str]]:
    crumbs = [{"name": "根目录", "path": ""}]
    if not rel_dir:
        return crumbs
    acc: list[str] = []
    for seg in rel_dir.split("/"):
        acc.append(seg)
        crumbs.append({"name": seg, "path": "/".join(acc)})
    return crumbs


def _scan_disk_strm_index(root: Path) -> tuple[dict[str, dict[str, Any]], bool]:
    """扫描磁盘 STRM 根目录下的所有 .strm 文件（忽略 .trash 与隐藏文件），返回索引与是否截断。"""
    from app.core.net_safety import is_path_within

    disk_map: dict[str, dict[str, Any]] = {}
    truncated = False
    if not root.exists() or not root.is_dir():
        return disk_map, truncated
    resolved_root = root.resolve()
    stack: list[Path] = [resolved_root]
    while stack:
        cur = stack.pop()
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError as exc:
            logger.debug("扫描 STRM 目录跳过 dir=%s err=%s", cur, exc)
            continue
        for entry in entries:
            name = entry.name
            if not name or name.startswith(".") or name == ".trash":
                continue
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    child_resolved = Path(entry.path).resolve()
                    if is_path_within(child_resolved, resolved_root, strict_child=True):
                        stack.append(child_resolved)
                    continue
                if not name.lower().endswith(".strm"):
                    continue
                if len(disk_map) >= _PREVIEW_MAX_DISK_STRM_SCAN:
                    truncated = True
                    return disk_map, truncated
                child_resolved = Path(entry.path).resolve()
                if not is_path_within(child_resolved, resolved_root, strict_child=True):
                    continue
                rel = child_resolved.relative_to(resolved_root).as_posix()
                st = entry.stat(follow_symlinks=False)
                raw_text = child_resolved.read_text(encoding="utf-8", errors="replace")
                first_line = (raw_text.splitlines() or [""])[0].strip()
                disk_map[rel] = {
                    "url": first_line,
                    "size": int(st.st_size),
                    "mtime": float(st.st_mtime),
                }
            except OSError as exc:
                logger.debug("读取磁盘 .strm 元数据跳过 path=%s err=%s", entry.path, exc)
    return disk_map, truncated


_ACCOUNT_MEDIA_COUNT_TTL_SEC = 60.0
_account_media_count_lock = threading.Lock()
# key: (account_id, cache_total, last_scanned_iso, sources_sig) -> (monotonic_ts, media_count)
_account_media_count_cache: dict[tuple[int, int, str, tuple[tuple[str, tuple[str, ...]], ...]], tuple[float, int]] = {}


def _invalidate_account_media_count_cache() -> None:
    with _account_media_count_lock:
        _account_media_count_cache.clear()


def _count_account_cached_media_fast(
    db: Session,
    *,
    account_id: int,
    sources: list[Any],
    cache_total: int,
    last_scanned: Any,
) -> int:
    """PB 级大库账号可生成媒体计数：
    1. 结合 (account_id, cache_total, last_scanned, sources_sig) 做 60s 进程内缓存，日常预览/轮询 0ms 命中；
    2. 缓存未命中时走主键游标投影分页（仅取 id, full_path），单 source 真正 O(1) 内存，且 100% 精准过滤后缀与 staging 目录。
    """
    if not sources or cache_total <= 0:
        return 0
    sources_sig = tuple(
        (
            _normalize_posix_dir(src.scan_base_path),
            tuple(sorted(src.allowed_exts)) if src.allowed_exts else (),
        )
        for src in sources
    )
    cache_key = (int(account_id), int(cache_total), str(_iso_dt(last_scanned) or ""), sources_sig)
    now_mono = time.monotonic()
    with _account_media_count_lock:
        hit = _account_media_count_cache.get(cache_key)
        if hit is not None and (now_mono - hit[0]) < _ACCOUNT_MEDIA_COUNT_TTL_SEC:
            return hit[1]

    if len(sources) == 1:
        src = sources[0]
        count = 0
        for fp in iter_cached_media_items_batched(
            db,
            account_id,
            src.scan_base_path,
            allowed_exts=src.allowed_exts,
        ):
            if is_staging_path(fp):
                continue
            count += 1
    else:
        media_paths: set[str] = set()
        for src in sources:
            for fp in iter_cached_media_items_batched(
                db,
                account_id,
                src.scan_base_path,
                allowed_exts=src.allowed_exts,
            ):
                if is_staging_path(fp):
                    continue
                media_paths.add(fp)
        count = len(media_paths)

    with _account_media_count_lock:
        if len(_account_media_count_cache) >= 256:
            _account_media_count_cache.clear()
        _account_media_count_cache[cache_key] = (time.monotonic(), count)
    return count


def _collect_accounts_cache_diagnostics(
    db: Session,
    *,
    config: dict[str, Any],
    accounts: list[DriveAccount],
    cookie_missing_accounts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """汇总各网盘账号的目录缓存刷新状态与可生成 STRM 媒体计数。"""
    from app.services import drive_account_lsdir_refresh_status as refresh_status

    agg_rows = db.execute(
        select(
            DriveAccountLsdirCache.account_id,
            func.count(DriveAccountLsdirCache.id),
            func.max(DriveAccountLsdirCache.scanned_at),
        ).group_by(DriveAccountLsdirCache.account_id)
    ).all()
    agg_map: dict[int, tuple[int, Any]] = {
        int(row[0]): (int(row[1] or 0), row[2])
        for row in agg_rows
        if row[0] is not None
    }

    missing_ids = {int(item["account_id"]) for item in cookie_missing_accounts if item.get("account_id")}
    all_active = _list_active_dl302_accounts(db)
    dl2_drives = _effective_dl2_strm_drives(config.get("dl2_strm_drives"))
    diagnostics: list[dict[str, Any]] = []

    for account in all_active:
        acc_id = int(account.id)
        drive_type = str(account.drive_type or "")
        supported, unsupported_reason = account_supports_strm_302(account)
        if acc_id in missing_ids:
            supported = False
        scan_base_paths = extract_account_media_base_paths(account)
        sources = list_account_strm_sources(config, account) if supported else []
        cache_total, last_scanned = agg_map.get(acc_id, (0, None))

        cache_media_count = _count_account_cached_media_fast(
            db,
            account_id=acc_id,
            sources=sources,
            cache_total=cache_total,
            last_scanned=last_scanned,
        )

        rstate = refresh_status.get_status(acc_id) or {}
        r_status = str(rstate.get("status") or "idle")
        r_err = str(rstate.get("last_error") or "").strip() or None

        if not supported:
            status = "unsupported_cookie"
            status_message = "缺少网页 Cookie，已跳过生成（不支持 302 直链）"
        elif r_status in {"queued", "running"}:
            status = "refreshing"
            cur_p = str(rstate.get("current_path") or "").strip()
            status_message = f"正在刷新缓存（已扫 {int(rstate.get('scanned_dirs') or 0)} 目录 / {int(rstate.get('cached_items') or 0)} 项{f' · {cur_p}' if cur_p else ''}）"
        elif not scan_base_paths:
            status = "no_scan_path"
            status_message = "未配置 STRM 扫描路径或缓存路径"
        elif r_status == "failed" and cache_media_count == 0:
            status = "refresh_failed"
            status_message = f"上次缓存刷新失败：{r_err or '未知错误'}"
        elif cache_media_count == 0:
            status = "empty_cache"
            status_message = (
                "扫描路径下暂无视频/CAS 缓存，请点击「刷新缓存」"
                if cache_total == 0
                else f"账号共 {cache_total} 条缓存，但扫描路径下未命中视频文件"
            )
        else:
            status = "ready"
            status_message = f"缓存就绪：{cache_media_count} 个可生成媒体文件"

        route_tag = _drive_route_for(drive_type, dl2_drives=dl2_drives) or ""
        diagnostics.append(
            {
                "account_id": acc_id,
                "account_name": str(account.name or ""),
                "drive_type": drive_type,
                "route_tag": route_tag,
                "supports_302": supported,
                "unsupported_reason": unsupported_reason,
                "scan_base_paths": scan_base_paths,
                "cache_total_entries": cache_total,
                "cache_media_count": cache_media_count,
                "last_scanned_at": _iso_dt(last_scanned),
                "refresh_status": {
                    "status": r_status,
                    "finished_at": rstate.get("finished_at"),
                    "updated_at": rstate.get("updated_at"),
                    "scanned_dirs": int(rstate.get("scanned_dirs") or 0),
                    "cached_items": int(rstate.get("cached_items") or 0),
                    "current_path": str(rstate.get("current_path") or ""),
                    "duration_ms": int(rstate.get("duration_ms") or 0),
                    "last_error": r_err,
                },
                "status": status,
                "status_message": status_message,
            }
        )
    return diagnostics


def _build_planned_tree_for_preview(
    db: Session,
    *,
    config: dict[str, Any],
    accounts: list[DriveAccount],
    prefix_url: str,
) -> tuple[dict[str, str], int]:
    effective_mode = str(config.get("strm_mode") or "auto")
    effective_prefix = prefix_url or "http://<待配置前缀>"
    if effective_mode == "independent":
        tree, _, collisions = build_independent_strm_tree(db, accounts, effective_prefix, config)
        return tree, int(collisions)
    tree, _ = build_auto_strm_tree(db, accounts, effective_prefix, config)
    return tree, 0


def _collect_dir_sidecar_flags(target_dir: Path) -> tuple[set[str], bool]:
    """统计指定目录内 NFO / 海报 / MediaInfo 侧车存在情况（返回 stem 集合与目录级海报标志）。"""
    nfo_stems: set[str] = set()
    mediainfo_stems: set[str] = set()
    has_dir_poster = False
    has_dir_nfo = False
    if not target_dir.exists() or not target_dir.is_dir():
        return set(), False
    try:
        for entry in os.scandir(target_dir):
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            low = entry.name.lower()
            if low in {"poster.jpg", "poster.png", "poster.webp", "folder.jpg", "cover.jpg"} or low.endswith("-poster.jpg"):
                has_dir_poster = True
            if low in {"movie.nfo", "tvshow.nfo"}:
                has_dir_nfo = True
            if low.endswith(".nfo"):
                nfo_stems.add(low[:-4])
            if low.endswith("-mediainfo.json"):
                mediainfo_stems.add(low[: -len("-mediainfo.json")])
            elif low.endswith(".mediainfo.json"):
                mediainfo_stems.add(low[: -len(".mediainfo.json")])
    except OSError as exc:
        logger.debug("扫描侧车文件标志跳过 dir=%s err=%s", target_dir, exc)
    # 用特殊前缀编码回传，减少额外对象创建
    flags: set[str] = set()
    if has_dir_nfo:
        flags.add("__DIR_NFO__")
    for s in nfo_stems:
        flags.add(f"nfo:{s}")
    for s in mediainfo_stems:
        flags.add(f"mi:{s}")
    return flags, has_dir_poster


class PreviewBusyError(RuntimeError):
    """重型预览（缓存预期视图 / 关键字搜索）已有请求在执行，拒绝叠加。"""


_preview_heavy_sem = threading.BoundedSemaphore(1)
_PREVIEW_HEAVY_WAIT_SEC = 3.0
_PREVIEW_DIFF_TTL_SEC = 120.0
_preview_diff_lock = threading.Lock()
_preview_diff_running = False
_preview_diff_cache: dict[str, Any] = {"at": 0.0, "summary": None, "prefix": None}


def _invalidate_preview_diff_cache() -> None:
    with _preview_diff_lock:
        _preview_diff_cache["summary"] = None
        _preview_diff_cache["prefix"] = None
        _preview_diff_cache["at"] = 0.0


def _invalidate_strm_derived_caches() -> None:
    """STRM 文件或目录缓存变化时丢弃派生缓存（预览差异统计、前缀审计、账号媒体计数）。"""
    _invalidate_preview_diff_cache()
    invalidate_strm_prefix_audit_cache()
    _invalidate_account_media_count_cache()


def _compute_diff_summary(
    planned_tree: dict[str, str],
    disk_strm_map: dict[str, dict[str, Any]],
    *,
    collisions: int,
    disk_scan_truncated: bool,
) -> dict[str, Any]:
    planned_keys = set(planned_tree.keys())
    disk_keys = set(disk_strm_map.keys())
    matched_count = 0
    pending_update_count = 0
    for k in planned_keys & disk_keys:
        if disk_strm_map[k]["url"] == planned_tree[k]:
            matched_count += 1
        else:
            pending_update_count += 1
    pending_add_count = len(planned_keys - disk_keys)
    disk_only_count = len(disk_keys - planned_keys)
    return {
        "planned_total": len(planned_tree),
        "disk_total": len(disk_strm_map),
        "matched_count": matched_count,
        "pending_add_count": pending_add_count,
        "pending_update_count": pending_update_count,
        "disk_only_count": disk_only_count,
        "collisions": collisions,
        "in_sync": pending_add_count == 0 and pending_update_count == 0 and disk_only_count == 0,
        "disk_scan_truncated": disk_scan_truncated,
    }


def _preview_diff_worker(derived_prefix: str) -> None:
    """后台单飞计算整库差异统计：短会话查完 DB 立即释放连接，再执行磁盘扫描。"""
    global _preview_diff_running
    from app.db.session import SessionLocal

    acquired = _preview_heavy_sem.acquire(blocking=False)
    try:
        if not acquired:
            return
        with SessionLocal() as short_db:
            config = load_effective_strm_config(short_db)
            accounts = list_strm_source_accounts(short_db)
            planned_tree, collisions = _build_planned_tree_for_preview(
                short_db, config=config, accounts=accounts, prefix_url=derived_prefix
            )
        root = Path(str(config.get("strm_root_dir") or "/strm"))
        disk_strm_map, truncated = _scan_disk_strm_index(root)
        summary = _compute_diff_summary(
            planned_tree, disk_strm_map, collisions=collisions, disk_scan_truncated=truncated
        )
        with _preview_diff_lock:
            _preview_diff_cache["summary"] = summary
            _preview_diff_cache["prefix"] = derived_prefix
            _preview_diff_cache["at"] = time.monotonic()
    except Exception:
        logger.warning("STRM 预览差异统计后台计算失败", exc_info=True)
    finally:
        if acquired:
            _preview_heavy_sem.release()
        with _preview_diff_lock:
            _preview_diff_running = False


def _get_preview_diff_summary(
    derived_prefix: str, *, spawn_bg: bool = True
) -> tuple[dict[str, Any] | None, bool]:
    """返回 (缓存的差异统计或 None, 是否正在后台计算)；缓存缺失/过期且允许后台计算时触发单飞线程。"""
    global _preview_diff_running
    with _preview_diff_lock:
        summary = _preview_diff_cache.get("summary")
        fresh = (
            summary is not None
            and _preview_diff_cache.get("prefix") == derived_prefix
            and (time.monotonic() - float(_preview_diff_cache.get("at") or 0.0)) < _PREVIEW_DIFF_TTL_SEC
        )
        if fresh:
            return summary, False
        if spawn_bg and not _preview_diff_running:
            _preview_diff_running = True
            threading.Thread(
                target=_preview_diff_worker,
                args=(derived_prefix,),
                name="strm-preview-diff",
                daemon=True,
            ).start()
        return summary, bool(_preview_diff_running)


def preview_strm_directory(
    db: Session | None,
    *,
    request: Request | None = None,
    dir_path: str = "",
    view: str = "disk",
    q: str = "",
    limit: int = 100,
) -> dict[str, Any]:
    """只读预览 STRM 目录结构（支持磁盘实有逐层 / 缓存预期 Dry-Run 双视图）与各账号目录缓存刷新诊断。

    - db 为 None 时（HTTP 路由）内部开短会话并在磁盘遍历前归还连接池；
    - 默认磁盘视图且无关键字：仅扫描当前 dir_path 单层（O(当前层条目)），整库差异统计走后台单飞缓存；
    - 缓存预期视图 / 关键字搜索：由信号量限流最多 1 并发（其余抛 PreviewBusyError）。
    """
    rel_dir = _normalize_preview_rel_path(dir_path)
    eff_view = "planned" if str(view or "").strip().lower() == "planned" else "disk"
    keyword = str(q or "").strip().lower()

    own_session = db is None
    if own_session:
        from app.db.session import SessionLocal

        db = SessionLocal()
    try:
        if eff_view == "disk" and not keyword:
            return _preview_strm_directory_light(
                db,
                request=request,
                rel_dir=rel_dir,
                limit=limit,
                release_db=own_session,
            )
        if not _preview_heavy_sem.acquire(timeout=_PREVIEW_HEAVY_WAIT_SEC):
            raise PreviewBusyError("STRM 全量预览正在计算中，请稍后再试（或返回默认的磁盘视图逐层浏览）")
        try:
            return _preview_strm_directory_full(
                db,
                request=request,
                dir_path=dir_path,
                view=view,
                q=q,
                limit=limit,
                release_db=own_session,
            )
        finally:
            _preview_heavy_sem.release()
    finally:
        if own_session:
            db.close()


def _preview_strm_directory_light(
    db: Session,
    *,
    request: Request | None,
    rel_dir: str,
    limit: int,
    release_db: bool,
) -> dict[str, Any]:
    """默认磁盘视图：短会话读配置与账号缓存诊断，随后立即释放连接，仅列举当前一层目录。"""
    from app.core.net_safety import is_path_within

    eff_limit = max(10, min(500, int(limit or 100)))
    config = load_effective_strm_config(db)
    effective_mode = "independent" if str(config.get("strm_mode") or "auto") == "independent" else "auto"
    effective_layout = "flat" if str(config.get("strm_layout") or "account") == "flat" else "account"
    root_dir = str(config.get("strm_root_dir") or "/strm")
    root = Path(root_dir)
    configured_prefix = str(config.get("strm_prefix_url") or "").strip().rstrip("/")
    derived_prefix = configured_prefix or str(derive_request_prefix_url(request) or "").strip().rstrip("/")

    accounts = list_strm_source_accounts(db)
    cookie_missing_accounts = list_strm_cookie_missing_accounts(db)
    accounts_cache = _collect_accounts_cache_diagnostics(
        db,
        config=config,
        accounts=accounts,
        cookie_missing_accounts=cookie_missing_accounts,
    )
    if release_db:
        db.close()

    def _prefix_matches(url: str) -> bool:
        if not url or not url.startswith(("http://", "https://")):
            return False
        if not configured_prefix:
            return True
        return url.startswith(f"{configured_prefix}/")

    directories: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    total_files_in_dir = 0
    truncated = False

    if root.exists() and root.is_dir():
        resolved_root = root.resolve()
        target_dir = (resolved_root / rel_dir).resolve() if rel_dir else resolved_root
        if rel_dir and not is_path_within(target_dir, resolved_root, strict_child=True):
            raise ValueError("指定目录超出已配置的 STRM 根目录范围")
        if target_dir.exists() and target_dir.is_dir():
            sidecar_flags, has_dir_poster = _collect_dir_sidecar_flags(target_dir)
            has_dir_nfo = "__DIR_NFO__" in sidecar_flags

            raw_dirs: list[os.DirEntry] = []
            raw_files: list[os.DirEntry] = []
            try:
                for entry in sorted(os.scandir(target_dir), key=lambda e: e.name.lower()):
                    name = entry.name
                    if not name or name.startswith(".") or name == ".trash":
                        continue
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        raw_dirs.append(entry)
                    elif entry.is_file(follow_symlinks=False):
                        raw_files.append(entry)
            except OSError as exc:
                logger.debug("列举 STRM 目录失败 dir=%s err=%s", target_dir, exc)

            for d_entry in raw_dirs:
                d_rel = f"{rel_dir}/{d_entry.name}" if rel_dir else d_entry.name
                child_cnt = 0
                try:
                    child_cnt = sum(
                        1
                        for sub in os.scandir(d_entry.path)
                        if not sub.name.startswith(".") and sub.name != ".trash"
                    )
                except OSError as exc:
                    logger.debug("统计子目录项数跳过 dir=%s err=%s", d_entry.path, exc)
                directories.append(
                    {
                        "name": d_entry.name,
                        "rel_path": d_rel,
                        "strm_count": 0,
                        "child_count": child_cnt,
                        "pending_add_count": 0,
                        "pending_update_count": 0,
                    }
                )

            raw_files.sort(key=lambda e: (0 if e.name.lower().endswith(".strm") else 1, e.name.lower()))
            total_files_in_dir = len(raw_files)
            truncated = total_files_in_dir > eff_limit
            for f_entry in raw_files[:eff_limit]:
                f_rel = f"{rel_dir}/{f_entry.name}" if rel_dir else f_entry.name
                kind = _classify_preview_file_kind(f_entry.name)
                ext = Path(f_entry.name).suffix.lower()
                try:
                    fst = f_entry.stat(follow_symlinks=False)
                    f_size = int(fst.st_size)
                    f_mtime = _iso_mtime(fst.st_mtime)
                except OSError as exc:
                    logger.debug("读取文件元数据失败 path=%s err=%s", f_entry.path, exc)
                    f_size = None
                    f_mtime = None
                if kind == "strm":
                    try:
                        with open(f_entry.path, "r", encoding="utf-8", errors="replace") as fh:
                            disk_u = fh.readline().strip()
                    except OSError as exc:
                        logger.debug("读取 .strm 首行失败 path=%s err=%s", f_entry.path, exc)
                        disk_u = ""
                    stem_low = Path(f_entry.name).stem.lower()
                    files.append(
                        {
                            "name": f_entry.name,
                            "rel_path": f_rel,
                            "kind": "strm",
                            "size": f_size,
                            "mtime": f_mtime,
                            "url": disk_u,
                            "decoded_url": unquote(disk_u),
                            "planned_url": None,
                            "disk_url": disk_u,
                            "route_tag": _extract_route_tag(disk_u),
                            "prefix_ok": _prefix_matches(disk_u),
                            "sync_state": "unchecked",
                            "previewable": True,
                            "has_nfo": has_dir_nfo or f"nfo:{stem_low}" in sidecar_flags,
                            "has_poster": has_dir_poster,
                            "has_mediainfo": f"mi:{stem_low}" in sidecar_flags,
                        }
                    )
                else:
                    files.append(
                        {
                            "name": f_entry.name,
                            "rel_path": f_rel,
                            "kind": kind,
                            "size": f_size,
                            "mtime": f_mtime,
                            "url": None,
                            "decoded_url": None,
                            "planned_url": None,
                            "disk_url": None,
                            "route_tag": "",
                            "prefix_ok": True,
                            "sync_state": "sidecar",
                            "previewable": ext in _PREVIEW_TEXT_EXTS,
                            "has_nfo": False,
                            "has_poster": False,
                            "has_mediainfo": False,
                        }
                    )

    cached_summary, computing = _get_preview_diff_summary(derived_prefix, spawn_bg=release_db)
    if cached_summary is not None:
        diff_summary = {**cached_summary, "computed": True, "computing": computing}
    else:
        diff_summary = {
            "planned_total": 0,
            "disk_total": 0,
            "matched_count": 0,
            "pending_add_count": 0,
            "pending_update_count": 0,
            "disk_only_count": 0,
            "collisions": 0,
            "in_sync": False,
            "disk_scan_truncated": False,
            "computed": False,
            "computing": computing,
        }

    return {
        "view": "disk",
        "dir_path": rel_dir,
        "q": "",
        "breadcrumbs": _build_breadcrumbs(rel_dir),
        "config_snapshot": {
            "strm_enabled": bool(config.get("strm_enabled")),
            "strm_mode": effective_mode,
            "strm_layout": effective_layout,
            "strm_root_dir": root_dir,
            "root_exists": root.exists() and root.is_dir(),
            "strm_prefix_url": configured_prefix,
            "effective_prefix_url": derived_prefix,
            "prefix_ready": bool(configured_prefix),
            "dl2_strm_drives": sorted(_effective_dl2_strm_drives(config.get("dl2_strm_drives"))),
            "strm_source_priority": str(config.get("strm_source_priority") or "video_first"),
            "strm_include_cas_root_dir": bool(config.get("strm_include_cas_root_dir")),
        },
        "diff_summary": diff_summary,
        "accounts_cache": accounts_cache,
        "directories": directories,
        "files": files,
        "total_files_in_dir": total_files_in_dir,
        "truncated": truncated,
    }


def _preview_strm_directory_full(
    db: Session,
    *,
    request: Request | None = None,
    dir_path: str = "",
    view: str = "disk",
    q: str = "",
    limit: int = 100,
    release_db: bool = False,
) -> dict[str, Any]:
    """整库视图（缓存预期 / 关键字搜索）：先完成全部 DB 读取并归还连接，再执行磁盘扫描。"""
    from app.core.net_safety import is_path_within

    rel_dir = _normalize_preview_rel_path(dir_path)
    eff_view = "planned" if str(view or "").strip().lower() == "planned" else "disk"
    keyword = str(q or "").strip().lower()
    eff_limit = max(10, min(500, int(limit or 100)))

    config = load_effective_strm_config(db)
    effective_mode = "independent" if str(config.get("strm_mode") or "auto") == "independent" else "auto"
    effective_layout = "flat" if str(config.get("strm_layout") or "account") == "flat" else "account"
    root_dir = str(config.get("strm_root_dir") or "/strm")
    root = Path(root_dir)
    configured_prefix = str(config.get("strm_prefix_url") or "").strip().rstrip("/")
    derived_prefix = configured_prefix or str(derive_request_prefix_url(request) or "").strip().rstrip("/")

    accounts = list_strm_source_accounts(db)
    cookie_missing_accounts = list_strm_cookie_missing_accounts(db)
    planned_tree, collisions = _build_planned_tree_for_preview(
        db,
        config=config,
        accounts=accounts,
        prefix_url=derived_prefix,
    )
    accounts_cache = _collect_accounts_cache_diagnostics(
        db,
        config=config,
        accounts=accounts,
        cookie_missing_accounts=cookie_missing_accounts,
    )
    if release_db:
        db.close()

    disk_strm_map, disk_scan_truncated = _scan_disk_strm_index(root)

    full_diff = _compute_diff_summary(
        planned_tree,
        disk_strm_map,
        collisions=collisions,
        disk_scan_truncated=disk_scan_truncated,
    )
    with _preview_diff_lock:
        _preview_diff_cache["summary"] = full_diff
        _preview_diff_cache["prefix"] = derived_prefix
        _preview_diff_cache["at"] = time.monotonic()

    directories: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    total_files_in_dir = 0
    truncated = False

    def _sync_state_for_strm(rel: str) -> tuple[str, str | None, str | None]:
        planned_u = planned_tree.get(rel)
        disk_info = disk_strm_map.get(rel)
        disk_u = disk_info["url"] if disk_info else None
        if planned_u is not None and disk_u is not None:
            return ("matched" if planned_u == disk_u else "pending_update"), planned_u, disk_u
        if planned_u is not None:
            return "pending_add", planned_u, None
        return "disk_only", None, disk_u

    def _prefix_matches(url: str) -> bool:
        if not url or not url.startswith(("http://", "https://")):
            return False
        if not configured_prefix:
            return True
        return url.startswith(f"{configured_prefix}/")

    if eff_view == "planned":
        if keyword:
            matched_items = [
                (rel, url)
                for rel, url in sorted(planned_tree.items())
                if keyword in rel.lower() or keyword in unquote(url).lower()
            ]
            total_files_in_dir = len(matched_items)
            truncated = total_files_in_dir > eff_limit
            for rel, planned_u in matched_items[:eff_limit]:
                state, _, disk_u = _sync_state_for_strm(rel)
                files.append(
                    {
                        "name": PurePosixPath(rel).name,
                        "rel_path": rel,
                        "kind": "strm",
                        "size": disk_strm_map[rel]["size"] if rel in disk_strm_map else None,
                        "mtime": _iso_mtime(disk_strm_map[rel]["mtime"]) if rel in disk_strm_map else None,
                        "url": planned_u,
                        "decoded_url": unquote(planned_u),
                        "planned_url": planned_u,
                        "disk_url": disk_u,
                        "route_tag": _extract_route_tag(planned_u),
                        "prefix_ok": _prefix_matches(planned_u),
                        "sync_state": state,
                        "previewable": rel in disk_strm_map,
                        "has_nfo": False,
                        "has_poster": False,
                        "has_mediainfo": False,
                    }
                )
        else:
            dir_stats: dict[str, dict[str, int]] = {}
            prefix_filter = f"{rel_dir}/" if rel_dir else ""
            direct_files: list[tuple[str, str]] = []
            for rel, planned_u in sorted(planned_tree.items()):
                if prefix_filter:
                    if not rel.startswith(prefix_filter):
                        continue
                    rest = rel[len(prefix_filter) :]
                else:
                    rest = rel
                if "/" in rest:
                    child_dir = rest.split("/", 1)[0]
                    st = dir_stats.setdefault(
                        child_dir,
                        {"strm_count": 0, "pending_add_count": 0, "pending_update_count": 0},
                    )
                    st["strm_count"] += 1
                    state, _, _ = _sync_state_for_strm(rel)
                    if state == "pending_add":
                        st["pending_add_count"] += 1
                    elif state == "pending_update":
                        st["pending_update_count"] += 1
                else:
                    direct_files.append((rel, planned_u))

            for dname in sorted(dir_stats.keys()):
                d_rel = f"{rel_dir}/{dname}" if rel_dir else dname
                st = dir_stats[dname]
                directories.append(
                    {
                        "name": dname,
                        "rel_path": d_rel,
                        "strm_count": st["strm_count"],
                        "child_count": st["strm_count"],
                        "pending_add_count": st["pending_add_count"],
                        "pending_update_count": st["pending_update_count"],
                    }
                )

            total_files_in_dir = len(direct_files)
            truncated = total_files_in_dir > eff_limit
            for rel, planned_u in direct_files[:eff_limit]:
                state, _, disk_u = _sync_state_for_strm(rel)
                files.append(
                    {
                        "name": PurePosixPath(rel).name,
                        "rel_path": rel,
                        "kind": "strm",
                        "size": disk_strm_map[rel]["size"] if rel in disk_strm_map else None,
                        "mtime": _iso_mtime(disk_strm_map[rel]["mtime"]) if rel in disk_strm_map else None,
                        "url": planned_u,
                        "decoded_url": unquote(planned_u),
                        "planned_url": planned_u,
                        "disk_url": disk_u,
                        "route_tag": _extract_route_tag(planned_u),
                        "prefix_ok": _prefix_matches(planned_u),
                        "sync_state": state,
                        "previewable": rel in disk_strm_map,
                        "has_nfo": False,
                        "has_poster": False,
                        "has_mediainfo": False,
                    }
                )
    else:
        # disk 视图
        if keyword:
            matched_disk = [
                (rel, info)
                for rel, info in sorted(disk_strm_map.items())
                if keyword in rel.lower() or keyword in unquote(info["url"]).lower()
            ]
            total_files_in_dir = len(matched_disk)
            truncated = total_files_in_dir > eff_limit
            for rel, info in matched_disk[:eff_limit]:
                state, planned_u, disk_u = _sync_state_for_strm(rel)
                url_val = disk_u or ""
                files.append(
                    {
                        "name": PurePosixPath(rel).name,
                        "rel_path": rel,
                        "kind": "strm",
                        "size": info["size"],
                        "mtime": _iso_mtime(info["mtime"]),
                        "url": url_val,
                        "decoded_url": unquote(url_val),
                        "planned_url": planned_u,
                        "disk_url": url_val,
                        "route_tag": _extract_route_tag(url_val),
                        "prefix_ok": _prefix_matches(url_val),
                        "sync_state": state,
                        "previewable": True,
                        "has_nfo": False,
                        "has_poster": False,
                        "has_mediainfo": False,
                    }
                )
        elif root.exists() and root.is_dir():
            resolved_root = root.resolve()
            target_dir = (resolved_root / rel_dir).resolve() if rel_dir else resolved_root
            if rel_dir and not is_path_within(target_dir, resolved_root, strict_child=True):
                raise ValueError("指定目录超出已配置的 STRM 根目录范围")
            if target_dir.exists() and target_dir.is_dir():
                # 预统计当前目录下各直接子目录包含的 .strm 及待变更数
                prefix_filter = f"{rel_dir}/" if rel_dir else ""
                sub_strm_counts: dict[str, dict[str, int]] = {}
                for rel in disk_strm_map:
                    if prefix_filter:
                        if not rel.startswith(prefix_filter):
                            continue
                        rest = rel[len(prefix_filter) :]
                    else:
                        rest = rel
                    if "/" in rest:
                        dname = rest.split("/", 1)[0]
                        st = sub_strm_counts.setdefault(
                            dname,
                            {"strm_count": 0, "pending_add_count": 0, "pending_update_count": 0},
                        )
                        st["strm_count"] += 1
                        state, _, _ = _sync_state_for_strm(rel)
                        if state == "pending_update":
                            st["pending_update_count"] += 1
                for rel in planned_tree:
                    if rel in disk_strm_map:
                        continue
                    if prefix_filter:
                        if not rel.startswith(prefix_filter):
                            continue
                        rest = rel[len(prefix_filter) :]
                    else:
                        rest = rel
                    if "/" in rest:
                        dname = rest.split("/", 1)[0]
                        st = sub_strm_counts.setdefault(
                            dname,
                            {"strm_count": 0, "pending_add_count": 0, "pending_update_count": 0},
                        )
                        st["pending_add_count"] += 1

                sidecar_flags, has_dir_poster = _collect_dir_sidecar_flags(target_dir)
                has_dir_nfo = "__DIR_NFO__" in sidecar_flags

                raw_dirs: list[os.DirEntry] = []
                raw_files: list[os.DirEntry] = []
                try:
                    for entry in sorted(os.scandir(target_dir), key=lambda e: e.name.lower()):
                        name = entry.name
                        if not name or name.startswith(".") or name == ".trash":
                            continue
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            raw_dirs.append(entry)
                        elif entry.is_file(follow_symlinks=False):
                            raw_files.append(entry)
                except OSError as exc:
                    logger.debug("列举 STRM 目录失败 dir=%s err=%s", target_dir, exc)

                for d_entry in raw_dirs:
                    d_rel = f"{rel_dir}/{d_entry.name}" if rel_dir else d_entry.name
                    st_info = sub_strm_counts.get(d_entry.name) or {}
                    child_cnt = 0
                    try:
                        child_cnt = sum(
                            1
                            for sub in os.scandir(d_entry.path)
                            if not sub.name.startswith(".") and sub.name != ".trash"
                        )
                    except OSError as exc:
                        logger.debug("统计子目录项数跳过 dir=%s err=%s", d_entry.path, exc)
                    directories.append(
                        {
                            "name": d_entry.name,
                            "rel_path": d_rel,
                            "strm_count": int(st_info.get("strm_count") or 0),
                            "child_count": child_cnt,
                            "pending_add_count": int(st_info.get("pending_add_count") or 0),
                            "pending_update_count": int(st_info.get("pending_update_count") or 0),
                        }
                    )

                # .strm 文件优先展示，其余侧车按名称排序
                raw_files.sort(key=lambda e: (0 if e.name.lower().endswith(".strm") else 1, e.name.lower()))
                total_files_in_dir = len(raw_files)
                truncated = total_files_in_dir > eff_limit
                for f_entry in raw_files[:eff_limit]:
                    f_rel = f"{rel_dir}/{f_entry.name}" if rel_dir else f_entry.name
                    kind = _classify_preview_file_kind(f_entry.name)
                    ext = Path(f_entry.name).suffix.lower()
                    try:
                        fst = f_entry.stat(follow_symlinks=False)
                        f_size = int(fst.st_size)
                        f_mtime = _iso_mtime(fst.st_mtime)
                    except OSError as exc:
                        logger.debug("读取文件元数据失败 path=%s err=%s", f_entry.path, exc)
                        f_size = None
                        f_mtime = None
                    if kind == "strm":
                        state, planned_u, disk_u = _sync_state_for_strm(f_rel)
                        if disk_u is None:
                            try:
                                raw_t = Path(f_entry.path).read_text(encoding="utf-8", errors="replace")
                                disk_u = (raw_t.splitlines() or [""])[0].strip()
                            except OSError as exc:
                                logger.debug("读取 .strm 首行失败 path=%s err=%s", f_entry.path, exc)
                                disk_u = ""
                        stem_low = Path(f_entry.name).stem.lower()
                        files.append(
                            {
                                "name": f_entry.name,
                                "rel_path": f_rel,
                                "kind": "strm",
                                "size": f_size,
                                "mtime": f_mtime,
                                "url": disk_u,
                                "decoded_url": unquote(disk_u),
                                "planned_url": planned_u,
                                "disk_url": disk_u,
                                "route_tag": _extract_route_tag(disk_u),
                                "prefix_ok": _prefix_matches(disk_u),
                                "sync_state": state,
                                "previewable": True,
                                "has_nfo": has_dir_nfo or f"nfo:{stem_low}" in sidecar_flags,
                                "has_poster": has_dir_poster,
                                "has_mediainfo": f"mi:{stem_low}" in sidecar_flags,
                            }
                        )
                    else:
                        files.append(
                            {
                                "name": f_entry.name,
                                "rel_path": f_rel,
                                "kind": kind,
                                "size": f_size,
                                "mtime": f_mtime,
                                "url": None,
                                "decoded_url": None,
                                "planned_url": None,
                                "disk_url": None,
                                "route_tag": "",
                                "prefix_ok": True,
                                "sync_state": "sidecar",
                                "previewable": ext in _PREVIEW_TEXT_EXTS,
                                "has_nfo": False,
                                "has_poster": False,
                                "has_mediainfo": False,
                            }
                        )

    return {
        "view": eff_view,
        "dir_path": rel_dir,
        "q": str(q or "").strip(),
        "breadcrumbs": _build_breadcrumbs(rel_dir),
        "config_snapshot": {
            "strm_enabled": bool(config.get("strm_enabled")),
            "strm_mode": effective_mode,
            "strm_layout": effective_layout,
            "strm_root_dir": root_dir,
            "root_exists": root.exists() and root.is_dir(),
            "strm_prefix_url": configured_prefix,
            "effective_prefix_url": derived_prefix,
            "prefix_ready": bool(configured_prefix),
            "dl2_strm_drives": sorted(_effective_dl2_strm_drives(config.get("dl2_strm_drives"))),
            "strm_source_priority": str(config.get("strm_source_priority") or "video_first"),
            "strm_include_cas_root_dir": bool(config.get("strm_include_cas_root_dir")),
        },
        "diff_summary": {**full_diff, "computed": True, "computing": False},
        "accounts_cache": accounts_cache,
        "directories": directories,
        "files": files,
        "total_files_in_dir": total_files_in_dir,
        "truncated": truncated,
    }


def preview_strm_file(
    db: Session,
    *,
    request: Request | None = None,
    rel_path: str,
) -> dict[str, Any]:
    """只读查看 STRM 目录下单个文本文件（.strm / .nfo / -mediainfo.json / 字幕）详情与伴随侧车。"""
    from app.core.errors import bad_request, not_found
    from app.core.net_safety import is_path_within

    try:
        clean_rel = _normalize_preview_rel_path(rel_path)
    except ValueError as exc:
        raise bad_request("STRM_ROOT_OUT_OF_BOUNDS", str(exc)) from exc
    if not clean_rel:
        raise bad_request("STRM_ROOT_OUT_OF_BOUNDS", "请指定有效的文件相对路径")

    config = load_effective_strm_config(db)
    root_dir = str(config.get("strm_root_dir") or "/strm")
    root = Path(root_dir).resolve()
    rel_parts = [p for p in clean_rel.split("/") if p]
    if any(p.startswith(".") for p in rel_parts):
        raise bad_request("STRM_PREVIEW_UNSUPPORTED_FILE", "隐藏文件或隐藏目录不支持在线预览")
    raw_target = root.joinpath(*rel_parts)
    # 须在 resolve() 之前检查路径及其父级是否包含符号链接，防止软链逃逸或死代码判断
    probe_cur = root
    for seg in rel_parts:
        probe_cur = probe_cur / seg
        if probe_cur.is_symlink():
            raise bad_request("STRM_ROOT_OUT_OF_BOUNDS", "不允许预览符号链接路径")
    target = raw_target.resolve()
    if not is_path_within(target, root, strict_child=True):
        raise bad_request("STRM_ROOT_OUT_OF_BOUNDS", "指定文件超出已配置的 STRM 根目录范围")
    if not target.exists() or not target.is_file():
        raise not_found("STRM_PREVIEW_FILE_NOT_FOUND", f"文件不存在：{clean_rel}")

    ext = target.suffix.lower()
    if ext not in _PREVIEW_TEXT_EXTS:
        raise bad_request("STRM_PREVIEW_UNSUPPORTED_FILE", f"不支持预览该类型文件（{ext or '无后缀'}）")

    st = target.stat()
    with target.open("rb") as fh:
        raw_bytes = fh.read(_PREVIEW_MAX_FILE_BYTES)
    truncated = st.st_size > _PREVIEW_MAX_FILE_BYTES
    content = raw_bytes.decode("utf-8", errors="replace")

    configured_prefix = str(config.get("strm_prefix_url") or "").strip().rstrip("/")
    derived_prefix = configured_prefix or str(derive_request_prefix_url(request) or "").strip().rstrip("/")

    strm_url: str | None = None
    decoded_url: str | None = None
    route_tag = ""
    prefix_ok = True
    planned_url: str | None = None
    sync_state = "sidecar"

    if ext == ".strm":
        first_line = (content.splitlines() or [""])[0].strip()
        strm_url = first_line
        decoded_url = unquote(first_line)
        route_tag = _extract_route_tag(first_line)
        prefix_ok = bool(first_line.startswith(("http://", "https://"))) and (
            not configured_prefix or first_line.startswith(f"{configured_prefix}/")
        )
        accounts = list_strm_source_accounts(db)
        planned_tree, _ = _build_planned_tree_for_preview(
            db,
            config=config,
            accounts=accounts,
            prefix_url=derived_prefix,
        )
        planned_url = planned_tree.get(clean_rel)
        if planned_url is None:
            sync_state = "disk_only"
        elif planned_url == first_line:
            sync_state = "matched"
        else:
            sync_state = "pending_update"

    siblings: list[dict[str, Any]] = []
    parent_rel = str(PurePosixPath(clean_rel).parent)
    if parent_rel == ".":
        parent_rel = ""
    try:
        for entry in sorted(os.scandir(target.parent), key=lambda e: e.name.lower()):
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            sib_rel = f"{parent_rel}/{entry.name}" if parent_rel else entry.name
            sib_ext = Path(entry.name).suffix.lower()
            try:
                sib_size = int(entry.stat(follow_symlinks=False).st_size)
            except OSError as exc:
                logger.debug("读取侧车文件大小失败 path=%s err=%s", entry.path, exc)
                sib_size = None
            siblings.append(
                {
                    "name": entry.name,
                    "rel_path": sib_rel,
                    "kind": _classify_preview_file_kind(entry.name),
                    "size": sib_size,
                    "previewable": sib_ext in _PREVIEW_TEXT_EXTS,
                    "is_current": sib_rel == clean_rel,
                }
            )
            if len(siblings) >= 40:
                break
    except OSError as exc:
        logger.debug("列举同目录侧车文件失败 dir=%s err=%s", target.parent, exc)

    return {
        "rel_path": clean_rel,
        "name": target.name,
        "kind": _classify_preview_file_kind(target.name),
        "ext": ext,
        "size": int(st.st_size),
        "mtime": _iso_mtime(st.st_mtime),
        "truncated": truncated,
        "content": content,
        "strm_url": strm_url,
        "decoded_url": decoded_url,
        "route_tag": route_tag,
        "configured_prefix": configured_prefix,
        "prefix_ok": prefix_ok,
        "planned_url": planned_url,
        "sync_state": sync_state,
        "siblings": siblings,
    }


# =============================================================================
# 后台异步 STRM 全量/增量同步任务管理器（支持大库进度条、手动安全暂停与断点续扫）
# =============================================================================

_STRM_SYNC_JOBS_LOCK = threading.Lock()
_STRM_SYNC_JOBS: dict[str, dict[str, Any]] = {}
_STRM_SYNC_CANCEL_EVENTS: dict[str, threading.Event] = {}
_STRM_SYNC_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="strm-sync-job")
_MAX_RETAINED_STRM_SYNC_JOBS = 20


def shutdown_strm_sync_executor(*, wait: bool = False) -> None:
    """服务退出时优雅关闭 STRM 后台同步线程池并通知运行中任务取消。"""
    with _STRM_SYNC_JOBS_LOCK:
        for ev in _STRM_SYNC_CANCEL_EVENTS.values():
            ev.set()
    _STRM_SYNC_EXECUTOR.shutdown(wait=wait, cancel_futures=True)


def _now_utc_z() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _prune_old_strm_sync_jobs_locked() -> None:
    if len(_STRM_SYNC_JOBS) <= _MAX_RETAINED_STRM_SYNC_JOBS:
        return
    finished = [
        (jid, float(item.get("_started_mono") or 0.0))
        for jid, item in _STRM_SYNC_JOBS.items()
        if item.get("finished")
    ]
    finished.sort(key=lambda pair: pair[1])
    for jid, _ in finished[: max(0, len(_STRM_SYNC_JOBS) - _MAX_RETAINED_STRM_SYNC_JOBS)]:
        _STRM_SYNC_JOBS.pop(jid, None)
        _STRM_SYNC_CANCEL_EVENTS.pop(jid, None)


def _public_strm_sync_job(job: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    started_mono = float(job.get("_started_mono") or 0.0)
    finished_mono = float(job.get("_finished_mono") or 0.0)
    if started_mono > 0:
        end_mono = finished_mono if finished_mono > 0 else time.monotonic()
        out["elapsed_sec"] = round(max(0.0, end_mono - started_mono), 1)
    else:
        out["elapsed_sec"] = 0.0
    return out


def _update_strm_sync_job(job_id: str, **updates: Any) -> None:
    with _STRM_SYNC_JOBS_LOCK:
        job = _STRM_SYNC_JOBS.get(job_id)
        if not job:
            return
        job.update(updates)
        job["updated_at"] = _now_utc_z()
        if updates.get("finished") and not job.get("_finished_mono"):
            job["_finished_mono"] = time.monotonic()


def list_strm_scan_checkpoints(db: Session) -> list[dict[str, Any]]:
    """汇总全部启用网盘账号尚未完成的扫盘断点，供前端展示「从断点继续」横幅。"""
    from app.services.drive_account_lsdir_static_state import get_lsdir_checkpoint_summary

    items: list[dict[str, Any]] = []
    for acc in list_strm_source_accounts(db):
        cp = get_lsdir_checkpoint_summary(int(acc.id), str(acc.drive_type or ""))
        if cp:
            cp["account_name"] = str(acc.name or f"#{acc.id}")
            items.append(cp)
    return items


def get_strm_sync_job(job_id: str) -> dict[str, Any]:
    with _STRM_SYNC_JOBS_LOCK:
        job = _STRM_SYNC_JOBS.get(str(job_id or "").strip())
        if not job:
            return {"ok": False, "found": False, "job_id": str(job_id or ""), "message": "同步任务不存在或已过期"}
        return {"ok": True, "found": True, **_public_strm_sync_job(job)}


def get_active_strm_sync_job(db: Session) -> dict[str, Any]:
    """返回当前正在运行或最近一次的后台 STRM 同步任务、可续扫断点列表及已启用账号清单。"""
    active: dict[str, Any] | None = None
    latest: dict[str, Any] | None = None
    with _STRM_SYNC_JOBS_LOCK:
        ordered = sorted(
            _STRM_SYNC_JOBS.values(),
            key=lambda it: float(it.get("_started_mono") or 0.0),
            reverse=True,
        )
        for item in ordered:
            if not item.get("finished"):
                active = _public_strm_sync_job(item)
                break
        if ordered:
            latest = _public_strm_sync_job(ordered[0])

    accounts_meta = [
        {
            "id": int(a.id),
            "name": str(a.name or f"#{a.id}"),
            "drive_type": str(a.drive_type or ""),
        }
        for a in list_strm_source_accounts(db)
    ]
    return {
        "ok": True,
        "active_job": active,
        "latest_job": latest,
        "checkpoints": list_strm_scan_checkpoints(db),
        "accounts": accounts_meta,
    }


def pause_strm_sync_job(job_id: str) -> dict[str, Any]:
    """安全暂停运行中的 STRM 同步任务：通知扫盘线程立即落盘断点并优雅中止。"""
    from app.services.drive_account_lsdir_scan import request_account_scan_pause

    jid = str(job_id or "").strip()
    with _STRM_SYNC_JOBS_LOCK:
        job = _STRM_SYNC_JOBS.get(jid)
        ev = _STRM_SYNC_CANCEL_EVENTS.get(jid)
        if not job or ev is None:
            return {"ok": False, "found": False, "job_id": jid, "message": "同步任务不存在或已结束"}
        if job.get("finished"):
            return {"ok": True, "already_finished": True, **_public_strm_sync_job(job)}
        ev.set()
        job["pause_requested"] = True
        job["message"] = "正在安全暂停并保存当前扫盘断点，请稍候..."
        job["updated_at"] = _now_utc_z()
        target_account_ids = list(job.get("account_ids") or [])
        snap = _public_strm_sync_job(job)

    for aid in target_account_ids:
        try:
            request_account_scan_pause(int(aid))
        except Exception as exc:
            logger.debug("request_account_scan_pause failed account_id=%s err=%s", aid, exc)
    return {"ok": True, **snap}


def submit_strm_sync_job(
    db: Session,
    *,
    request: Request | None = None,
    mode: str = "full",
    account_ids: list[int] | None = None,
    dry_run: bool = False,
    prune_orphans: bool = False,
    refresh_first: bool = True,
    include_staging: bool = False,
    request_interval_sec: float | None = None,
    max_concurrency: int | None = None,
    skip_static_if_cached: bool | None = None,
    trigger: str = "manual",
) -> dict[str, Any]:
    """提交后台异步 STRM 全量/增量同步任务（彻底避免大库 HTTP 超时，支持实时进度条与安全暂停续扫）。"""
    from app.db.session import SessionLocal

    sync_mode = "full" if str(mode or "").strip().lower() == "full" else "incremental"
    config = load_effective_strm_config(db)
    if not bool(config.get("strm_enabled")):
        return {
            "ok": False,
            "mode": sync_mode,
            "reason": "strm_disabled",
            "message": "STRM 未启用，请先开启「开启生成 STRM」并保存",
        }
    prefix_url = ensure_strm_prefix_url(db, request, persist_if_empty=True) or str(config.get("strm_prefix_url") or "").strip()
    if not prefix_url:
        return {
            "ok": False,
            "mode": sync_mode,
            "reason": "no_prefix_url",
            "message": "STRM 前缀 URL 为空，无法同步",
        }

    root_dir = str(config.get("strm_root_dir") or "/strm")
    root_lock_key = _strm_root_lock_key(root_dir)

    all_accounts = list_strm_source_accounts(db)
    if account_ids:
        id_set = {int(i) for i in account_ids}
        selected_ids = [int(a.id) for a in all_accounts if int(a.id) in id_set]
    else:
        selected_ids = [int(a.id) for a in all_accounts]

    eff_interval: float | None = None
    if request_interval_sec is not None:
        eff_interval = round(max(0.2, min(30.0, float(request_interval_sec))), 2)
    eff_concurrency = max(1, min(4, int(max_concurrency or 2)))

    job_id = uuid.uuid4().hex[:16]
    cancel_event = threading.Event()
    now_iso = _now_utc_z()
    job_record: dict[str, Any] = {
        "job_id": job_id,
        "root_lock_key": root_lock_key,
        "status": "running",
        "finished": False,
        "paused": False,
        "pause_requested": False,
        "mode": sync_mode,
        "dry_run": bool(dry_run),
        "prune_orphans": bool(prune_orphans) if sync_mode == "full" else False,
        "refresh_first": bool(refresh_first),
        "account_ids": selected_ids,
        "request_interval_sec": eff_interval,
        "max_concurrency": eff_concurrency,
        "skip_static_if_cached": (sync_mode == "incremental") if skip_static_if_cached is None else bool(skip_static_if_cached),
        "stage": "init",
        "percent": 1,
        "accounts_total": len(selected_ids),
        "accounts_done": 0,
        "current_account": "",
        "current_path": "",
        "scanned_dirs": 0,
        "pending_dirs": 0,
        "cached_items": 0,
        "current_rps": 0.0,
        "rate_limited_events": 0,
        "resumed_from_checkpoint": False,
        "write_done": 0,
        "write_total": 0,
        "message": f"正在启动 STRM {'全量同步' if sync_mode == 'full' else '增量同步'}...",
        "error": None,
        "result": None,
        "started_at": now_iso,
        "updated_at": now_iso,
        "finished_at": None,
        "_started_mono": time.monotonic(),
        "_finished_mono": 0.0,
    }
    # 原子临界区：同一次持锁内完成运行态检查、根锁预占与作业登记，消除 TOCTOU
    with _STRM_SYNC_JOBS_LOCK:
        with _strm_sync_guard_lock:
            for existing in _STRM_SYNC_JOBS.values():
                if not existing.get("finished") and str(existing.get("root_lock_key") or root_lock_key) == root_lock_key:
                    return {
                        "ok": True,
                        "reused": True,
                        "async": True,
                        **_public_strm_sync_job(existing),
                    }
            if root_lock_key in _active_strm_sync_keys:
                return {
                    "ok": False,
                    "mode": sync_mode,
                    "reason": "sync_already_running",
                    "message": "已有 STRM 同步任务正在运行，请稍后再试",
                }
            _active_strm_sync_keys.add(root_lock_key)
            _STRM_SYNC_JOBS[job_id] = job_record
            _STRM_SYNC_CANCEL_EVENTS[job_id] = cancel_event
            _prune_old_strm_sync_jobs_locked()

    def _on_progress(payload: dict[str, Any]) -> None:
        if isinstance(payload, dict):
            _update_strm_sync_job(job_id, **payload)

    def _runner() -> None:
        try:
            with SessionLocal() as bg_db:
                res = run_strm_sync(
                    bg_db,
                    request=None,
                    mode=sync_mode,
                    account_ids=selected_ids or None,
                    dry_run=bool(dry_run),
                    prune_orphans=bool(prune_orphans),
                    refresh_first=bool(refresh_first),
                    include_staging=bool(include_staging),
                    trigger=trigger,
                    request_interval_sec=eff_interval,
                    max_concurrency=eff_concurrency,
                    skip_static_if_cached=skip_static_if_cached,
                    progress_cb=_on_progress,
                    cancel_event=cancel_event,
                    _lock_preacquired=True,
                )
                bg_db.commit()
            is_paused = bool(res.get("paused"))
            ok = bool(res.get("ok"))
            _update_strm_sync_job(
                job_id,
                status="paused" if is_paused else ("success" if ok else "failed"),
                finished=True,
                paused=is_paused,
                stage="paused" if is_paused else "done",
                percent=job_record.get("percent", 0) if is_paused else (100 if ok else job_record.get("percent", 0)),
                scanned_dirs=int(res.get("scanned_dirs", job_record.get("scanned_dirs", 0)) or 0),
                pending_dirs=int(res.get("pending_dirs", 0) or 0),
                cached_items=int(res.get("scanned_files", job_record.get("cached_items", 0)) or 0),
                message=str(res.get("message") or ("已暂停" if is_paused else ("同步完成" if ok else "同步失败"))),
                error=None if (ok or is_paused) else str(res.get("message") or "同步失败"),
                result=res,
                finished_at=_now_utc_z(),
            )
        except Exception as exc:
            logger.exception("async strm sync job failed job_id=%s", job_id)
            _update_strm_sync_job(
                job_id,
                status="failed",
                finished=True,
                stage="done",
                message=f"同步异常：{exc}",
                error=str(exc),
                finished_at=_now_utc_z(),
            )
        finally:
            with _strm_sync_guard_lock:
                _active_strm_sync_keys.discard(root_lock_key)

    try:
        _STRM_SYNC_EXECUTOR.submit(_runner)
    except Exception as exc:
        with _STRM_SYNC_JOBS_LOCK:
            with _strm_sync_guard_lock:
                _active_strm_sync_keys.discard(root_lock_key)
                _STRM_SYNC_JOBS.pop(job_id, None)
                _STRM_SYNC_CANCEL_EVENTS.pop(job_id, None)
        raise exc
    return {"ok": True, "async": True, **get_strm_sync_job(job_id)}
