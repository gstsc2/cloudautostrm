"""v2.61.0 Batch B: 纯开源壳（无核心边车）503 统一兜底路由。

当本进程不存在本地核心模块（`not core_client.is_local_core_available()`）时由 `main.py` 挂载，
对 `/dl2/*`、`/dl/*`、`/dav`、`/dav/*`、`/api/dl2/*` 统一返回结构化 HTTP 503 + `CORE_ENGINE_UNAVAILABLE`，
所有端点强制 `include_in_schema=False`，确保不污染 OpenAPI 契约。
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()

_FALLBACK_METHODS = [
    "GET",
    "HEAD",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "OPTIONS",
    "PROPFIND",
    "MKCOL",
    "COPY",
    "MOVE",
    "LOCK",
    "UNLOCK",
]

_FALLBACK_BODY = {
    "code": "CORE_ENGINE_UNAVAILABLE",
    "message": (
        "播放 / WebDAV / 原生 CAS 核心边车未安装："
        "请使用官方完整镜像（ghcr.io/hufangchao123/cloudautostrm）"
        "或按 docs/CORE_PROTOCOL.md 挂载核心边车"
    ),
}


external_router = APIRouter()


def _external_proxy_required() -> JSONResponse:
    return JSONResponse(status_code=503, content={
        "code": "CORE_EXTERNAL_PROXY_REQUIRED", "core_mode": "external",
        "message": "请在反向代理中将此路径转发至 CORE_BASE_URL 指向的外置核心。",
    })


for _path in ("/dl2/{path:path}", "/dl/{path:path}", "/dav", "/dav/{path:path}", "/api/dl2/{path:path}"):
    external_router.add_api_route(_path, _external_proxy_required, methods=_FALLBACK_METHODS, include_in_schema=False)


def _core_unavailable_response(_request: Request) -> JSONResponse:
    return JSONResponse(status_code=503, content=_FALLBACK_BODY)


@router.api_route("/dl2/{path:path}", methods=_FALLBACK_METHODS, include_in_schema=False)
def fallback_dl2(path: str, request: Request) -> JSONResponse:
    _ = path
    return _core_unavailable_response(request)


@router.api_route("/dl/{path:path}", methods=_FALLBACK_METHODS, include_in_schema=False)
def fallback_dl(path: str, request: Request) -> JSONResponse:
    _ = path
    return _core_unavailable_response(request)


@router.api_route("/dav", methods=_FALLBACK_METHODS, include_in_schema=False)
def fallback_dav_root(request: Request) -> JSONResponse:
    return _core_unavailable_response(request)


@router.api_route("/dav/{path:path}", methods=_FALLBACK_METHODS, include_in_schema=False)
def fallback_dav(path: str, request: Request) -> JSONResponse:
    _ = path
    return _core_unavailable_response(request)


@router.api_route("/api/dl2/{path:path}", methods=_FALLBACK_METHODS, include_in_schema=False)
def fallback_api_dl2(path: str, request: Request) -> JSONResponse:
    _ = path
    return _core_unavailable_response(request)
