"""追剧分享生命周期与搜索源调度。调用方拥有事务，工作线程不接触 Session。"""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import math
import re
import threading
import time
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.db.config_store import read_config_raw, write_config_raw
from app.db.session import sqlite_session_holds_write_lock
from app.services import drama_source_reputation as reputation
from app.services.drama_share_expiry import DAY, is_invalid_share, share_stability
from app.services.invalid_share_links import list_invalid_shareurls, share_key
from app.services.outbound_probe_coordinator import NeutralProbeError, outbound_probe_coordinator
from app.services.resource_share_identity import sanitize_share_url

logger = logging.getLogger(__name__)
LINK_KEY = "drama_link_stability_v1"
SEARCH_KEY = "drama_search_metrics_v1"
MAX_LINKS = 1000
MAX_SOURCES = 200
_LOCK = threading.RLock()


def _number(value: Any) -> float:
    if value is None:
        return 0
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        logger.debug("忽略异常统计字段 %s", type(exc).__name__)
        return 0
    return n if math.isfinite(n) and n > 0 else 0


def _load(db, key):
    data = read_config_raw(db, key)
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)}


def _save(db, key, rows, limit):
    # JSON 对象保留插入顺序。每次触及的条目移到末尾，同秒的访问也能正确淘汰。
    while len(rows) > limit:
        rows.pop(next(iter(rows)))
    if db.get_bind().dialect.name in {"mysql", "mariadb"}:
        # TEXT 的 64 KiB 还要容纳 Fernet 编码开销。
        available = 46_000
        kept = {}
        for k in reversed(rows):
            available -= len(json.dumps({k: rows[k]}, ensure_ascii=False).encode())
            if available < 0:
                break
            kept[k] = rows[k]
        rows = dict(reversed(kept.items()))
    write_config_raw(db, key, rows)


@contextmanager
def _ledger(db, batch=None):
    if batch is not None:
        yield batch
        return
    with _LOCK:
        rows = _load(db, LINK_KEY)
        yield rows
        if rows:
            _save(db, LINK_KEY, rows, MAX_LINKS)


def _touch(rows, key, now, source_key="", channel_key="", publisher_id=""):
    row = rows.pop(key, {})
    rows[key] = row
    for field in ("first_seen_at", "last_success_at", "bound_at", "invalid_at", "success_count",
                  "episode_growth_count", "last_max_episode", "short_lived_penalty"):
        row[field] = int(_number(row.get(field)))
    row["first_seen_at"] = row["first_seen_at"] or now
    for name, value in (("source_key", source_key), ("channel_key", channel_key), ("publisher_id", publisher_id)):
        # 主链由多个频道转发时，后续预览不能抢走实际绑定者的归因。
        row[name] = str(row.get(name) or value or "")[:128]
    return row


def record_link_preview_success(db: Session, *, url, drive_type=None, max_episode=None,
                                source_key="", channel_key="", publisher_id=None, _batch=None):
    key = share_key(url)
    if not key:
        return
    with _ledger(db, _batch) as rows:
        now = int(time.time())
        row = _touch(rows, key, now, source_key, channel_key, publisher_id)
        row["last_success_at"] = now
        row["success_count"] += 1
        ep = int(_number(max_episode))
        if ep > row["last_max_episode"]:
            row["last_max_episode"] = ep
            row["episode_growth_count"] += 1


def record_link_bound(db: Session, *, url, drive_type=None, source_key="", channel_key="", publisher_id=None):
    key = share_key(url)
    if not key:
        return
    with _ledger(db) as rows:
        now = int(time.time())
        row = _touch(rows, key, now, source_key, channel_key, publisher_id)
        row.update(bound_at=now, invalid_at=0)
        if channel_key or source_key:
            row["source_key"] = str(source_key or "")[:128]
            row["channel_key"] = str(channel_key or source_key)[:128]
        if publisher_id:
            row["publisher_id"] = str(publisher_id)[:128]


