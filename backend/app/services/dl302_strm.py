from __future__ import annotations

import hashlib
import json
import logging
import os
import posixpath
import re
import threading
import time
import uuid
import zipfile
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlparse, urlsplit, urlunsplit

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.strm_sync_state import StrmSyncState
from app.services.dl302_settings import (
    DL302_SUPPORTED_DRIVE_TYPES,
    extract_dl302_strm_output_subdir,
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

# STAGING-B2 单一真相源：仅认本系统直链引擎生成的 /dl2/<drive>/ 与历史 /dl/<drive>/ 路由归属，
# 严禁将 OpenList (/d/)、CD2 (/static/http/)、CMS (/cms/)、外部 HTTP (/video/) 或本地路径误判为本系统孤儿。
_OWNED_STRM_ROUTE_PREFIXES: tuple[str, ...] = tuple(
    sorted(
        {
            f"{route.rstrip('/')}/"
            for route in (
                *_DL2_DRIVE_TYPE_ROUTE_MAP.values(),
                *_DRIVE_TYPE_ROUTE_MAP.values(),
                "/dl2/auto",
                "/dl2/cas",
                "/dl2/baidu",
                "/dl/auto",
            )
            if route
        }
    )
)
_MAX_UNMANAGED_STRM_PROBE_BYTES = 16384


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
_HASHES_PREFIX = ".dl302_strm_hashes_"
_MAX_COMPONENT_UTF8_BYTES = 240
_CONFIG_REBUILD_LOCK = threading.Lock()
_CONFIG_REBUILD_RUNNING = False
_CONFIG_REBUILD_PENDING = False


_SIDECAR_MULTI_SUFFIX_RE = re.compile(
    r"^(?P<stem>.+?)(?P<suffix>"
    r"-mediainfo\.json"
    r"|-(?:thumb|poster|fanart|backdrop|banner|landscape|clearlogo|clearart|logo|disc|cover)\.(?:jpe?g|png|webp|tbn)"
    r"|(?:\.[a-z0-9_-]{1,20})?\.(?:ass|ssa|srt|vtt|sub|idx|sup|lrc)"
    r"|\.(?:strm|nfo|jpe?g|png|webp|tbn)"
    r")$",
    re.IGNORECASE,
)


def _truncate_component_utf8(segment: str, *, max_bytes: int = _MAX_COMPONENT_UTF8_BYTES) -> str:
    """v2.50.0 (M-02): 按 UTF-8 字节长度安全截断超长目录/文件名（防 Linux Errno 36），
    保留 .strm/.nfo/多段字幕（.chs.ass 等）及海报后缀，并基于共享视频主干计算一致短哈希保证 Emby 挂靠。
    """
    raw = str(segment or "").strip()
    if not raw:
        return raw
    encoded = raw.encode("utf-8")
    if len(encoded) <= max_bytes:
        return raw
    m = _SIDECAR_MULTI_SUFFIX_RE.match(raw)
    if m and len(m.group("suffix").encode("utf-8")) <= 64:
        base = m.group("stem")
        suffix = m.group("suffix")
        digest = hashlib.sha1(base.encode("utf-8")).hexdigest()[:8]
        tail = f"_{digest}{suffix}"
        tail_bytes = len(tail.encode("utf-8"))
        # 统一预留固定后缀槽位（24 字节），确保同作品 .strm / .nfo / .chs.ass 等截断后共享完全一致的 stem
        uniform_budget = max_bytes - 9 - 24
        budget = max(16, min(max_bytes - tail_bytes, uniform_budget))
    else:
        base = raw
        suffix = ""
        digest = hashlib.sha1(encoded).hexdigest()[:8]
        tail = f"_{digest}"
        tail_bytes = len(tail.encode("utf-8"))
        budget = max(16, max_bytes - tail_bytes)
    prefix_bytes = base.encode("utf-8")[:budget]
    # 避免把多字节 UTF-8 字符从中间劈开
    safe_prefix = prefix_bytes.decode("utf-8", errors="ignore").rstrip(" ._-")
    if not safe_prefix:
        safe_prefix = "strm"
    return f"{safe_prefix}{tail}"


def _safe_strm_path_parts(clean_parts: list[str]) -> list[str]:
    return [_truncate_component_utf8(part) for part in clean_parts if part]


def _hash_strm_url(url_text: str) -> str:
    return hashlib.sha1(str(url_text or "").encode("utf-8")).hexdigest()[:12]


def _load_hashes_manifest(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        logger.debug("读取 STRM 哈希快照失败 path=%s err=%s", path, exc)
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if str(k).strip() and str(v).strip()}


def _iter_disk_strm_rel_paths(root: Path) -> set[str]:
    """使用 os.scandir 递归扫描 .strm 文件，替代慢速 Path.rglob。"""
    found: set[str] = set()
    root_str = str(root)
    stack: list[tuple[str, str]] = [(root_str, "")]
    while stack:
        cur_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    if name == ".trash" or name.startswith(".dl302_strm_"):
                        continue
                    rel = f"{rel_prefix}/{name}" if rel_prefix else name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append((entry.path, rel))
                        elif entry.is_file(follow_symlinks=False) and name.lower().endswith(".strm"):
                            found.add(rel)
                    except OSError as ent_exc:
                        logger.debug("scandir 条目跳过 path=%s err=%s", entry.path, ent_exc)
        except OSError as dir_exc:
            logger.warning("scandir 扫描目录失败 dir=%s err=%s", cur_dir, dir_exc)
    return found


def schedule_async_strm_rebuild(
    *,
    trigger: str = "config_update",
    persist_prefix_if_empty: bool = True,
) -> bool:
    """v2.46.1: 配置变更后异步单飞合并触发 STRM 重建，避免阻塞 PATCH /api/dl302/config 几十秒。"""
    global _CONFIG_REBUILD_RUNNING, _CONFIG_REBUILD_PENDING
    with _CONFIG_REBUILD_LOCK:
        if _CONFIG_REBUILD_RUNNING:
            _CONFIG_REBUILD_PENDING = True
            return False
        _CONFIG_REBUILD_RUNNING = True
        _CONFIG_REBUILD_PENDING = False

    def _run_loop() -> None:
        global _CONFIG_REBUILD_RUNNING, _CONFIG_REBUILD_PENDING
        from app.db.session import SessionLocal

        while True:
            try:
                with SessionLocal() as bg_db:
                    res = rebuild_dl302_strm(
                        bg_db,
                        request=None,
                        trigger=trigger,
                        persist_prefix_if_empty=persist_prefix_if_empty,
                    )
                    bg_db.commit()
                    if not bool(res.get("ok")):
                        if str(res.get("reason") or "") == "strm_sync_running":
                            rk = _strm_root_lock_key(str(res.get("strm_root_dir") or "/strm"))
                            _queue_pending_rebuild_after_sync(
                                rk,
                                trigger=trigger,
                                persist_prefix_if_empty=persist_prefix_if_empty,
                            )
                        logger.warning("async dl302 strm rebuild skipped trigger=%s msg=%s", trigger, res.get("message"))
            except Exception:
                logger.exception("async dl302 strm rebuild failed trigger=%s", trigger)
            with _CONFIG_REBUILD_LOCK:
                if _CONFIG_REBUILD_PENDING:
                    _CONFIG_REBUILD_PENDING = False
                    continue
                _CONFIG_REBUILD_RUNNING = False
                return

    from app.services.dl302_strm_parts.jobs import _STRM_SYNC_EXECUTOR

    _STRM_SYNC_EXECUTOR.submit(_run_loop)
    return True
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


def iter_cached_media_entries_with_size_batched(
    db: Session,
    account_id: int,
    media_base_path: str,
    *,
    allowed_exts: set[str] | None = None,
    since: datetime | None = None,
    batch_size: int = _STREAM_MEDIA_BATCH_SIZE,
    max_items: int | None = None,
):
    """v2.50.0 (B-01/M-04): PB 级大库游标分页流式读取媒体缓存，投影 (id, full_path, fid, pick_code, size) 五列。"""
    base = _normalize_posix_dir(media_base_path)
    eff_batch = max(200, min(20000, int(batch_size or _STREAM_MEDIA_BATCH_SIZE)))
    since_naive = None
    if since is not None:
        since_naive = since.astimezone(timezone.utc).replace(tzinfo=None) if since.tzinfo else since
    last_id = 0
    yielded = 0
    while True:
        stmt = select(
            DriveAccountLsdirCache.id,
            DriveAccountLsdirCache.full_path,
            DriveAccountLsdirCache.fid,
            DriveAccountLsdirCache.pick_code,
            DriveAccountLsdirCache.size,
        ).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.is_dir.is_(False),
            DriveAccountLsdirCache.id > last_id,
        )
        if base != "/":
            escaped_base = base.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            stmt = stmt.where(
                (DriveAccountLsdirCache.full_path == base)
                | (DriveAccountLsdirCache.full_path.like(f"{escaped_base}/%", escape="\\"))
            )
        if since_naive is not None:
            stmt = stmt.where(DriveAccountLsdirCache.scanned_at >= since_naive)
        stmt = stmt.order_by(DriveAccountLsdirCache.id.asc()).limit(eff_batch)
        rows = db.execute(stmt).all()
        if not rows:
            break
        for row_id, full_path, fid_val, pick_code_val, size_val in rows:
            last_id = int(row_id or 0)
            fp = str(full_path or "")
            if not _is_allowed_media_file_path(fp, allowed_exts):
                continue
            yield (
                fp,
                str(fid_val or "").strip(),
                str(pick_code_val or "").strip(),
                max(0, int(size_val or 0)),
            )
            yielded += 1
            if max_items is not None and yielded >= max_items:
                return
        if len(rows) < eff_batch:
            break


def iter_cached_media_entries_batched(
    db: Session,
    account_id: int,
    media_base_path: str,
    *,
    allowed_exts: set[str] | None = None,
    since: datetime | None = None,
    batch_size: int = _STREAM_MEDIA_BATCH_SIZE,
    max_items: int | None = None,
):
    """v2.47.0: PB 级大库游标分页流式读取媒体缓存，投影 (full_path, fid, pick_code) 三元组（向后兼容）。"""
    for fp, fid_val, pc_val, _sz in iter_cached_media_entries_with_size_batched(
        db,
        account_id,
        media_base_path,
        allowed_exts=allowed_exts,
        since=since,
        batch_size=batch_size,
        max_items=max_items,
    ):
        yield (fp, fid_val, pc_val)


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
    """PB 级大库游标分页流式读取媒体缓存路径（向后兼容包装）。"""
    for fp, _fid, _pc in iter_cached_media_entries_batched(
        db,
        account_id,
        media_base_path,
        allowed_exts=allowed_exts,
        since=since,
        batch_size=batch_size,
        max_items=max_items,
    ):
        yield fp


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
        from app.services.drive_account_lsdir_cache import _escape_like

        esc_base = _escape_like(base)
        stmt = stmt.where(
            (DriveAccountLsdirCache.full_path == base)
            | (DriveAccountLsdirCache.full_path.like(f"{esc_base}/%", escape="\\"))
        )
    if since is not None:
        since_naive = since.astimezone(timezone.utc).replace(tzinfo=None) if since.tzinfo else since
        stmt = stmt.where(DriveAccountLsdirCache.scanned_at >= since_naive)
    stmt = stmt.order_by(DriveAccountLsdirCache.full_path.asc())
    rows = db.execute(stmt).scalars().all()
    return [row for row in rows if _is_allowed_media_file_path(str(getattr(row, "full_path", "") or ""), allowed_exts)]


_ANCHOR_SKIP_DRIVE_TYPES = frozenset({"baidu", "local"})
_ANCHOR_SAFE_RE = re.compile(r"^[A-Za-z0-9._:@~-]{1,128}$")


def _append_dl2_url_token(url: str, token: str | None) -> str:
    tok = str(token or "").strip()
    if not tok:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}token={quote(tok, safe='._~-')}"


