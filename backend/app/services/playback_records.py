"""302 播放遥测服务（记录写入、分页查询、阶段耗时与缓存命中率聚合、过期清理）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models.playback_record import PlaybackRecord


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create_playback_record(db: Session, payload: dict[str, Any]) -> PlaybackRecord:
    stage_sum = sum(
        int(payload.get(k) or 0)
        for k in ("auth_ms", "rate_limit_ms", "resolve_ms", "output_ms", "stream_ms", "match_ms", "source_ms", "restore_ms", "link_ms")
    )
    total_ms = int(payload.get("total_ms") or 0) or stage_sum
    status_code = int(payload.get("status_code") or 302)
    client_ip = str(payload.get("client_ip") or "")[:64] or None
    file_path = payload.get("file_path")
    route = str(payload.get("route") or "")[:128]
    raw_sid = str(payload.get("session_id") or "").strip()[:64]
    if not raw_sid:
        bucket_10m = int(_now().timestamp() // 600)
        raw_sid = hashlib.sha1(f"{client_ip or 'unknown'}|{file_path or route}|{bucket_10m}".encode("utf-8")).hexdigest()[:16]
    resolve_ok_val = payload.get("resolve_ok")
    if resolve_ok_val is None:
        resolve_ok_val = bool(status_code < 400 and not payload.get("error_stage"))
    row = PlaybackRecord(
        session_id=raw_sid,
        method=str(payload.get("method") or "GET").strip().upper()[:16] or "GET",
        bytes_sent=max(0, int(payload.get("bytes_sent") or 0)),
        resolve_ok=bool(resolve_ok_val),
        resolve_reason=str(payload.get("resolve_reason") or "")[:256] or None,
        route=route,
        proxy_mode=str(payload.get("proxy_mode") or "302")[:32],
        file_path=file_path,
        media_title=str(payload.get("media_title") or "")[:512] or None,
        client_ip=client_ip,
        user_agent=str(payload.get("user_agent") or "")[:512] or None,
        cache_hit=bool(payload.get("cache_hit", False)),
        seed_source_drive=str(payload.get("seed_source_drive") or "")[:64] or None,
        seed_source_account=str(payload.get("seed_source_account") or "")[:128] or None,
        status_code=status_code,
        auth_ms=int(payload.get("auth_ms") or 0),
        rate_limit_ms=int(payload.get("rate_limit_ms") or 0),
        resolve_ms=int(payload.get("resolve_ms") or 0),
        output_ms=int(payload.get("output_ms") or 0),
        stream_ms=int(payload.get("stream_ms") or 0),
        match_ms=int(payload.get("match_ms") or 0),
        source_ms=int(payload.get("source_ms") or 0),
        restore_ms=int(payload.get("restore_ms") or 0),
        link_ms=int(payload.get("link_ms") or 0),
        total_ms=total_ms,
        error_stage=str(payload.get("error_stage") or "")[:64] or None,
        error_reason=payload.get("error_reason"),
    )
    db.add(row)
    db.flush()
    return row


def list_playback_records(
    db: Session,
    *,
    route: str | None = None,
    drive: str | None = None,
    cache_hit: bool | None = None,
    only_errors: bool = False,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    stmt = select(PlaybackRecord)
    if route and route.strip():
        stmt = stmt.where(PlaybackRecord.route == route.strip())
    if drive and drive.strip():
        stmt = stmt.where(PlaybackRecord.seed_source_drive == drive.strip())
    if cache_hit is not None:
        stmt = stmt.where(PlaybackRecord.cache_hit.is_(bool(cache_hit)))
    if only_errors:
        stmt = stmt.where(PlaybackRecord.error_stage.is_not(None))

    total = int(db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0)
    p = max(1, int(page))
    ps = max(1, min(200, int(page_size)))
    rows = list(
        db.scalars(stmt.order_by(PlaybackRecord.id.desc()).offset((p - 1) * ps).limit(ps)).all()
    )
    return {"total": total, "page": p, "page_size": ps, "items": rows}


def _classify_client(ua: str | None) -> str:
    raw = str(ua or "").strip()
    if not raw:
        return "unknown"
    low = raw.lower()
    for needle, label in (
        ("infuse", "Infuse"),
        ("vidhub", "VidHub"),
        ("senplayer", "SenPlayer"),
        ("emby", "Emby"),
        ("jellyfin", "Jellyfin"),
        ("plex", "Plex"),
        ("kodi", "Kodi"),
        ("mpv", "mpv"),
        ("vlc", "VLC"),
        ("iina", "IINA"),
        ("potplayer", "PotPlayer"),
        ("lavf", "FFmpeg/Lavf"),
        ("okhttp", "Android/OkHttp"),
        ("mozilla", "Browser"),
    ):
        if needle in low:
            return label
    return raw.split("/", 1)[0][:32] or "other"


def _utc_dt(dt: datetime | None) -> datetime:
    if dt is None:
        return _now()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_playback_stats(db: Session, *, hours: int = 24, top_n: int = 10) -> dict[str, Any]:
    h = max(1, min(24 * 90, int(hours)))
    now = _now()
    cutoff = now - timedelta(hours=h)
    rows = list(db.scalars(select(PlaybackRecord).where(PlaybackRecord.created_at >= cutoff)).all())
    total = len(rows)
    hits = sum(1 for r in rows if r.cache_hit)
    errors = sum(1 for r in rows if r.error_stage or (r.status_code and r.status_code >= 400))
    by_drive: dict[str, int] = {}
    by_error_stage: dict[str, int] = {}
    by_client: dict[str, int] = {}
    by_route: dict[str, int] = {}

    # 趋势分桶：<= 72 小时按小时分桶，否则按天分桶，并补齐空桶便于图表展示
    granularity = "hour" if h <= 72 else "day"
    buckets: dict[str, dict[str, Any]] = {}
    if granularity == "hour":
        cursor = cutoff.replace(minute=0, second=0, microsecond=0)
        end = now.replace(minute=0, second=0, microsecond=0)
        while cursor <= end:
            key = cursor.strftime("%m-%d %H:00")
            buckets[key] = {"bucket": key, "total": 0, "cache_hits": 0, "errors": 0, "_ms_sum": 0}
            cursor += timedelta(hours=1)
    else:
        cursor = cutoff.replace(hour=0, minute=0, second=0, microsecond=0)
        end = now.replace(hour=0, minute=0, second=0, microsecond=0)
        while cursor <= end:
            key = cursor.strftime("%Y-%m-%d")
            buckets[key] = {"bucket": key, "total": 0, "cache_hits": 0, "errors": 0, "_ms_sum": 0}
            cursor += timedelta(days=1)

    hot_map: dict[str, dict[str, Any]] = {}

    for r in rows:
        dkey = r.seed_source_drive or "unknown"
        by_drive[dkey] = by_drive.get(dkey, 0) + 1
        if r.error_stage:
            by_error_stage[r.error_stage] = by_error_stage.get(r.error_stage, 0) + 1
        ckey = _classify_client(r.user_agent)
        by_client[ckey] = by_client.get(ckey, 0) + 1
        rkey = (r.route or r.proxy_mode or "302").strip() or "302"
        by_route[rkey] = by_route.get(rkey, 0) + 1

        ts = _utc_dt(r.created_at)
        bkey = ts.strftime("%m-%d %H:00") if granularity == "hour" else ts.strftime("%Y-%m-%d")
        slot = buckets.setdefault(bkey, {"bucket": bkey, "total": 0, "cache_hits": 0, "errors": 0, "_ms_sum": 0})
        slot["total"] += 1
        if r.cache_hit:
            slot["cache_hits"] += 1
        if r.error_stage or (r.status_code and r.status_code >= 400):
            slot["errors"] += 1
        # L2: 趋势与热点平均耗时按「换链/首包耗时」统计（剔除 stream_ms 整片传输时间，避免 1GB 传输拉歪平均耗时）
        latency_ms = max(0, int(r.total_ms or 0) - int(r.stream_ms or 0))
        if latency_ms == 0 and int(r.link_ms or 0) > 0:
            latency_ms = int(r.link_ms or 0)
        slot["_ms_sum"] += latency_ms

        title = (r.media_title or "").strip()
        if not title and r.file_path:
            title = r.file_path.rstrip("/").rsplit("/", 1)[-1]
        if title:
            hkey = title.lower()
            entry = hot_map.get(hkey)
            if entry is None:
                entry = {
                    "title": title[:256],
                    "file_path": r.file_path,
                    "plays": 0,
                    "cache_hits": 0,
                    "_ms_sum": 0,
                    "last_played_at": ts,
                }
                hot_map[hkey] = entry
            entry["plays"] += 1
            if r.cache_hit:
                entry["cache_hits"] += 1
            entry["_ms_sum"] += latency_ms
            if ts > entry["last_played_at"]:
                entry["last_played_at"] = ts
                if r.file_path:
                    entry["file_path"] = r.file_path

    def _avg(attr: str) -> float:
        if not total:
            return 0.0
        return round(sum(int(getattr(r, attr) or 0) for r in rows) / total, 1)

    trend = [
        {
            "bucket": b["bucket"],
            "total": b["total"],
            "cache_hits": b["cache_hits"],
            "errors": b["errors"],
            "avg_total_ms": round(b["_ms_sum"] / b["total"], 1) if b["total"] else 0.0,
        }
        for b in buckets.values()
    ]

    limit = max(1, min(50, int(top_n)))
    hot_items = [
        {
            "title": e["title"],
            "file_path": e["file_path"],
            "plays": e["plays"],
            "cache_hits": e["cache_hits"],
            "avg_ms": round(e["_ms_sum"] / e["plays"], 1) if e["plays"] else 0.0,
            "last_played_at": e["last_played_at"],
        }
        for e in sorted(hot_map.values(), key=lambda x: (-x["plays"], -x["last_played_at"].timestamp()))[:limit]
    ]

    sorted_clients = dict(sorted(by_client.items(), key=lambda kv: -kv[1])[:10])

    return {
        "hours": h,
        "total": total,
        "cache_hits": hits,
        "cache_hit_rate": round(hits / total, 4) if total else 0.0,
        "errors": errors,
        "avg_ms": {
            "total": _avg("total_ms"),
            "auth": _avg("auth_ms"),
            "resolve": _avg("resolve_ms"),
            "link": _avg("link_ms"),
            "stream": _avg("stream_ms"),
        },
        "by_drive": by_drive,
        "by_error_stage": by_error_stage,
        "by_client": sorted_clients,
        "by_route": by_route,
        "trend_granularity": granularity,
        "trend": trend,
        "hot_items": hot_items,
    }


def list_playback_sessions(
    db: Session,
    *,
    drive: str | None = None,
    only_errors: bool = False,
    hours: int = 168,
    page: int = 1,
    page_size: int = 30,
) -> dict[str, Any]:
    """F-053 + L4: 按 session_id 聚合播放器分片/探针子请求为「每次播放」人类可读会话列表。"""
    h = max(1, min(24 * 90, int(hours)))
    cutoff = _now() - timedelta(hours=h)
    stmt = select(PlaybackRecord).where(PlaybackRecord.created_at >= cutoff)
    if drive and drive.strip():
        stmt = stmt.where(PlaybackRecord.seed_source_drive == drive.strip())
    rows = list(db.scalars(stmt.order_by(PlaybackRecord.id.desc()).limit(5000)).all())

    groups: dict[str, dict[str, Any]] = {}
    for r in rows:
        ts = _utc_dt(r.created_at)
        sid = str(r.session_id or "").strip()
        if not sid:
            bucket_10m = int(ts.timestamp() // 600)
            sid = hashlib.sha1(f"{r.client_ip or 'unknown'}|{r.file_path or r.route}|{bucket_10m}".encode("utf-8")).hexdigest()[:16]
        g = groups.get(sid)
        is_err = bool(r.error_stage or (r.status_code and r.status_code >= 400) or (r.resolve_ok is False))
        client_label = _classify_client(r.user_agent)
        title = (r.media_title or "").strip() or (
            r.file_path.rstrip("/").rsplit("/", 1)[-1] if r.file_path else (r.route or "未知影片")
        )
        if g is None:
            g = {
                "session_id": sid,
                "media_title": title[:256],
                "file_path": r.file_path,
                "client": client_label,
                "client_ip": r.client_ip,
                "drive": r.seed_source_drive,
                "proxy_mode": r.proxy_mode,
                "request_count": 0,
                "bytes_sent": 0,
                "_link_ms_sum": 0,
                "_link_ms_cnt": 0,
                "cache_hits": 0,
                "errors": 0,
                "resolve_ok": not is_err,
                "resolve_reason": r.resolve_reason or r.error_reason,
                "started_at": ts,
                "last_at": ts,
            }
            groups[sid] = g

        g["request_count"] += 1
        g["bytes_sent"] += max(0, int(r.bytes_sent or 0))
        if int(r.link_ms or 0) > 0:
            g["_link_ms_sum"] += int(r.link_ms or 0)
            g["_link_ms_cnt"] += 1
        if r.cache_hit:
            g["cache_hits"] += 1
        if is_err:
            g["errors"] += 1
            g["resolve_ok"] = False
            if r.error_reason or r.resolve_reason:
                g["resolve_reason"] = r.error_reason or r.resolve_reason
        if g["client"] == "unknown" and client_label != "unknown":
            g["client"] = client_label
        if not g["drive"] and r.seed_source_drive:
            g["drive"] = r.seed_source_drive
        if ts < g["started_at"]:
            g["started_at"] = ts
        if ts > g["last_at"]:
            g["last_at"] = ts

    sessions = list(groups.values())
    if only_errors:
        sessions = [s for s in sessions if s["errors"] > 0 or not s["resolve_ok"]]
    sessions.sort(key=lambda x: x["last_at"], reverse=True)

    total = len(sessions)
    p = max(1, int(page))
    ps = max(1, min(100, int(page_size)))
    page_items = []
    for s in sessions[(p - 1) * ps : p * ps]:
        avg_link = round(s["_link_ms_sum"] / s["_link_ms_cnt"], 1) if s["_link_ms_cnt"] else 0.0
        page_items.append(
            {
                "session_id": s["session_id"],
                "media_title": s["media_title"],
                "file_path": s["file_path"],
                "client": s["client"],
                "client_ip": s["client_ip"],
                "drive": s["drive"],
                "proxy_mode": s["proxy_mode"],
                "request_count": s["request_count"],
                "bytes_sent": s["bytes_sent"],
                "avg_link_ms": avg_link,
                "cache_hits": s["cache_hits"],
                "errors": s["errors"],
                "resolve_ok": s["resolve_ok"],
                "resolve_reason": s["resolve_reason"],
                "started_at": s["started_at"],
                "last_at": s["last_at"],
            }
        )
    return {"total": total, "page": p, "page_size": ps, "items": page_items}


def purge_old_records(db: Session, *, retention_days: int = 30) -> int:
    cutoff = _now() - timedelta(days=max(1, int(retention_days)))
    res = db.execute(delete(PlaybackRecord).where(PlaybackRecord.created_at < cutoff))
    return int(getattr(res, "rowcount", 0) or 0)


# ---------------------------------------------------------------------------
# T7: 播放质量回流看板聚合（按作品聚合 errors/error_stage/avg_ttfb_ms/proxy_mode/cache_hit/transcode_ratio）
# ---------------------------------------------------------------------------
def parse_quality_hours(raw: str | int | None, *, default: int = 24) -> int:
    if raw is None:
        return default
    text_val = str(raw).strip().lower()
    if not text_val:
        return default
    if text_val.endswith("d") and text_val[:-1].isdigit():
        return max(1, min(24 * 90, int(text_val[:-1]) * 24))
    if text_val.endswith("h") and text_val[:-1].isdigit():
        return max(1, min(24 * 90, int(text_val[:-1])))
    try:
        return max(1, min(24 * 90, int(text_val)))
    except ValueError:
        return default


def _work_title_of_record(r: PlaybackRecord) -> str:
    title = str(r.media_title or "").strip()
    if title:
        return title
    fp = str(r.file_path or "").strip()
    if fp:
        base = fp.replace("\\", "/").rsplit("/", 1)[-1]
        if "." in base:
            base = base.rsplit(".", 1)[0]
        if base:
            return base
    return str(r.route or "未知作品").strip() or "未知作品"


def _is_transcode_record(r: PlaybackRecord) -> bool:
    route = str(r.route or "").lower()
    mode = str(r.proxy_mode or "").lower()
    fp = str(r.file_path or "").lower()
    return any(tok in route or tok in mode or tok in fp for tok in ("hls", "transcode", "m3u8", "adaptive"))


def get_playback_quality_summary(db: Session, *, hours: str | int = 24) -> dict[str, Any]:
    h = parse_quality_hours(hours, default=24)
    cutoff = _now() - timedelta(hours=h)
    rows = list(
        db.scalars(
            select(PlaybackRecord)
            .where(PlaybackRecord.created_at >= cutoff)
            .order_by(PlaybackRecord.id.desc())
        ).all()
    )

    total_plays = len(rows)
    total_errors = 0
    total_4xx = 0
    total_5xx = 0
    total_cache_hits = 0
    total_transcodes = 0
    ttfb_sum = 0
    ttfb_cnt = 0
    global_error_stages: dict[str, int] = {}
    global_proxy_modes: dict[str, int] = {}

    works_map: dict[str, dict[str, Any]] = {}

    for r in rows:
        work = _work_title_of_record(r)
        g = works_map.get(work)
        if g is None:
            g = {
                "work_title": work,
                "plays": 0,
                "errors": 0,
                "errors_4xx": 0,
                "errors_5xx": 0,
                "error_stage_distribution": {},
                "proxy_mode_distribution": {},
                "_ttfb_sum": 0,
                "_ttfb_cnt": 0,
                "_cache_hits": 0,
                "_transcodes": 0,
                "last_played_at": _utc_dt(r.created_at).isoformat().replace("+00:00", "Z"),
                "sample_path": r.file_path or r.route or "",
                "last_error": None,
                "drives": set(),
            }
            works_map[work] = g

        g["plays"] += 1
        if r.seed_source_drive:
            g["drives"].add(str(r.seed_source_drive))
        pm = str(r.proxy_mode or "302").strip() or "302"
        g["proxy_mode_distribution"][pm] = g["proxy_mode_distribution"].get(pm, 0) + 1
        global_proxy_modes[pm] = global_proxy_modes.get(pm, 0) + 1

        if r.cache_hit:
            g["_cache_hits"] += 1
            total_cache_hits += 1

        if _is_transcode_record(r):
            g["_transcodes"] += 1
            total_transcodes += 1

        ttfb = int(r.link_ms or 0) or int(r.resolve_ms or 0) or int(r.total_ms or 0)
        if ttfb > 0:
            g["_ttfb_sum"] += ttfb
            g["_ttfb_cnt"] += 1
            ttfb_sum += ttfb
            ttfb_cnt += 1

        code = int(r.status_code or 0)
        is_err = bool(r.error_stage) or code >= 400 or (r.resolve_ok is False)
        if is_err:
            g["errors"] += 1
            total_errors += 1
            if 400 <= code < 500:
                g["errors_4xx"] += 1
                total_4xx += 1
            elif code >= 500:
                g["errors_5xx"] += 1
                total_5xx += 1
            stage = str(r.error_stage or (f"http_{code}" if code >= 400 else "resolve_failed"))
            g["error_stage_distribution"][stage] = g["error_stage_distribution"].get(stage, 0) + 1
            global_error_stages[stage] = global_error_stages.get(stage, 0) + 1
            if not g["last_error"]:
                g["last_error"] = str(r.error_reason or r.resolve_reason or stage)[:180]

    works_out: list[dict[str, Any]] = []
    for g in works_map.values():
        plays = g["plays"]
        avg_ttfb = round(g["_ttfb_sum"] / g["_ttfb_cnt"], 1) if g["_ttfb_cnt"] > 0 else 0.0
        works_out.append(
            {
                "work_title": g["work_title"],
                "plays": plays,
                "errors": g["errors"],
                "errors_4xx": g["errors_4xx"],
                "errors_5xx": g["errors_5xx"],
                "error_rate": round(g["errors"] / plays, 4) if plays > 0 else 0.0,
                "error_stage_distribution": g["error_stage_distribution"],
                "avg_ttfb_ms": avg_ttfb,
                "proxy_mode_distribution": g["proxy_mode_distribution"],
                "cache_hit_rate": round(g["_cache_hits"] / plays, 4) if plays > 0 else 0.0,
                "transcode_ratio": round(g["_transcodes"] / plays, 4) if plays > 0 else 0.0,
                "drives": sorted(g["drives"]),
                "last_played_at": g["last_played_at"],
                "sample_path": g["sample_path"],
                "last_error": g["last_error"],
            }
        )
    works_out.sort(key=lambda x: (x["errors"], x["plays"]), reverse=True)

    return {
        "hours": h,
        "total_plays": total_plays,
        "total_errors": total_errors,
        "errors_4xx": total_4xx,
        "errors_5xx": total_5xx,
        "error_rate": round(total_errors / total_plays, 4) if total_plays > 0 else 0.0,
        "avg_ttfb_ms": round(ttfb_sum / ttfb_cnt, 1) if ttfb_cnt > 0 else 0.0,
        "cache_hit_rate": round(total_cache_hits / total_plays, 4) if total_plays > 0 else 0.0,
        "transcode_ratio": round(total_transcodes / total_plays, 4) if total_plays > 0 else 0.0,
        "error_stage_distribution": global_error_stages,
        "proxy_mode_distribution": global_proxy_modes,
        "works": works_out,
    }


def get_playback_quality_top(
    db: Session,
    *,
    kind: str = "error",
    limit: int = 20,
    hours: str | int = 24,
) -> dict[str, Any]:
    summary = get_playback_quality_summary(db, hours=hours)
    works = list(summary["works"])
    k = str(kind or "error").strip().lower()
    lim = max(1, min(100, int(limit or 20)))
    if k == "slow":
        items = sorted(works, key=lambda x: (x["avg_ttfb_ms"], x["plays"]), reverse=True)[:lim]
    else:
        k = "error"
        items = [w for w in works if w["errors"] > 0]
        items.sort(key=lambda x: (x["errors"], x["error_rate"], x["plays"]), reverse=True)
        items = items[:lim]
    return {
        "kind": k,
        "hours": summary["hours"],
        "limit": lim,
        "items": items,
    }