def _invalidate(db, row, now, reason, *, link_key: str = ""):
    if row["invalid_at"]:
        return row["short_lived_penalty"]
    row["invalid_at"] = now
    age = now - (row["bound_at"] or row["first_seen_at"])
    weight = 4 if age < 6 * 3600 else 2 if age < DAY else 0
    row["short_lived_penalty"] = weight
    if weight:
        row["penalized_at"] = now
        reputation.record_channel_outcome(
            db, channel_key=row["channel_key"] or row["source_key"], success=False,
            reason=reason, share_key_id=link_key, short_lived_penalty=weight, revoke_hit=False,
        )
    return weight


def record_link_confirmed_invalid(db: Session, *, url, drive_type=None, reason, _batch=None):
    key = share_key(url)
    if not key or not is_invalid_share(reason):
        return 0
    with _ledger(db, _batch) as rows:
        now = int(time.time())
        if key not in rows:
            # 失效时才首次看见，无法推断此前的寿命。
            _touch(rows, key, now)["invalid_at"] = now
            return 0
        row = _touch(rows, key, now)
        if _batch is None and row["source_key"] and not row["invalid_at"]:
            update_search_metrics(db, [(row["source_key"], None, 0, None)])
        return _invalidate(db, row, now, reason, link_key=key)