def _append_strm_anchor_params(
    url: str,
    *,
    drive_type: str,
    fid: str | None,
    pick_code: str | None = None,
    account_id: int = 0,
    file_size: int = 0,
    url_token: str | None = None,
) -> str:
    """v2.50.0 (B-01/B-02/M-03/M-04): 为 ID 型网盘 `.strm` URL 附带 HMAC 签名锚点（?fid=&pc=&aid=&sz=&sig=），
    绑定 (drive, clean_path, aid, fid, pc, sz) 彻底杜绝越权 IDOR、缓存投毒、多号串号与 size=0 失配。
    """
    from urllib.parse import unquote as _unquote
    from app.services.dl2_redirect_parts.primitives import (
        _STRM_DL_RE,
        normalize_dl2_path,
        resolve_dl2_drive_key,
        sign_dl2_anchor,
    )

    dtype = str(drive_type or "").strip().lower()
    if dtype in _ANCHOR_SKIP_DRIVE_TYPES:
        return url
    fid_clean = str(fid or "").strip()
    if not fid_clean or fid_clean.startswith("/") or not _ANCHOR_SAFE_RE.match(fid_clean):
        return url
    dkey = resolve_dl2_drive_key(dtype)
    pc_clean = str(pick_code or "").strip() if dkey == "115" else ""
    if pc_clean and not _ANCHOR_SAFE_RE.match(pc_clean):
        pc_clean = ""
    aid_i = max(0, int(account_id or 0))
    sz_i = max(0, int(file_size or 0))
    parts = urlsplit(url)
    m = _STRM_DL_RE.search(parts.path)
    if not m:
        return url
    route_drive = m.group(1).strip().lower()
    route_clean_path = normalize_dl2_path(_unquote(m.group(2)), decode=False)
    # 若调用方未显式传 url_token，尝试从原 URL 的 ?token= 提取确保签名口径一致
    eff_token = str(url_token or "").strip()
    orig_pairs = parse_qsl(parts.query, keep_blank_values=True)
    if not eff_token:
        for k, v in orig_pairs:
            if k == "token" and str(v or "").strip():
                eff_token = str(v).strip()
                break
    sig = sign_dl2_anchor(
        drive_key=route_drive or dkey,
        clean_path=route_clean_path,
        fid=fid_clean,
        pick_code=pc_clean,
        account_id=aid_i,
        file_size=sz_i,
        url_token=eff_token,
    )
    q_pairs = [(k, v) for k, v in orig_pairs if k not in {"fid", "pc", "aid", "sz", "sig"}]
    q_pairs.append(("fid", fid_clean))
    if pc_clean:
        q_pairs.append(("pc", pc_clean))
    if aid_i > 0:
        q_pairs.append(("aid", str(aid_i)))
    if sz_i > 0:
        q_pairs.append(("sz", str(sz_i)))
    q_pairs.append(("sig", sig))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q_pairs), parts.fragment))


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
    from app.services.dl302_strm_parts.streaming_writer import iter_strm_entries

    local_stats: dict[str, Any] = stats_out if stats_out is not None else {}
    tree: dict[str, str] = {}
    for output_key, strm_url in iter_strm_entries(
        db,
        accounts,
        prefix_url,
        config,
        mode="auto",
        since=since,
        include_staging=include_staging,
        stats_out=local_stats,
    ):
        if output_key not in tree:
            tree[output_key] = strm_url
    return tree, int(local_stats.get("skipped_accounts") or 0)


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
    from app.services.dl302_strm_parts.streaming_writer import iter_strm_entries

    local_stats: dict[str, Any] = stats_out if stats_out is not None else {}
    tree: dict[str, str] = {}
    for output_key, strm_url in iter_strm_entries(
        db,
        accounts,
        prefix_url,
        config,
        mode="independent",
        since=since,
        include_staging=include_staging,
        stats_out=local_stats,
    ):
        # M-19: 保留高优先级账号首次写入结果，与流式写盘器及 build_auto_strm_tree 一致
        if output_key not in tree:
            tree[output_key] = strm_url
    return (
        tree,
        int(local_stats.get("skipped_accounts") or 0),
        int(local_stats.get("collisions") or 0),
    )


_ORIG_BUILD_AUTO_STRM_TREE = build_auto_strm_tree
_ORIG_BUILD_INDEPENDENT_STRM_TREE = build_independent_strm_tree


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
    skip_post_hooks: bool = False,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    _invalidate_strm_derived_caches()
    config = load_effective_strm_config(db, mode=mode)
    effective_mode = str(config.get("strm_mode") or "auto")
    root_dir = str(config.get("strm_root_dir") or "/strm")
    pre_source_accounts = list_strm_source_accounts(db)
    has_ready_accounts = bool(
        pre_source_accounts and any(list_account_strm_sources(config, acc) for acc in pre_source_accounts)
    )
    pre_cookie_missing = list_strm_cookie_missing_accounts(db)
    # STAGING-B1 Fail-Closed：无任何已配置 STRM 扫描路径的启用网盘账号时（且非纯 TV 缺 Cookie 诊断场景），
    # 立即跳过重建，绝不带空树进入 _write_strm_files(..., prune_orphans=True) 误删外部 /strm 目录。
    if not has_ready_accounts and not pre_cookie_missing:
        logger.info(
            "STRM 重建已跳过：无已配置扫描路径的启用网盘账号 trigger=%s total_source_accounts=%s",
            trigger,
            len(pre_source_accounts),
        )
        return {
            "ok": False,
            "mode": effective_mode,
            "strm_root_dir": root_dir,
            "generated_files": 0,
            "total_files": 0,
            "generated_dirs": 0,
            "added_files": 0,
            "updated_files": 0,
            "removed_files": 0,
            "unchanged_files": 0,
            "skipped_accounts": len(pre_source_accounts),
            "reason": "no_scan_path",
            "message": "未检测到已配置 STRM 扫描路径的启用网盘账号，已跳过重写以保护存量目录",
        }
    effective_persist = bool(persist_prefix_if_empty and has_ready_accounts)
    prefix_url = ensure_strm_prefix_url(db, request, persist_if_empty=effective_persist) or str(config.get("strm_prefix_url") or "").strip()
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
    from app.services.cache_freshness_coordinator import ensure_fresh
    from app.services.write_gate import write_gate

    # M-19 / P1-R4: 占用 _active_strm_sync_keys 并等待在途增量 O(1) 写盘收尾，杜绝竞写清单/哈希
    lock_key = _strm_root_lock_key(root_dir)
    if not _acquire_strm_root_lock(lock_key):
        return {
            "ok": False,
            "mode": effective_mode,
            "strm_root_dir": root_dir,
            "generated_files": 0,
            "total_files": 0,
            "generated_dirs": 0,
            "skipped_accounts": 0,
            "reason": "strm_sync_running",
            "message": "当前 STRM 目录正在执行同步或对账，已跳过本次重建以避免清单竞态",
        }

    try:
        # P1-3 (M-10) & P1-1 (B-02): 先在 write_gate 之外执行网盘缓存新鲜度保障，避免持重型写锁跨网盘网络 I/O；
        # 独立会话刷完缓存后立即 rollback + expire_all，确保 MySQL 事务读到最新 lsdir_cache 快照
        pre_accounts = list_strm_source_accounts(db)
        for acc in pre_accounts:
            if list_account_strm_sources(config, acc):
                ensure_fresh(db, acc, "/", intent="strm_sync")
        db.rollback()
        db.expire_all()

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
            from app.services.dl302_strm_parts.streaming_writer import (
                estimate_strm_candidate_count,
                iter_strm_entries,
            )

            accounts = list_strm_source_accounts(db)
            cookie_missing_accounts = list_strm_cookie_missing_accounts(db)
            effective_mode = "independent" if effective_mode == "independent" else "auto"

            # v2.41.4 P0-1: 预收集失活/缺 Cookie 账号名；空缓存账号在流式遍历结束后、删孤儿前合并判定
            strm_drive_types = tuple(DL302_SUPPORTED_DRIVE_TYPES) + ("123pan", "aliyun")
            inactive_enabled_accounts = [
                acc
                for acc in db.execute(
                    select(DriveAccount).where(
                        DriveAccount.enabled.is_(True),
                        DriveAccount.runtime_status != "active",
                        DriveAccount.drive_type.in_(strm_drive_types),
                    )
                )
                .scalars()
                .all()
                if list_account_strm_sources(config, acc)
            ]
            base_protected_names: set[str] = set()
            for acc in inactive_enabled_accounts:
                nm = str(getattr(acc, "name", "") or "").strip()
                if nm:
                    base_protected_names.add(nm)
            for item in cookie_missing_accounts:
                nm = str(item.get("name") or "").strip()
                if nm:
                    base_protected_names.add(nm)

            tree_stats: dict[str, Any] = {}
            use_streaming = (
                (effective_mode == "independent" and build_independent_strm_tree is _ORIG_BUILD_INDEPENDENT_STRM_TREE)
                or (effective_mode == "auto" and build_auto_strm_tree is _ORIG_BUILD_AUTO_STRM_TREE)
            )
            stream_entries: Iterable[tuple[str, str]] | None = None
            legacy_tree: dict[str, str] | None = None
            estimated_total: int | None = None
            path_skipped_accounts = 0
            collisions = 0

            if use_streaming:
                estimated_total = estimate_strm_candidate_count(db, accounts)
                # R2-65: 落盘写 .strm 文件前先提交/释放当前写事务，杜绝磁盘 I/O 期间持有 SQLite 写锁
                try:
                    db.commit()
                except Exception as commit_exc:
                    logger.debug("STRM 重建流式写前提交事务回退 err=%s", commit_exc)
                    db.rollback()
                stream_entries = iter_strm_entries(
                    db,
                    accounts,
                    prefix_url,
                    config,
                    mode=effective_mode,
                    stats_out=tree_stats,
                )
                hb.beat("write_files", progress=f"流式并发落盘（预估 {estimated_total} 文件）")
            else:
                if effective_mode == "independent":
                    legacy_tree, path_skipped_accounts, collisions = build_independent_strm_tree(
                        db, accounts, prefix_url, config, stats_out=tree_stats
                    )
                else:
                    legacy_tree, path_skipped_accounts = build_auto_strm_tree(
                        db, accounts, prefix_url, config, stats_out=tree_stats
                    )
                try:
                    db.commit()
                except Exception as commit_exc:
                    logger.debug("STRM 重建落盘前提交事务回退 err=%s", commit_exc)
                    db.rollback()
                estimated_total = len(legacy_tree)
                hb.beat("write_files", progress=f"{len(legacy_tree)} 文件")

            def _resolve_rebuild_prune_safety() -> tuple[bool, Any]:
                from app.services.drive_account_lsdir_scan import is_account_scan_running, scan_is_complete

                eff_prune = bool(prune_orphans)
                eff_pred = None
                if not eff_prune:
                    return False, None
                if not any(list_account_strm_sources(config, acc) for acc in accounts):
                    return False, None
                protected_account_names = set(base_protected_names)
                for item in list(tree_stats.get("empty_cache_accounts") or []):
                    nm = str(item.get("name") or "").strip()
                    if nm:
                        protected_account_names.add(nm)
                # B-09: 活跃账号若正在扫盘或扫描未完整结束（含 115 扁平断点暂停），严禁误删其已有 .strm；
                # 未配置默认媒体库/STRM 目录的纯播放号不参与 STRM 生成，不纳入阻塞保护集合
                for acc in accounts:
                    if not list_account_strm_sources(config, acc):
                        continue
                    aid = int(acc.id)
                    dt = str(getattr(acc, "drive_type", "") or "")
                    nm = str(getattr(acc, "name", "") or "").strip()
                    if not nm:
                        continue
                    if is_account_scan_running(aid) or not scan_is_complete(account_id=aid, drive_type=dt):
                        protected_account_names.add(nm)
                if not protected_account_names:
                    return True, None
                strm_layout = str(config.get("strm_layout") or "account").strip().lower()
                if effective_mode == "independent" and strm_layout == "account":
                    protected_prefixes = {
                        _sanitize_path_segment(nm) for nm in protected_account_names if _sanitize_path_segment(nm)
                    }

                    def _protect_unavailable_accounts(rel_candidate: str, _cand_path: Path) -> bool:
                        first_seg = str(rel_candidate or "").split("/", 1)[0]
                        return first_seg not in protected_prefixes

                    eff_pred = _protect_unavailable_accounts
                    logger.info(
                        "STRM 自动重建已启用跨账号孤儿保护（account 布局） trigger=%s protected_accounts=%s",
                        trigger,
                        sorted(protected_account_names),
                    )
                    return True, eff_pred
                logger.warning(
                    "STRM 自动重建检测到异常/空缓存账号（%s），当前布局(%s/%s)已降级为禁删保护防误删他账 .strm",
                    ",".join(sorted(protected_account_names)),
                    effective_mode,
                    strm_layout,
                )
                return False, None

            stats = _write_strm_files(
                root_dir=root_dir,
                mode=effective_mode,
                tree=legacy_tree,
                entries=stream_entries,
                prune_orphans=bool(prune_orphans),
                prefix_url=prefix_url,
                progress_cb=progress_cb,
                post_stream_safety_cb=_resolve_rebuild_prune_safety,
                heartbeat_cb=lambda done: hb.beat("write_files", progress=f"已处理 {done} 文件"),
                total_hint=estimated_total,
                streaming_mode=use_streaming,
            )
            if use_streaming:
                path_skipped_accounts = int(tree_stats.get("skipped_accounts") or 0)
                collisions = int(tree_stats.get("collisions") or 0)
            total_skipped = int(path_skipped_accounts) + len(cookie_missing_accounts)
    finally:
        _release_strm_root_lock(lock_key)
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
    rebuild_prune_downgraded_reason = stats.get("prune_downgraded_reason")
    rebuild_skipped_unmanaged_external = int(stats.get("skipped_unmanaged_external") or 0)
    if rebuild_prune_downgraded_reason == "first_sync_no_manifest":
        extra_parts.append("首次建立本地清单已禁删孤儿（保护外部/存量目录）")
    if rebuild_skipped_unmanaged_external > 0:
        extra_parts.append(f"已保护跳过 {rebuild_skipped_unmanaged_external} 个外部未纳管 .strm")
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
        "skipped_unmanaged_external": rebuild_skipped_unmanaged_external,
        "prune_downgraded_reason": rebuild_prune_downgraded_reason,
        "reason": reason,
        "cookie_missing_accounts": cookie_missing_accounts,
        "empty_cache_accounts": empty_cache_accounts,
        "account_breakdown": account_breakdown,
        "changed_dirs": list(stats.get("changed_dirs") or []),
        "removed_dirs": list(stats.get("removed_dirs") or []),
        "sidecar_dirty_dirs": list(stats.get("sidecar_dirty_dirs") or []),
        "changed_urls": list(stats.get("changed_urls") or []),
        "all_urls": list(stats.get("all_urls") or []),
        "write_workers": int(stats.get("write_workers") or 1),
        "write_duration_ms": int(stats.get("write_duration_ms") or 0),
        "write_rate_per_sec": float(stats.get("write_rate_per_sec") or 0.0),
        "streaming_mode": bool(stats.get("streaming_mode", True)),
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

    tls_state = getattr(_POST_HOOK_SUPPRESS_TLS, "state", None) or {}
    eff_skip_all = bool(skip_post_hooks or tls_state.get("skip_all"))
    eff_skip_nfo = bool(skip_async_nfo_backfill or eff_skip_all or tls_state.get("skip_nfo"))
    eff_skip_refresh = bool(eff_skip_all or tls_state.get("skip_refresh"))

    if not eff_skip_all:
        # R2-90 / v2.50.0 (M-07): 若同时开启伴随元数据镜像与改动目录，将 NFO 补齐串联在镜像之后避免双线程竞写同一 NFO/poster
        has_strm_writes = int(stats.get("added_files") or 0) > 0 or int(stats.get("updated_files") or 0) > 0
        defer_nfo_after_mirror = bool(
            (not eff_skip_nfo)
            and has_strm_writes
            and bool(config.get("strm_mirror_sidecars"))
            and bool(stats.get("changed_dirs"))
        )
        if (not eff_skip_nfo) and has_strm_writes and (not defer_nfo_after_mirror):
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
        # v2.50.0 P0: 统一投递至 PostIngestPipeline（Sidecar -> NFO -> 单次 Emby/Jellyfin 局部刷新 -> Prewarm）
        _dispatch_strm_phase3_post_hooks(
            config=config,
            root_dir=root_dir,
            stats=stats,
            trigger=f"rebuild:{trigger}",
            trigger_nfo_after_mirror=defer_nfo_after_mirror,
            skip_media_refresh=eff_skip_refresh,
        )
    return result_payload


