"""v2.45.0: 内置只读 WebDAV 协议端点（/dav 与 /dav/{dav_path:path}，不纳入 /api 与 OpenAPI 冒烟）。

支持方法：
- `OPTIONS`：返回 `DAV: 1`、`Allow: OPTIONS, GET, HEAD, PROPFIND`、`MS-Author-Via: DAV`；
- `PROPFIND`：仅允许 `Depth: 0 / 1`（拒绝 `Depth: infinity` 返 403），返回标准 `207 Multi-Status` XML；
- `HEAD` / `GET`：本地 NFO/海报/字幕直出磁盘，虚拟 `.strm` 视频 `HEAD` 零 API 返回 `200 OK`、`GET` 返回 `302 Found`（或按账号策略回退流式反代）；
- 全部写方法（`PUT / POST / DELETE / MKCOL / MOVE / COPY / PROPPATCH / LOCK / UNLOCK`）：一律 `405 Method Not Allowed`。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.core.net_safety import get_client_ip
from app.db.session import get_db
from app.services.webdav_accounts import authenticate_webdav_basic
from app.services.webdav_service import (
    build_local_file_response,
    build_multistatus_xml,
    build_virtual_video_get_response,
    build_virtual_video_head_response,
    list_directory_entries,
    normalize_dav_rel_path,
    resolve_strm_root_dir,
    resolve_webdav_entry,
)

router = APIRouter()

_DAV_ALLOW = "OPTIONS, GET, HEAD, PROPFIND"
_DAV_ALL_METHODS = [
    "OPTIONS",
    "GET",
    "HEAD",
    "PROPFIND",
    "PUT",
    "POST",
    "DELETE",
    "MKCOL",
    "MOVE",
    "COPY",
    "PROPPATCH",
    "LOCK",
    "UNLOCK",
]
_DAV_WRITE_METHODS = frozenset({"PUT", "POST", "DELETE", "MKCOL", "MOVE", "COPY", "PROPPATCH", "LOCK", "UNLOCK"})


def _unauthorized_response() -> Response:
    return Response(
        status_code=401,
        content="Authentication required",
        headers={
            "WWW-Authenticate": 'Basic realm="cloudautostrm WebDAV", charset="UTF-8"',
            "DAV": "1",
        },
    )


async def _handle_webdav_request(dav_path: str, request: Request, db: Session) -> Response:
    method = str(request.method or "GET").upper()
    client_ip = get_client_ip(request)
    ua = str(request.headers.get("user-agent") or "")

    account, auth_status = authenticate_webdav_basic(
        db,
        request.headers.get("authorization"),
        client_ip=client_ip,
        user_agent=ua,
    )
    if auth_status == "disabled":
        return Response(status_code=404, content="WebDAV service is disabled")
    if auth_status == "rate_limited":
        return Response(
            status_code=429,
            content="Too many authentication failures, please retry later",
            headers={"Retry-After": "60"},
        )
    if account is None:
        return _unauthorized_response()

    if method == "OPTIONS":
        return Response(
            status_code=200,
            headers={
                "DAV": "1",
                "Allow": _DAV_ALLOW,
                "MS-Author-Via": "DAV",
                "Accept-Ranges": "bytes",
            },
        )

    if method in _DAV_WRITE_METHODS:
        return Response(
            status_code=405,
            content="cloudautostrm WebDAV is read-only",
            headers={"Allow": _DAV_ALLOW},
        )

    rel_path = normalize_dav_rel_path(dav_path)
    if rel_path is None:
        return Response(status_code=400, content="Invalid WebDAV path")

    root = resolve_strm_root_dir(db)
    if root is None:
        return Response(status_code=503, content="STRM media library root is not configured")

    entry, status = resolve_webdav_entry(
        db,
        root=root,
        rel_path=rel_path,
        allowed_roots=account.allowed_roots,
    )
    if status == "forbidden":
        return Response(status_code=403, content="Directory not permitted for this WebDAV account")
    if entry is None:
        return Response(status_code=404, content="Not Found")

    if method == "PROPFIND":
        raw_depth = str(request.headers.get("depth", "1") or "1").strip().lower()
        if raw_depth == "infinity":
            return Response(status_code=403, content="Depth: infinity is not allowed")
        if raw_depth not in {"0", "1"}:
            return Response(status_code=400, content="Unsupported Depth header (use 0 or 1)")
        items = [entry]
        if raw_depth == "1" and entry.is_dir:
            items.extend(
                list_directory_entries(
                    db,
                    root=root,
                    rel_dir=entry.rel_path,
                    allowed_roots=account.allowed_roots,
                )
            )
        xml_bytes = build_multistatus_xml(items)
        return Response(
            status_code=207,
            content=xml_bytes,
            media_type='application/xml; charset="utf-8"',
            headers={"DAV": "1"},
        )

    if entry.is_dir:
        return Response(
            status_code=405,
            content="Directory cannot be downloaded directly; use PROPFIND",
            headers={"Allow": "OPTIONS, PROPFIND"},
        )

    if entry.kind == "local_file":
        return build_local_file_response(entry, is_head=(method == "HEAD"))

    if entry.kind == "strm_video":
        if method == "HEAD":
            return build_virtual_video_head_response(entry)
        return await build_virtual_video_get_response(db, request, entry, account=account)

    return Response(status_code=404)


@router.api_route("/dav", methods=_DAV_ALL_METHODS, include_in_schema=False)
async def webdav_root_endpoint(request: Request, db: Session = Depends(get_db)) -> Response:
    return await _handle_webdav_request("", request, db)


@router.api_route("/dav/{dav_path:path}", methods=_DAV_ALL_METHODS, include_in_schema=False)
async def webdav_path_endpoint(dav_path: str, request: Request, db: Session = Depends(get_db)) -> Response:
    return await _handle_webdav_request(dav_path, request, db)
