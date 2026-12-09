"""v2.45.0: 内置只读 WebDAV（/dav/）媒体库融合引擎（RFC 4918 + 302 直连 + 本地 NFO/海报融合）。

核心设计：
1. 仅暴露 `StrmRootDir` 整理后的媒体库目录（媒体库融合视图）：
   - 本地 `.strm` 自动隐藏 `.strm` 后缀，映射为原始视频文件名与 `lsdir_cache` 真实体积；
   - 同目录本地 `.nfo` / 海报 / 背景图 / `.srt` / `.ass` / `.vtt` 侧车直接从本地磁盘秒出；
   - 扫库 `PROPFIND (Depth 0/1)` 与 `HEAD` **0 次网盘 API 请求**；
2. 8 大目标客户端专项兼容（Infuse / VidHub / SenPlayer / Fileball / AfuseKt / Kodi / PotPlayer / RaiDrive）：
   - 标准 `xmlns:D="DAV:"` XML、目录 `<D:href>` 末尾带 `/` 且 UTF-8 单次 percent-encode；
   - RFC 1123 `getlastmodified`、ISO 8601 UTC `creationdate`、带引号 `getetag`、精准 MIME 与真实字节数；
   - 视频 `HEAD` 由后端直接返回 `200 OK` + `Content-Length` + `Accept-Ranges: bytes`（绕过天翼 S3 拒 HEAD 403）；
   - 视频 `GET` 优先命中真 302 网盘或 `.cas` 真 302 备源并返回 **`302 Found`**（透传客户端原始 `User-Agent` 适配 115 UA 分桶）；
3. 外网 FRP / 家宽流量保护：
   - 当账号关闭 `allow_proxy_fallback` 时，遇到夸克/UC 等无 302 备源的文件明确返回 `403`（带 `X-WebDAV-Reason: PROXY_FALLBACK_DISABLED`），防止意外跑爆 FRP 中转云服务器带宽。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import format_datetime
import hashlib
import logging
import mimetypes
from pathlib import Path, PurePosixPath
import re
from typing import Any
from urllib.parse import quote, unquote, urlsplit
from xml.sax.saxutils import escape as xml_escape

from fastapi import Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import get_client_ip
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import native_cas
from app.services.dl2_redirect import (
    DL2_DRIVE_SPECS,
    DL2_SUPPORTED,
    Dl2Error,
    build_rfc5987_content_disposition,
    dl2_adapter_cache,
    dl2_link_cache,
    dl2_stats,
    get_dl2_playback_options,
    is_dl2_enabled,
    is_streaming_direct_link,
    normalize_dl2_path,
    record_dl2_auth_failure,
    resolve_effective_quark_quality,
    resolve_for_redirect,
    resolve_for_redirect_in_fresh_session,
    schedule_next_episode_prewarm,
    should_force_quark_windowed_proxy,
)
from app.services.dl2_stream_proxy import proxy_stream_response
from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config
from app.services.webdav_accounts import AuthenticatedWebDavAccount

logger = logging.getLogger(__name__)

_STRM_DL_PATH_RE = re.compile(r"^/dl2?/([^/]+)/(.+)$")
_VIDEO_EXTS = frozenset({
    ".mkv", ".mp4", ".m4v", ".ts", ".m2ts", ".avi", ".mov",
    ".wmv", ".flv", ".webm", ".rmvb", ".rm", ".iso", ".mpg", ".mpeg",
})
_SIDECAR_EXTS = frozenset({
    ".nfo", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp",
    ".srt", ".ass", ".ssa", ".sub", ".vtt", ".idx", ".sup", ".lrc", ".txt",
})
_MIME_OVERRIDES: dict[str, str] = {
    ".mkv": "video/x-matroska",
    ".mp4": "video/mp4",
    ".m4v": "video/x-m4v",
    ".ts": "video/mp2t",
    ".m2ts": "video/mp2t",
    ".avi": "video/x-msvideo",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".flv": "video/x-flv",
    ".wmv": "video/x-ms-wmv",
    ".iso": "application/octet-stream",
    ".nfo": "application/xml; charset=utf-8",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".srt": "application/x-subrip; charset=utf-8",
    ".ass": "text/x-ssa; charset=utf-8",
    ".ssa": "text/x-ssa; charset=utf-8",
    ".vtt": "text/vtt; charset=utf-8",
}
_TRUE_302_DRIVE_KEYS = frozenset(
    key for key, spec in DL2_DRIVE_SPECS.items() if str(spec.mode or "") == "redirect"
)


@dataclass(frozen=True)
class ParsedStrmTarget:
    raw_url: str
    drive_key: str
    clean_path: str
    ext: str


@dataclass(frozen=True)
class WebDavEntry:
    rel_path: str  # POSIX relative to /dav/, "" for root, e.g. "电影/沙丘2 (2024)/沙丘2.2024.mkv"
    name: str
    is_dir: bool
    size: int
    mtime_utc: datetime
    etag: str
    content_type: str
    kind: str  # "dir" | "local_file" | "strm_video"
    local_path: Path | None = None
    strm_target: ParsedStrmTarget | None = None


def resolve_strm_root_dir(db: Session) -> Path | None:
    from app.core.net_safety import validate_strm_root_path

    cfg = load_dl302_config(get_or_create_dl302_setting(db))
    raw = str(cfg.get("strm_root_dir") or "").strip()
    if not raw:
        return None
    try:
        validate_strm_root_path(raw)
    except ValueError as exc:
        logger.warning("WebDAV 拒绝访问受限 STRM 根目录 raw=%s err=%s", raw, exc)
        return None
    root = Path(raw).resolve()
    if not root.exists() or not root.is_dir():
        return None
    return root


def _is_hidden_root_dir_name(name: str) -> bool:
    """屏蔽根目录下的隐藏目录与系统/备份内部目录（如 `.cache`、`/_artifacts-backup-*`、`/_回收`）。"""
    return str(name or "").startswith((".", "_"))


def list_media_library_top_dirs(db: Session) -> list[str]:
    """列出媒体库根目录下的一级子目录（供前端子账号白名单勾选）。"""
    root = resolve_strm_root_dir(db)
    if root is None:
        return []
    dirs: list[str] = []
    try:
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if _is_hidden_root_dir_name(child.name) or not child.is_dir():
                continue
            dirs.append(f"/{child.name}")
    except OSError as exc:
        logger.warning("枚举媒体库一级目录失败 root=%s err=%s", root, exc)
    return dirs


def normalize_dav_rel_path(raw_path: str | None) -> str | None:
    """规范化 WebDAV 相对路径，拦截路径穿越（`..` / 空字节 / 反斜杠逃逸）。"""
    text = str(raw_path or "").replace("\\", "/")
    if "\x00" in text:
        return None
    parts: list[str] = []
    for seg in text.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            return None
        parts.append(seg)
    return "/".join(parts)


def is_path_allowed_for_account(rel_path: str, allowed_roots: tuple[str, ...]) -> bool:
    if not allowed_roots:
        return True
    if not rel_path:
        return True
    norm = "/" + rel_path.strip("/")
    for root in allowed_roots:
        r = "/" + str(root or "").strip("/")
        if r == "/":
            return True
        if norm == r or norm.startswith(r + "/"):
            return True
        # 允许访问被授权子目录的祖先目录以便逐级进入（例如授权 /电影/华语 时允许先进入 /电影）
        if r.startswith(norm + "/"):
            return True
    return False


def _guess_mime(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def parse_strm_file(strm_path: Path) -> ParsedStrmTarget | None:
    try:
        raw = strm_path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError as exc:
        logger.debug("读取 .strm 文件失败 path=%s err=%s", strm_path, exc)
        return None
    if not raw:
        return None
    first_line = raw.splitlines()[0].strip()
    parsed = urlsplit(first_line)
    m = _STRM_DL_PATH_RE.match(parsed.path or "")
    if not m:
        return None
    drive_key = str(m.group(1) or "").strip().lower()
    clean_path = unquote(str(m.group(2) or "")).lstrip("/")
    if not drive_key or not clean_path:
        return None
    ext = PurePosixPath(clean_path).suffix.lower()
    if ext not in _VIDEO_EXTS:
        ext = ".mkv"
    return ParsedStrmTarget(
        raw_url=first_line,
        drive_key=drive_key,
        clean_path=clean_path,
        ext=ext,
    )


def _virtual_video_name_from_strm(strm_path: Path, target: ParsedStrmTarget) -> str:
    stem = strm_path.stem
    if PurePosixPath(stem).suffix.lower() in _VIDEO_EXTS:
        return stem
    return f"{stem}{target.ext}"


def _make_etag(seed: str, size: int, mtime_ts: float) -> str:
    raw = f"{seed}:{size}:{int(mtime_ts)}".encode("utf-8")
    return f'"{hashlib.md5(raw).hexdigest()}"'


def _batch_lookup_cached_sizes(db: Session, targets: list[ParsedStrmTarget]) -> dict[str, int]:
    """P2-2 (M-20): 按 (drive_type, full_path) 分片批量查询 `DriveAccountLsdirCache` 真实体积（支持 .cas 去后缀，防跨盘撞体积）。"""
    if not targets:
        return {}

    def _effective_path(raw: str) -> str:
        p = str(raw or "").lstrip("/")
        if p.lower().endswith(".cas"):
            p = p[:-4]
        return p

    names = sorted({PurePosixPath(_effective_path(t.clean_path)).name for t in targets if _effective_path(t.clean_path)})
    if not names:
        return {}

    rows: list[tuple[Any, Any, Any, Any]] = []
    chunk_size = 400
    for i in range(0, len(names), chunk_size):
        batch = names[i : i + chunk_size]
        rows.extend(
            db.execute(
                select(
                    DriveAccountLsdirCache.drive_type,
                    DriveAccountLsdirCache.full_path,
                    DriveAccountLsdirCache.name,
                    DriveAccountLsdirCache.size,
                ).where(
                    DriveAccountLsdirCache.is_dir.is_(False),
                    DriveAccountLsdirCache.name.in_(batch),
                )
            ).all()
        )

    by_drive_suffix: list[tuple[str, str, int]] = []
    by_drive_name: dict[tuple[str, str], int] = {}
    by_any_name: dict[str, int] = {}
    for drive_type, full_path, name, size in rows:
        sz = int(size or 0)
        if sz <= 0:
            continue
        dt_norm = str(drive_type or "").strip().lower()
        fp_norm = "/" + str(full_path or "").strip().lstrip("/")
        by_drive_suffix.append((dt_norm, fp_norm, sz))
        if name:
            n_str = str(name)
            if dt_norm and (dt_norm, n_str) not in by_drive_name:
                by_drive_name[(dt_norm, n_str)] = sz
            if n_str not in by_any_name:
                by_any_name[n_str] = sz

    size_map: dict[str, int] = {}
    for t in targets:
        eff_clean = _effective_path(t.clean_path)
        if not eff_clean:
            continue
        want_dt = str(DL2_SUPPORTED.get(t.drive_key, "") or "").strip().lower()
        want_suffix = "/" + eff_clean.lstrip("/")
        want_name = PurePosixPath(eff_clean).name
        matched = 0
        if want_dt:
            for dt_norm, fp_norm, sz in by_drive_suffix:
                if dt_norm == want_dt and (fp_norm == want_suffix or fp_norm.endswith(want_suffix)):
                    matched = sz
                    break
            if matched <= 0:
                matched = by_drive_name.get((want_dt, want_name), 0)
        else:
            for _dt_norm, fp_norm, sz in by_drive_suffix:
                if fp_norm == want_suffix or fp_norm.endswith(want_suffix):
                    matched = sz
                    break
            if matched <= 0:
                matched = by_any_name.get(want_name, 0)
        if matched > 0:
            size_map[t.clean_path] = matched
    return size_map


def _safe_child_path(root: Path, rel_path: str) -> Path | None:
    candidate = (root / rel_path) if rel_path else root
    try:
        resolved = candidate.resolve()
        resolved.relative_to(root)
    except Exception as exc:
        logger.debug("WebDAV 路径越界拦截 rel_path=%r err=%s", rel_path, exc)
        return None
    return resolved


def list_directory_entries(
    db: Session,
    *,
    root: Path,
    rel_dir: str,
    allowed_roots: tuple[str, ...],
) -> list[WebDavEntry]:
    """列举虚拟媒体库目录下的所有可见条目（目录 + 融合后视频 + 本地侧车，隐藏 .strm 与隐藏文件）。"""
    dir_path = _safe_child_path(root, rel_dir)
    if dir_path is None or not dir_path.exists() or not dir_path.is_dir():
        return []

    raw_children: list[Path] = []
    try:
        raw_children = sorted(dir_path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as exc:
        logger.warning("读取媒体库目录失败 path=%s err=%s", dir_path, exc)
        return []

    parsed_strms: list[tuple[Path, ParsedStrmTarget, str]] = []
    for child in raw_children:
        if child.name.startswith("."):
            continue
        if child.is_file() and child.suffix.lower() == ".strm":
            parsed = parse_strm_file(child)
            if parsed is not None:
                vname = _virtual_video_name_from_strm(child, parsed)
                parsed_strms.append((child, parsed, vname))

    size_map = _batch_lookup_cached_sizes(db, [p for _, p, _ in parsed_strms])
    strm_by_virtual_name: dict[str, tuple[Path, ParsedStrmTarget]] = {
        vname: (sp, target) for sp, target, vname in parsed_strms
    }

    entries: list[WebDavEntry] = []
    emitted_names: set[str] = set()
    for child in raw_children:
        if child.name.startswith("."):
            continue
        if child.is_dir():
            if not rel_dir and _is_hidden_root_dir_name(child.name):
                continue
            child_rel = f"{rel_dir}/{child.name}".strip("/")
            if not is_path_allowed_for_account(child_rel, allowed_roots):
                continue
            st = child.stat()
            mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
            entries.append(
                WebDavEntry(
                    rel_path=child_rel,
                    name=child.name,
                    is_dir=True,
                    size=0,
                    mtime_utc=mtime,
                    etag=_make_etag(f"dir:{child_rel}", 0, st.st_mtime),
                    content_type="httpd/unix-directory",
                    kind="dir",
                    local_path=child,
                )
            )
            emitted_names.add(child.name)
            continue

        ext = child.suffix.lower()
        if ext == ".strm":
            continue
        if ext not in _SIDECAR_EXTS and ext not in _VIDEO_EXTS:
            continue
        if child.name in strm_by_virtual_name:
            # 若同目录已有同名真实本地视频，优先本地文件
            strm_by_virtual_name.pop(child.name, None)
        child_rel = f"{rel_dir}/{child.name}".strip("/")
        if not is_path_allowed_for_account(child_rel, allowed_roots):
            continue
        st = child.stat()
        mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
        entries.append(
            WebDavEntry(
                rel_path=child_rel,
                name=child.name,
                is_dir=False,
                size=int(st.st_size),
                mtime_utc=mtime,
                etag=_make_etag(f"local:{child_rel}", int(st.st_size), st.st_mtime),
                content_type=_guess_mime(child.name),
                kind="local_file",
                local_path=child,
            )
        )
        emitted_names.add(child.name)

    for sp, target, vname in parsed_strms:
        if vname in emitted_names:
            continue
        child_rel = f"{rel_dir}/{vname}".strip("/")
        if not is_path_allowed_for_account(child_rel, allowed_roots):
            continue
        st = sp.stat()
        mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
        real_size = int(size_map.get(target.clean_path) or 0)
        entries.append(
            WebDavEntry(
                rel_path=child_rel,
                name=vname,
                is_dir=False,
                size=real_size,
                mtime_utc=mtime,
                etag=_make_etag(f"strm:{target.drive_key}:{target.clean_path}", real_size, st.st_mtime),
                content_type=_guess_mime(vname),
                kind="strm_video",
                local_path=sp,
                strm_target=target,
            )
        )
        emitted_names.add(vname)

    entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
    return entries


def resolve_webdav_entry(
    db: Session,
    *,
    root: Path,
    rel_path: str,
    allowed_roots: tuple[str, ...],
) -> tuple[WebDavEntry | None, str]:
    """解析单个 WebDAV 路径，返回 `(entry, status)`，status 为 `ok` / `forbidden` / `not_found`。"""
    if not is_path_allowed_for_account(rel_path, allowed_roots):
        return None, "forbidden"

    if not rel_path:
        st = root.stat()
        return (
            WebDavEntry(
                rel_path="",
                name="",
                is_dir=True,
                size=0,
                mtime_utc=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
                etag=_make_etag("dir:/", 0, st.st_mtime),
                content_type="httpd/unix-directory",
                kind="dir",
                local_path=root,
            ),
            "ok",
        )

    parts = [p for p in rel_path.split("/") if p]
    if any(p.startswith(".") for p in parts) or (parts and _is_hidden_root_dir_name(parts[0])):
        return None, "not_found"

    # 先检查是否直接命中物理目录或本地文件（侧车/本地视频，但屏蔽原始 .strm 直接暴露）
    direct = _safe_child_path(root, rel_path)
    if direct is not None and direct.exists():
        if direct.name.startswith("."):
            return None, "not_found"
        if direct.is_dir():
            st = direct.stat()
            return (
                WebDavEntry(
                    rel_path=rel_path,
                    name=direct.name,
                    is_dir=True,
                    size=0,
                    mtime_utc=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
                    etag=_make_etag(f"dir:{rel_path}", 0, st.st_mtime),
                    content_type="httpd/unix-directory",
                    kind="dir",
                    local_path=direct,
                ),
                "ok",
            )
        if direct.is_file() and direct.suffix.lower() != ".strm":
            ext = direct.suffix.lower()
            if ext in _SIDECAR_EXTS or ext in _VIDEO_EXTS:
                st = direct.stat()
                return (
                    WebDavEntry(
                        rel_path=rel_path,
                        name=direct.name,
                        is_dir=False,
                        size=int(st.st_size),
                        mtime_utc=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
                        etag=_make_etag(f"local:{rel_path}", int(st.st_size), st.st_mtime),
                        content_type=_guess_mime(direct.name),
                        kind="local_file",
                        local_path=direct,
                    ),
                    "ok",
                )

    # 再检查是否命中融合后的虚拟视频（由父目录内 `.strm` 投影而来）
    parent_rel = str(PurePosixPath(rel_path).parent)
    if parent_rel == ".":
        parent_rel = ""
    target_name = PurePosixPath(rel_path).name
    parent_dir = _safe_child_path(root, parent_rel)
    if parent_dir is None or not parent_dir.exists() or not parent_dir.is_dir():
        return None, "not_found"

    # 快速匹配：<stem>.strm 或 <name>.strm
    stem_candidate = parent_dir / f"{PurePosixPath(target_name).stem}.strm"
    full_candidate = parent_dir / f"{target_name}.strm"
    candidates = [c for c in (stem_candidate, full_candidate) if c.exists() and c.is_file()]
    for sp in candidates:
        parsed = parse_strm_file(sp)
        if parsed is None:
            continue
        vname = _virtual_video_name_from_strm(sp, parsed)
        if vname == target_name:
            st = sp.stat()
            size_map = _batch_lookup_cached_sizes(db, [parsed])
            real_size = int(size_map.get(parsed.clean_path) or 0)
            return (
                WebDavEntry(
                    rel_path=rel_path,
                    name=vname,
                    is_dir=False,
                    size=real_size,
                    mtime_utc=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
                    etag=_make_etag(f"strm:{parsed.drive_key}:{parsed.clean_path}", real_size, st.st_mtime),
                    content_type=_guess_mime(vname),
                    kind="strm_video",
                    local_path=sp,
                    strm_target=parsed,
                ),
                "ok",
            )
    return None, "not_found"


def _format_dav_href(rel_path: str, is_dir: bool) -> str:
    clean = rel_path.strip("/")
    if not clean:
        return "/dav/"
    encoded = quote(clean, safe="/")
    return f"/dav/{encoded}/" if is_dir else f"/dav/{encoded}"


def build_multistatus_xml(entries: list[WebDavEntry]) -> bytes:
    """生成严格符合 RFC 4918 与 8 大客户端兼容规范的 `207 Multi-Status` XML。"""
    parts: list[str] = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<D:multistatus xmlns:D="DAV:">',
    ]
    for entry in entries:
        href = xml_escape(_format_dav_href(entry.rel_path, entry.is_dir))
        display_name = xml_escape(entry.name or "dav")
        last_mod = format_datetime(entry.mtime_utc, usegmt=True)
        created = entry.mtime_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        etag = xml_escape(entry.etag)
        parts.append("  <D:response>")
        parts.append(f"    <D:href>{href}</D:href>")
        parts.append("    <D:propstat>")
        parts.append("      <D:prop>")
        parts.append(f"        <D:displayname>{display_name}</D:displayname>")
        parts.append(f"        <D:getlastmodified>{last_mod}</D:getlastmodified>")
        parts.append(f"        <D:creationdate>{created}</D:creationdate>")
        parts.append(f"        <D:getetag>{etag}</D:getetag>")
        if entry.is_dir:
            parts.append("        <D:resourcetype><D:collection/></D:resourcetype>")
        else:
            parts.append("        <D:resourcetype/>")
            parts.append(f"        <D:getcontentlength>{max(0, int(entry.size))}</D:getcontentlength>")
            parts.append(f"        <D:getcontenttype>{xml_escape(entry.content_type)}</D:getcontenttype>")
        parts.append("      </D:prop>")
        parts.append("      <D:status>HTTP/1.1 200 OK</D:status>")
        parts.append("    </D:propstat>")
        parts.append("  </D:response>")
    parts.append("</D:multistatus>")
    return ("\n".join(parts) + "\n").encode("utf-8")


def build_virtual_video_head_response(entry: WebDavEntry) -> Response:
    """视频 HEAD 直接返回 200 OK + 真实体积与 MIME（0 次网盘 API 调用，绕过天翼 S3 拒 HEAD 403）。"""
    headers = {
        "Content-Type": entry.content_type,
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Pragma": "no-cache",
        "ETag": entry.etag,
        "Last-Modified": format_datetime(entry.mtime_utc, usegmt=True),
        "X-WebDAV-Source": "strm-virtual",
    }
    if entry.size > 0:
        headers["Content-Length"] = str(int(entry.size))
    return Response(status_code=200, headers=headers)


def _find_cas_302_backup_sources(db: Session, clean_path: str) -> list[tuple[str, str]]:
    """P2-2 (M-20): 查询全部健康（enabled & active）的 `.cas` 真 302 备源列表，支持依次降级。"""
    dl_cfg = load_dl302_config(get_or_create_dl302_setting(db))
    cas_root = str(dl_cfg.get("cas_root_dir") or "").strip()
    manifest = native_cas.read_local_cas_manifest(clean_path, cas_root_dir=cas_root)
    if not manifest:
        return []
    sources = manifest.get("sources") or []
    if not sources:
        return []
    healthy_drive_types = {
        str(dt or "").strip().lower()
        for dt in db.execute(
            select(DriveAccount.drive_type).where(
                DriveAccount.enabled.is_(True),
                DriveAccount.runtime_status == "active",
            )
        ).scalars().all()
        if str(dt or "").strip()
    }
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for src in sources:
        if not isinstance(src, dict):
            continue
        dkey = str(src.get("drive") or "").strip().lower()
        spath = str(src.get("path") or "").strip().lstrip("/")
        if dkey not in _TRUE_302_DRIVE_KEYS or not spath:
            continue
        dt_target = str(DL2_SUPPORTED.get(dkey, "") or "").strip().lower()
        if dt_target and dt_target not in healthy_drive_types:
            continue
        pair = (dkey, spath)
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


def _find_cas_302_backup_source(db: Session, clean_path: str) -> tuple[str, str] | None:
    """兼容旧单返回签名：返回首个健康 `.cas` 真 302 备源。"""
    items = _find_cas_302_backup_sources(db, clean_path)
    return items[0] if items else None


async def build_virtual_video_get_response(
    db: Session | None,
    request: Request,
    entry: WebDavEntry,
    *,
    account: AuthenticatedWebDavAccount,
) -> Response:
    """响应 WebDAV 视频 GET：真 302 盘（含 .cas 302 备源）返 302 Found；非 302 盘按账号策略决定代理或拒绝。"""
    from app.db.session import engine as db_engine, get_db, session_scope

    target = entry.strm_target
    if target is None:
        return Response(status_code=404)
    if not is_dl2_enabled():
        return Response(
            status_code=503,
            content="DL2 playback engine is disabled",
            headers={"X-WebDAV-Reason": "DL2_DISABLED"},
        )

    ua = str(request.headers.get("user-agent") or "")
    client_ip = get_client_ip(request)
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    use_override_db = (db is not None) and (get_db in overrides or True)

    orig_drive_key = target.drive_key
    orig_clean_path = normalize_dl2_path(target.clean_path, decode=False)
    spec = DL2_DRIVE_SPECS.get(orig_drive_key)
    backup_candidates: list[tuple[str, str]] = []

    if db is not None:
        playback_opts = get_dl2_playback_options(db)
        if spec is not None and str(spec.mode or "") == "proxy":
            backup_candidates = [
                (b_dk, normalize_dl2_path(b_path, decode=False))
                for b_dk, b_path in _find_cas_302_backup_sources(db, orig_clean_path)
            ]
    else:
        def _load_opts_and_backups() -> tuple[dict[str, Any], list[tuple[str, str]]]:
            with session_scope(auto_commit=False) as sdb:
                opts = get_dl2_playback_options(sdb)
                bkps = (
                    [
                        (b_dk, normalize_dl2_path(b_path, decode=False))
                        for b_dk, b_path in _find_cas_302_backup_sources(sdb, orig_clean_path)
                    ]
                    if (spec is not None and str(spec.mode or "") == "proxy")
                    else []
                )
                return opts, bkps

        playback_opts, backup_candidates = await asyncio.to_thread(_load_opts_and_backups)

    refresh_bind: Any = db.get_bind() if db is not None else db_engine
    attempts: list[tuple[str, str, bool]] = [
        (b_dk, b_path, True) for b_dk, b_path in backup_candidates
    ]
    attempts.append((orig_drive_key, orig_clean_path, False))

    drive_key = orig_drive_key
    clean_path = orig_clean_path
    cas_promoted = False
    eff_quality = ""
    link = None
    cache_state = "miss"
    resolve_ms = 0.0
    hop_ms = 0.0
    last_exc: Dl2Error | None = None

    for cand_dk, cand_path, is_cas_bkp in attempts:
        cand_quality = resolve_effective_quark_quality(
            cand_dk,
            playback_opts,
            client_ip=client_ip,
        )
        try:
            if db is not None and (get_db in overrides or use_override_db):
                link, cache_state, resolve_ms, hop_ms = resolve_for_redirect(
                    db,
                    cand_dk,
                    cand_path,
                    user_agent=ua,
                    client_ip=client_ip,
                    nocache=False,
                    is_head=False,
                    quality=cand_quality,
                    already_decoded=True,
                )
            else:
                def _resolve_in_thread(dk=cand_dk, cp=cand_path, q=cand_quality):
                    return resolve_for_redirect_in_fresh_session(
                        refresh_bind,
                        dk,
                        cp,
                        user_agent=ua,
                        client_ip=client_ip,
                        nocache=False,
                        is_head=False,
                        quality=q,
                        already_decoded=True,
                    )

                link, cache_state, resolve_ms, hop_ms = await asyncio.to_thread(_resolve_in_thread)
            drive_key = cand_dk
            clean_path = cand_path
            cas_promoted = is_cas_bkp
            eff_quality = cand_quality
            break
        except Dl2Error as exc:
            last_exc = exc
            if is_cas_bkp:
                logger.warning(
                    "WebDAV .cas 302 备源解析失败，降级下一备源/原盘 drive=%s path=%s err=%s",
                    cand_dk,
                    cand_path,
                    exc,
                )
                continue
            logger.warning("WebDAV 播放直链解析失败 drive=%s path=%s err=%s", cand_dk, cand_path, exc)

    if link is None:
        exc = last_exc or Dl2Error("WebDAV 播放直链解析失败")
        return Response(
            status_code=int(getattr(exc, "http_status", 502) or 502),
            content=str(getattr(exc, "message", None) or exc),
            headers={"X-WebDAV-Reason": str(getattr(exc, "code", "DL2_RESOLVE_FAILED"))},
        )

    effective_mode = str(link.mode or "redirect")
    is_streaming_link = is_streaming_direct_link(link)
    is_quark_target = drive_key == "quark" or "quark.cn" in urlsplit(str(link.url or "")).netloc.lower()
    if is_quark_target and effective_mode == "redirect":
        force_proxy, _ = should_force_quark_windowed_proxy(
            request.headers.get("range"),
            is_head=False,
            transport_mode=str(playback_opts.get("quark_intranet_transport") or "auto"),
            is_m3u8=is_streaming_link,
        )
        if force_proxy:
            effective_mode = "proxy"

    if link.account_id > 0:
        schedule_next_episode_prewarm(
            drive_key=drive_key,
            clean_path=clean_path,
            account_id=link.account_id,
            user_agent=ua,
            quality=eff_quality,
            client_ip=client_ip,
        )
    dl2_stats.record_success(
        drive=drive_key,
        cache_hit=(cache_state in ("hit", "prewarm")),
        elapsed_ms=round(resolve_ms + hop_ms, 2),
        cache_state=cache_state,
        count_prewarm_hit=True,
    )

    if effective_mode == "proxy":
        if not account.allow_proxy_fallback:
            return Response(
                status_code=403,
                content=(
                    f"当前 WebDAV 子账号已关闭流式反代回退以保护外网/FRP 上行带宽；"
                    f"网盘 {drive_key} 无真 302 直链或 CAS 备源。"
                ),
                media_type="text/plain; charset=utf-8",
                headers={
                    "X-WebDAV-Mode": "blocked-proxy",
                    "X-WebDAV-Drive": drive_key,
                    "X-WebDAV-Reason": "PROXY_FALLBACK_DISABLED",
                },
            )
        active_account = {"id": int(link.account_id or 0), "name": str(link.account_name or "")}

        def _evict_on_auth() -> None:
            aid = int(active_account["id"] or 0)
            if aid > 0:
                dl2_adapter_cache.pop(aid)
                record_dl2_auth_failure(aid, active_account["name"], drive_key, "webdav_proxy_401_403")
                dl2_link_cache.evict_account_path(aid, clean_path)

        def _refresh_upstream() -> tuple[str, tuple[tuple[str, str], ...]]:
            old_id = int(active_account["id"] or 0)
            if old_id > 0:
                dl2_link_cache.evict_account_path(old_id, clean_path)
            refreshed, _, _, _ = resolve_for_redirect_in_fresh_session(
                refresh_bind,
                drive_key,
                clean_path,
                user_agent=ua,
                client_ip=client_ip,
                nocache=True,
                is_head=False,
                quality=eff_quality,
                already_decoded=True,
            )
            active_account["id"] = int(refreshed.account_id or 0)
            active_account["name"] = str(refreshed.account_name or "")
            return refreshed.url, refreshed.upstream_headers

        return await proxy_stream_response(
            request,
            drive_key=drive_key,
            clean_path=clean_path,
            fid=link.fid,
            account_id=int(link.account_id or 0),
            upstream_url=link.url,
            upstream_headers=link.upstream_headers,
            extra_headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
                "X-WebDAV-Mode": "proxy",
                "X-WebDAV-Drive": drive_key,
                "X-WebDAV-Cache": cache_state,
            },
            is_head=False,
            file_size=link.size,
            on_auth_error=_evict_on_auth,
            refresh_upstream=_refresh_upstream,
            proxy_url=str(getattr(link, "proxy_url", "") or ""),
        )

    # 真 302 直连：统一返回 302 Found（兼容 Infuse / VidHub / SenPlayer / Fileball / Kodi / AfuseKt / PotPlayer / RaiDrive）
    resp_headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Pragma": "no-cache",
        "X-WebDAV-Mode": "302-cas-backup" if cas_promoted else "302",
        "X-WebDAV-Drive": drive_key,
        "X-WebDAV-Cache": cache_state,
    }
    if not is_streaming_link:
        resp_headers["Content-Disposition"] = build_rfc5987_content_disposition(clean_path)
    return RedirectResponse(url=link.url, status_code=302, headers=resp_headers)


def build_local_file_response(entry: WebDavEntry, *, is_head: bool) -> Response:
    assert entry.local_path is not None
    headers = {
        "ETag": entry.etag,
        "Last-Modified": format_datetime(entry.mtime_utc, usegmt=True),
        "Accept-Ranges": "bytes",
        "X-WebDAV-Source": "local-sidecar",
    }
    if is_head:
        headers["Content-Length"] = str(int(entry.size))
        headers["Content-Type"] = entry.content_type
        return Response(status_code=200, headers=headers)
    return FileResponse(
        path=str(entry.local_path),
        media_type=entry.content_type,
        headers=headers,
    )


def run_webdav_self_test(db: Session) -> dict[str, Any]:
    """一键模拟客户端自检（验证 StrmRootDir、PROPFIND 根目录、首个虚拟视频 HEAD 元数据与真 302 兼容性）。"""
    from app.services.webdav_accounts import load_webdav_config_model

    cfg = load_webdav_config_model(db)
    root = resolve_strm_root_dir(db)
    checks: list[dict[str, Any]] = []
    if root is None:
        checks.append({
            "name": "STRM 媒体库根目录",
            "ok": False,
            "detail": "尚未配置或目录不存在，请先在「STRM 同步」配置有效的 StrmRootDir",
        })
        return {"ok": False, "enabled": cfg.enabled, "checks": checks}

    checks.append({"name": "STRM 媒体库根目录", "ok": True, "detail": str(root)})

    top_entries = list_directory_entries(db, root=root, rel_dir="", allowed_roots=())
    checks.append({
        "name": "PROPFIND 根目录融合列举",
        "ok": True,
        "detail": f"共发现 {len(top_entries)} 个顶层项目（0 次网盘 API 请求）",
    })

    # 寻找首个虚拟 .strm 视频样本（最多深入 3 层防大库遍历卡顿）
    sample_video: WebDavEntry | None = None
    queue: list[tuple[str, int]] = [("", 0)]
    visited_dirs = 0
    while queue and sample_video is None and visited_dirs < 40:
        cur_dir, depth = queue.pop(0)
        visited_dirs += 1
        items = top_entries if cur_dir == "" else list_directory_entries(db, root=root, rel_dir=cur_dir, allowed_roots=())
        for it in items:
            if it.kind == "strm_video":
                sample_video = it
                break
            if it.is_dir and depth < 3:
                queue.append((it.rel_path, depth + 1))

    if sample_video is not None and sample_video.strm_target is not None:
        dkey = sample_video.strm_target.drive_key
        is_true_302 = dkey in _TRUE_302_DRIVE_KEYS
        cas_hit = None if is_true_302 else _find_cas_302_backup_source(db, sample_video.strm_target.clean_path)
        mode_desc = (
            f"真 302 直连（{dkey}，0 家宽/FRP 视频上行）"
            if is_true_302
            else (
                f"命中 CAS 真 302 备源（{cas_hit[0]}）"
                if cas_hit
                else f"流式代理盘（{dkey}；若走 FRP 中转建议开启 CAS 自动秒传备源至 189/139）"
            )
        )
        checks.append({
            "name": "虚拟视频样本 HEAD / 路由预测",
            "ok": True,
            "detail": f"{sample_video.rel_path}（{sample_video.size} B，{sample_video.content_type}）→ {mode_desc}",
        })
    else:
        checks.append({
            "name": "虚拟视频样本 HEAD / 路由预测",
            "ok": True,
            "detail": "暂未在媒体库前 3 层发现 .strm 样本（已有侧车或待生成 STRM）",
        })

    enabled_accounts = [acc for acc in cfg.accounts if acc.enabled]
    checks.append({
        "name": "只读子账号就绪度",
        "ok": len(enabled_accounts) > 0,
        "detail": (
            f"已启用 {len(enabled_accounts)} 个只读子账号"
            if enabled_accounts
            else "尚未创建已启用的 WebDAV 只读子账号"
        ),
    })
    return {
        "ok": all(c["ok"] for c in checks),
        "enabled": bool(cfg.enabled),
        "checks": checks,
    }