def _dispatch_strm_phase3_post_hooks(
    *,
    config: dict[str, Any],
    root_dir: str,
    stats: dict[str, Any],
    trigger: str,
    trigger_nfo_after_mirror: bool = False,
    account_id: int | None = None,
    skip_media_refresh: bool = False,
    sidecar_full_library: bool = False,
    debounce_seconds: float | None = None,
) -> dict[str, bool]:
    """v2.50.0 P0 / v2.57.1: 将 STRM 落盘后的伴随镜像（全量支持全库补漏 / 增量仅补变动目录）、NFO、单次媒体库刷新与 302 预热统一并入 PostIngestPipeline。"""
    changed_dirs = list(stats.get("changed_dirs") or [])
    removed_dirs = list(stats.get("removed_dirs") or [])
    sidecar_dirs = list(stats.get("sidecar_dirty_dirs") or [])
    prewarm_urls = list(stats.get("prewarm_urls") or [])
    if not prewarm_urls:
        c_urls = list(stats.get("changed_urls") or [])
        c_set = set(c_urls)
        a_urls = list(stats.get("all_urls") or [])
        prewarm_urls = c_urls + [u for u in a_urls if u not in c_set]

    mirror_targets = sorted(set(changed_dirs) | set(sidecar_dirs))
    eff_full_sidecar = bool(sidecar_full_library) and bool(config.get("strm_mirror_sidecars"))
    want_mirror = bool(config.get("strm_mirror_sidecars")) and (bool(mirror_targets) or eff_full_sidecar)
    want_refresh = bool(config.get("strm_auto_refresh_media")) and (not skip_media_refresh) and bool(
        changed_dirs or removed_dirs or sidecar_dirs or eff_full_sidecar
    )
    want_nfo = bool(trigger_nfo_after_mirror)
    want_prewarm = bool(prewarm_urls)

    if not (want_mirror or want_refresh or want_nfo or want_prewarm):
        return {"sidecar_mirror_triggered": False, "media_refresh_triggered": False}

    try:
        from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

        res = post_ingest_pipeline.enqueue(
            PostIngestRequest(
                account_id=account_id,
                storage_kind="cloud",
                root_dir=root_dir,
                changed_dirs=changed_dirs,
                removed_dirs=removed_dirs,
                sidecar_dirty_dirs=sidecar_dirs,
                sidecar_full_library=eff_full_sidecar,
                prewarm_urls=prewarm_urls,
                trigger=trigger,
                debounce_seconds=debounce_seconds,
                want_strm=False,
                want_sidecar=want_mirror,
                want_nfo=want_nfo,
                want_media_refresh=want_refresh,
                want_cas=False,
                want_prewarm=want_prewarm,
            )
        )
        queued = bool((res or {}).get("queued"))
        return {
            "sidecar_mirror_triggered": queued and want_mirror,
            "media_refresh_triggered": queued and want_refresh,
        }
    except Exception as exc:
        logger.debug("dispatch post_ingest hooks skipped trigger=%s err=%s", trigger, exc)
        return {"sidecar_mirror_triggered": False, "media_refresh_triggered": False}


_auto_strm_rebuild_lock = threading.Lock()
_POST_HOOK_SUPPRESS_TLS = threading.local()


@contextmanager
def suppress_strm_post_hooks(
    *,
    skip_nfo: bool = False,
    skip_refresh: bool = False,
    skip_all: bool = False,
) -> Iterator[None]:
    """线程局部抑制 STRM 重建后自动派发异步 NFO/刷新钩子（供 media_post.pipeline 等同步串联调用防双刷）。"""
    prev = getattr(_POST_HOOK_SUPPRESS_TLS, "state", None)
    cur = {
        "skip_nfo": bool(skip_nfo or skip_all or (prev or {}).get("skip_nfo")),
        "skip_refresh": bool(skip_refresh or skip_all or (prev or {}).get("skip_refresh")),
        "skip_all": bool(skip_all or (prev or {}).get("skip_all")),
    }
    _POST_HOOK_SUPPRESS_TLS.state = cur
    try:
        yield
    finally:
        _POST_HOOK_SUPPRESS_TLS.state = prev


def maybe_auto_generate_dl302_strm(
    db: Session,
    *,
    source: str,
    prune_orphans: bool = True,
    skip_async_nfo_backfill: bool = False,
    skip_post_hooks: bool = False,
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
                skip_post_hooks=bool(skip_post_hooks),
            )
            try:
                db.commit()
            except Exception:
                db.rollback()
            return res
    finally:
        _auto_strm_rebuild_lock.release()


def cleanup_dl302_strm_outputs(*, root_dir: str, mode: str) -> dict[str, Any]:
    """P1-R4 (M-19): 清理存量 .strm、manifest 与 hashes 快照，纳入 _active_strm_sync_keys 互斥并失效摘要缓存。"""
    norm_mode = _normalize_strm_mode(mode)
    lock_key = _strm_root_lock_key(root_dir)
    if not _acquire_strm_root_lock(lock_key):
        return {
            "ok": False,
            "reason": "strm_sync_running",
            "removed_files": 0,
            "message": "当前 STRM 目录正在执行同步或重建，已跳过清理以避免并发竞态",
        }
    try:
        root = Path(str(root_dir or "").strip() or "/strm")
        manifest_path = root / f"{_MANIFEST_PREFIX}{norm_mode}.json"
        hashes_path = root / f"{_HASHES_PREFIX}{norm_mode}.json"
        previous_files = _load_manifest(manifest_path)
        removed_files = 0
        for relative_strm_path in previous_files:
            if _delete_managed_file(root, relative_strm_path):
                removed_files += 1
        for meta_path in (manifest_path, hashes_path):
            try:
                if meta_path.exists() or meta_path.is_symlink():
                    meta_path.unlink()
            except OSError as exc:
                logger.debug("删除 STRM 元数据文件失败 path=%s err=%s", meta_path, exc)
        with _MANIFEST_SUMMARY_LOCK:
            _MANIFEST_SUMMARY_CACHE.pop(str(manifest_path), None)
        return {
            "ok": True,
            "removed_files": removed_files,
        }
    finally:
        _release_strm_root_lock(lock_key)


_MANIFEST_SUMMARY_LOCK = threading.Lock()
_MANIFEST_SUMMARY_CACHE: dict[str, tuple[int, int, int, int]] = {}


def _get_manifest_counts_cached(manifest_path: Path) -> tuple[int, int]:
    """v2.46.2: 按 (path, mtime_ns, size) 缓存 manifest 汇总，避免 GET /api/dl302/config 反复解析数 MB JSON。"""
    key = str(manifest_path)
    try:
        st = manifest_path.stat()
    except OSError:
        with _MANIFEST_SUMMARY_LOCK:
            _MANIFEST_SUMMARY_CACHE.pop(key, None)
        return 0, 0
    mtime_ns = int(st.st_mtime_ns)
    size = int(st.st_size)
    with _MANIFEST_SUMMARY_LOCK:
        cached = _MANIFEST_SUMMARY_CACHE.get(key)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return cached[2], cached[3]
    generated_files = _load_manifest(manifest_path)
    dir_set: set[str] = set()
    for rel in generated_files:
        parent = posixpath.dirname(str(rel or "").replace("\\", "/"))
        if parent and parent not in {".", "/"}:
            dir_set.add(parent)
    file_count = len(generated_files)
    dir_count = len(dir_set)
    with _MANIFEST_SUMMARY_LOCK:
        if len(_MANIFEST_SUMMARY_CACHE) > 32:
            _MANIFEST_SUMMARY_CACHE.clear()
        _MANIFEST_SUMMARY_CACHE[key] = (mtime_ns, size, file_count, dir_count)
    return file_count, dir_count


def get_dl302_strm_summary(db: Session, *, mode: str | None = None) -> dict[str, Any]:
    config = load_effective_strm_config(db, mode=mode)
    effective_mode = str(config.get("strm_mode") or "auto")
    root_dir = str(config.get("strm_root_dir") or "/strm")
    prefix_url = str(config.get("strm_prefix_url") or "").strip()
    accounts = list_strm_source_accounts(db)
    cookie_missing_accounts = list_strm_cookie_missing_accounts(db)
    path_ready_account_count = sum(1 for account in accounts if list_account_strm_sources(config, account))
    file_count, dir_count = _get_manifest_counts_cached(Path(root_dir) / f"{_MANIFEST_PREFIX}{effective_mode}.json")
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
        "generated_file_count": file_count,
        "generated_dir_count": dir_count,
    }


