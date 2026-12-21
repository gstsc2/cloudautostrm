"""MoviePilot 手动拉取。实例标识不含凭据，远端状态仅在整批解析通过后应用。"""
import hashlib
import json
import logging
from urllib.parse import urlsplit

from app.core.errors import bad_request
from app.core.net_safety import scrub_sensitive_text, url_origin
from app.core.outbound import build_proxies
from app.core.subscription_http import checked_list, safe_fetch
from app.services import operation_logs
from app.services.outbound_probe_coordinator import outbound_probe_coordinator
from app.services.subscription_source_health import fetch_batch, record_health, scope


def business_state(value, *, from_pull=False):
    state = str(value or "").strip().lower()
    state = {"": "active", "r": "active", "n": "active", "c": "completed",
             "finished": "completed", "p": "paused", "s": "paused"}.get(state, state)
    if state not in {"active", "completed", "paused"}:
        if from_pull:
            return "paused"
        raise bad_request("VALIDATION_ERROR", "订阅状态仅支持进行中、已完成或已暂停")
    return state


def _origin(raw):
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        logging.getLogger(__name__).warning("MoviePilot 历史筛选配置格式异常，跳过实例匹配")
        return "invalid"
    return data.get("source_origin") if isinstance(data, dict) else None


def preserve_origin(raw, old, origin):
    """忽略无效的筛选更新，保留既有规则和拉取实例标识。"""
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, RecursionError):
        logging.getLogger(__name__).warning("忽略 MoviePilot 无效筛选配置")
        return old
    origin = origin or _origin(old)
    if raw is None:  # 手动清空规则
        return json.dumps({"source_origin": origin}) if origin and origin != "invalid" else None
    if not isinstance(data, dict):
        return old
    if origin and origin != "invalid":
        data = {**data, "source_origin": origin}
    return json.dumps(data, ensure_ascii=False)


def match_origin(db, stmt, origin):
    if not origin:
        return db.scalars(stmt).first()
    legacy = None
    for row in db.scalars(stmt):
        stored = _origin(row.filter_json)
        if stored == origin:
            return row
        if not stored and legacy is None:
            legacy = row
    return legacy


def _fetch(batch, base, token, origin):
    parsed = urlsplit(base)
    if not origin or parsed.username is not None or parsed.query or parsed.fragment:
        raise ValueError("MoviePilot 服务地址无效")
    url = f"{base.rstrip('/')}/api/v1/subscribe/"
    proxies = build_proxies("subreq", target_url=url)
    resp = safe_fetch(
        url,
        proxies=proxies,
        headers={"X-API-KEY": token},
        params={"apikey": token},
        timeout=15,
    )
    if getattr(resp, "status_code", None) == 304:
        return
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, dict) and data.get("code") not in (None, 0, 200, "0", "200"):
        raise ValueError("MoviePilot 返回异常状态")
    rows = data if isinstance(data, list) else checked_list(data, "data")
    batch.raw = len(rows)
    for item in rows:
        if not isinstance(item, dict):
            raise ValueError("MoviePilot 订阅格式错误")
        name = str(item.get("name") or item.get("title") or "").strip()
        tid = item.get("tmdbid") or item.get("tmdb_id")
        ident = str(item.get("id") or "").strip()
        if len(ident) > 128 or (tid and not 0 < int(tid) <= 2147483647):
            raise ValueError("MoviePilot 订阅标识无效")
        if not name or not (ident or tid):
            raise ValueError("MoviePilot 订阅缺少标题或标识")
        for field in ("season", "year"):
            if item.get(field) not in (None, "") and not 0 <= int(item[field]) <= 2147483647:
                raise ValueError("MoviePilot 季数或年份超出范围")
        state = str(item.get("state") or "R").strip().upper()
        if state in ("FAILED", "ERROR"):
            raise ValueError("MoviePilot 返回异常订阅状态")
        batch.items.append({
            "mp_sub_id": item.get("id"), "title": name, "media_type": item.get("type"),
            "tmdb_id": tid, "year": item.get("year"), "season": item.get("season"),
            "quality_profile_id": item.get("quality"), "source_origin": origin,
            "filter": {k: item[k] for k in ("include", "exclude", "resolution", "effect") if item.get(k)},
            "state": business_state(state, from_pull=True),
        })


def pull(db, base_url, token, account, savepath, upsert, *, force_half_open: bool = True):
    base = base_url.strip()
    try:
        parts = url_origin(base)
    except ValueError:
        parts = None
    origin = ""
    if parts:
        scheme, host, port = parts
        host = f"[{host}]" if ":" in host else host
        origin = f"{scheme}://{host}:{port}"
    source_id = hashlib.sha256(origin.encode()).hexdigest()[:16]
    if not force_half_open:
        is_open, remaining_s, open_reason = outbound_probe_coordinator.is_open(f"subscription:moviepilot:{source_id}")
        if is_open:
            rem = max(1, int(round(remaining_s)))
            suffix = f"：{scrub_sensitive_text(open_reason, max_len=120)}" if open_reason else ""
            msg = f"MoviePilot 订阅源连续失败已熔断冷却（约 {rem} 秒后重试）{suffix}"
            return dict(ok=False, skipped_circuit_open=True, cooldown_remaining_s=rem, created=0, updated=0, message=msg, error=msg)
    batch = fetch_batch(lambda b: _fetch(b, base, token, origin))
    with scope(db) as writer:
        created = updated = 0
        for item in batch.items:
            _, new = upsert(writer, dict(item, target_account_name=account, savepath=savepath))
            created += int(new)
            updated += int(not new)
        message = (f"连接 MoviePilot 失败：{batch.error}" if batch.error else
                   f"MoviePilot 同步完成：新增 {created} / 更新 {updated}")
        out = dict(ok=not batch.error, created=created, updated=updated, message=message)
        operation_logs.write_operation_log(
            writer, module="subscription", action="moviepilot_pull", status="failed" if batch.error else "success",
            trigger="sync", target_type="moviepilot", summary=message, detail=out, error_message=batch.error or None,
        )
        record_health(writer, "moviepilot", source_id, batch)
        return out
