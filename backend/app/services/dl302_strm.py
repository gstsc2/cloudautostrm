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
        stmt = stmt.where(
            (DriveAccountLsdirCache.full_path == base) | (DriveAccountLsdirCache.full_path.like(f"{base}/%"))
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
    tree: dict[str, str] = {}
    skipped_accounts = 0
    skipped_unmanaged_cas = 0
    cas_root_dir = str(config.get("cas_root_dir") or "").strip()
    url_token = str(config.get("dl2_url_token") or "").strip()
    breakdown: list[dict[str, Any]] = []
    empty_cache_accounts: list[dict[str, Any]] = []

    for account in accounts:
        scan_base_paths = extract_account_media_base_paths(account)
        output_subdir = extract_dl302_strm_output_subdir(account)
        sources = list_account_strm_sources(config, account, include_staging=include_staging)
        if not sources:
            skipped_accounts += 1
            breakdown.append(
                {
                    "account_id": int(account.id),
                    "name": str(account.name or ""),
                    "drive_type": str(account.drive_type or ""),
                    "scan_base_paths": scan_base_paths,
                    "strm_output_subdir": output_subdir,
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
                strm_rel = _media_path_to_strm_relative_path(output_relative_path)
                output_key = _join_relative_output(output_subdir, strm_rel) if output_subdir else strm_rel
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
            "strm_output_subdir": output_subdir,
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
    embed_fid_anchor = bool(config.get("strm_embed_fid_anchor"))
    breakdown: list[dict[str, Any]] = []
    empty_cache_accounts: list[dict[str, Any]] = []

    layout = str(config.get("strm_layout") or "account").strip().lower()
    if layout not in {"account", "flat"}:
        layout = "account"
    dl2_drives = config.get("dl2_strm_drives")
    for account in accounts:
        scan_base_paths = extract_account_media_base_paths(account)
        output_subdir = extract_dl302_strm_output_subdir(account)
        sources = list_account_strm_sources(config, account, include_staging=include_staging)
        if not sources:
            skipped_accounts += 1
            breakdown.append(
                {
                    "account_id": int(account.id),
                    "name": str(account.name or ""),
                    "drive_type": str(account.drive_type or ""),
                    "scan_base_paths": scan_base_paths,
                    "strm_output_subdir": output_subdir,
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
                    "strm_output_subdir": output_subdir,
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
            for raw_full_path, raw_fid, raw_pick_code, raw_size in iter_cached_media_entries_with_size_batched(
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
                scoped_rel = _join_relative_output(output_subdir, strm_rel) if output_subdir else strm_rel
                if layout == "flat":
                    output_key = scoped_rel
                    # v2.30.0: flat 布局多账号同名文件按优先级去重（高优先级网盘保留唯一 .strm，跳过低优先级重复项，不再在根目录生成 <账号名>/ 幽灵目录）
                    if output_key in tree:
                        collisions += 1
                        logger.debug(
                            "STRM flat 布局去重跳过低优先级重复项: account=%s drive=%s path=%s",
                            account.name,
                            account.drive_type,
                            scoped_rel,
                        )
                        continue
                else:
                    output_key = _join_relative_output(account_dir, scoped_rel)
                url_path = full_path if source.use_full_path_for_url else relative_path
                strm_url = _append_dl2_url_token(
                    render_account_strm_url(
                        prefix_url,
                        str(account.drive_type),
                        str(account.name),
                        url_path,
                        dl2_drives=dl2_drives,
                    ),
                    url_token,
                )
                if embed_fid_anchor and not full_path.lower().endswith(".cas"):
                    strm_url = _append_strm_anchor_params(
                        strm_url,
                        drive_type=str(account.drive_type),
                        fid=raw_fid,
                        pick_code=raw_pick_code,
                        account_id=int(account.id),
                        file_size=int(raw_size or 0),
                        url_token=url_token,
                    )
                tree[output_key] = strm_url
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
            "strm_output_subdir": output_subdir,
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
    skip_post_hooks: bool = False,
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
    from app.services.cache_freshness_coordinator import ensure_fresh
    from app.services.write_gate import write_gate

    # P1-3 (M-10) & P1-1 (B-02): 先在 write_gate 之外执行网盘缓存新鲜度保障，避免持重型写锁跨网盘网络 I/O；
    # 独立会话刷完缓存后立即 rollback + expire_all，确保 MySQL 事务读到最新 lsdir_cache 快照
    pre_accounts = list_strm_source_accounts(db)
    for acc in pre_accounts:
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
        accounts = list_strm_source_accounts(db)
        cookie_missing_accounts = list_strm_cookie_missing_accounts(db)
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
        "changed_dirs": list(stats.get("changed_dirs") or []),
        "removed_dirs": list(stats.get("removed_dirs") or []),
        "sidecar_dirty_dirs": list(stats.get("sidecar_dirty_dirs") or []),
        "changed_urls": list(stats.get("changed_urls") or []),
        "all_urls": list(stats.get("all_urls") or []),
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
) -> dict[str, bool]:
    """v2.50.0 P0: 将 STRM 落盘后的伴随镜像、NFO、单次媒体库刷新与 302 预热统一并入 PostIngestPipeline。"""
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
    want_mirror = bool(config.get("strm_mirror_sidecars")) and bool(mirror_targets)
    want_refresh = bool(config.get("strm_auto_refresh_media")) and (not skip_media_refresh) and bool(
        changed_dirs or removed_dirs or sidecar_dirs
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
                prewarm_urls=prewarm_urls,
                trigger=trigger,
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
    tree: dict[str, str],
    prune_orphans: bool = True,
    merge_manifest: bool = False,
    dry_run: bool = False,
    protected_keys: set[str] | None = None,
    prune_predicate: Any = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    from app.core.net_safety import is_path_within, validate_strm_root_path

    validate_strm_root_path(root_dir)
    root = Path(root_dir).resolve()
    if not dry_run:
        root.mkdir(parents=True, exist_ok=True)
    manifest_path = root / f"{_MANIFEST_PREFIX}{_normalize_strm_mode(mode)}.json"
    hashes_path = root / f"{_HASHES_PREFIX}{_normalize_strm_mode(mode)}.json"
    previous_files = set(_load_manifest(manifest_path))
    previous_hashes = _load_hashes_manifest(hashes_path)

    generated_dirs: set[str] = set()
    current_manifest: list[str] = []
    current_hashes: dict[str, str] = {}
    added_files = 0
    updated_files = 0
    unchanged_files = 0
    skipped_os_errors = 0
    changed_urls: list[str] = []
    all_urls: list[str] = []
    changed_dirs: set[str] = set()
    removed_dirs: set[str] = set()
    total_tree_items = len(tree)
    processed_tree_items = 0
    for relative_strm_path, url in tree.items():
        processed_tree_items += 1
        clean_parts = [p for p in PurePosixPath(str(relative_strm_path).replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
        if not clean_parts:
            continue
        # v2.46.1: 对超 240B UTF-8 的路径段做确定性截断防 Errno 36；.strm 内容仍保留原始完整直链 URL
        safe_parts = _safe_strm_path_parts(clean_parts)
        safe_rel = str(PurePosixPath(*safe_parts))
        target = (root / Path(*safe_parts)).resolve()
        if not is_path_within(target, root, strict_child=True):
            logger.warning("跳过越界 STRM 路径：%s", relative_strm_path)
            continue
        desired = str(url)
        desired_hash = _hash_strm_url(desired)
        all_urls.append(desired)

        # v2.46.1: 差量 Diff 落盘——哈希匹配且磁盘文件存在时仅 1 次 stat 跳过 read_text，大库 46s → 1~3s
        prev_hash = previous_hashes.get(safe_rel)
        if prev_hash is not None and prev_hash == desired_hash and target.is_file():
            unchanged_files += 1
            current_manifest.append(safe_rel)
            current_hashes[safe_rel] = desired_hash
        else:
            existing = _read_managed_file(target)
            if existing is not None and existing == desired:
                unchanged_files += 1
                current_manifest.append(safe_rel)
                current_hashes[safe_rel] = desired_hash
            else:
                if not dry_run:
                    try:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(desired, encoding="utf-8")
                    except OSError as write_exc:
                        skipped_os_errors += 1
                        logger.warning(
                            "写入单个 STRM 文件失败已跳过（不影响整轮重建）path=%s err=%s",
                            safe_rel[:180],
                            write_exc,
                        )
                        continue
                changed_urls.append(desired)
                chg_parent = posixpath.dirname(safe_rel.replace("\\", "/")).strip("/")
                changed_dirs.add(chg_parent or ".")
                if existing is None:
                    added_files += 1
                else:
                    updated_files += 1
                current_manifest.append(safe_rel)
                current_hashes[safe_rel] = desired_hash
        parent_rel = str(Path(safe_rel).parent)
        if parent_rel and parent_rel != ".":
            generated_dirs.add(parent_rel)
        if progress_cb is not None and (processed_tree_items % 50 == 0 or processed_tree_items == total_tree_items):
            try:
                progress_cb(processed_tree_items, total_tree_items, safe_rel)
            except Exception as cb_exc:
                logger.debug("strm write progress_cb error: %s", cb_exc)

    # R2-130 + v2.46.1: 使用高速 os.scandir 收集磁盘 .strm 孤儿候选
    disk_strm_files: set[str] = set()
    if prune_orphans and not merge_manifest and root.exists():
        disk_strm_files = _iter_disk_strm_rel_paths(root)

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
                    rem_parent = posixpath.dirname(str(relative_strm_path or "").replace("\\", "/")).strip("/")
                    removed_dirs.add(rem_parent or ".")

    if merge_manifest or not prune_orphans:
        final_manifest = sorted(previous_files | set(current_manifest))
        final_hashes = dict(previous_hashes)
        final_hashes.update(current_hashes)
    elif protected_set or callable(prune_predicate):
        # D-41: 按账号子集清理时保留其他账号的历史 manifest 条目，仅移除本次真实清理掉的本账号孤儿
        final_manifest = sorted((previous_files - set(pruned_paths)) | set(current_manifest) | protected_set)
        pruned_set = set(pruned_paths)
        final_hashes = {k: v for k, v in previous_hashes.items() if k not in pruned_set}
        final_hashes.update(current_hashes)
    else:
        final_manifest = sorted(set(current_manifest))
        final_hashes = dict(current_hashes)

    if not dry_run:
        manifest_path.write_text(json.dumps(final_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            hashes_path.write_text(
                json.dumps(final_hashes, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
        except OSError as hash_exc:
            logger.warning("写入 STRM 哈希快照失败 path=%s err=%s", hashes_path, hash_exc)
    return {
        "generated_files": len(final_manifest),
        "generated_dirs": len(generated_dirs),
        "added_files": added_files,
        "updated_files": updated_files,
        "removed_files": removed_files,
        "removed_sidecars": removed_sidecars,
        "unchanged_files": unchanged_files,
        "skipped_os_errors": skipped_os_errors,
        "skipped_orphans": (0 if prune_orphans else len(orphan_candidates)) + protected_skipped,
        "pruned_paths": pruned_paths[:50],
        "changed_urls": changed_urls,
        "all_urls": all_urls,
        "changed_dirs": sorted(changed_dirs),
        "removed_dirs": sorted(removed_dirs),
    }


# ---------------------------------------------------------------- F-057: .strm 地址前缀审计与原地批量替换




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
                from app.services.drive_account_lsdir_cache import get_drive_account_lsdir_cache_subtree_stats
                from app.services.drive_account_lsdir_scan import (
                    extract_dl302_cache_base_paths,
                    extract_dl302_static_cache_base_path,
                    extract_dl302_strm_scan_base_paths,
                    is_account_scan_running,
                    refresh_drive_account_lsdir_paths,
                )

                # v2.46.2 / v2.51.0: 预提取纯值账号快照（含 strm_roots 与对应子树缓存计数）并立即释放当前 DB 事务
                acc_snapshots: list[dict[str, Any]] = []
                for acc in accounts:
                    aid = int(acc.id)
                    strm_roots = list(extract_dl302_strm_scan_base_paths(acc))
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
                            f"{acc_name}: 该账号当前正在后台刷新目录缓存，请等待现有扫盘完成后再执行 STRM 同步"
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
                        refresh_roots = ["/"]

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

            # P0-2 (B-06): 全量删孤儿前复核全部已启用账号健康与缓存完整性（覆盖被 list_strm_source_accounts 过滤的失活/缺 Cookie 账号及空缓存账号）
            if effective_prune and sync_mode == "full":
                unsafe_prune_reasons: list[str] = []
                cookie_missing_list = list_strm_cookie_missing_accounts(db)
                if cookie_missing_list:
                    unsafe_prune_reasons.append(
                        f"缺网页 Cookie 账号({len(cookie_missing_list)})"
                    )
                inactive_enabled = [
                    str(getattr(a, "name", "") or f"#{getattr(a, 'id', 0)}")
                    for a in db.execute(
                        select(DriveAccount).where(DriveAccount.enabled.is_(True))
                    ).scalars().all()
                    if str(getattr(a, "runtime_status", "") or "").lower() != "active"
                    and account_supports_strm_302(a)[0]
                ]
                if inactive_enabled:
                    unsafe_prune_reasons.append(
                        f"失活/异常账号({','.join(inactive_enabled[:5])})"
                    )
                empty_cache_list = list(sync_tree_stats.get("empty_cache_accounts") or [])
                if empty_cache_list:
                    empty_names_str = ",".join(str(it.get("name") or "") for it in empty_cache_list[:5])
                    unsafe_prune_reasons.append(f"空缓存账号({empty_names_str})")
                if unsafe_prune_reasons:
                    effective_prune = False
                    prune_downgraded_reason = "unsafe_or_empty_accounts"
                    logger.warning(
                        "STRM full sync 检测到异常/空缓存账号（%s），强制关闭 prune_orphans 保护存量 STRM",
                        "；".join(unsafe_prune_reasons),
                    )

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
                _dispatch_strm_phase3_post_hooks(config=config, root_dir=root_dir, stats=stats, trigger=f"sync:{sync_mode}")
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
    """R2-72 / D-42 / v2.50.0 (M-06): 删除孤儿 .strm 时联动清理同名 sidecar（.nfo / -mediainfo.json / 图片 / 多语言外挂字幕），并在目录无有效媒体仅剩 sidecar 时一并清空空目录。"""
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
    # 同目录联动清理同名 <stem>-mediainfo.json / <stem>.nfo / 图片 / 多语言字幕（<stem>.srt / <stem>.chs.ass 等）
    stem = target.stem
    if stem and target.parent.is_dir():
        same_stem_candidates: list[Path] = [
            target.with_name(f"{stem}-mediainfo.json"),
            target.with_name(f"{stem}.nfo"),
        ]
        for suffix in ("-thumb", "-poster", "-fanart", "-backdrop", "-banner", "-landscape", "-clearlogo", "-clearart", "-logo", "-disc", "-cover", ""):
            for ext in _SIDECAR_IMAGE_EXTS:
                same_stem_candidates.append(target.with_name(f"{stem}{suffix}{ext}"))
        # 枚举同目录匹配 <stem>.<sub_ext> 与 <stem>.<lang>.<sub_ext> 的外挂字幕
        stem_low = stem.lower()
        try:
            for sib in target.parent.iterdir():
                if not sib.is_file() or sib.is_symlink():
                    continue
                sib_low = sib.name.lower()
                if sib_low.endswith(_SIDECAR_SUBTITLE_EXTS) and (
                    sib_low.startswith(f"{stem_low}.")
                ):
                    same_stem_candidates.append(sib)
        except OSError as exc:
            logger.debug("列举同目录伴随字幕失败 dir=%s err=%s", target.parent, exc)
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
    """P0-2 (B-05): 检查全部已启用支持 STRM 的账号，识别失活、缺 Cookie、0 缓存或扫描未完成的账号。"""
    from app.services.drive_account_lsdir_scan import scan_is_complete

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
        acc_id = int(acc.id)
        acc_name = str(acc.name or f"#{acc_id}")
        drive_type = str(acc.drive_type or "")
        reasons: list[str] = []
        if str(getattr(acc, "runtime_status", "") or "").lower() != "active":
            reasons.append(f"runtime_status={getattr(acc, 'runtime_status', None) or 'unknown'}")
        if acc_id in cookie_missing_ids:
            reasons.append("cookie_missing")
        sources = list_account_strm_sources(config, acc)
        if sources:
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
        with _strm_sync_guard_lock:
            if root_lock_key in _active_strm_sync_keys:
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
            _active_strm_sync_keys.add(root_lock_key)
            acquired_sync_guard = True

    try:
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
        trashed_sidecars = 0
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        trash_base = root / ".trash" / ts

        def _do_reconcile_walk() -> None:
            nonlocal disk_count, orphan_count, trashed_count, trashed_sidecars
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
            "trashed_count": trashed_count,
            "trashed_sidecars": trashed_sidecars,
            "orphans": orphans[:100],
            "trash_dir": str(trash_base) if (trashed_count > 0 or trashed_sidecars > 0) else None,
            "message": summary,
        }
    finally:
        if acquired_sync_guard:
            with _strm_sync_guard_lock:
                _active_strm_sync_keys.discard(root_lock_key)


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