def _write_strm_files(
    *,
    root_dir: str,
    mode: str,
    tree: Mapping[str, str] | None = None,
    entries: Iterable[tuple[str, str]] | None = None,
    prune_orphans: bool = True,
    merge_manifest: bool = False,
    dry_run: bool = False,
    protected_keys: set[str] | None = None,
    prune_predicate: Any = None,
    prefix_url: str = "",
    progress_cb: Callable[[int, int, str], None] | None = None,
    heartbeat_cb: Callable[[int], None] | None = None,
    post_stream_safety_cb: Callable[[], tuple[bool, Any]] | None = None,
    cancel_event: threading.Event | None = None,
    total_hint: int | None = None,
    max_workers: int | None = None,
    chunk_size: int = 2000,
    streaming_mode: bool | None = None,
) -> dict[str, Any]:
    """委托流式分批 + 有界并发落盘引擎执行 `.strm` 差量生成、孤儿清理与原子清单提交。"""
    from app.services.dl302_strm_parts.streaming_writer import write_strm_files_streaming

    if entries is not None:
        eff_entries: Iterable[tuple[str, str]] = entries
        eff_streaming = True if streaming_mode is None else bool(streaming_mode)
        eff_hint = total_hint
    else:
        tree_map = tree or {}
        eff_entries = tree_map.items()
        eff_streaming = False if streaming_mode is None else bool(streaming_mode)
        eff_hint = len(tree_map) if total_hint is None else total_hint

    return write_strm_files_streaming(
        root_dir=root_dir,
        mode=mode,
        entries=eff_entries,
        prune_orphans=prune_orphans,
        merge_manifest=merge_manifest,
        dry_run=dry_run,
        protected_keys=protected_keys,
        prune_predicate=prune_predicate,
        prefix_url=prefix_url,
        progress_cb=progress_cb,
        heartbeat_cb=heartbeat_cb,
        post_stream_safety_cb=post_stream_safety_cb,
        cancel_event=cancel_event,
        total_hint=eff_hint,
        max_workers=max_workers,
        chunk_size=chunk_size,
        streaming_mode=eff_streaming,
    )


# ---------------------------------------------------------------- F-057: .strm 地址前缀审计与原地批量替换




# ---------------------------------------------------------------- F-060: STRM 显式全量/增量同步

_strm_sync_guard_lock = threading.Lock()
_strm_sync_guard_cond = threading.Condition(_strm_sync_guard_lock)
_active_strm_sync_keys: set[str] = set()
_active_incremental_roots: dict[str, int] = {}
_pending_rebuild_after_sync: dict[str, tuple[str, bool]] = {}


