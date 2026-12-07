"""Batch 3: 302 播放链路一键探针、自诊断建议与双进程回环指标聚合路由。"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.core.deps import require_permissions_scoped
from app.core.errors import forbidden
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ
from app.db.session import get_db, session_scope
from app.services.dl2_playback_probe import (
    build_internal_playback_stats_snapshot,
    collect_playback_diagnostics_hints,
    probe_playback_chain,
)

router = APIRouter()


class Dl2PlaybackProbeIn(BaseModel):
    strm_rel_path: str | None = Field(default=None, max_length=2048)
    url: str | None = Field(default=None, max_length=4096)
    drive: str | None = Field(default=None, max_length=32)
    path: str | None = Field(default=None, max_length=2048)
    user_agent: str = Field(default="cloudautostrm-probe/1.0", max_length=512)
    quality: str = Field(default="", max_length=64)
    mode: str = Field(default="", max_length=32)
    nocache: bool = True
    probe_upstream: bool = True


def _run_with_short_db(request: Request, fn: Any) -> Any:
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    override_fn = overrides.get(get_db)
    if callable(override_fn):
        res = override_fn()
        if hasattr(res, "__next__"):
            try:
                test_db = next(res)
                return fn(test_db)
            finally:
                next(res, None)
        return fn(res)
    with session_scope(auto_commit=False) as db:
        return fn(db)


def _ensure_loopback(request: Request) -> None:
    host = str(getattr(getattr(request, "client", None), "host", "") or "").strip()
    if host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
        raise forbidden("AUTH_FORBIDDEN", "仅允许本机回环调用")


@router.post("/probe", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
async def post_dl2_playback_probe(payload: Dl2PlaybackProbeIn, request: Request) -> dict[str, Any]:
    """一键执行端到端 302 播放链路探针（STRM/URL/网盘路径 -> 直链解析 -> 安全上游 Range 探活 -> 自诊断建议）。"""
    client_ip = get_client_ip(request)
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    has_db_override = callable(overrides.get(get_db))

    def _work() -> dict[str, Any]:
        probe_kwargs = dict(
            strm_rel_path=payload.strm_rel_path,
            url=payload.url,
            drive=payload.drive,
            path=payload.path,
            user_agent=payload.user_agent,
            client_ip=client_ip,
            quality=payload.quality,
            mode=payload.mode,
            nocache=payload.nocache,
            probe_upstream=payload.probe_upstream,
        )
        if has_db_override:
            return _run_with_short_db(request, lambda db: probe_playback_chain(db, **probe_kwargs))
        # M-10: 生产路径全程按阶段短会话，网络探活与解析阶段零持 DB 连接
        return probe_playback_chain(None, **probe_kwargs)

    return await asyncio.to_thread(_work)


@router.get("/diagnostics-hints", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
async def get_dl2_diagnostics_hints(request: Request) -> dict[str, Any]:
    """返回当前播放与 302 配置/运行时自诊断建议列表。"""

    def _work() -> dict[str, Any]:
        from app.services.playback_sync import fetch_playback_stats_snapshot

        stats = fetch_playback_stats_snapshot(timeout=1.5)
        hints = _run_with_short_db(
            request,
            lambda db: collect_playback_diagnostics_hints(db, stats_snapshot=stats),
        )
        return {"ok": True, "hints": hints}

    return await asyncio.to_thread(_work)


@router.get("/internal/stats", include_in_schema=False)
def get_dl2_internal_stats(request: Request) -> dict[str, Any]:
    """供控制面 :8000 /api/diagnostics/status 回环拉取播放进程 :8001 的真实运行指标（Nginx 已对外封锁）。"""
    _ensure_loopback(request)
    return build_internal_playback_stats_snapshot()
