"""302 播放日志增量采集器：将 nginx `/dl/` 或 dl302 产生的访问日志自动解析并写入 `playback_records`。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import threading
import time
from typing import Any
from urllib.parse import unquote, urlsplit

from sqlalchemy.orm import Session

from app.services import operation_logs, playback_records

logger = logging.getLogger(__name__)

# L1: 短窗口 UA 补全缓存（(client_ip, file_path) -> (user_agent, monotonic_ts)），
# 解决同一秒成对请求里第二条子请求/Range 探针未携带 UA 导致一半日志变 unknown 的问题。
_UA_CACHE_LOCK = threading.Lock()
_RECENT_UA_CACHE: dict[tuple[str, str], tuple[str, float]] = {}
_UA_CACHE_TTL_SECONDS = 15.0

# L3: 按需触发增量采集节流状态，保证读接口在 2 秒内可即时看到刚产生的播放日志
_ON_DEMAND_LOCK = threading.Lock()
_LAST_ON_DEMAND_AT = 0.0

# 后台采集 stat() 短路缓存：(st_ino, st_mtime_ns, st_size)
_LAST_INGEST_LOCK = threading.Lock()
_LAST_INGEST_STAT: tuple[int, int, int] | None = None
_LAST_INGEST_PATH: str | None = None


def reset_ingest_stat_cache_for_tests() -> None:
    global _LAST_INGEST_STAT, _LAST_INGEST_PATH
    with _LAST_INGEST_LOCK:
        _LAST_INGEST_STAT = None
        _LAST_INGEST_PATH = None


def should_skip_playback_log_ingest() -> bool:
    """在打开 DB 连接前用 os.stat() 检查默认日志文件是否存在且自上次采集后是否有变化。"""
    target = default_dl302_log_path()
    try:
        st = os.stat(target)
    except OSError:
        return True
    if not stat.S_ISREG(st.st_mode) or int(st.st_size) <= 0:
        return True
    sig = (
        int(getattr(st, "st_ino", 0) or 0),
        int(getattr(st, "st_mtime_ns", 0) or 0),
        int(st.st_size),
    )
    target_key = str(target)
    with _LAST_INGEST_LOCK:
        return _LAST_INGEST_PATH == target_key and _LAST_INGEST_STAT == sig

_DRIVE_HINTS: tuple[tuple[str, str], ...] = (
    ("quark", "quark"),
    ("uc.cn", "uc"),
    ("/uc/", "uc"),
    ("115.com", "115"),
    ("115cdn", "115"),
    ("/115/", "115"),
    ("aliyundrive", "aliyun"),
    ("alipan", "aliyun"),
    ("/aliyun/", "aliyun"),
    ("123pan", "123pan"),
    ("/123pan/", "123pan"),
    ("cloud.189", "cloud189"),
    ("ctyunxs", "cloud189"),
    ("/cloud189/", "cloud189"),
    ("139.com", "cloud139"),
    ("/cloud139/", "cloud139"),
    ("xunlei", "xunlei"),
)


def default_dl302_log_path() -> Path:
    env_path = str(os.environ.get("DL302_PLAYBACK_LOG_PATH") or "").strip()
    if env_path:
        return Path(env_path)
    backend_dir = Path(__file__).resolve().parents[2]
    return backend_dir / "data" / "dl302_access.log"


def _to_ms(value: Any) -> int:
    if value is None:
        return 0
    s = str(value).strip()
    if not s or s == "-":
        return 0
    # nginx upstream_response_time 可能是逗号分隔多段 "0.012, 0.030"
    parts = [p.strip() for p in s.split(",") if p.strip() and p.strip() != "-"]
    total = 0.0
    for p in parts:
        try:
            total += float(p)
        except ValueError as _exc:
            logger.debug("handled exception at services/playback_collector.py:73: %s", _exc)
            continue
    return max(0, int(round(total * 1000.0)))


def _infer_drive(uri: str, location: str) -> str | None:
    haystack = f"{uri} {location}".lower()
    for needle, drive in _DRIVE_HINTS:
        if needle in haystack:
            return drive
    return None


def _extract_file_and_title(uri: str) -> tuple[str | None, str | None]:
    raw_path = urlsplit(uri).path
    decoded = unquote(raw_path).strip()
    if not decoded:
        return None, None
    seg = decoded.rstrip("/").rsplit("/", 1)[-1] if "/" in decoded else decoded
    title = re.sub(r"\.(mp4|mkv|avi|mov|flv|ts|m2ts|wmv|webm|strm)$", "", seg, flags=re.IGNORECASE).strip() or None
    return decoded[:1024], (title[:512] if title else None)


def parse_dl302_log_entry(raw: str | dict[str, Any]) -> dict[str, Any] | None:
    """将 nginx dl302_json 日志行或 dict 归一化为 `playback_records.create_playback_record` 入参。"""
    obj: dict[str, Any] | None = None
    if isinstance(raw, dict):
        obj = raw
    else:
        text = str(raw or "").strip()
        if not text:
            return None
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    obj = parsed
            except Exception as _exc:
                logger.debug("handled exception at services/playback_collector.py:110: %s", _exc)
                return None
        else:
            # 简单兼容 common/combined nginx 行：`<ip> - - [...] "GET /dl/... HTTP/1.1" 302 ...`
            m = re.search(r'"([A-Z]+)\s+(\S+)\s+HTTP/[^"]+"\s+(\d{3})', text)
            if not m:
                return None
            obj = {"method": m.group(1), "uri": m.group(2), "status": int(m.group(3))}

    if not obj:
        return None

    uri = str(obj.get("uri") or obj.get("route") or obj.get("request_uri") or "").strip()
    if not uri:
        return None

    status = int(obj.get("status") or obj.get("status_code") or 200)
    location = str(obj.get("location") or obj.get("redirect_url") or "").strip()
    file_path, media_title = _extract_file_and_title(uri)

    # L2: 严格区分「换链首包耗时 link_ms」与「正片流式传输耗时 stream_ms」：
    # - nginx $upstream_header_time 才是拿到上游响应头的真实换链耗时；
    # - $upstream_response_time 含整段 1GB+ 视频流发送时间，必须归入 stream_ms 而非 link_ms，防止 stats.avg_ms.link 失真。
    bytes_sent = 0
    try:
        bytes_sent = int(obj.get("bytes") or obj.get("bytes_sent") or 0)
    except (TypeError, ValueError):
        bytes_sent = 0

    if "total_ms" in obj:
        total_ms = int(obj.get("total_ms") or 0)
        link_ms = int(obj.get("link_ms") or 0)
        auth_ms = int(obj.get("auth_ms") or 0)
        resolve_ms = int(obj.get("resolve_ms") or 0)
        stream_ms = int(obj.get("stream_ms") or 0)
    else:
        total_ms = _to_ms(obj.get("request_time"))
        auth_ms = _to_ms(obj.get("upstream_connect_time"))
        upstream_resp_ms = _to_ms(obj.get("upstream_response_time"))
        raw_header_time = obj.get("upstream_header_time")
        has_header_time = raw_header_time is not None and str(raw_header_time).strip() not in ("", "-")
        if has_header_time:
            header_ms = _to_ms(raw_header_time)
            link_ms = max(0, header_ms - auth_ms)
            stream_ms = max(0, upstream_resp_ms - header_ms)
            resolve_ms = max(0, total_ms - auth_ms - link_ms - stream_ms)
        elif status in (200, 206) and bytes_sent > 65536:
            # 兼容旧格式日志（缺 upstream_header_time）：大块媒体流代理传输归入 stream_ms，不污染 link_ms
            link_ms = 0
            stream_ms = max(upstream_resp_ms, max(0, total_ms - auth_ms))
            resolve_ms = max(0, total_ms - auth_ms - stream_ms)
        else:
            link_ms = max(0, upstream_resp_ms - auth_ms) if upstream_resp_ms >= auth_ms else upstream_resp_ms
            stream_ms = 0
            resolve_ms = max(0, total_ms - link_ms - auth_ms)

    cache_status = str(obj.get("cache_status") or "").strip().upper()
    ttfb_ms = auth_ms + resolve_ms + link_ms
    cache_hit = bool(obj.get("cache_hit")) or cache_status == "HIT" or (status in (301, 302, 307) and 0 < (ttfb_ms or total_ms) <= 25)
    proxy_mode = str(obj.get("proxy_mode") or ("302" if status in (301, 302, 303, 307, 308) else "proxy"))
    drive = str(obj.get("seed_source_drive") or "").strip() or _infer_drive(uri, location)

    error_stage = obj.get("error_stage")
    error_reason = obj.get("error_reason")
    if status >= 400 and not error_stage:
        if status in (401, 403):
            error_stage = "auth"
        elif status in (404, 410):
            error_stage = "resolve"
        else:
            error_stage = "upstream"
        error_reason = error_reason or f"HTTP {status}"

    # 去掉 query 敏感参数后再存 route
    clean_route = urlsplit(uri).path or uri

    raw_ua = str(obj.get("user_agent") or "").strip()
    if raw_ua == "-":
        raw_ua = ""

    client_ip = str(obj.get("client_ip") or obj.get("remote_addr") or "")[:64] or None
    method = str(obj.get("method") or obj.get("request_method") or "GET").strip().upper()[:16] or "GET"
    norm_file_path = str(obj.get("file_path") or file_path or "")[:1024] or None
    # F-053: 同一客户端 IP + 同一媒体文件在 10 分钟窗口内归为同一次播放会话
    raw_session_id = str(obj.get("session_id") or "").strip()[:64]
    if not raw_session_id:
        bucket_10m = int(time.time() // 600)
        sig = f"{client_ip or 'unknown'}|{norm_file_path or clean_route}|{bucket_10m}"
        raw_session_id = hashlib.sha1(sig.encode("utf-8")).hexdigest()[:16]

    resolve_ok = bool(status < 400 and not error_stage)
    resolve_reason = str(obj.get("resolve_reason") or "").strip() or (
        str(error_reason or f"HTTP {status}") if not resolve_ok else ("cache_hit" if cache_hit else "ok")
    )

    return {
        "session_id": raw_session_id,
        "method": method,
        "bytes_sent": max(0, int(bytes_sent or 0)),
        "resolve_ok": resolve_ok,
        "resolve_reason": resolve_reason[:256],
        "route": clean_route[:128],
        "proxy_mode": proxy_mode[:32],
        "file_path": norm_file_path,
        "media_title": str(obj.get("media_title") or media_title or "")[:512] or None,
        "cache_hit": cache_hit,
        "seed_source_drive": drive,
        "seed_source_account": str(obj.get("seed_source_account") or "")[:128] or None,
        "status_code": status,
        "auth_ms": auth_ms,
        "resolve_ms": resolve_ms,
        "link_ms": link_ms,
        "stream_ms": stream_ms,
        "total_ms": total_ms,
        "error_stage": error_stage,
        "error_reason": error_reason,
        "client_ip": client_ip,
        "user_agent": raw_ua[:512] or None,
    }


def _fill_missing_user_agents(records: list[dict[str, Any]]) -> None:
    """L1: 补齐同批次/短窗口内同 (client_ip, file_path) 成对请求的空 User-Agent。"""
    now = time.monotonic()
    batch_ua: dict[tuple[str, str], str] = {}
    for rec in records:
        ip = str(rec.get("client_ip") or "").strip()
        fp = str(rec.get("file_path") or rec.get("route") or "").strip()
        ua = str(rec.get("user_agent") or "").strip()
        if ua and ip and fp:
            batch_ua[(ip, fp)] = ua
            with _UA_CACHE_LOCK:
                _RECENT_UA_CACHE[(ip, fp)] = (ua, now)

    with _UA_CACHE_LOCK:
        expired = [k for k, (_u, ts) in _RECENT_UA_CACHE.items() if (now - ts) > _UA_CACHE_TTL_SECONDS]
        for k in expired:
            _RECENT_UA_CACHE.pop(k, None)
        cache_snap = dict(_RECENT_UA_CACHE)

    for rec in records:
        if rec.get("user_agent"):
            continue
        ip = str(rec.get("client_ip") or "").strip()
        fp = str(rec.get("file_path") or rec.get("route") or "").strip()
        if not ip or not fp:
            continue
        fallback = batch_ua.get((ip, fp))
        if not fallback and (ip, fp) in cache_snap:
            fallback = cache_snap[(ip, fp)][0]
        if fallback:
            rec["user_agent"] = fallback


def ingest_playback_entries(db: Session, entries: list[str | dict[str, Any]]) -> dict[str, int]:
    parsed_list: list[dict[str, Any]] = []
    skipped = 0
    for item in entries:
        parsed = parse_dl302_log_entry(item)
        if parsed is None:
            skipped += 1
            continue
        parsed_list.append(parsed)
    _fill_missing_user_agents(parsed_list)
    if parsed_list:
        rows = [playback_records.build_playback_record(rec) for rec in parsed_list]
        db.add_all(rows)
        db.flush()
    return {"ingested": len(parsed_list), "skipped": skipped}


def _load_cursor(cursor_path: Path) -> dict[str, int]:
    if not cursor_path.exists():
        return {"inode": 0, "offset": 0}
    try:
        data = json.loads(cursor_path.read_text(encoding="utf-8"))
        return {"inode": int(data.get("inode") or 0), "offset": int(data.get("offset") or 0)}
    except Exception:
        return {"inode": 0, "offset": 0}


def _save_cursor(cursor_path: Path, *, inode: int, offset: int) -> None:
    try:
        cursor_path.parent.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
        cursor_path.write_text(json.dumps({"inode": inode, "offset": offset}), encoding="utf-8")  # media-fs-perm: allowed-private-data
    except Exception as exc:
        logger.debug("保存 302 播放日志游标失败 path=%s err=%s", cursor_path, exc)


def ingest_playback_log_file(
    db: Session,
    *,
    log_path: str | Path | None = None,
    max_lines: int = 2000,
) -> dict[str, Any]:
    """增量扫描 302/nginx 访问日志并批量落库到 `playback_records`。"""
    global _LAST_INGEST_STAT, _LAST_INGEST_PATH
    is_default = log_path is None
    target = Path(log_path) if log_path else default_dl302_log_path()
    if not target.exists() or not target.is_file():
        return {"ok": True, "ingested": 0, "skipped": 0, "log_path": str(target), "exists": False}

    st = target.stat()
    inode = int(getattr(st, "st_ino", 0) or 0)
    stat_sig = (inode, int(getattr(st, "st_mtime_ns", 0) or 0), int(st.st_size))
    cursor_path = target.with_name(target.name + ".cursor.json")
    cursor = _load_cursor(cursor_path)

    offset = cursor["offset"]
    if cursor["inode"] != inode or st.st_size < offset:
        offset = 0

    lines: list[str] = []
    new_offset = offset
    reached_eof = False
    limit = max(1, int(max_lines))
    with target.open("rb") as fp:
        fp.seek(offset)
        for _ in range(limit):
            raw_line = fp.readline()
            if not raw_line:
                reached_eof = True
                break
            if not raw_line.endswith(b"\n"):
                # 半行未写完，等待下次采集
                reached_eof = True
                break
            new_offset = fp.tell()
            lines.append(raw_line.decode("utf-8", errors="replace"))
        else:
            # 恰好读满 limit 行时再探测 1 字节确认是否已到末尾
            reached_eof = not fp.read(1)

    if not lines:
        if is_default or str(target) == str(default_dl302_log_path()):
            with _LAST_INGEST_LOCK:
                _LAST_INGEST_PATH = str(target)
                _LAST_INGEST_STAT = stat_sig
        return {"ok": True, "ingested": 0, "skipped": 0, "log_path": str(target), "exists": True, "offset": new_offset}

    res = ingest_playback_entries(db, lines)
    _save_cursor(cursor_path, inode=inode, offset=new_offset)
    if reached_eof and (is_default or str(target) == str(default_dl302_log_path())):
        with _LAST_INGEST_LOCK:
            _LAST_INGEST_PATH = str(target)
            _LAST_INGEST_STAT = stat_sig
    if int(res.get("ingested") or 0) > 0:
        operation_logs.write_operation_log(
            db,
            module="playback_ingest",
            action="ingest_file",
            status="success",
            trigger="collector",
            target_type="dl302_access_log",
            target_name=target.name,
            summary=f"采集播放日志 {res['ingested']} 条（跳过 {res['skipped']} 条）",
            detail={"ingested": res["ingested"], "skipped": res["skipped"], "offset": new_offset},
        )
    return {
        "ok": True,
        "ingested": res["ingested"],
        "skipped": res["skipped"],
        "log_path": str(target),
        "exists": True,
        "offset": new_offset,
    }


def maybe_ingest_playback_log_file(db: Session, *, min_interval_seconds: float = 2.0) -> int:
    """L3: 读接口按需触发的轻量节流增量采集，避免等待后台定时任务而出现分钟级延迟。"""
    global _LAST_ON_DEMAND_AT
    now = time.monotonic()
    with _ON_DEMAND_LOCK:
        if (now - _LAST_ON_DEMAND_AT) < min_interval_seconds:
            return 0
        _LAST_ON_DEMAND_AT = now
    try:
        res = ingest_playback_log_file(db)
        ingested = int(res.get("ingested") or 0)
        if ingested > 0:
            db.commit()
        return ingested
    except Exception as exc:
        logger.debug("按需采集 302 播放日志忽略异常: %s", exc)
        return 0