def _wait_incremental_drain_locked(lock_key: str, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + max(0.1, float(timeout))
    while _active_incremental_roots.get(lock_key, 0) > 0:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return False
        _strm_sync_guard_cond.wait(timeout=min(0.2, rem))
    return _active_incremental_roots.get(lock_key, 0) <= 0


def _acquire_strm_root_lock(lock_key: str, *, wait_incremental_sec: float = 5.0) -> bool:
    timed_out = False
    with _strm_sync_guard_cond:
        if lock_key in _active_strm_sync_keys:
            return False
        _active_strm_sync_keys.add(lock_key)
        if not _wait_incremental_drain_locked(lock_key, timeout=wait_incremental_sec):
            timed_out = True
    if timed_out:
        # P2-0.2 / P2-F1: 5s 内增量写盘仍未收尾时 Fail-Closed 释放锁，并清理/补派发等待期间入队的待补写任务
        _release_strm_root_lock(lock_key, dispatch_pending=True)
        return False
    return True


def _queue_pending_rebuild_after_sync(
    lock_key: str,
    *,
    trigger: str = "config_update",
    persist_prefix_if_empty: bool = True,
) -> bool:
    """P2-0.2: 仅在 lock_key 仍被同步持有时挂起补写；若锁已释放则立即补派发防 TOCTOU 丢唤醒。"""
    dispatch_now = False
    with _strm_sync_guard_cond:
        if lock_key in _active_strm_sync_keys:
            _pending_rebuild_after_sync[lock_key] = (
                str(trigger or "config_update"),
                bool(persist_prefix_if_empty),
            )
        else:
            dispatch_now = True
    if dispatch_now:
        try:
            schedule_async_strm_rebuild(
                trigger=f"{str(trigger or 'config_update')}:immediate",
                persist_prefix_if_empty=bool(persist_prefix_if_empty),
            )
        except Exception as exc:
            logger.warning("dispatch immediate pending strm rebuild failed root=%s err=%s", lock_key, exc)
        return False
    return True


def _release_strm_root_lock(lock_key: str, *, dispatch_pending: bool = True) -> None:
    pending_spec: tuple[str, bool] | None = None
    with _strm_sync_guard_cond:
        _active_strm_sync_keys.discard(lock_key)
        _strm_sync_guard_cond.notify_all()
        if dispatch_pending:
            pending_spec = _pending_rebuild_after_sync.pop(lock_key, None)
    if pending_spec is not None:
        trig, persist_flag = pending_spec
        try:
            schedule_async_strm_rebuild(trigger=f"{trig}:after_sync", persist_prefix_if_empty=persist_flag)
        except Exception as exc:
            logger.warning("dispatch pending strm rebuild after sync failed root=%s err=%s", lock_key, exc)


def _try_enter_incremental_strm_root(lock_key: str) -> bool:
    with _strm_sync_guard_cond:
        if lock_key in _active_strm_sync_keys:
            return False
        _active_incremental_roots[lock_key] = _active_incremental_roots.get(lock_key, 0) + 1
        return True


def _exit_incremental_strm_root(lock_key: str) -> None:
    with _strm_sync_guard_cond:
        cur = _active_incremental_roots.get(lock_key, 0) - 1
        if cur <= 0:
            _active_incremental_roots.pop(lock_key, None)
        else:
            _active_incremental_roots[lock_key] = cur
        _strm_sync_guard_cond.notify_all()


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
    """P1-R4: 统一按 Path.resolve() 规范化 STRM 根目录互斥锁键，消除 /strm 与 /strm/./ 失配。"""
    raw = str(root_dir or "/strm").strip() or "/strm"
    try:
        resolved = str(Path(raw).resolve()).replace("\\", "/")
    except OSError:
        resolved = posixpath.normpath(raw.replace("\\", "/"))
    return resolved.rstrip("/") or "/"


def _build_sync_integrity_report(
    *,
    dry_run: bool,
    candidate_total: int,
    generated_files: int,
    refresh_errors: list[str],
    refresh_failed_dirs: int,
    refresh_failed_dir_paths: list[str],
    refresh_recovered_failed_dirs: int,
    empty_cache_accounts: list[dict[str, Any]],
    skipped_os_errors: int = 0,
) -> dict[str, Any]:
    """v2.53.0 / M-19: 构建缓存与本地 .strm 完整性核验报告，纳入 skipped_os_errors 杜绝磁盘写失败伪绿。"""
    missing_count = max(0, int(candidate_total) - int(generated_files)) if not dry_run else 0
    os_err_cnt = max(0, int(skipped_os_errors or 0))
    is_complete = (
        not refresh_errors
        and int(refresh_failed_dirs or 0) == 0
        and not bool(empty_cache_accounts)
        and missing_count == 0
        and os_err_cnt == 0
    )
    return {
        "complete": is_complete,
        "expected_candidates": int(candidate_total),
        "generated_strm_files": int(generated_files),
        "missing_count": missing_count,
        "skipped_os_errors": os_err_cnt,
        "failed_dirs": int(refresh_failed_dirs or 0),
        "failed_dir_paths": list(refresh_failed_dir_paths[:50]),
        "recovered_failed_dirs": int(refresh_recovered_failed_dirs or 0),
        "refresh_errors": list(refresh_errors[:20]),
    }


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
    preview_prefix_url: str | None = None,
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
            "message": "STRM 已被环境变量 STRM_ENABLED=0 应急关闭",
        }
    root_dir = str(config.get("strm_root_dir") or "/strm")
    pre_all_accounts = list_strm_source_accounts(db)
    if account_ids:
        _pre_id_set = {int(i) for i in account_ids}
        pre_accounts = [a for a in pre_all_accounts if int(a.id) in _pre_id_set]
    else:
        pre_accounts = pre_all_accounts
    has_ready_accounts = bool(
        pre_accounts and any(list_account_strm_sources(config, acc, include_staging=bool(include_staging)) for acc in pre_accounts)
    )
    # M-03 / R-M1: 仅在非 dry_run 且存在已配置扫描路径的启用账号时才自动落盘 strm_prefix_url；
    # 后台异步 dry_run=True（_runner 无 HTTP request）或同步预演允许复用内存派生前缀而不写库。
    allow_persist_prefix = bool(has_ready_accounts and not dry_run)
    in_memory_prefix = (
        str(preview_prefix_url or "").strip().rstrip("/")
        if has_ready_accounts
        else ""
    )
    prefix_url = (
        ensure_strm_prefix_url(db, request, persist_if_empty=allow_persist_prefix)
        or str(config.get("strm_prefix_url") or "").strip()
        or in_memory_prefix
        or (derive_request_prefix_url(request) if (dry_run and has_ready_accounts) else "")
    )
    if not prefix_url:
        return {
            "ok": False,
            "mode": sync_mode,
            "reason": "no_prefix_url",
            "message": "STRM 前缀 URL 为空，无法同步",
        }

    lock_key = _strm_root_lock_key(root_dir)
    if not _lock_preacquired:
        if not _acquire_strm_root_lock(lock_key):
            return {
                "ok": False,
                "mode": sync_mode,
                "reason": "sync_already_running",
                "message": "已有 STRM 同步任务正在运行，请稍后再试",
            }
    else:
        with _strm_sync_guard_cond:
            drained = _wait_incremental_drain_locked(lock_key, timeout=5.0)
        if not drained:
            # P2-F1: _lock_preacquired=True 时统一由调用方（submit_strm_sync_job）负责唯一释放，避免双释/盗锁
            return {
                "ok": False,
                "mode": sync_mode,
                "reason": "incremental_ops_busy",
                "message": "当前 STRM 目录仍有增量写盘尚未收尾，请稍后再试",
            }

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
            all_configured_accounts = [
                a for a in all_accounts
                if list_account_strm_sources(config, a, include_staging=bool(include_staging))
            ]
            if account_ids:
                id_set = {int(i) for i in account_ids}
                selected_raw = [a for a in all_accounts if int(a.id) in id_set]
            else:
                selected_raw = list(all_accounts)
            accounts = [
                a for a in selected_raw
                if list_account_strm_sources(config, a, include_staging=bool(include_staging))
            ]
            skipped_unconfigured_accounts = [
                str(a.name or f"#{a.id}")
                for a in selected_raw
                if a not in accounts
            ]
            if selected_raw and not accounts:
                return {
                    "ok": False,
                    "mode": sync_mode,
                    "dry_run": bool(dry_run),
                    "reason": "no_scan_path",
                    "skipped_unconfigured_accounts": skipped_unconfigured_accounts,
                    "message": "所选网盘账号均未配置默认媒体库/STRM 扫描目录（纯播放号自动跳过，不会扫根目录），请先前往「网盘账号」配置扫描目录",
                }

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
            refresh_failed_dir_paths: list[str] = []
            refresh_recovered_failed_dirs = 0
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
                from app.services.drive_account_lsdir_cache import get_drive_account_lsdir_cache_subtree_stats
                from app.services.drive_account_lsdir_scan import (
                    DriveAccountLsdirScanBusyError,
                    extract_dl302_cache_base_paths,
                    extract_dl302_static_cache_base_path,
                    is_account_scan_running,
                    refresh_drive_account_lsdir_paths,
                )

                # v2.46.2 / v2.51.0 / v2.57.4: 预提取纯值账号快照（仅含已配置有效 STRM 扫描目录的账号，绝不回退扫根目录 /）
                acc_snapshots: list[dict[str, Any]] = []
                for acc in accounts:
                    aid = int(acc.id)
                    raw_strm_roots = list(extract_account_media_base_paths(acc))
                    strm_roots = (
                        raw_strm_roots
                        if include_staging
                        else [p for p in raw_strm_roots if not is_staging_path(p)]
                    )
                    if not strm_roots:
                        continue
                    static_root = extract_dl302_static_cache_base_path(acc)
                    dynamic_roots = list(extract_dl302_cache_base_paths(acc))
                    cnt = int(
                        db.execute(
                            select(func.count()).select_from(DriveAccountLsdirCache).where(
                                DriveAccountLsdirCache.account_id == aid
                            )
                        ).scalar()
                        or 0
                    )
                    static_cache_files = 0
                    if static_root:
                        st_stats = get_drive_account_lsdir_cache_subtree_stats(db, account_id=aid, full_path=static_root)
                        static_cache_files = int(st_stats.get("entry_total") or 0)
                    acc_snapshots.append(
                        {
                            "id": aid,
                            "name": str(acc.name or f"#{aid}"),
                            "drive_type": str(acc.drive_type or ""),
                            "strm_roots": strm_roots,
                            "dynamic_roots": dynamic_roots,
                            "static_root": static_root,
                            "cache_count": cnt,
                            "static_cache_count": static_cache_files,
                        }
                    )
                try:
                    db.commit()
                except Exception as commit_exc:
                    logger.debug("run_strm_sync pre-refresh commit fallback rollback: %s", commit_exc)
                    db.rollback()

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
                    elapsed_s = max(0.1, time.monotonic() - started_mono)
                    eta_sec: int | None = None
                    eta_basis = ""
                    if tot_scanned >= 1 and tot_pending > 0 and elapsed_s >= 0.8:
                        raw_rate = tot_scanned / elapsed_s
                        eff_rate = (
                            raw_rate
                            if tot_scanned >= 3
                            else (max(0.15, (raw_rate + latest_rps * 0.7) / 2.0) if latest_rps > 0 else raw_rate)
                        )
                        scan_rem = tot_pending / max(0.1, eff_rate)
                        est_total_files = max(tot_items, int(tot_items * (denom / max(1, tot_scanned))))
                        write_rem = est_total_files / 3500.0
                        eta_sec = max(1, int(round(scan_rem + write_rem)))
                        eta_basis = "scan_live"
                    elif tot_pending == 0 and tot_items > 0:
                        eta_sec = max(1, int(round(tot_items / 3500.0)))
                        eta_basis = "write_est"
                    _emit_progress(
                        {
                            "stage": "refresh_cache",
                            "accounts_total": len(acc_snapshots),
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
                            "eta_seconds": eta_sec,
                            "eta_basis": eta_basis,
                            "message": f"正在扫盘 [{curr_acc_name}]：{curr_path or '/'}（已扫 {tot_scanned} 目录 / 队列剩 {tot_pending} / 已缓存 {tot_items} 项）",
                        }
                    )

                def _refresh_one_account(acc_snap: dict[str, Any]) -> dict[str, Any]:
                    nonlocal accounts_done_count
                    acc_id = int(acc_snap["id"])
                    acc_name = str(acc_snap["name"])
                    acc_dtype = str(acc_snap["drive_type"])
                    res_local: dict[str, Any] = {
                        "scanned_dirs": 0,
                        "scanned_files": 0,
                        "pending_dirs": 0,
                        "failed_dirs": 0,
                        "failed_dir_paths": [],
                        "recovered_failed_dirs": 0,
                        "errors": [],
                        "incomplete": False,
                        "refreshed": False,
                        "paused": False,
                        "skipped_static": False,
                    }
                    if cancel_event is not None and cancel_event.is_set():
                        res_local["paused"] = True
                        return res_local

                    strm_roots = list(acc_snap.get("strm_roots") or [])
                    dynamic_roots = list(acc_snap["dynamic_roots"])
                    static_root = acc_snap["static_root"]
                    static_cache_count = int(acc_snap.get("static_cache_count") or 0)
                    cp_summary = get_lsdir_checkpoint_summary(acc_id, acc_dtype)
                    has_unfinished_cp = cp_summary is not None

                    # v2.51.0: 若该账号正在网盘页执行独立后台缓存刷新，立即明确提示而非卡满 60s 后报「候选 0」
                    if is_account_scan_running(acc_id):
                        res_local["incomplete"] = True
                        res_local["errors"].append(
                            f"{acc_name}: 该账号当前正在后台刷新目录缓存（本次仅读取已落库部分缓存），请待后台首扫完成后重新全量同步"
                        )
                        with progress_lock:
                            accounts_done_count += 1
                        return res_local

                    refresh_roots: list[str] = []
                    allow_static_here = sync_mode == "full" and not effective_skip_static
                    include_static_here = False
                    # v2.51.0: STRM 同步严格优先按 strm_scan_path（如 /Emby）开扫，不再错拿动态转存目录当主入口和断点标签
                    if strm_roots:
                        is_pure_static_strm = bool(static_root and strm_roots == [static_root])
                        if is_pure_static_strm:
                            static_st = load_static_scan_state(acc_id, acc_dtype) or {}
                            static_done = (
                                str(static_st.get("status") or "").strip().lower() == "completed"
                                and str(static_st.get("static_path") or "").strip() == static_root
                                and static_cache_count > 0
                                and not has_unfinished_cp
                            )
                            if effective_skip_static and static_done:
                                res_local["skipped_static"] = True
                                with progress_lock:
                                    accounts_done_count += 1
                                _emit_progress(
                                    {
                                        "stage": "refresh_cache",
                                        "accounts_total": len(acc_snapshots),
                                        "accounts_done": accounts_done_count,
                                        "current_account": acc_name,
                                        "message": f"[{acc_name}] 静态归档库（{static_root}）已完成首扫，增量模式跳过重扫直接复用缓存",
                                    }
                                )
                                return res_local
                            # 首次缓存为空或全量同步时放行重扫静态归档库
                            allow_static_here = True
                        else:
                            # 多路径或包含静态子树时，若静态库尚未首扫也一并放行
                            if static_root and static_cache_count == 0:
                                allow_static_here = True
                        refresh_roots = list(strm_roots)
                    elif dynamic_roots:
                        refresh_roots = list(dynamic_roots)
                        include_static_here = bool(static_root and (allow_static_here or static_cache_count == 0))
                        allow_static_here = bool(allow_static_here or (static_root and static_cache_count == 0))
                    elif static_root:
                        static_st = load_static_scan_state(acc_id, acc_dtype) or {}
                        static_done = (
                            str(static_st.get("status") or "").strip().lower() == "completed"
                            and str(static_st.get("static_path") or "").strip() == static_root
                            and static_cache_count > 0
                            and not has_unfinished_cp
                        )
                        if effective_skip_static and static_done:
                            res_local["skipped_static"] = True
                            with progress_lock:
                                accounts_done_count += 1
                            _emit_progress(
                                {
                                    "stage": "refresh_cache",
                                    "accounts_total": len(acc_snapshots),
                                    "accounts_done": accounts_done_count,
                                    "current_account": acc_name,
                                    "message": f"[{acc_name}] 静态归档库（{static_root}）已完成首扫，增量模式跳过重扫直接复用缓存",
                                }
                            )
                            return res_local
                        refresh_roots = [static_root]
                        allow_static_here = True
                        include_static_here = False
                    else:
                        # 绝不对未配置默认目录的纯播放账号回退扫描根目录 "/"
                        with progress_lock:
                            accounts_done_count += 1
                        return res_local

                    def _on_acc_progress(*p_args: Any) -> None:
                        if len(p_args) == 1 and isinstance(p_args[0], dict):
                            p_dict = p_args[0]
                            s_dirs = int(p_dict.get("scanned_dirs") or 0)
                            p_q = int(p_dict.get("pending_dirs") or 0)
                            c_items = int(p_dict.get("cached_items") or 0)
                            cur_path = str(p_dict.get("current_path") or "")
                            rps_v = 0.0
                            rl_v = 0
                            resumed_v = False
                        elif len(p_args) >= 3:
                            st_obj, cur_path_raw, pending_q_raw = p_args[0], p_args[1], p_args[2]
                            s_dirs = int(getattr(st_obj, "scanned_dirs", 0) or 0)
                            c_items = int(getattr(st_obj, "cached_items", 0) or 0)
                            cur_path = str(cur_path_raw or "")
                            try:
                                p_q = int(pending_q_raw or 0)
                            except (TypeError, ValueError):
                                p_q = 0
                            rps_v = float(getattr(st_obj, "final_rps", 0.0) or 0.0)
                            rl_v = int(getattr(st_obj, "rate_limited_events", 0) or 0)
                            resumed_v = bool(getattr(st_obj, "resumed_from_checkpoint", False))
                        else:
                            return
                        with progress_lock:
                            per_acc_progress[acc_id] = {
                                "scanned_dirs": s_dirs,
                                "pending_dirs": p_q,
                                "cached_items": c_items,
                                "rps": rps_v,
                                "rate_limited_events": rl_v,
                                "resumed": resumed_v,
                            }
                        hb.beat(
                            f"refresh:{acc_name}",
                            progress=f"已扫 {s_dirs} / 队列 {p_q}",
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
                            rec_fd = int(getattr(st, "recovered_failed_dirs", 0) or 0)
                            if rec_fd > 0:
                                res_local["recovered_failed_dirs"] += rec_fd
                            if fd > 0:
                                res_local["failed_dirs"] += fd
                                for fp_miss in list(getattr(st, "failed_dir_paths", ()) or ()):
                                    if fp_miss and fp_miss not in res_local["failed_dir_paths"]:
                                        res_local["failed_dir_paths"].append(str(fp_miss))
                                res_local["errors"].append(f"{acc_name}({savepath}): {fd} 个子目录经 2 轮回炉仍失败，已保留精准断点")
                            if not scan_is_complete(st, account_id=acc_id, drive_type=acc_dtype):
                                res_local["incomplete"] = True
                            res_local["refreshed"] = True
                        except DriveAccountLsdirScanBusyError as busy_exc:
                            res_local["incomplete"] = True
                            res_local["errors"].append(
                                f"{acc_name}({savepath}): 该账号正在后台扫盘中（等待锁超时，本次仅读取已落库部分缓存），"
                                f"请待首扫完成后重新全量同步（{busy_exc}）"
                            )
                        except Exception as exc:
                            res_local["incomplete"] = True
                            res_local["errors"].append(f"{acc_name}({savepath}): {exc}")

                    with progress_lock:
                        accounts_done_count += 1
                    return res_local

                if eff_concurrency > 1 and len(acc_snapshots) > 1:
                    with ThreadPoolExecutor(max_workers=min(eff_concurrency, len(acc_snapshots)), thread_name_prefix="strm-scan") as pool:
                        futs = {pool.submit(_refresh_one_account, snap): snap for snap in acc_snapshots}
                        for fut in as_completed(futs):
                            snap_ref = futs[fut]
                            local = fut.result()
                            scanned_dirs += local["scanned_dirs"]
                            scanned_files += local["scanned_files"]
                            pending_dirs_total += local["pending_dirs"]
                            refresh_failed_dirs += local["failed_dirs"]
                            refresh_recovered_failed_dirs += local["recovered_failed_dirs"]
                            for fp_miss in local["failed_dir_paths"]:
                                if fp_miss not in refresh_failed_dir_paths and len(refresh_failed_dir_paths) < 50:
                                    refresh_failed_dir_paths.append(fp_miss)
                            refresh_errors.extend(local["errors"])
                            if local["incomplete"]:
                                scan_incomplete = True
                            if local["refreshed"]:
                                cache_refreshed = True
                            if local["paused"]:
                                paused_by_user = True
                            if local["skipped_static"]:
                                skipped_static_accounts.append(str(snap_ref["name"]))
                else:
                    for snap in acc_snapshots:
                        local = _refresh_one_account(snap)
                        scanned_dirs += local["scanned_dirs"]
                        scanned_files += local["scanned_files"]
                        pending_dirs_total += local["pending_dirs"]
                        refresh_failed_dirs += local["failed_dirs"]
                        refresh_recovered_failed_dirs += local["recovered_failed_dirs"]
                        for fp_miss in local["failed_dir_paths"]:
                            if fp_miss not in refresh_failed_dir_paths and len(refresh_failed_dir_paths) < 50:
                                refresh_failed_dir_paths.append(fp_miss)
                        refresh_errors.extend(local["errors"])
                        if local["incomplete"]:
                            scan_incomplete = True
                        if local["refreshed"]:
                            cache_refreshed = True
                        if local["paused"]:
                            paused_by_user = True
                            break
                        if local["skipped_static"]:
                            skipped_static_accounts.append(str(snap["name"]))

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

            from app.services.dl302_strm_parts.streaming_writer import (
                collect_strm_safe_keys,
                estimate_strm_candidate_count,
                iter_strm_entries,
                resolve_strm_write_workers,
            )

            effective_mode = "independent" if str(config.get("strm_mode") or "auto") == "independent" else "auto"
            sync_tree_stats: dict[str, Any] = {}
            use_streaming = (
                (effective_mode == "independent" and build_independent_strm_tree is _ORIG_BUILD_INDEPENDENT_STRM_TREE)
                or (effective_mode == "auto" and build_auto_strm_tree is _ORIG_BUILD_AUTO_STRM_TREE)
            )
            sync_stream_entries: Iterable[tuple[str, str]] | None = None
            sync_legacy_tree: dict[str, str] | None = None

            # D-41: 当按 account_ids 子集同步时，严格隔离 prune 范围，绝不误删其他账号的 .strm
            selected_id_set = {int(a.id) for a in accounts}
            all_id_set = {int(a.id) for a in all_configured_accounts}
            is_account_subset = bool(account_ids) and (selected_id_set != all_id_set)
            protected_keys: set[str] | None = None
            prune_predicate = None
            if is_account_subset:
                other_accounts = [a for a in all_configured_accounts if int(a.id) not in selected_id_set]
                protected_keys = collect_strm_safe_keys(
                    db,
                    other_accounts,
                    config,
                    mode=effective_mode,
                    include_staging=bool(include_staging),
                )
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

            # P0-2 (B-06): 预检缺 Cookie 与失活账号；空缓存账号在流式遍历结束后、删孤儿前复核
            pre_unsafe_prune_reasons: list[str] = []
            if effective_prune and sync_mode == "full":
                cookie_missing_list = list_strm_cookie_missing_accounts(db)
                if cookie_missing_list:
                    pre_unsafe_prune_reasons.append(f"缺网页 Cookie 账号({len(cookie_missing_list)})")
                inactive_enabled = [
                    str(getattr(a, "name", "") or f"#{getattr(a, 'id', 0)}")
                    for a in db.execute(select(DriveAccount).where(DriveAccount.enabled.is_(True))).scalars().all()
                    if str(getattr(a, "runtime_status", "") or "").lower() != "active"
                    and account_supports_strm_302(a)[0]
                    and list_account_strm_sources(config, a, include_staging=bool(include_staging))
                ]
                if inactive_enabled:
                    pre_unsafe_prune_reasons.append(f"失活/异常账号({','.join(inactive_enabled[:5])})")

            if use_streaming:
                estimated_candidates = estimate_strm_candidate_count(db, accounts, since=since_dt)
                sync_stream_entries = iter_strm_entries(
                    db,
                    accounts,
                    prefix_url,
                    config,
                    mode=effective_mode,
                    since=since_dt,
                    include_staging=bool(include_staging),
                    stats_out=sync_tree_stats,
                )
            else:
                if effective_mode == "independent":
                    sync_legacy_tree, _, _ = build_independent_strm_tree(
                        db,
                        accounts,
                        prefix_url,
                        config,
                        since=since_dt,
                        include_staging=bool(include_staging),
                        stats_out=sync_tree_stats,
                    )
                else:
                    sync_legacy_tree, _ = build_auto_strm_tree(
                        db,
                        accounts,
                        prefix_url,
                        config,
                        since=since_dt,
                        include_staging=bool(include_staging),
                        stats_out=sync_tree_stats,
                    )
                estimated_candidates = len(sync_legacy_tree)

            write_workers_cfg = resolve_strm_write_workers()
            write_started_mono = time.monotonic()
            hb.beat("write_files", progress=f"预估 {estimated_candidates} 文件（{write_workers_cfg} 线程流式落盘）")
            _emit_progress(
                {
                    "stage": "write_files",
                    "write_done": 0,
                    "write_total": estimated_candidates,
                    "percent": 86,
                    "eta_seconds": max(1, int(round(estimated_candidates / 3500.0))) if estimated_candidates > 0 else 1,
                    "eta_basis": "write_est",
                    "message": f"正在流式并发写入本地 .strm 文件（{write_workers_cfg} 线程 · 预估 {estimated_candidates} 个候选）...",
                }
            )

            def _on_write_progress(done_cnt: int, tot_cnt: int, rel_file: str) -> None:
                pct = 86 + int(round((done_cnt / max(1, tot_cnt)) * 13))
                elapsed_w = max(0.05, time.monotonic() - write_started_mono)
                rate = done_cnt / elapsed_w
                rem_files = max(0, tot_cnt - done_cnt)
                write_eta = 0 if rem_files == 0 else max(1, int(round(rem_files / max(1.0, rate))))
                _emit_progress(
                    {
                        "stage": "write_files",
                        "write_done": done_cnt,
                        "write_total": tot_cnt,
                        "current_path": rel_file,
                        "percent": min(99, pct),
                        "eta_seconds": write_eta,
                        "eta_basis": "write_rate",
                        "message": f"正在流式并发写入 .strm（{write_workers_cfg} 线程）：{done_cnt}/{tot_cnt} · {int(round(rate))}/s",
                    }
                )

            def _resolve_sync_prune_safety() -> tuple[bool, Any]:
                nonlocal effective_prune, prune_downgraded_reason
                if not effective_prune or sync_mode != "full":
                    return effective_prune, prune_predicate
                reasons = list(pre_unsafe_prune_reasons)
                empty_cache_list = list(sync_tree_stats.get("empty_cache_accounts") or [])
                if empty_cache_list:
                    empty_names_str = ",".join(str(it.get("name") or "") for it in empty_cache_list[:5])
                    reasons.append(f"空缓存账号({empty_names_str})")
                if reasons:
                    effective_prune = False
                    prune_downgraded_reason = "unsafe_or_empty_accounts"
                    logger.warning(
                        "STRM full sync 检测到异常/空缓存账号（%s），强制关闭 prune_orphans 保护存量 STRM",
                        "；".join(reasons),
                    )
                return effective_prune, prune_predicate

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
                    tree=sync_legacy_tree,
                    entries=sync_stream_entries,
                    prune_orphans=effective_prune,
                    merge_manifest=(sync_mode == "incremental"),
                    dry_run=bool(dry_run),
                    protected_keys=protected_keys,
                    prune_predicate=prune_predicate,
                    prefix_url=prefix_url,
                    progress_cb=_on_write_progress,
                    heartbeat_cb=lambda done: hb.beat("write_files", progress=f"已写入 {done} 文件"),
                    post_stream_safety_cb=_resolve_sync_prune_safety,
                    cancel_event=cancel_event,
                    total_hint=estimated_candidates,
                    max_workers=write_workers_cfg,
                    streaming_mode=use_streaming,
                )
            candidate_total = int(stats.get("candidates") or 0)
            if stats.get("cancelled"):
                duration_ms = int((time.monotonic() - started_mono) * 1000)
                pause_write_msg = (
                    f"STRM {label}在写盘阶段已安全暂停：已处理 {candidate_total} 项"
                    f"（新增 {stats['added_files']}、更新 {stats['updated_files']}、未变 {stats['unchanged_files']}），"
                    "已保留清单且未删孤儿，下次运行将直接跳过已落盘文件"
                )
                _emit_progress(
                    {
                        "stage": "paused",
                        "paused": True,
                        "write_done": candidate_total,
                        "write_total": max(candidate_total, estimated_candidates),
                        "message": pause_write_msg,
                    }
                )
                return {
                    "ok": True,
                    "paused": True,
                    "mode": sync_mode,
                    "strm_mode": effective_mode,
                    "dry_run": bool(dry_run),
                    "root_dir": root_dir,
                    "scanned_dirs": scanned_dirs,
                    "scanned_files": scanned_files,
                    "candidates": candidate_total,
                    "added": int(stats["added_files"]),
                    "updated": int(stats["updated_files"]),
                    "unchanged": int(stats["unchanged_files"]),
                    "pruned": 0,
                    "total_files": int(stats["generated_files"]),
                    "write_workers": int(stats.get("write_workers") or write_workers_cfg),
                    "write_duration_ms": int(stats.get("write_duration_ms") or 0),
                    "write_rate_per_sec": float(stats.get("write_rate_per_sec") or 0.0),
                    "streaming_mode": bool(stats.get("streaming_mode", use_streaming)),
                    "duration_ms": duration_ms,
                    "cache_refreshed": cache_refreshed,
                    "message": pause_write_msg,
                }
            duration_ms = int((time.monotonic() - started_mono) * 1000)
            writer_prune_downgraded = stats.get("prune_downgraded_reason")
            if writer_prune_downgraded and not prune_downgraded_reason:
                effective_prune = False
                prune_downgraded_reason = str(writer_prune_downgraded)
            orphan_note = (
                f"，本次未刷新缓存已保护禁删（保留 {stats['skipped_orphans']} 个旧 .strm）"
                if prune_downgraded_reason == "stale_cache_without_refresh"
                else (
                    f"，按账号过滤模式已保护其他账号不删（保留 {stats['skipped_orphans']} 个旧 .strm，如需全盘清理请不传 account_ids）"
                    if prune_downgraded_reason in {"account_subset_auto_mode", "account_subset_shared_drive_flat"}
                    else (
                        "，首次生成尚未建立本地清单，已保护禁删以防误清外部目录"
                        if prune_downgraded_reason in {"first_sync_no_manifest", "empty_output_no_previous_manifest"}
                        else (
                            f"，存在异常或空缓存账号已保护禁删（保留 {stats['skipped_orphans']} 个旧 .strm）"
                            if prune_downgraded_reason == "unsafe_or_empty_accounts"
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
                )
            )
            sync_account_breakdown = list(sync_tree_stats.get("account_breakdown") or [])
            sync_empty_cache_accounts = list(sync_tree_stats.get("empty_cache_accounts") or [])
            sync_skipped_unmanaged_cas = int(sync_tree_stats.get("skipped_unmanaged_cas_count") or 0)
            sync_skipped_unmanaged_external = int(stats.get("skipped_unmanaged_external") or 0)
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
            if sync_skipped_unmanaged_external > 0:
                warn_notes.append(f"已保护跳过 {sync_skipped_unmanaged_external} 个外部未纳管 .strm（非本系统 /dl2/ 归属）")
            if skipped_static_accounts:
                warn_notes.append(f"静态归档库直接复用已有缓存（未重扫）：{'、'.join(skipped_static_accounts)}")
            if skipped_unconfigured_accounts:
                warn_notes.append(f"已跳过 {len(skipped_unconfigured_accounts)} 个未配默认目录的播放号")
            if refresh_failed_dirs > 0:
                warn_notes.append(f"检测到 {refresh_failed_dirs} 个遗漏目录（已保留精准断点并禁删孤儿，可一键仅补扫遗漏目录）")
            elif refresh_recovered_failed_dirs > 0:
                warn_notes.append(f"已自动回炉补扫恢复 {refresh_recovered_failed_dirs} 个瞬时失败目录（0 遗漏）")
            non_failed_dir_errors = [
                str(err) for err in refresh_errors if "经 2 轮回炉仍失败" not in str(err)
            ]
            if non_failed_dir_errors:
                err_preview = "；".join(non_failed_dir_errors[:2])
                if len(non_failed_dir_errors) > 2:
                    err_preview += f" 等 {len(non_failed_dir_errors)} 项"
                warn_notes.append(
                    f"警告：部分账号缓存刷新未完成或仍在后台扫盘（{err_preview}），"
                    "本次仅按现有缓存生成并已保护禁删孤儿，待后台扫盘完成后请重新全量同步"
                )
            sync_skipped_os_errors = int(stats.get("skipped_os_errors") or 0)
            if sync_skipped_os_errors > 0:
                warn_notes.append(
                    f"警告：本地落盘时有 {sync_skipped_os_errors} 个 .strm 发生 I/O 异常跳过，请检查磁盘空间或权限后重试"
                )
            integrity = _build_sync_integrity_report(
                dry_run=bool(dry_run),
                candidate_total=candidate_total,
                generated_files=int(stats["generated_files"]),
                refresh_errors=refresh_errors,
                refresh_failed_dirs=refresh_failed_dirs,
                refresh_failed_dir_paths=refresh_failed_dir_paths,
                refresh_recovered_failed_dirs=refresh_recovered_failed_dirs,
                empty_cache_accounts=sync_empty_cache_accounts,
                skipped_os_errors=sync_skipped_os_errors,
            )
            warn_suffix = ("；" + "；".join(warn_notes)) if warn_notes else ""
            msg = (
                f"{'[预览] ' if dry_run else ''}STRM {label}完成：候选 {candidate_total}，新增 {stats['added_files']}，"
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
                "candidates": candidate_total,
                "added": int(stats["added_files"]),
                "updated": int(stats["updated_files"]),
                "unchanged": int(stats["unchanged_files"]),
                "pruned": int(stats["removed_files"]),
                "pruned_sidecars": int(stats.get("removed_sidecars", 0)),
                "skipped_orphans": int(stats.get("skipped_orphans", 0)),
                "skipped_unmanaged_external": sync_skipped_unmanaged_external,
                "pruned_paths": stats.get("pruned_paths", []),
                "total_files": int(stats["generated_files"]),
                "failed_dirs": refresh_failed_dirs,
                "failed_dir_paths": refresh_failed_dir_paths[:50],
                "recovered_failed_dirs": refresh_recovered_failed_dirs,
                "integrity": integrity,
                "skipped": [{"path": "", "reason": err} for err in refresh_errors],
                "skipped_static_accounts": skipped_static_accounts,
                "skipped_unconfigured_accounts": skipped_unconfigured_accounts,
                "account_breakdown": sync_account_breakdown,
                "empty_cache_accounts": sync_empty_cache_accounts,
                "skipped_unmanaged_cas_count": sync_skipped_unmanaged_cas,
                "write_workers": int(stats.get("write_workers") or write_workers_cfg),
                "write_duration_ms": int(stats.get("write_duration_ms") or 0),
                "write_rate_per_sec": float(stats.get("write_rate_per_sec") or 0.0),
                "streaming_mode": bool(stats.get("streaming_mode", use_streaming)),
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
                single_sync_acc_id = int(accounts[0].id) if (account_ids and len(accounts) == 1) else None
                post_hooks = _dispatch_strm_phase3_post_hooks(
                    config=config,
                    root_dir=root_dir,
                    stats=stats,
                    trigger=f"sync:{sync_mode}",
                    account_id=single_sync_acc_id,
                    sidecar_full_library=(sync_mode == "full"),
                    debounce_seconds=1.0,
                )
                result["sidecar_mirror_triggered"] = bool(post_hooks.get("sidecar_mirror_triggered"))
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
                        "candidates": candidate_total,
                        "added": result["added"],
                        "updated": result["updated"],
                        "unchanged": result["unchanged"],
                        "pruned": result["pruned"],
                        "total_files": result["total_files"],
                        "write_workers": result["write_workers"],
                        "write_duration_ms": result["write_duration_ms"],
                        "write_rate_per_sec": result["write_rate_per_sec"],
                        "streaming_mode": result["streaming_mode"],
                    },
                    duration_ms=duration_ms,
                )
            except Exception:
                logger.warning("写入 strm_sync 运行日志失败", exc_info=True)
            return result
    finally:
        if not _lock_preacquired:
            _release_strm_root_lock(lock_key)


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


def _load_manifest_with_state(path: Path) -> tuple[bool, list[str]]:
    """STAGING-B2: 读取 STRM manifest 并明确区分「首次无有效清单」与「存在合法清单（含空列表）」。"""
    try:
        if path.is_symlink() or not path.is_file():
            return False, []
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        logger.debug("读取 STRM manifest 失败 path=%s err=%s", path, exc)
        return False, []
    if not isinstance(raw, list):
        return False, []
    return True, [str(item).strip() for item in raw if str(item).strip()]


def _load_manifest(path: Path) -> list[str]:
    _, items = _load_manifest_with_state(path)
    return items


def is_cloudautostrm_owned_strm_url(raw_text: str, *, prefix_url: str = "") -> bool:
    """STAGING-B2: 严格校验 `.strm` 首行 URL 是否归属本系统 `/dl2/<drive>/`（或 `/dl/<drive>/`）直链路由。

    仅按 `urlsplit(first_line).path` 根前缀（或配置反向代理子路径前缀之后）精确匹配已知驱动路由，
    绝不被查询参数 `?url=/dl2/...`、嵌套路径 `/other/dl2/...`、OpenList `/d/`、CD2 `/static/http/`、
    CMS `/cms/`、外部 HTTP 或本地挂载路径欺骗或误判。
    """
    text = str(raw_text or "").lstrip("\ufeff")
    first_line = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            first_line = stripped
            break
    if not first_line:
        return False
    try:
        parsed = urlsplit(first_line)
    except ValueError as exc:
        logger.debug("解析 STRM 首行 URL 失败（按非本系统归属跳过） err=%s", exc)
        return False
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return False
    raw_path = parsed.path or ""
    if not raw_path.startswith("/"):
        return False
    path_low = raw_path.lower()
    if ".." in path_low.split("/"):
        return False

    candidate_paths: list[str] = [path_low]
    clean_prefix = str(prefix_url or "").strip()
    if clean_prefix:
        try:
            pfx_path = (urlsplit(clean_prefix).path or "").rstrip("/").lower()
        except ValueError as exc:
            logger.debug("解析 STRM 前缀 URL 失败 prefix=%s err=%s", clean_prefix[:80], exc)
            pfx_path = ""
        if pfx_path and pfx_path != "/" and path_low.startswith(f"{pfx_path}/"):
            candidate_paths.append(path_low[len(pfx_path) :])

    for cand_path in candidate_paths:
        for route_prefix in _OWNED_STRM_ROUTE_PREFIXES:
            if cand_path.startswith(route_prefix):
                tail = cand_path[len(route_prefix) :].strip("/")
                if tail:
                    return True
    return False


def _is_owned_unmanaged_strm_file(root: Path, relative_strm_path: str, *, prefix_url: str = "") -> bool:
    """STAGING-B2: 安全读取未纳入历史 manifest 的磁盘 `.strm` 并校验本系统 `/dl2/` 归属（Fail-Closed）。"""
    from app.core.net_safety import is_path_within

    resolved_root = root.resolve()
    rel_clean = str(relative_strm_path or "").strip().replace("\\", "/").lstrip("/")
    rel_parts = [p for p in PurePosixPath(rel_clean).parts if p not in ("", "/", ".")]
    if not rel_parts or ".." in rel_parts:
        return False
    cur_parent = resolved_root
    for parent_seg in rel_parts[:-1]:
        cur_parent = cur_parent / parent_seg
        try:
            if cur_parent.is_symlink():
                return False
        except OSError as exc:
            logger.debug("校验未纳管 STRM 父目录软链失败（Fail-Closed） path=%s err=%s", cur_parent, exc)
            return False
    raw_target = cur_parent / rel_parts[-1]
    try:
        if raw_target.is_symlink() or not raw_target.is_file():
            return False
        resolved_target = raw_target.resolve()
        if not is_path_within(resolved_target, resolved_root, strict_child=True):
            return False
        st = resolved_target.stat()
        if st.st_size <= 0 or st.st_size > _MAX_UNMANAGED_STRM_PROBE_BYTES:
            return False
        with resolved_target.open("rb") as fh:
            raw_bytes = fh.read(8192)
    except OSError as exc:
        logger.debug("读取未纳管 STRM 归属校验跳过（Fail-Closed） path=%s err=%s", raw_target, exc)
        return False
    if not raw_bytes or b"\x00" in raw_bytes:
        return False
    return is_cloudautostrm_owned_strm_url(raw_bytes.decode("utf-8", errors="replace"), prefix_url=prefix_url)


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


_SIDECAR_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".tbn")
_SIDECAR_SUBTITLE_EXTS = (".ass", ".ssa", ".srt", ".vtt", ".sub", ".idx", ".sup", ".lrc")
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
            "cover",
        )
        for ext in _SIDECAR_IMAGE_EXTS
    ),
}
_SIDECAR_ARTWORK_RE = re.compile(
    r"^(?:season(?:\d+|-specials)-(?:poster|banner|thumb|fanart)|.+-(?:thumb|poster|fanart|backdrop|banner|landscape|clearlogo|clearart|logo|disc|cover))\.(?:jpe?g|png|webp|tbn)$",
    re.IGNORECASE,
)