def _score(row, now, expire_type, remaining_seconds, channel_score):
    if remaining_seconds is not None and remaining_seconds < DAY:
        return -100
    age = max(0, _number(row.get("last_success_at")) - _number(row.get("first_seen_at")))
    growth = min(5, int(_number(row.get("episode_growth_count"))))
    score = growth * 3 + (6 if age >= 7 * DAY else 3 if age >= 3 * DAY else 0)
    if expire_type == "long_term" or (remaining_seconds is not None and remaining_seconds >= 30 * DAY):
        score += 6
    elif remaining_seconds is not None and remaining_seconds < 7 * DAY:
        score -= 5
    if now - _number(row.get("penalized_at", row.get("invalid_at"))) < 7 * DAY:
        score -= 4 * int(_number(row.get("short_lived_penalty")))
    return score + max(-6, min(4, int(channel_score or 0) // 5))


def compute_link_stability_tier(db: Session, *, url, drive_type=None, expire_type=None,
                                remaining_seconds=None, channel_score=0):
    key = share_key(url)
    with _LOCK:
        rows = _load(db, LINK_KEY)
        row = rows.get(key, {})
        if row and key != next(reversed(rows)):
            rows[key] = rows.pop(key)
            _save(db, LINK_KEY, rows, MAX_LINKS)
        return _score(row, int(time.time()), expire_type, remaining_seconds, channel_score)


def observe_previews(db, suggestions, previews):
    """一次批量落库，返回按 URL 分配的分数。只统计真实预览集数，不采用宣传标题。"""
    scores = {}
    signals = []
    channels = reputation.load_reputation(db)["channels"]
    now = int(time.time())
    with _ledger(db) as rows:
        for item in suggestions:
            url = item.get("shareurl")
            preview = previews.get(url)
            key = share_key(url)
            if preview is None or url in scores or not getattr(preview, "preview_complete", True):
                continue
            ok = bool(getattr(preview, "ok", False))
            reason = str(getattr(preview, "message", "") or getattr(preview, "error", "") or "")
            if not ok and not is_invalid_share(reason):
                continue
            source = item.get("source_key") or item.get("source")
            channel = reputation.extract_channel_key(item)
            if not key:
                if not ok:
                    reputation.record_channel_outcome(db, channel_key=channel, success=False, reason=reason, share_key_id=url)
                scores[url] = 0
                continue
            publisher = getattr(preview, "publisher_id", None)
            if ok:
                video_cnt = getattr(preview, "video_count", None)
                latest = getattr(preview, "latest_video", None)
                if video_cnt == 0 and latest is None:
                    # 空包属于核验出的内容缺陷，按单链去重记 1 次证据
                    reputation.record_channel_outcome(
                        db, channel_key=channel, success=False, reason="empty_share", share_key_id=key,
                    )
                else:
                    ep = latest.get("episode") if isinstance(latest, dict) else getattr(latest, "episode", None)
                    record_link_preview_success(db, url=url, max_episode=ep, source_key=source, channel_key=channel,
                                                publisher_id=publisher, _batch=rows)
            elif not rows.get(key, {}).get("invalid_at"):
                weight = record_link_confirmed_invalid(db, url=url, reason=reason, _batch=rows)
                if not weight:
                    reputation.record_channel_outcome(
                        db, channel_key=channel, success=False, reason=reason, share_key_id=key,
                    )
            row = _touch(rows, key, now, source, channel, publisher)
            if row["source_key"]:
                signals.append((row["source_key"], None, int(ok), None))
            score = reputation.channel_reputation_score(channels.get(channel or row["channel_key"]))
            scores[url] = _score(row, now, getattr(preview, "expire_type", None),
                                 getattr(preview, "remaining_seconds", None), score)
    update_search_metrics(db, signals)
    return scores


def bind_preview(db, url, preview, suggestion=None):
    item = suggestion or {}
    channel = reputation.extract_channel_key(item)
    record_link_bound(db, url=url, source_key=item.get("source_key") or item.get("source"),
                      channel_key=channel, publisher_id=getattr(preview, "publisher_id", None))
    if channel:
        reputation.record_channel_outcome(db, channel_key=channel, success=True)


def search_session_factory(db):
    """Only engines with independent connections may run deadline workers."""
    from sqlalchemy.pool import SingletonThreadPool, StaticPool
    if not isinstance(db, Session) or sqlite_session_holds_write_lock(db):
        return None
    bind = db.get_bind()
    if not hasattr(bind, "url") or isinstance(bind.pool, (StaticPool, SingletonThreadPool)):
        return None
    if bind.dialect.name == "sqlite" and bind.url.database in (None, "", ":memory:"):
        return None
    return sessionmaker(bind=bind, autoflush=False, expire_on_commit=False)


def current_status(db, url, ban, preview):
    factory = search_session_factory(db)
    if factory:
        with factory.begin() as isolated:
            return _current_status(isolated, url, ban, preview)
    # Single-connection callers must not acquire a write lock before the
    # subsequent provider and candidate preview calls.
    if not url:
        return False, 0, False
    reason = getattr(preview, "message", "") if not getattr(preview, "ok", False) else ""
    invalid = bool(is_invalid_share(ban) or is_invalid_share(reason) or list_invalid_shareurls(db, shareurls=[url]))
    tier = _score(_load(db, LINK_KEY).get(share_key(url), {}), int(time.time()),
                  getattr(preview, "expire_type", None), getattr(preview, "remaining_seconds", None), 0)
    return invalid, 0 if invalid else tier, False


def _current_status(db, url, ban, preview):
    """明确失效时覆盖旧的缓存成功预览；临时访问错误不触发恢复。"""
    if not url:
        return False, 0, False
    reason = getattr(preview, "message", "") if not getattr(preview, "ok", False) else ""
    if is_invalid_share(ban) or is_invalid_share(reason) or list_invalid_shareurls(db, shareurls=[url]):
        record_link_confirmed_invalid(db, url=url, reason="分享已失效")
        return True, 0, True
    if getattr(preview, "ok", False):
        scores = observe_previews(db, [{"shareurl": url}], {url: preview})
        return False, scores.get(url, 0), True
    return False, 0, False


def restore_bound_quality(metrics, auto_search):
    from app.services.drama_quality_policy import detect_resolution_rank

    diff = auto_search.get("last_switch_diff")
    saved = diff.get("new") if isinstance(diff, dict) else None
    if not isinstance(saved, dict) or not saved.get("shareurl"):
        return
    url = metrics["shareurl"]
    if not same_share(url, saved["shareurl"]):
        return
    progress = re.fullmatch(r"S(\d+)E(\d+)", str(saved.get("max_ep") or ""))
    if progress and metrics.get("episode") is None:
        metrics.update(season=int(progress[1]), episode=int(progress[2]), max_ep=progress[0])
    rank, label = detect_resolution_rank(saved.get("resolution"))
    if rank > metrics["resolution_rank"]:
        metrics.update(resolution_rank=rank, resolution=label)
    for k in ("files", "bytes", "max_file_size"):
        if not metrics.get(k):
            metrics[k] = int(_number(saved.get(k)))


def same_share(url, old):
    key = share_key(url) if old else ""
    return url == old or bool(key and key == share_key(old))


def protects_current(current, current_score, candidate, candidate_score, episode_gap):
    """长期且持续更新的健康主链，低稳定候选至少领先四集才可接管。"""
    return (getattr(current, "ok", False) and share_stability(current) == 2
            and current_score >= 15 and candidate_score < current_score
            and share_stability(candidate) < 2 and episode_gap < 4)


def update_search_metrics(db, samples):
    if not samples:
        return
    with _LOCK:
        rows = _load(db, SEARCH_KEY)
        for source, elapsed_ms, live, timeout in samples:
            key = str(source or "")[:96]
            if not key:
                continue
            row = rows.pop(key, {})
            for field, value in (("latency_ms", elapsed_ms), ("live_rate", live), ("timeout_rate", timeout)):
                if value is not None:
                    previous = _number(row.get(field, value))
                    row[field] = round(0.7 * previous + 0.3 * _number(value), 4)
            rows[key] = row
        _save(db, SEARCH_KEY, rows, MAX_SOURCES)


def order_search_providers(db, providers):
    with _LOCK:
        metrics = _load(db, SEARCH_KEY)

    def cost(provider):
        row = metrics.get(provider.key, {})
        return (_number(row.get("latency_ms", 1500)) + 12000 * _number(row.get("timeout_rate"))
                + 4000 * (1 - _number(row.get("live_rate", 0.5))))

    return sorted(providers, key=cost)


def run_search_providers(open_db, providers, run, started, deadline, *, own_session, persist=True,
                         cancel_event=None, deep=0, interactive=True, search_start=None, usable=None, local_stop=None):
    start = time.monotonic() if search_start is None else search_start

    def tail_deadline(value):
        if not value or value[1].error or len(value[1].items) < 10:
            return None
        items = usable(value[1].items) if usable is not None else value[1].items
        urls = {sanitize_share_url(item["shareurl"]) for item in items
                if isinstance(item, dict) and item.get("shareurl")}
        urls.discard("")
        if len(urls) < 10:
            return None
        with open_db() as db:
            if len(urls - list_invalid_shareurls(db, shareurls=list(urls))) < 10:
                return None
        return max(start + 5.0, time.monotonic()) + 2.0

    with open_db() as db:
        ordered = order_search_providers(db, providers)
    budget = None if deadline is None else max(0.0, deadline - time.monotonic())
    try:
        outcomes = outbound_probe_coordinator.map_bounded(
            domain="search_provider", tasks=[(p.key, lambda p=p: run(p)) for p in ordered],
            timeout_seconds=budget, wrap_execute=False, cancel_event=cancel_event,
            soft_deadline_for_result=tail_deadline if interactive and deep == 0 and len(ordered) > 1 else None,
        )
    finally:
        if local_stop is not None:
            local_stop.set()
    if cancel_event is not None and cancel_event.is_set():
        from concurrent.futures import CancelledError
        raise CancelledError()
    samples = []
    partial = any(isinstance(exc, NeutralProbeError) for _, _, exc in outcomes)
    now = time.monotonic()
    urls = {}
    for _, value, exc in outcomes:
        if value and not exc:
            key, result = value
            urls[key] = {sanitize_share_url(x["shareurl"]) for x in result.items
                         if isinstance(x, dict) and x.get("shareurl")}
    with open_db() as db:
        dead = list_invalid_shareurls(db, shareurls=[url for group in urls.values() for url in group])
        if not persist:
            partial |= any(isinstance(exc, TimeoutError) for _, _, exc in outcomes)
            return outcomes, partial, False, dead
        for index, value, exc in outcomes:
            key = ordered[index].key
            if isinstance(exc, TimeoutError):
                partial = True
                if key in started:
                    samples.append((key, 1000 * (now - started[key]), 0, 1))
            elif value and key in started:
                result = value[1]
                group = urls[key]
                live = (
                    None
                    if (not group and not result.error)
                    else (sum(bool(share_key(url)) for url in group - dead) / max(1, len(group)))
                )
                timeout = ("timeout" in str(result.error_class or "").lower() or "超时" in str(result.error or "")
                           or "本轮搜索总耗时已到上限" in str(result.error or ""))
                partial |= timeout
                samples.append((key, result.elapsed_ms, live, int(timeout)))
        update_search_metrics(db, samples)
        if own_session and samples:
            db.commit()
    return outcomes, partial, bool(samples), dead
