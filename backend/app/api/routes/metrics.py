"""F-047 指标导出 API：保留 `/api/metrics` JSON 快照并支持 Prometheus 文本格式（`?format=prometheus` 或 `/api/metrics/prometheus`）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.metrics import metrics_store
from app.core.permissions import TASK_READ
from app.db.session import get_db
from app.models.drive_account import DriveAccount
from app.models.operation_log import OperationLog
from app.models.playback_record import PlaybackRecord
from app.models.strm_scrape import StrmScrapeItem
from app.services import quota_scheduler

router = APIRouter()


def _prom_escape(val: str) -> str:
    return str(val or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def build_prometheus_text(db: Session) -> str:
    lines: list[str] = [
        "# HELP cloudautostrm_up Application liveness indicator (1=up)",
        "# TYPE cloudautostrm_up gauge",
        "cloudautostrm_up 1",
    ]

    # 1. 网盘账号统计
    lines.append("# HELP cloudautostrm_drive_accounts_total Total drive accounts by drive_type and runtime_status")
    lines.append("# TYPE cloudautostrm_drive_accounts_total gauge")
    drive_rows = db.execute(
        select(DriveAccount.drive_type, DriveAccount.runtime_status, func.count(DriveAccount.id))
        .group_by(DriveAccount.drive_type, DriveAccount.runtime_status)
    ).all()
    for dtype, rstatus, cnt in drive_rows:
        lines.append(
            f'cloudautostrm_drive_accounts_total{{drive_type="{_prom_escape(dtype or "unknown")}",status="{_prom_escape(rstatus or "unknown")}"}} {int(cnt or 0)}'
        )

    # 2. 近 24 小时运行日志聚合
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    lines.append("# HELP cloudautostrm_operation_logs_24h_total Operation log counts in last 24h by module and status")
    lines.append("# TYPE cloudautostrm_operation_logs_24h_total gauge")
    op_rows = db.execute(
        select(OperationLog.module, OperationLog.status, func.count(OperationLog.id))
        .where(OperationLog.started_at >= cutoff)
        .group_by(OperationLog.module, OperationLog.status)
    ).all()
    for mod, st, cnt in op_rows:
        lines.append(
            f'cloudautostrm_operation_logs_24h_total{{module="{_prom_escape(mod)}",status="{_prom_escape(st)}"}} {int(cnt or 0)}'
        )

    # 3. 302 播放遥测近 24 小时指标
    pb_rows = list(db.scalars(select(PlaybackRecord).where(PlaybackRecord.created_at >= cutoff)).all())
    pb_total = len(pb_rows)
    pb_hits = sum(1 for r in pb_rows if r.cache_hit)
    pb_errs = sum(1 for r in pb_rows if r.error_stage or (r.status_code and r.status_code >= 400))
    pb_avg_link = round(sum(int(r.link_ms or 0) for r in pb_rows) / pb_total, 2) if pb_total else 0.0
    pb_hit_ratio = round(pb_hits / pb_total, 4) if pb_total else 0.0
    lines.append("# HELP cloudautostrm_playback_requests_24h_total Playback requests in last 24h")
    lines.append("# TYPE cloudautostrm_playback_requests_24h_total gauge")
    lines.append(f"cloudautostrm_playback_requests_24h_total {pb_total}")
    lines.append("# HELP cloudautostrm_playback_errors_24h_total Playback errors in last 24h")
    lines.append("# TYPE cloudautostrm_playback_errors_24h_total gauge")
    lines.append(f"cloudautostrm_playback_errors_24h_total {pb_errs}")
    lines.append("# HELP cloudautostrm_playback_cache_hit_ratio Playback cache hit ratio in last 24h")
    lines.append("# TYPE cloudautostrm_playback_cache_hit_ratio gauge")
    lines.append(f"cloudautostrm_playback_cache_hit_ratio {pb_hit_ratio}")
    lines.append("# HELP cloudautostrm_playback_link_ms_avg Average 302 link resolve latency in ms")
    lines.append("# TYPE cloudautostrm_playback_link_ms_avg gauge")
    lines.append(f"cloudautostrm_playback_link_ms_avg {pb_avg_link}")

    # 4. STRM 索引与调度配额状态
    strm_total = int(db.execute(select(func.count(StrmScrapeItem.id))).scalar() or 0)
    qstate = quota_scheduler.get_runtime_status(db)
    rt = qstate["runtime"]
    lines.append("# HELP cloudautostrm_strm_indexed_files_total Indexed STRM files count")
    lines.append("# TYPE cloudautostrm_strm_indexed_files_total gauge")
    lines.append(f"cloudautostrm_strm_indexed_files_total {strm_total}")
    lines.append("# HELP cloudautostrm_scheduler_paused Whether global scheduler/quota gate is paused (1=paused)")
    lines.append("# TYPE cloudautostrm_scheduler_paused gauge")
    lines.append(f"cloudautostrm_scheduler_paused {1 if rt.get('paused') else 0}")
    lines.append("# HELP cloudautostrm_quota_active_slots Current active concurrency slots")
    lines.append("# TYPE cloudautostrm_quota_active_slots gauge")
    lines.append(f"cloudautostrm_quota_active_slots {int(rt.get('global_active') or 0)}")
    lines.append("# HELP cloudautostrm_quota_throttled_total Total quota throttle events since process start")
    lines.append("# TYPE cloudautostrm_quota_throttled_total counter")
    lines.append(f"cloudautostrm_quota_throttled_total {int(rt.get('throttled_total') or 0)}")

    # 5. HTTP 内存聚合指标
    snap = metrics_store.snapshot()
    if isinstance(snap, dict):
        lines.append("# HELP cloudautostrm_http_routes_tracked Tracked HTTP route buckets")
        lines.append("# TYPE cloudautostrm_http_routes_tracked gauge")
        lines.append(f"cloudautostrm_http_routes_tracked {len(snap)}")

    return "\n".join(lines) + "\n"


@router.get("/metrics", dependencies=[Depends(require_permissions(TASK_READ))])
def metrics(
    request: Request,
    format: str | None = Query(default=None),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
) -> Any:
    accept = str(request.headers.get("accept") or "").lower()
    if (format and format.strip().lower() == "prometheus") or ("text/plain" in accept and "application/json" not in accept):
        return PlainTextResponse(build_prometheus_text(db), media_type="text/plain; version=0.0.4; charset=utf-8")
    return {"metrics": metrics_store.snapshot()}


@router.get("/metrics/prometheus", dependencies=[Depends(require_permissions(TASK_READ))])
def metrics_prometheus(
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    return PlainTextResponse(build_prometheus_text(db), media_type="text/plain; version=0.0.4; charset=utf-8")