def _is_orphan_strm_sidecar_file(path: Path) -> bool:
    """D-42 / v2.50.0 (M-06): 识别孤儿元数据、图片与外挂字幕 sidecar（不含视频与 .strm）。"""
    if not path.is_file() or path.is_symlink():
        return False
    low = path.name.lower()
    if (
        low in _STRM_DIR_SIDECAR_NAMES
        or low.endswith("-mediainfo.json")
        or low.endswith(".nfo")
        or low.endswith(_SIDECAR_SUBTITLE_EXTS)
    ):
        return True
    return bool(_SIDECAR_ARTWORK_RE.match(low))


def _delete_managed_file_with_stats(root: Path, relative_strm_path: str) -> tuple[bool, int]:
    """R2-72 / D-42 / v2.50.0 (M-06) / M-15: 删除孤儿 .strm（遇到符号链接仅删软链自身绝不追删指向目标），联动清理同名 sidecar 与空目录。"""
    from app.core.net_safety import is_path_within

    resolved_root = root.resolve()
    rel_clean = str(relative_strm_path or "").strip().replace("\\", "/").lstrip("/")
    rel_parts = [p for p in PurePosixPath(rel_clean).parts if p not in ("", "/", ".")]
    if not rel_parts or ".." in rel_parts:
        return False, 0
    raw_target = resolved_root.joinpath(*rel_parts)
    # P1-R3 (M-15): 先逐级检查所有中间父目录段是否为软链，杜绝通过中间目录软链删除根外或根内受保护文件
    cur_parent = resolved_root
    for parent_seg in rel_parts[:-1]:
        cur_parent = cur_parent / parent_seg
        try:
            if cur_parent.is_symlink():
                logger.warning("拒绝经由符号链接父目录删除 STRM 路径：%s", rel_clean[:180])
                return False, 0
        except OSError as exc:
            logger.debug("检查 STRM 父目录软链失败 path=%s err=%s", cur_parent, exc)
            return False, 0
    # M-15: 再按未 resolve 路径检测叶节点符号链接：若是软链，验证父目录在根内后仅 unlink 软链本身，绝不跟随删除目标文件及其 sidecar
    if raw_target.is_symlink():
        try:
            parent_resolved = raw_target.parent.resolve()
            if not (parent_resolved == resolved_root or is_path_within(parent_resolved, resolved_root, strict_child=True)):
                return False, 0
            raw_target.unlink()
            return True, 0
        except OSError as exc:
            logger.debug("删除 STRM 符号链接失败 path=%s err=%s", raw_target, exc)
            return False, 0

    target = raw_target.resolve()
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
    # 同目录联动清理同名 <stem>-mediainfo.json / <stem>.nfo / 图片 / 多语言字幕（<stem>.srt / <stem>.chs.ass 等）
    stem = target.stem
    if stem and target.parent.is_dir():
        stem_low = stem.lower()
        dir_entries: list[Path] = []
        try:
            dir_entries = list(target.parent.iterdir())
        except OSError as exc:
            logger.debug("列举同目录伴随文件失败 dir=%s err=%s", target.parent, exc)
        other_strm_stems = {
            ent.stem.lower()
            for ent in dir_entries
            if ent.is_file()
            and not ent.is_symlink()
            and ent.suffix.lower() == ".strm"
            and ent.stem.lower() != stem_low
            and len(ent.stem) > len(stem_low)
        }
        has_shared_version_sibling = any(
            os_stem.startswith(f"{stem_low}.") or os_stem.startswith(f"{stem_low}-") or os_stem.startswith(f"{stem_low} ")
            for os_stem in other_strm_stems
        )
        same_stem_candidates: list[Path] = [
            target.with_name(f"{stem}-mediainfo.json"),
            target.with_name(f"{stem}.nfo"),
        ]
        # M-01: 若同目录存在共享片名前缀的其他版本（如 终结者.1080p.strm），保留共享 <stem>-poster/-fanart 等海报图不被误清
        if not has_shared_version_sibling:
            for suffix in ("-thumb", "-poster", "-fanart", "-backdrop", "-banner", "-landscape", "-clearlogo", "-clearart", "-logo", "-disc", "-cover", ""):
                for ext in _SIDECAR_IMAGE_EXTS:
                    same_stem_candidates.append(target.with_name(f"{stem}{suffix}{ext}"))
        # 枚举同目录匹配 <stem>.<sub_ext> 与 <stem>.<lang>.<sub_ext> 的外挂字幕（保护同目录更长兄弟 .strm 字幕不被误清）
        for sib in dir_entries:
            if not sib.is_file() or sib.is_symlink():
                continue
            sib_low = sib.name.lower()
            if sib_low.endswith(_SIDECAR_SUBTITLE_EXTS) and sib_low.startswith(f"{stem_low}."):
                sib_stem_low = sib.stem.lower()
                if any(
                    sib_stem_low == os_stem or sib_stem_low.startswith(f"{os_stem}.")
                    for os_stem in other_strm_stems
                ):
                    continue
                same_stem_candidates.append(sib)
        seen_sidecars: set[Path] = set()
        for sidecar in same_stem_candidates:
            if sidecar in seen_sidecars:
                continue
            seen_sidecars.add(sidecar)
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


