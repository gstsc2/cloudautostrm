"""302 播放遥测服务（记录写入、分页查询、阶段耗时与缓存命中率聚合、过期清理）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
from itertools import chain
from time import monotonic
from typing import Any

from sqlalchemy import and_, case, delete, func, literal, or_, select, union_all
from sqlalchemy.orm import Session

from app.core.net_safety import scrub_sensitive_text
from app.core.playback_contract import DL2_SUPPORTED
from app.core.routing_v2_contracts import PROVIDER_CAPABILITIES
from app.models.playback_record import PlaybackRecord

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _clip_opt(val: Any, max_len: int) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    return s[:max_len]


def _summarize_playback_error(raw: Any, *, max_len: int = 255) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    extracted = text
    brace_idx = text.find("{")
    if brace_idx >= 0:
        try:
            obj = json.loads(text[brace_idx:])
            if isinstance(obj, dict):
                code = str(obj.get("code") or "").strip()
                msg = str(obj.get("message") or obj.get("detail") or "").strip()
                if code and msg:
                    extracted = f"{code}: {msg}"
                elif msg:
                    extracted = msg
                elif code:
                    extracted = code
        except (ValueError, TypeError):
            extracted = text
    cleaned = scrub_sensitive_text(extracted)
    return cleaned[:max_len] or None


def build_playback_record(payload: dict[str, Any]) -> PlaybackRecord:
    stage_sum = sum(
        int(payload.get(k) or 0)
        for k in ("auth_ms", "rate_limit_ms", "resolve_ms", "output_ms", "stream_ms", "match_ms", "source_ms", "restore_ms", "link_ms")
    )
    total_ms = int(payload.get("total_ms") or 0) or stage_sum
    status_code = int(payload.get("status_code") or 302)
    client_ip = _clip_opt(payload.get("client_ip"), 64)
    file_path = _clip_opt(payload.get("file_path"), 4096)
    route = str(payload.get("route") or "")[:128]
    raw_sid = str(payload.get("session_id") or "").strip()[:64]
    if not raw_sid:
        bucket_10m = int(_now().timestamp() // 600)
        raw_sid = hashlib.sha1(f"{client_ip or 'unknown'}|{file_path or route}|{bucket_10m}".encode("utf-8")).hexdigest()[:16]
    resolve_ok_val = payload.get("resolve_ok")
    if resolve_ok_val is None:
        resolve_ok_val = bool(status_code < 400 and not payload.get("error_stage"))
    return PlaybackRecord(
        session_id=raw_sid,
        method=str(payload.get("method") or "GET").strip().upper()[:16] or "GET",
        bytes_sent=max(0, int(payload.get("bytes_sent") or 0)),
        resolve_ok=bool(resolve_ok_val),
        resolve_reason=_clip_opt(payload.get("resolve_reason"), 255),
        route=route,
        proxy_mode=str(payload.get("proxy_mode") or "302")[:32],
        file_path=file_path,
        media_title=_clip_opt(payload.get("media_title"), 512),
        client_ip=client_ip,
        user_agent=_clip_opt(payload.get("user_agent"), 512),
        cache_hit=bool(payload.get("cache_hit", False)),
        seed_source_drive=_clip_opt(payload.get("seed_source_drive"), 64),
        seed_source_account=_clip_opt(payload.get("seed_source_account"), 128),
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
        error_stage=_clip_opt(payload.get("error_stage"), 64),
        error_reason=_clip_opt(payload.get("error_reason"), 2000),
    )


def _sample_errors(samples):
    from app.services.workflow_actions import record_playback_error_sample
    from app.services.workflow_engine import is_event_subscribed

    if is_event_subscribed("playback_error_spike"):
        for sample in samples:
            record_playback_error_sample(*sample)


def create_playback_record(db: Session, payload: dict[str, Any]) -> PlaybackRecord:
    row = build_playback_record(payload)
    db.add(row)
    db.flush()
    from app.db.session import after_session_commit
    from app.services.dl302_strm_parts.ghost_deadlink_ledger import record_passive_playback_outcome

    event = dict(
        drive_key=payload.get("drive_key") or payload.get("drive"),
        rel_path=payload.get("rel_path") or payload.get("file_path"),
        route=payload.get("route"), status_code=row.status_code, cache_hit=row.cache_hit,
        error_reason=payload.get("error_reason"), outcome=payload.get("outcome") or payload.get("resolve_reason"),
    )
    bind = db.get_bind()
    after_session_commit(db, lambda: record_passive_playback_outcome(session_bind=bind, **event))
    if row.status_code >= 400:
        sample = (row.session_id, row.status_code, row.error_reason,
                  (event["outcome"], row.error_stage, payload.get("outcome_status")))
        after_session_commit(db, lambda: _sample_errors([sample]))
    return row


_PERSISTABLE_DATAPLANE_EVENTS = frozenset({"playback", "revproxy", "webdav"})


def _normal_client_abort(status_code: int, outcome: str | None) -> bool:
    return outcome == "client_aborted" and (200 <= status_code < 300 or status_code == 499)


def _is_playback_error(
    status_code: int, error_stage: str | None, resolve_reason: str | None, resolve_ok: bool | None = None,
) -> bool:
    # A seek or stop leaves the stream incomplete (ok=False) without a playback failure.
    if _normal_client_abort(status_code, resolve_reason):
        return False
    return bool(error_stage) or status_code >= 400 or resolve_ok is False


def _extract_route_drive(route: str | None) -> str:
    raw = str(route or "").strip().lstrip("/")
    parts = raw.split("/")
    if len(parts) >= 2 and parts[0] in ("dl2", "revproxy"):
        return parts[1].strip().lower()
    return ""


def _escape_like_pattern(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _load_account_seeding_roles(db: Session) -> dict[str, dict[str, Any]]:
    """加载全库账号角色与主号归属映射（供播种溯源、筛选与大盘聚合复用）。"""
    from app.extensions.runtime.adapter_registry import AdapterRegistry
    from app.models.drive_account import DriveAccount
    from app.services.drive_account_roles import extract_account_role_fields

    accs = list(db.execute(select(DriveAccount).order_by(DriveAccount.id.asc())).scalars().all())
    id_to_name = {int(a.id): str(a.name or f"#{a.id}") for a in accs}
    by_name: dict[str, dict[str, Any]] = {}
    by_id: dict[int, dict[str, Any]] = {}
    for a in accs:
        cfg = AdapterRegistry.parse_config_json(a.drive_type, a.config_json, a.cookie)
        rf = extract_account_role_fields(cfg if isinstance(cfg, dict) else {})
        mid = rf["master_account_id"]
        mids = rf["master_account_ids"]
        master_names = [id_to_name.get(int(m), f"#{m}") for m in mids]
        info = {
            "id": int(a.id),
            "name": str(a.name or f"#{a.id}"),
            "drive_type": str(a.drive_type or "").strip().lower(),
            "role": str(rf["account_role"] or "standalone"),
            "master_account_id": mid,
            "master_account_ids": mids,
            "master_name": " / ".join(master_names) if master_names else "",
            "strict_lease_max_ips": (cfg or {}).get("strict_lease_max_ips") if isinstance(cfg, dict) else None,
        }
        by_id[int(a.id)] = info
        if info["name"]:
            by_name[info["name"]] = info
    return {"by_id": by_id, "by_name": by_name}


def _derive_seed_provenance(
    *,
    route: str | None,
    seed_source_drive: str | None,
    seed_source_account: str | None,
    resolve_reason: str | None,
    by_name: dict[str, dict[str, Any]],
) -> tuple[bool, str | None]:
    """统一判定一条播放记录是否属于播种/跨盘分流，并返回来源标签（来源主号或来源网盘）。"""
    rr = str(resolve_reason or "").strip()
    if rr.startswith("seed:"):
        idx = rr.find("src=")
        src = rr[idx + 4 :].strip() if idx >= 0 else ""
        return True, src or None
    route_dk = _extract_route_drive(route)
    served_dk = str(seed_source_drive or "").strip().lower()
    if route_dk and served_dk and route_dk != served_dk and route_dk not in ("auto", "cas"):
        return True, route_dk
    acc_name = str(seed_source_account or "").strip()
    if acc_name and acc_name in by_name:
        role = by_name[acc_name]["role"]
        if role == "sub_player":
            return True, by_name[acc_name]["master_name"] or route_dk or served_dk or None
        if role == "cas_backup":
            return True, route_dk or served_dk or None
    return False, None


def persist_dataplane_outcomes(items: list[Any], *, session_bind: Any = None, writer=None) -> int:
    """B-07: 将 Go 数据面批量上报的播放结果在单次短事务内落库至 playback_records（失败向调用方传播）。"""
    candidates = [
        it
        for it in (items or ())
        if str(getattr(it, "event_type", "") or "").strip().lower() in _PERSISTABLE_DATAPLANE_EVENTS
        and (str(getattr(it, "path", "") or "").strip() or str(getattr(it, "drive", "") or "").strip())
    ]
    if not candidates:
        return 0
    try:
        from app.db.session import session_scope
        from app.services.playback_collector import _extract_file_and_title

        from contextlib import nullcontext
        with (nullcontext(writer) if writer is not None else session_scope(bind=session_bind)) as db:
            role_ctx = _load_account_seeding_roles(db)
            acc_by_id = role_ctx["by_id"]
            rows: list[PlaybackRecord] = []
            events = []
            for it in candidates:
                ev = str(getattr(it, "event_type", "") or "playback").strip().lower()
                drive = str(getattr(it, "drive", "") or "").strip().lower()
                resolved_dk = str(getattr(it, "resolved_drive_key", "") or drive).strip().lower()
                raw_path = str(getattr(it, "path", "") or "").strip()
                clean_rel = raw_path.lstrip("/")
                if ev == "webdav":
                    route = f"/dav/{clean_rel}" if clean_rel else "/dav/"
                elif ev == "revproxy":
                    route = f"/revproxy/{drive}/{clean_rel}" if drive else f"/revproxy/{clean_rel}"
                else:
                    route = f"/dl2/{drive}/{clean_rel}" if drive else f"/dl2/{clean_rel}"
                file_path, media_title = _extract_file_and_title(raw_path or route)
                raw_mode = str(getattr(it, "mode", "") or "").strip().lower()
                is_streaming = bool(getattr(it, "is_streaming_link", False))
                if is_streaming:
                    proxy_mode = "hls_proxy" if raw_mode == "proxy" else "hls_302"
                else:
                    proxy_mode = "proxy" if raw_mode == "proxy" else "302"
                status_code = int(getattr(it, "status_code", 0) or (200 if getattr(it, "ok", True) else 502))
                outcome = str(getattr(it, "outcome", "") or getattr(it, "outcome_status", "") or "").strip().lower()
                normal_abort = _normal_client_abort(status_code, outcome)
                resolve_ok = bool(getattr(it, "ok", True) and status_code < 400 and outcome != "upstream_error")
                aid = int(getattr(it, "account_id", 0) or 0)
                acc_info = acc_by_id.get(aid) if aid > 0 else None
                cache_hit = bool(getattr(it, "cache_hit", False))
                raw_resolve = max(0.0, float(getattr(it, "resolve_ms", 0.0) or 0.0))
                raw_ttfb = max(0.0, float(getattr(it, "ttfb_ms", 0.0) or 0.0))
                raw_stream = max(0.0, float(getattr(it, "stream_ms", 0.0) or 0.0))
                raw_latency = max(0.0, float(getattr(it, "latency_ms", 0.0) or 0.0))
                resolve_ms_val = int(round(raw_resolve))
                ttfb_ms_val = int(round(raw_ttfb))
                stream_ms_val = int(round(raw_stream))
                latency_ms_val = int(round(raw_latency))
                link_ms_val = resolve_ms_val or ttfb_ms_val or (0 if cache_hit else latency_ms_val)
                stored_resolve_ms = 0 if cache_hit else (resolve_ms_val or ttfb_ms_val or latency_ms_val)
                if raw_ttfb > 0 or raw_stream > 0:
                    total_ms_val = int(round(raw_ttfb + raw_stream))
                else:
                    total_ms_val = latency_ms_val
                err_detail = str(getattr(it, "error_detail", "") or "").strip()
                err_stage = err_reason = None
                if not resolve_ok and not normal_abort:
                    err_stage = "proxy" if proxy_mode in ("proxy", "hls_proxy") and aid > 0 else "resolve"
                    err_reason = _summarize_playback_error(err_detail or f"HTTP {status_code}", max_len=1000)
                events.append(dict(
                    drive_key=drive, rel_path=raw_path, status_code=status_code, cache_hit=cache_hit,
                    error_reason=None if normal_abort else (err_detail or getattr(it, "error_reason", "")),
                    outcome=outcome,
                ))
                seed_tag: str | None = None
                if resolve_ok:
                    if resolved_dk and drive and resolved_dk != drive and drive not in ("auto", "cas"):
                        seed_tag = f"seed:cross_drive:src={drive}"
                    elif acc_info and acc_info["role"] == "sub_player":
                        src_m = acc_info["master_name"] or drive or resolved_dk
                        seed_tag = f"seed:sub_player:src={src_m}"
                    elif acc_info and acc_info["role"] == "cas_backup":
                        seed_tag = f"seed:cas_backup:src={drive or resolved_dk}"
                rows.append(
                    build_playback_record(
                        {
                            "method": str(getattr(it, "method", None) or "GET").strip().upper()[:16] or "GET",
                            "route": route,
                            "session_id": getattr(it, "session_id", None),
                            "proxy_mode": proxy_mode,
                            "file_path": file_path,
                            "media_title": media_title,
                            "client_ip": str(getattr(it, "client_ip", "") or "").strip() or None,
                            "user_agent": str(getattr(it, "user_agent", "") or "").strip() or None,
                            "cache_hit": cache_hit,
                            "seed_source_drive": resolved_dk or drive or None,
                            "seed_source_account": acc_info["name"] if acc_info else None,
                            "status_code": status_code,
                            "bytes_sent": max(0, int(getattr(it, "bytes_sent", 0) or 0)),
                            "resolve_ok": resolve_ok,
                            "resolve_reason": outcome or err_reason or seed_tag,
                            "link_ms": link_ms_val,
                            "resolve_ms": stored_resolve_ms,
                            "stream_ms": stream_ms_val,
                            "total_ms": total_ms_val,
                            "error_stage": err_stage,
                            "error_reason": err_reason,
                        }
                    )
                )
            db.add_all(rows)
            from app.db.session import after_session_commit
            from app.services.dl302_strm_parts.ghost_deadlink_ledger import record_playback_batch

            bind = db.get_bind()
            from app.services.routing_v2.playback_errors import authoritative_missing
            observations = [ev for ev, it in zip(events, candidates) if ev["status_code"] != 404
                            or authoritative_missing(it, acc_by_id)]
            after_session_commit(db, lambda: record_playback_batch(observations, session_bind=bind))
            samples = [(row.session_id, row.status_code, ev["error_reason"],
                        (ev["outcome"], getattr(item, "outcome_status", "")))
                       for row, ev, item in zip(rows, events, candidates) if row.status_code >= 400 and row.error_stage]
            if samples:
                after_session_commit(db, lambda: _sample_errors(samples))
            return len(rows)
    except Exception as exc:
        logger.warning("persist_dataplane_outcomes failed count=%s reason=%s", len(candidates), type(exc).__name__)
        raise


def list_playback_records(
    db: Session,
    *,
    route: str | None = None,
    drive: str | None = None,
    proxy_mode: str | None = None,
    seeded: str | None = None,
    account: str | None = None,
    source_account: str | None = None,
    cache_hit: bool | None = None,
    only_errors: bool = False,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    filters: list[Any] = []
    role_ctx = _load_account_seeding_roles(db)
    by_name = role_ctx["by_name"]
    seed_role_names = sorted(n for n, info in by_name.items() if info["role"] in ("sub_player", "cas_backup"))

    if route and route.strip():
        filters.append(PlaybackRecord.route == route.strip())
    if drive and drive.strip():
        filters.append(PlaybackRecord.seed_source_drive == drive.strip())
    if proxy_mode and proxy_mode.strip():
        pm = proxy_mode.strip().lower()
        if pm == "302":
            filters.append(PlaybackRecord.proxy_mode.in_(("302", "hls_302")))
        elif pm == "proxy":
            filters.append(PlaybackRecord.proxy_mode.in_(("proxy", "hls_proxy")))
        else:
            filters.append(PlaybackRecord.proxy_mode == pm)
    if account and account.strip():
        pat = f"%{_escape_like_pattern(account.strip().lower())}%"
        filters.append(func.lower(func.coalesce(PlaybackRecord.seed_source_account, "")).like(pat, escape="\\"))
    if source_account and source_account.strip():
        src_q = source_account.strip().lower()
        pat_rr = f"%src={_escape_like_pattern(src_q)}%"
        pat_rt = f"/dl2/{_escape_like_pattern(src_q)}/%"
        sub_names_for_master = [
            n for n, info in by_name.items()
            if info["role"] == "sub_player" and src_q in str(info.get("master_name") or "").lower()
        ]
        conds = [
            func.lower(func.coalesce(PlaybackRecord.resolve_reason, "")).like(pat_rr, escape="\\"),
            func.lower(func.coalesce(PlaybackRecord.route, "")).like(pat_rt, escape="\\"),
        ]
        if sub_names_for_master:
            conds.append(PlaybackRecord.seed_source_account.in_(sub_names_for_master))
        filters.append(or_(*conds))
    if seeded and seeded.strip():
        sd = seeded.strip().lower()
        seed_conds = [func.coalesce(PlaybackRecord.resolve_reason, "").like("seed:%", escape="\\")]
        if seed_role_names:
            seed_conds.append(func.coalesce(PlaybackRecord.seed_source_account, "").in_(seed_role_names))
        if sd == "only":
            filters.append(or_(*seed_conds))
        elif sd == "non_seeded":
            filters.append(and_(~or_(*seed_conds)))
    if cache_hit is not None:
        filters.append(PlaybackRecord.cache_hit.is_(bool(cache_hit)))
    if only_errors:
        filters.append(PlaybackRecord.error_stage.is_not(None))

    total = int(db.scalar(select(func.count(PlaybackRecord.id)).where(*filters)) or 0)
    stmt = select(PlaybackRecord).where(*filters)
    p = max(1, int(page))
    ps = max(1, min(200, int(page_size)))
    rows = list(
        db.scalars(stmt.order_by(PlaybackRecord.id.desc()).offset((p - 1) * ps).limit(ps)).all()
    )
    enriched: list[dict[str, Any]] = []
    for r in rows:
        is_sd, src_lbl = _derive_seed_provenance(
            route=r.route,
            seed_source_drive=r.seed_source_drive,
            seed_source_account=r.seed_source_account,
            resolve_reason=r.resolve_reason,
            by_name=by_name,
        )
        enriched.append({"row": r, "is_seeded": is_sd, "seed_source_label": src_lbl})
    return {"total": total, "page": p, "page_size": ps, "items": rows, "enriched": enriched}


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


def _init_playback_trend_buckets(
    cutoff: datetime,
    now: datetime,
    granularity: str,
) -> dict[str, dict[str, Any]]:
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
    return buckets


def playback_request_window(hours: int) -> tuple[datetime, datetime]:
    """UTC 闭区间，每条落库请求计一次（含 HEAD、分段请求、缓存命中与失败）。"""
    now = _now()
    return now - timedelta(hours=hours), now


def playback_request_drive(source: str | None, route: str) -> str:
    """优先使用来源盘，缺失时沿用分流分析的路由识别规则。"""
    key = (source or "").strip().lower()
    drive = DL2_SUPPORTED.get(key, key)
    if drive in PROVIDER_CAPABILITIES:
        return drive
    match = re.search(r"(?:/dl2/|/revproxy/|/dav/|:8097/)([^/?]+)", route.lower())
    if match:
        drive = DL2_SUPPORTED.get(match[1], match[1])
        if drive in PROVIDER_CAPABILITIES:
            return drive
    return "unknown"


def get_playback_stats(db: Session, *, hours: int = 24, top_n: int = 10) -> dict[str, Any]:
    h = max(1, min(24 * 90, int(hours)))
    cutoff, now = playback_request_window(h)

    total = 0
    hits = 0
    errors = 0
    sum_total_ms = 0
    sum_auth_ms = 0
    sum_resolve_ms = 0
    sum_link_ms = 0
    sum_stream_ms = 0
    by_drive: dict[str, int] = {}
    by_error_stage: dict[str, int] = {}
    by_client: dict[str, int] = {}
    by_route: dict[str, int] = {}

    # 趋势分桶：<= 72 小时按小时分桶，否则按天分桶，并补齐空桶便于图表展示
    granularity = "hour" if h <= 72 else "day"
    buckets = _init_playback_trend_buckets(cutoff, now, granularity)
    hot_map: dict[str, dict[str, Any]] = {}

    # 最小列投影流式读取（跳过 error_reason 等大字段及 ORM 对象实例化）
    stmt = select(
        PlaybackRecord.cache_hit,
        PlaybackRecord.error_stage,
        PlaybackRecord.status_code,
        PlaybackRecord.resolve_reason,
        PlaybackRecord.seed_source_drive,
        PlaybackRecord.route,
        PlaybackRecord.proxy_mode,
        PlaybackRecord.user_agent,
        PlaybackRecord.media_title,
        PlaybackRecord.file_path,
        PlaybackRecord.total_ms,
        PlaybackRecord.auth_ms,
        PlaybackRecord.resolve_ms,
        PlaybackRecord.link_ms,
        PlaybackRecord.stream_ms,
        PlaybackRecord.created_at,
    ).where(PlaybackRecord.created_at.between(cutoff, now) if h == 24 else PlaybackRecord.created_at >= cutoff)

    for (
        cache_hit,
        error_stage,
        status_code,
        resolve_reason,
        seed_source_drive,
        route,
        proxy_mode,
        user_agent,
        media_title,
        file_path,
        total_ms,
        auth_ms,
        resolve_ms,
        link_ms,
        stream_ms,
        created_at,
    ) in db.execute(stmt):
        total += 1
        is_hit = bool(cache_hit)
        is_err = _is_playback_error(status_code, error_stage, resolve_reason)
        if is_hit:
            hits += 1
        if is_err:
            errors += 1
        t_ms = int(total_ms or 0)
        s_ms = int(stream_ms or 0)
        l_ms = int(link_ms or 0)
        sum_total_ms += t_ms
        sum_auth_ms += int(auth_ms or 0)
        sum_resolve_ms += int(resolve_ms or 0)
        sum_link_ms += l_ms
        sum_stream_ms += s_ms

        dkey = playback_request_drive(seed_source_drive, route) if h == 24 else seed_source_drive or "unknown"
        by_drive[dkey] = by_drive.get(dkey, 0) + 1
        if is_err and error_stage:
            by_error_stage[error_stage] = by_error_stage.get(error_stage, 0) + 1
        ckey = _classify_client(user_agent)
        by_client[ckey] = by_client.get(ckey, 0) + 1
        rkey = (route or proxy_mode or "302").strip() or "302"
        by_route[rkey] = by_route.get(rkey, 0) + 1

        ts = _utc_dt(created_at)
        bkey = ts.strftime("%m-%d %H:00") if granularity == "hour" else ts.strftime("%Y-%m-%d")
        slot = buckets.setdefault(bkey, {"bucket": bkey, "total": 0, "cache_hits": 0, "errors": 0, "_ms_sum": 0})
        slot["total"] += 1
        if is_hit:
            slot["cache_hits"] += 1
        if is_err:
            slot["errors"] += 1
        latency_ms = max(0, t_ms - s_ms)
        if latency_ms == 0 and l_ms > 0:
            latency_ms = l_ms
        slot["_ms_sum"] += latency_ms

        title = (media_title or "").strip()
        if not title and file_path:
            title = file_path.rstrip("/").rsplit("/", 1)[-1]
        if title:
            hkey = title.lower()
            entry = hot_map.get(hkey)
            if entry is None:
                entry = {
                    "title": title[:256],
                    "file_path": file_path,
                    "plays": 0,
                    "cache_hits": 0,
                    "_ms_sum": 0,
                    "last_played_at": ts,
                }
                hot_map[hkey] = entry
            entry["plays"] += 1
            if is_hit:
                entry["cache_hits"] += 1
            entry["_ms_sum"] += latency_ms
            if ts > entry["last_played_at"]:
                entry["last_played_at"] = ts
                if file_path:
                    entry["file_path"] = file_path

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
            "total": round(sum_total_ms / total, 1) if total else 0.0,
            "auth": round(sum_auth_ms / total, 1) if total else 0.0,
            "resolve": round(sum_resolve_ms / total, 1) if total else 0.0,
            "link": round(sum_link_ms / total, 1) if total else 0.0,
            "stream": round(sum_stream_ms / total, 1) if total else 0.0,
        },
        "by_drive": by_drive,
        "by_error_stage": by_error_stage,
        "by_client": sorted_clients,
        "by_route": by_route,
        "trend_granularity": granularity,
        "trend": trend,
        "hot_items": hot_items,
    }


def _playback_error_condition():
    """SQL equivalent of _is_playback_error, including normal seeks and stops."""
    r = PlaybackRecord
    # HEX keeps the comparison case-sensitive even with MySQL's default collation.
    aborted = (func.hex(func.coalesce(r.resolve_reason, "")) == func.hex("client_aborted")) & (
        r.status_code.between(200, 299) | (r.status_code == 499)
    )
    return ~aborted & or_(func.length(r.error_stage) > 0, r.status_code >= 400, r.resolve_ok.is_(False))


def _session_page(db: Session, filters: list[Any], offset: int, size: int, *, only_errors: bool):
    """先按会话统计和分页，再分批读取本页会话的所有请求。"""
    r = PlaybackRecord
    latest = (func.max(r.created_at).label("last_at"), func.max(r.id).label("last_id"))
    # 直接按会话编号取本页明细，避免在索引列上套函数。
    sid = r.session_id
    named = (
        select(sid.label("sid"), literal(None).label("legacy"), *latest)
        .where(*filters, sid != "")
        .group_by(sid)
    )

    # 无会话编号的旧记录沿用客户端地址、路径和十分钟时间段分组。
    missing = or_(sid.is_(None), sid == "")
    legacy_key = (
        func.coalesce(func.nullif(r.client_ip, ""), "unknown") + "|"
        + func.coalesce(func.nullif(r.file_path, ""), r.route) + "|"
        + func.substr(r.created_at, 1, 15)
    )
    legacy = (
        select(literal(None), legacy_key, *latest)
        .where(*filters, missing)
        .group_by(legacy_key)
    )
    if only_errors:
        # 筛选整个会话，保留同一会话里成功请求的流量和时间。
        has_error = func.count(case((_playback_error_condition(), 1))) > 0
        named = named.having(has_error)
        legacy = legacy.having(has_error)
    sessions = union_all(named, legacy).subquery()
    page = db.execute(
        select(sessions.c.sid, sessions.c.legacy, func.count().over().label("total"))
        .order_by(sessions.c.last_at.desc(), sessions.c.last_id.desc())
        .offset(offset).limit(size)
    ).all()
    if not page:
        total = db.scalar(select(func.count()).select_from(sessions)) if offset else 0
        return int(total), ()

    ids = [row.sid for row in page if row.sid is not None]
    keys = [row.legacy for row in page if row.legacy is not None]
    on_page = sid.in_(ids)
    if keys:
        on_page = on_page | (missing & legacy_key.in_(keys))
    stmt = select(r).where(*filters, on_page).order_by(r.id.desc()).execution_options(yield_per=500)
    return int(page[0].total), db.scalars(stmt)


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
    cutoff, now = playback_request_window(h)
    filters = [PlaybackRecord.created_at.between(cutoff, now)]
    if drive and drive.strip():
        filters.append(PlaybackRecord.seed_source_drive == drive.strip())
    p = max(1, int(page))
    ps = max(1, min(100, int(page_size)))
    offset = (p - 1) * ps
    total, rows = _session_page(db, filters, offset, ps, only_errors=only_errors)

    groups: dict[str, dict[str, Any]] = {}
    for r in rows:
        ts = _utc_dt(r.created_at)
        sid = str(r.session_id or "").strip()
        if not sid:
            bucket_10m = int(ts.timestamp() // 600)
            sid = hashlib.sha1(f"{r.client_ip or 'unknown'}|{r.file_path or r.route}|{bucket_10m}".encode("utf-8")).hexdigest()[:16]
        g = groups.get(sid)
        is_err = _is_playback_error(r.status_code, r.error_stage, r.resolve_reason, r.resolve_ok)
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
    sessions.sort(key=lambda x: x["last_at"], reverse=True)
    page_items = []
    for s in sessions:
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


def _work_title_from_fields(media_title: str | None, file_path: str | None, route: str | None) -> str:
    title = str(media_title or "").strip()
    if title:
        return title
    fp = str(file_path or "").strip()
    if fp:
        base = fp.replace("\\", "/").rsplit("/", 1)[-1]
        if "." in base:
            base = base.rsplit(".", 1)[0]
        if base:
            return base
    return str(route or "未知作品").strip() or "未知作品"


def _work_title_of_record(r: PlaybackRecord) -> str:
    return _work_title_from_fields(r.media_title, r.file_path, r.route)


def _is_transcode_fields(route: str | None, proxy_mode: str | None, file_path: str | None) -> bool:
    r_low = str(route or "").lower()
    mode = str(proxy_mode or "").lower()
    fp = str(file_path or "").lower()
    return any(tok in r_low or tok in mode or tok in fp for tok in ("hls", "transcode", "m3u8", "adaptive"))


def _is_transcode_record(r: PlaybackRecord) -> bool:
    return _is_transcode_fields(r.route, r.proxy_mode, r.file_path)


_QUALITY_SUMMARY_MAX_ROWS = 50000


def get_playback_quality_summary(db: Session, *, hours: str | int = 24) -> dict[str, Any]:
    h = parse_quality_hours(hours, default=24)
    cutoff = _now() - timedelta(hours=h)
    stmt = (
        select(
            PlaybackRecord.media_title,
            PlaybackRecord.file_path,
            PlaybackRecord.route,
            PlaybackRecord.proxy_mode,
            PlaybackRecord.seed_source_drive,
            PlaybackRecord.cache_hit,
            PlaybackRecord.link_ms,
            PlaybackRecord.resolve_ms,
            PlaybackRecord.stream_ms,
            PlaybackRecord.total_ms,
            PlaybackRecord.status_code,
            PlaybackRecord.error_stage,
            PlaybackRecord.error_reason,
            PlaybackRecord.resolve_reason,
            PlaybackRecord.resolve_ok,
            PlaybackRecord.created_at,
        )
        .where(PlaybackRecord.created_at >= cutoff)
        .order_by(PlaybackRecord.id.desc())
        .limit(_QUALITY_SUMMARY_MAX_ROWS)
    )

    total_plays = 0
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

    for (
        media_title,
        file_path,
        route,
        proxy_mode,
        seed_source_drive,
        cache_hit,
        link_ms,
        resolve_ms,
        stream_ms,
        total_ms,
        status_code,
        error_stage,
        error_reason,
        resolve_reason,
        resolve_ok,
        created_at,
    ) in db.execute(stmt):
        total_plays += 1
        work = _work_title_from_fields(media_title, file_path, route)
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
                "last_played_at": _utc_dt(created_at).isoformat().replace("+00:00", "Z"),
                "sample_path": file_path or route or "",
                "last_error": None,
                "drives": set(),
            }
            works_map[work] = g

        g["plays"] += 1
        if seed_source_drive:
            g["drives"].add(str(seed_source_drive))
        pm = str(proxy_mode or "302").strip() or "302"
        g["proxy_mode_distribution"][pm] = g["proxy_mode_distribution"].get(pm, 0) + 1
        global_proxy_modes[pm] = global_proxy_modes.get(pm, 0) + 1

        if cache_hit:
            g["_cache_hits"] += 1
            total_cache_hits += 1

        if _is_transcode_fields(route, proxy_mode, file_path):
            g["_transcodes"] += 1
            total_transcodes += 1

        t_ms = int(total_ms or 0)
        s_ms = int(stream_ms or 0)
        l_ms = int(link_ms or 0)
        r_ms = int(resolve_ms or 0)
        if s_ms > 0 and t_ms >= s_ms:
            ttfb = (t_ms - s_ms) or l_ms or r_ms
        else:
            ttfb = l_ms or r_ms or t_ms
        if ttfb > 0:
            g["_ttfb_sum"] += ttfb
            g["_ttfb_cnt"] += 1
            ttfb_sum += ttfb
            ttfb_cnt += 1

        code = int(status_code or 0)
        is_err = _is_playback_error(code, error_stage, resolve_reason, resolve_ok)
        if is_err:
            g["errors"] += 1
            total_errors += 1
            if 400 <= code < 500:
                g["errors_4xx"] += 1
                total_4xx += 1
            elif code >= 500:
                g["errors_5xx"] += 1
                total_5xx += 1
            stage = str(error_stage or (f"http_{code}" if code >= 400 else "resolve_failed"))
            g["error_stage_distribution"][stage] = g["error_stage_distribution"].get(stage, 0) + 1
            global_error_stages[stage] = global_error_stages.get(stage, 0) + 1
            if not g["last_error"]:
                g["last_error"] = str(error_reason or resolve_reason or stage)[:180]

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


def _build_active_lease_rows(db: Session, by_id: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    from app.models.dl302_setting import DL302Setting
    from app.services import dl2_strict_lease
    from app.services.dl302_settings import parse_dl302_config_kv
    from app.services.routing_orchestration import parse_stage2_guardrail_kv

    setting_row = db.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
    kv_map = parse_dl302_config_kv(setting_row.config_kv if setting_row else "")
    global_max = int(parse_stage2_guardrail_kv(kv_map).get("strict_lease_max_ips") or 0)
    lease_map = dl2_strict_lease.get_strict_lease_summary(db)
    out: list[dict[str, Any]] = []
    for aid, active_ips in lease_map.items():
        if active_ips <= 0:
            continue
        info = by_id.get(int(aid)) or {}
        raw_ov = info.get("strict_lease_max_ips")
        max_ips = int(raw_ov) if raw_ov is not None and str(raw_ov).strip().isdigit() else global_max
        out.append({
            "account_id": int(aid),
            "account_name": str(info.get("name") or f"#{aid}"),
            "drive_type": str(info.get("drive_type") or ""),
            "active_ips": int(active_ips),
            "max_ips": max(0, max_ips),
        })
    out.sort(key=lambda x: (x["active_ips"], x["account_name"]), reverse=True)
    return out


def _seed_candidates(db, by_name):
    """Exclude only provable non-seeds. Python handles legacy routes and whitespace."""
    rec = PlaybackRecord
    drive, route = rec.seed_source_drive, rec.route
    cross_drive = and_(
        drive.is_not(None), drive != "",
        or_(func.instr(route, "dl2/") > 0, func.instr(route, "revproxy/") > 0),
    )
    if db.get_bind().dialect.name == "sqlite":
        # Literal, bytewise prefix comparison. Keep malformed drives containing
        # slashes and noncanonical routes for _extract_route_drive to resolve.
        cross_drive = and_(cross_drive, or_(
            func.instr(drive, "/") > 0,
            and_(func.instr(route, "/dl2/" + drive + "/") != 1,
                 func.instr(route, "/revproxy/" + drive + "/") != 1),
        ))
    candidates = [func.instr(rec.resolve_reason, "seed:") > 0, cross_drive]
    roles = [name for name, info in by_name.items() if info["role"] in ("sub_player", "cas_backup")]
    if roles:
        # SQL TRIM strips fewer characters than Python str.strip().
        account = rec.seed_source_account
        candidates.append(or_(*(func.instr(account, name) > 0 for name in roles)))
    return or_(*candidates)


def _seed_rows(db, statement, cutoff, hours, by_name):
    """Reuse small SQLite result sets only while the database is unchanged."""
    conn = db.connection()
    if conn.dialect.name != "sqlite" or conn.connection.driver_connection.in_transaction:
        return db.execute(statement)
    # data_version tracks commits by other connections, total_changes tracks
    # this connection. Never publish rows from a write transaction.
    roles = tuple((name, info["role"]) for name, info in by_name.items())
    key = (hours, roles, conn.exec_driver_sql("PRAGMA data_version").scalar_one(),
           conn.connection.driver_connection.total_changes)
    cached = conn.info.get("playback_seed_candidates")
    if cached is not None:
        version, expires, since, rows = cached
        if version == key and expires > monotonic() and since <= cutoff:
            return (row for row in rows if _utc_dt(row.created_at) >= cutoff)

    result = db.execute(statement.execution_options(yield_per=512))
    rows = tuple(result.fetchmany(513))
    if len(rows) > 512:
        return chain(rows, result)
    conn.info["playback_seed_candidates"] = (key, monotonic() + 15, cutoff, rows)
    return rows


def get_seeding_dashboard(db: Session, *, hours: int = 720) -> dict[str, Any]:
    """v3.3.0-beta.3: 聚合播种大盘（总次数/成功/失败/被播种与来源账号占比排行 + 实时严格 302 租约水位）。"""
    h = max(1, min(24 * 90, int(hours or 720)))
    cutoff = _now() - timedelta(hours=h)
    role_ctx = _load_account_seeding_roles(db)
    by_name = role_ctx["by_name"]
    by_id = role_ctx["by_id"]

    statement = select(
        PlaybackRecord.route,
        PlaybackRecord.seed_source_drive,
        PlaybackRecord.seed_source_account,
        PlaybackRecord.resolve_reason,
        PlaybackRecord.resolve_ok,
        PlaybackRecord.status_code,
        PlaybackRecord.error_stage,
        PlaybackRecord.created_at,
    ).where(PlaybackRecord.created_at >= cutoff, _seed_candidates(db, by_name))
    rows = _seed_rows(db, statement, cutoff, h, by_name)
    return _aggregate_seeding_dashboard(db, h, by_name, by_id, rows)


def _aggregate_seeding_dashboard(db, h, by_name, by_id, rows):
    from app.services import account_write_coordinator as awc

    total_seeded = 0
    success_seeded = 0
    failed_seeded = 0
    target_map: dict[tuple[str, str], dict[str, Any]] = {}
    source_map: dict[str, dict[str, Any]] = {}

    for route, s_drive, s_acc, r_reason, r_ok, s_code, err_stage, created_at in rows:
        is_sd, src_lbl = _derive_seed_provenance(
            route=route,
            seed_source_drive=s_drive,
            seed_source_account=s_acc,
            resolve_reason=r_reason,
            by_name=by_name,
        )
        if not is_sd:
            continue
        total_seeded += 1
        is_fail = bool(err_stage) or int(s_code or 0) >= 400 or (r_ok is False)
        if is_fail:
            failed_seeded += 1
        else:
            success_seeded += 1

        acc_key = str(s_acc or "未标记账号").strip()
        drv_key = str(s_drive or _extract_route_drive(route) or "unknown").strip().lower()
        ts = _utc_dt(created_at)

        tk = (drv_key, acc_key)
        t_item = target_map.get(tk)
        if t_item is None:
            t_item = {"account_name": acc_key, "drive": drv_key, "total": 0, "success": 0, "failed": 0, "last_at": ts}
            target_map[tk] = t_item
        t_item["total"] += 1
        t_item["failed" if is_fail else "success"] += 1
        if ts > t_item["last_at"]:
            t_item["last_at"] = ts

        src_key = str(src_lbl or _extract_route_drive(route) or drv_key).strip()
        s_item = source_map.get(src_key)
        if s_item is None:
            s_drv = by_name[src_key]["drive_type"] if src_key in by_name else src_key
            s_item = {"source_name": src_key, "drive": s_drv, "total": 0, "success": 0, "failed": 0, "last_at": ts}
            source_map[src_key] = s_item
        s_item["total"] += 1
        s_item["failed" if is_fail else "success"] += 1
        if ts > s_item["last_at"]:
            s_item["last_at"] = ts

    def _finalize(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        entries.sort(key=lambda x: (x["total"], x["last_at"]), reverse=True)
        for item in entries:
            item["ratio"] = round(item["total"] / total_seeded, 4) if total_seeded > 0 else 0.0
        return entries

    by_target = _finalize(list(target_map.values()))
    by_source = _finalize(list(source_map.values()))
    active_leases = _build_active_lease_rows(db, by_id)
    snapshot = awc.snapshot_playback_write_budget()
    budgets = {key: dict(stats) for key, stats in snapshot.get("accounts", {}).items()}
    for aid, info in by_id.items():
        if str(aid) in budgets:
            budgets[str(aid)].update(account_name=info["name"], drive_type=info["drive_type"])

    return {
        "hours": h,
        "summary": {
            "total": total_seeded,
            "success": success_seeded,
            "failed": failed_seeded,
            "seeded_accounts_count": len(by_target),
        },
        "by_target": by_target,
        "by_source": by_source,
        "active_leases": active_leases,
        "bound_accounts_count": len(active_leases),
        "total_active_ips": sum(x["active_ips"] for x in active_leases),
        "write_budget_snapshot": {**snapshot, "accounts": budgets},
    }