def _inspect_reconcile_unsafe_accounts(db: Session, config: dict[str, Any]) -> list[dict[str, Any]]:
    """P0-2 (B-05) / B-09: 检查全部已启用支持 STRM 的账号，识别失活、缺 Cookie、0 缓存、扫盘中或扫描未完成的账号。"""
    from app.services.drive_account_lsdir_scan import is_account_scan_running, scan_is_complete

    enabled_accounts = list(
        db.execute(
            select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.id.asc())
        ).scalars().all()
    )
    cookie_missing_ids = {
        int(it.get("account_id") or 0)
        for it in list_strm_cookie_missing_accounts(db)
        if it.get("account_id")
    }
    unsafe: list[dict[str, Any]] = []
    for acc in enabled_accounts:
        supported, _ = account_supports_strm_302(acc)
        if not supported:
            continue
        sources = list_account_strm_sources(config, acc)
        if not sources:
            # 未配置默认媒体库/STRM 扫描路径的纯播放号不参与 STRM 生成，跳过对账安全阻断（若全站 0 已配账号，由下方 no_scan_path 守卫兜底）
            continue
        acc_id = int(acc.id)
        acc_name = str(acc.name or f"#{acc_id}")
        drive_type = str(acc.drive_type or "")
        reasons: list[str] = []
        if str(getattr(acc, "runtime_status", "") or "").lower() != "active":
            reasons.append(f"runtime_status={getattr(acc, 'runtime_status', None) or 'unknown'}")
        if acc_id in cookie_missing_ids:
            reasons.append("cookie_missing")
        has_any_cache = (
            db.execute(
                select(DriveAccountLsdirCache.id)
                .where(
                    DriveAccountLsdirCache.account_id == acc_id,
                    DriveAccountLsdirCache.is_dir.is_(False),
                )
                .limit(1)
            ).first()
            is not None
        )
        if not has_any_cache:
            reasons.append("empty_cache")
        if is_account_scan_running(acc_id):
            reasons.append("scan_running")
        if not scan_is_complete(account_id=acc_id, drive_type=drive_type):
            reasons.append("scan_incomplete")
        if reasons:
            unsafe.append(
                {
                    "account_id": acc_id,
                    "name": acc_name,
                    "drive_type": drive_type,
                    "reasons": reasons,
                }
            )
    return unsafe


def reconcile_orphan_strm_files(
    db: Session,
    *,
    dry_run: bool = False,
    trigger: str = "manual",
) -> dict[str, Any]:
    """R2-52 / P0-2 (B-05): 轻量孤儿 .strm 对账——跨账号完整度护栏 + 写锁互斥 + 孤儿与 sidecar 统一移入 .trash/ 可恢复。"""
    import shutil

    from app.core.net_safety import is_path_within, validate_strm_root_path
    from app.services.write_gate import write_gate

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

    # B-03: strm_enabled 默认常开后，访问前缀 URL 为空表示用户尚未激活 STRM；必须 Fail-Closed 跳过对账，绝不把存量 /strm 移入 .trash/
    raw_prefix_url = str(config.get("strm_prefix_url") or "").strip()
    if not raw_prefix_url:
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "reason": "no_prefix_url",
            "expected_count": 0,
            "disk_count": 0,
            "orphan_count": 0,
            "trashed_count": 0,
            "orphans": [],
            "message": "STRM 尚未激活（访问前缀 URL 为空），已跳过孤儿对账以保护存量目录",
        }

    root_dir = str(config.get("strm_root_dir") or "/strm")
    validate_strm_root_path(root_dir)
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

    # P0-2: 存在失活/缺 Cookie/0 缓存/未完整扫描账号时，dry_run=False 必须拒绝搬空存量 STRM
    unsafe_accounts = _inspect_reconcile_unsafe_accounts(db, config)
    if unsafe_accounts and not dry_run:
        names = "、".join(f"{u['name']}({','.join(u['reasons'])})" for u in unsafe_accounts[:5])
        msg = f"检测到异常或缓存不完整账号（{names}），已中止孤儿 STRM 清理以防误删整库"
        logger.warning("reconcile_orphan_strm_files aborted: %s", msg)
        return {
            "ok": False,
            "dry_run": False,
            "reason": "unsafe_partial_cache",
            "unsafe_accounts": unsafe_accounts,
            "expected_count": 0,
            "disk_count": 0,
            "orphan_count": 0,
            "trashed_count": 0,
            "orphans": [],
            "message": msg,
        }

    root_lock_key = _strm_root_lock_key(root_dir)
    acquired_sync_guard = False
    if not dry_run:
        if not _acquire_strm_root_lock(root_lock_key):
            return {
                "ok": False,
                "dry_run": False,
                "reason": "strm_sync_running",
                "expected_count": 0,
                "disk_count": 0,
                "orphan_count": 0,
                "trashed_count": 0,
                "orphans": [],
                "message": "当前 STRM 目录正在同步中，已跳过孤儿对账以避免并发误删",
            }
        acquired_sync_guard = True

    try:
        effective_mode = str(config.get("strm_mode") or "auto")
        prefix_url = raw_prefix_url
        accounts = list_strm_source_accounts(db)
        configured_accounts = [acc for acc in accounts if list_account_strm_sources(config, acc)]
        if effective_mode == "independent":
            tree, _, _ = build_independent_strm_tree(db, accounts, prefix_url, config)
        else:
            tree, _ = build_auto_strm_tree(db, accounts, prefix_url, config)
        # M-19: 应用 _safe_strm_path_parts 与写盘口径对齐，避免超长文件名 (>240B) 截断后的合法 .strm 被误判为孤儿回收
        expected_set: set[str] = set()
        for k in tree.keys():
            raw_parts = [p for p in PurePosixPath(str(k).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
            if not raw_parts:
                continue
            safe_parts = _safe_strm_path_parts(raw_parts)
            if safe_parts:
                expected_set.add("/".join(safe_parts))

        # R-B1: 必须按「存在已配置 STRM 扫描路径的账号」判定，防老库留存 StrmPrefixURL 且仅有未配路径追剧账号时误清 /strm
        if not configured_accounts and not expected_set:
            return {
                "ok": False,
                "dry_run": bool(dry_run),
                "reason": "no_scan_path",
                "expected_count": 0,
                "disk_count": 0,
                "orphan_count": 0,
                "trashed_count": 0,
                "orphans": [],
                "message": "未检测到已配置 STRM 扫描路径的启用网盘账号，已跳过孤儿回收以保护存量目录",
            }

        norm_mode = _normalize_strm_mode(effective_mode)
        manifest_path = root / f"{_MANIFEST_PREFIX}{norm_mode}.json"
        has_valid_manifest, loaded_manifest = _load_manifest_with_state(manifest_path)
        manifest_files = set(loaded_manifest)
        # STAGING-B2: 首次尚未建立本系统 manifest 时，正式回收（dry_run=False，含 04:17 定时巡检）必须 Fail-Closed 跳过，
        # 绝不把外部挂载目录中的存量 .strm 移入 .trash/。
        if not has_valid_manifest and not dry_run:
            return {
                "ok": False,
                "dry_run": False,
                "reason": "no_manifest",
                "expected_count": len(expected_set),
                "disk_count": 0,
                "orphan_count": 0,
                "trashed_count": 0,
                "orphans": [],
                "message": "尚未建立本系统 STRM 清单（未完成首次 STRM 同步），已跳过孤儿回收以保护存量/外部目录",
            }

        disk_count = 0
        orphan_count = 0
        skipped_unmanaged_external = 0
        orphans: list[str] = []
        trashed_count = 0
        trashed_sidecars = 0
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        trash_base = root / ".trash" / ts

        def _do_reconcile_walk() -> None:
            nonlocal disk_count, orphan_count, skipped_unmanaged_external, trashed_count, trashed_sidecars
            # 流式遍历磁盘 .strm 并即时对账，避免 PB 级大库将几十万路径全部积攒在内存 list 中
            for abs_path, rel_posix in _iter_safe_strm_files(root):
                if rel_posix.startswith(".trash/") or "/.trash/" in rel_posix:
                    continue
                disk_count += 1
                if rel_posix in expected_set:
                    continue
                # STAGING-B2: 未纳入历史 manifest 的磁盘 .strm 必须校验本系统 /dl2/ 归属；外部第三方 .strm 一律保护跳过
                if rel_posix not in manifest_files:
                    if not _is_owned_unmanaged_strm_file(root, rel_posix, prefix_url=prefix_url):
                        skipped_unmanaged_external += 1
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
                                                rel_sc = ch.resolve().relative_to(root).as_posix()
                                                sc_dst = (trash_base / Path(rel_sc)).resolve()
                                                if is_path_within(sc_dst, trash_base.resolve(), strict_child=True):
                                                    sc_dst.parent.mkdir(parents=True, exist_ok=True)
                                                    shutil.move(str(ch), str(sc_dst))
                                                    trashed_sidecars += 1
                                            except OSError as exc_sc:
                                                logger.debug("移入回收区孤儿 sidecar 跳过 path=%s err=%s", ch, exc_sc)
                                    cur.rmdir()
                                except OSError as exc:
                                    logger.debug("移除孤儿 STRM 空父目录跳过 path=%s err=%s", cur, exc)
                                    break
                                cur = cur.parent
                        except OSError:
                            logger.warning("移动孤儿 STRM 至回收区失败：%s", rel_posix, exc_info=True)

        if dry_run:
            _do_reconcile_walk()
        else:
            with write_gate(
                db,
                task="STRM 孤儿对账",
                module="strm_reconcile",
                action="reconcile",
                register_heartbeat=False,
                use_heavy_slot=True,
            ):
                _do_reconcile_walk()

        summary = (
            f"{'[预览] ' if dry_run else ''}STRM 孤儿对账完成：缓存应有 {len(expected_set)}，磁盘 {disk_count}，"
            f"孤儿 {orphan_count}，已移入 .trash/ {trashed_count}"
            + (f"（含可恢复 sidecar {trashed_sidecars} 个）" if trashed_sidecars else "")
            + (f"，已保护跳过外部未纳管 .strm {skipped_unmanaged_external} 个" if skipped_unmanaged_external else "")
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
                    "trashed_sidecars": trashed_sidecars,
                    "sample_orphans": orphans[:30],
                },
            )
        except Exception:
            logger.warning("写入 strm_reconcile 运行日志失败", exc_info=True)

        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "unsafe_accounts": unsafe_accounts,
            "expected_count": len(expected_set),
            "disk_count": disk_count,
            "orphan_count": orphan_count,
            "skipped_unmanaged_external": skipped_unmanaged_external,
            "trashed_count": trashed_count,
            "trashed_sidecars": trashed_sidecars,
            "orphans": orphans[:100],
            "trash_dir": str(trash_base) if (trashed_count > 0 or trashed_sidecars > 0) else None,
            "message": summary,
        }
    finally:
        if acquired_sync_guard:
            _release_strm_root_lock(root_lock_key)


# ---------------------------------------------------------------- STRM 目录预览、内容检查与缓存刷新对照

# ---------------------------------------------------------------- 子模块聚合 re-export（保持 100% 向后兼容）
from app.services.dl302_strm_parts.audit import (
    _AUDIT_CACHE_TTL_SEC,
    _AUDIT_MAX_FILES,
    _AUDIT_ROUTE_MAX_FILES,
    _PREFIX_AUDIT_JOB_NAMESPACE,
    _STRM_BASE_RE,
    _audit_cache,
    _audit_cache_lock,
    _audit_strm_prefixes_impl,
    _iter_safe_strm_files,
    _normalize_strm_base,
    _run_full_strm_prefix_audit_job,
    audit_strm_prefixes,
    audit_strm_prefixes_cached,
    cancel_strm_prefix_audit_job,
    get_strm_prefix_audit_job,
    invalidate_strm_prefix_audit_cache,
    iter_safe_strm_files,
    rewrite_strm_prefix,
    submit_strm_prefix_audit_job,
)
from app.services.dl302_strm_parts.preview import (
    PreviewBusyError,
    _ACCOUNT_MEDIA_COUNT_TTL_SEC,
    _account_media_count_cache,
    _account_media_count_lock,
    _PREVIEW_DIFF_TTL_SEC,
    _PREVIEW_HEAVY_WAIT_SEC,
    _PREVIEW_IMAGE_EXTS,
    _PREVIEW_MAX_DISK_STRM_SCAN,
    _PREVIEW_MAX_FILE_BYTES,
    _PREVIEW_ROUTE_RE,
    _PREVIEW_SUB_EXTS,
    _PREVIEW_TEXT_EXTS,
    _build_breadcrumbs,
    _build_planned_tree_for_preview,
    _classify_preview_file_kind,
    _collect_accounts_cache_diagnostics,
    _collect_dir_sidecar_flags,
    _compute_diff_summary,
    _count_account_cached_media_fast,
    _extract_route_tag,
    _get_preview_diff_summary,
    _invalidate_account_media_count_cache,
    _invalidate_preview_diff_cache,
    _invalidate_strm_derived_caches,
    _iso_dt,
    _iso_mtime,
    _normalize_preview_rel_path,
    _preview_diff_cache,
    _preview_diff_lock,
    _preview_diff_running,
    _preview_diff_worker,
    _preview_heavy_sem,
    _preview_strm_directory_full,
    _preview_strm_directory_light,
    _scan_disk_strm_index,
    preview_strm_directory,
    preview_strm_file,
)
from app.services.dl302_strm_parts.jobs import (
    _MAX_RETAINED_STRM_SYNC_JOBS,
    _STRM_SYNC_CANCEL_EVENTS,
    _STRM_SYNC_EXECUTOR,
    _STRM_SYNC_JOBS,
    _STRM_SYNC_JOBS_LOCK,
    _now_utc_z,
    _prune_old_strm_sync_jobs_locked,
    _public_strm_sync_job,
    _update_strm_sync_job,
    get_active_strm_sync_job,
    get_strm_sync_job,
    list_running_strm_background_scans,
    list_strm_scan_checkpoints,
    pause_strm_account_scan,
    pause_strm_sync_job,
    shutdown_strm_sync_executor,
    submit_strm_sync_job,
)
