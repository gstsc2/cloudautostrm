"""F-064a / F-064b / F-064c: 关键词订阅、RSS/Atom 订阅与 TMDB 榜单/列表订阅核心服务。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
from typing import Any
import xml.etree.ElementTree as ET

import requests
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import humanize_adapter_error, validate_outbound_url
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.extended_subscriptions import KeywordSubscription, RssItem, RssSubscription, TmdbSubscription
from app.models.task import Task
from app.services import operation_logs, resource_search, subscription_task_linker
from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config
from app.thirdparty.tmdb_client import TMDBClient

logger = logging.getLogger(__name__)


def _utc_naive_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _loads_json(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        val = json.loads(raw)
        return val if type(val) is type(default) else default
    except Exception:
        return default


def _dumps_json(val: Any) -> str:
    return json.dumps(val, ensure_ascii=False, default=str)


def _is_due(last_at: datetime | None, interval_minutes: int) -> bool:
    if last_at is None:
        return True
    now = _utc_naive_now()
    last_naive = last_at.replace(tzinfo=None) if last_at.tzinfo else last_at
    return (now - last_naive) >= timedelta(minutes=max(5, int(interval_minutes or 60)))


# =============================================================================
# F-064a: 关键词订阅
# =============================================================================


def serialize_keyword_sub(row: KeywordSubscription) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "name": row.name,
        "enabled": bool(row.enabled),
        "keywords": _loads_json(row.keywords_json, []),
        "match_mode": row.match_mode or "any",
        "exclude": _loads_json(row.exclude_json, []),
        "drive_types": _loads_json(row.drive_types_json, []),
        "min_size_gb": float(row.min_size_gb or 0.0),
        "max_size_gb": float(row.max_size_gb or 0.0),
        "quality": _loads_json(row.quality_json, []),
        "interval_minutes": int(row.interval_minutes or 120),
        "top_n": int(row.top_n or 5),
        "auto_create_task": bool(row.auto_create_task),
        "task_defaults": _loads_json(row.task_defaults_json, {}),
        "last_run_at": row.last_run_at.isoformat() if row.last_run_at else None,
        "last_success_at": row.last_success_at.isoformat() if row.last_success_at else None,
        "last_error": row.last_error,
        "last_matches": _loads_json(row.last_matches_json, []),
        "consecutive_failures": int(row.consecutive_failures or 0),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def list_keyword_subscriptions(db: Session) -> list[dict[str, Any]]:
    rows = db.scalars(select(KeywordSubscription).order_by(desc(KeywordSubscription.id))).all()
    return [serialize_keyword_sub(r) for r in rows]


def create_keyword_subscription(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    keywords = [str(x).strip() for x in (payload.get("keywords") or []) if str(x).strip()]
    if not name:
        raise bad_request("KEYWORD_SUB_NAME_REQUIRED", "请填写订阅名称")
    if not keywords:
        raise bad_request("KEYWORD_SUB_KEYWORDS_REQUIRED", "请至少填写一个关键词")
    row = KeywordSubscription(
        name=name[:255],
        enabled=bool(payload.get("enabled", True)),
        keywords_json=_dumps_json(keywords),
        match_mode="all" if str(payload.get("match_mode") or "any").lower() == "all" else "any",
        exclude_json=_dumps_json([str(x).strip() for x in (payload.get("exclude") or []) if str(x).strip()]),
        drive_types_json=_dumps_json([str(x).strip().lower() for x in (payload.get("drive_types") or []) if str(x).strip()]),
        min_size_gb=max(0.0, float(payload.get("min_size_gb") or 0.0)),
        max_size_gb=max(0.0, float(payload.get("max_size_gb") or 0.0)),
        quality_json=_dumps_json([str(x).strip() for x in (payload.get("quality") or []) if str(x).strip()]),
        interval_minutes=max(15, min(10080, int(payload.get("interval_minutes") or 120))),
        top_n=max(1, min(50, int(payload.get("top_n") or 5))),
        auto_create_task=bool(payload.get("auto_create_task", False)),
        task_defaults_json=_dumps_json(payload.get("task_defaults") or {}),
    )
    db.add(row)
    db.flush()
    return serialize_keyword_sub(row)


def update_keyword_subscription(db: Session, sub_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    row = db.get(KeywordSubscription, int(sub_id))
    if row is None:
        raise not_found("KEYWORD_SUB_NOT_FOUND", "关键词订阅不存在")
    if "name" in payload and payload["name"] is not None:
        row.name = str(payload["name"]).strip()[:255] or row.name
    if "enabled" in payload and payload["enabled"] is not None:
        row.enabled = bool(payload["enabled"])
    if "keywords" in payload and payload["keywords"] is not None:
        kws = [str(x).strip() for x in payload["keywords"] if str(x).strip()]
        if not kws:
            raise bad_request("KEYWORD_SUB_KEYWORDS_REQUIRED", "关键词列表不能为空")
        row.keywords_json = _dumps_json(kws)
    if "match_mode" in payload and payload["match_mode"] is not None:
        row.match_mode = "all" if str(payload["match_mode"]).lower() == "all" else "any"
    if "exclude" in payload and payload["exclude"] is not None:
        row.exclude_json = _dumps_json([str(x).strip() for x in payload["exclude"] if str(x).strip()])
    if "drive_types" in payload and payload["drive_types"] is not None:
        row.drive_types_json = _dumps_json([str(x).strip().lower() for x in payload["drive_types"] if str(x).strip()])
    if "min_size_gb" in payload and payload["min_size_gb"] is not None:
        row.min_size_gb = max(0.0, float(payload["min_size_gb"]))
    if "max_size_gb" in payload and payload["max_size_gb"] is not None:
        row.max_size_gb = max(0.0, float(payload["max_size_gb"]))
    if "quality" in payload and payload["quality"] is not None:
        row.quality_json = _dumps_json([str(x).strip() for x in payload["quality"] if str(x).strip()])
    if "interval_minutes" in payload and payload["interval_minutes"] is not None:
        row.interval_minutes = max(15, min(10080, int(payload["interval_minutes"])))
    if "top_n" in payload and payload["top_n"] is not None:
        row.top_n = max(1, min(50, int(payload["top_n"])))
    if "auto_create_task" in payload and payload["auto_create_task"] is not None:
        row.auto_create_task = bool(payload["auto_create_task"])
    if "task_defaults" in payload and payload["task_defaults"] is not None:
        row.task_defaults_json = _dumps_json(payload["task_defaults"])
    db.flush()
    return serialize_keyword_sub(row)


def delete_keyword_subscription(db: Session, sub_id: int) -> None:
    row = db.get(KeywordSubscription, int(sub_id))
    if row is None:
        raise not_found("KEYWORD_SUB_NOT_FOUND", "关键词订阅不存在")
    db.delete(row)
    db.flush()


def run_keyword_subscription(db: Session, sub_id: int, *, trigger: str = "manual") -> dict[str, Any]:
    row = db.get(KeywordSubscription, int(sub_id))
    if row is None:
        raise not_found("KEYWORD_SUB_NOT_FOUND", "关键词订阅不存在")

    keywords: list[str] = _loads_json(row.keywords_json, [])
    excludes: list[str] = [x.lower() for x in _loads_json(row.exclude_json, [])]
    drive_types: list[str] = [x.lower() for x in _loads_json(row.drive_types_json, [])]
    qualities: list[str] = [x.lower() for x in _loads_json(row.quality_json, [])]
    defaults: dict[str, Any] = _loads_json(row.task_defaults_json, {})

    row.last_run_at = _utc_naive_now()
    raw_pool: dict[str, dict[str, Any]] = {}
    source_errors: list[str] = []

    for kw in keywords:
        items, _changed, msg = resource_search.fetch_task_suggestions(
            db,
            keyword=kw,
            deep=1,
            drive_types=drive_types or None,
        )
        if msg and "搜索源异常" in str(msg):
            source_errors.append(str(msg))
        for item in items or []:
            url = str(item.get("shareurl") or "").strip()
            if not url:
                continue
            raw_pool.setdefault(url, dict(item))

    matched: list[dict[str, Any]] = []
    for url, item in raw_pool.items():
        title = str(item.get("taskname") or item.get("content") or "").strip()
        hay = f"{title} {item.get('content') or ''}".lower()
        if row.match_mode == "all" and not all(k.lower() in hay for k in keywords):
            continue
        if excludes and any(ex in hay for ex in excludes):
            continue
        if qualities and not any(q in hay for q in qualities):
            continue
        if drive_types:
            dt = str(AdapterRegistry.detect_drive_type(url) or "").lower()
            if dt and dt not in drive_types:
                continue
        matched.append(
            {
                "shareurl": url,
                "taskname": title or keywords[0],
                "source": item.get("source") or item.get("source_key") or "",
                "datetime": str(item.get("datetime") or ""),
            }
        )

    matched.sort(key=lambda x: x.get("datetime") or "", reverse=True)
    matched = matched[: max(1, int(row.top_n or 5))]

    created_tasks = 0
    if row.auto_create_task:
        for cand in matched:
            url = cand["shareurl"]
            exists = db.scalars(select(Task).where(Task.shareurl == url)).first()
            if exists is not None:
                cand["task_id"] = int(exists.id)
                continue
            task, action = subscription_task_linker.ensure_drama_task_for_media(
                db,
                title=cand["taskname"],
                media_type="tv",
                shareurl=url,
                savepath=defaults.get("savepath"),
                account_name=defaults.get("account_name"),
                auto_search_share=False,
            )
            if task is not None and action == "created":
                extra = {"task_origin": f"keyword_sub:{row.id}"}
                task.addition = _dumps_json(extra)
                created_tasks += 1
                cand["task_id"] = int(task.id)

    row.last_matches_json = _dumps_json(matched)
    if source_errors and not matched:
        row.last_error = "；".join(dict.fromkeys(source_errors))[:1000]
        row.consecutive_failures = int(row.consecutive_failures or 0) + 1
        op_status = "failed"
    else:
        row.last_error = "；".join(dict.fromkeys(source_errors))[:1000] if source_errors else None
        row.last_success_at = _utc_naive_now()
        row.consecutive_failures = 0
        op_status = "success" if not source_errors else "partial"

    operation_logs.write_operation_log(
        db,
        module="keyword_sub",
        action="create" if created_tasks else ("fail" if op_status == "failed" else "match"),
        status=op_status,
        trigger=trigger,
        target_type="keyword_subscription",
        target_id=str(row.id),
        target_name=row.name,
        summary=f"关键词订阅「{row.name}」：命中 {len(matched)} 条，新建任务 {created_tasks} 个",
        detail={"keywords": keywords, "matched": len(matched), "created_tasks": created_tasks, "errors": source_errors[:5]},
        error_message=row.last_error if op_status == "failed" else None,
    )
    db.flush()
    return {
        "ok": op_status != "failed",
        "subscription": serialize_keyword_sub(row),
        "matched": len(matched),
        "created_tasks": created_tasks,
        "items": matched,
        "error": row.last_error,
    }


def run_due_keyword_subscriptions(db: Session) -> dict[str, Any]:
    rows = db.scalars(select(KeywordSubscription).where(KeywordSubscription.enabled.is_(True))).all()
    checked = 0
    ok_cnt = 0
    failed_cnt = 0
    for row in rows:
        if not _is_due(row.last_run_at, row.interval_minutes):
            continue
        checked += 1
        res = run_keyword_subscription(db, int(row.id), trigger="schedule")
        if res.get("ok"):
            ok_cnt += 1
        else:
            failed_cnt += 1
    return {"checked": checked, "ok": ok_cnt, "failed": failed_cnt}


# =============================================================================
# F-064b: RSS / Atom 订阅（仅发现 + 搜云盘分享建任务，不支持 BT 直下）
# =============================================================================


def serialize_rss_sub(row: RssSubscription) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "name": row.name,
        "enabled": bool(row.enabled),
        "feed_url": row.feed_url,
        "include_regex": row.include_regex or "",
        "exclude_regex": row.exclude_regex or "",
        "title_template": row.title_template or "",
        "interval_minutes": int(row.interval_minutes or 60),
        "auto_create_task": bool(row.auto_create_task),
        "task_defaults": _loads_json(row.task_defaults_json, {}),
        "last_fetched_at": row.last_fetched_at.isoformat() if row.last_fetched_at else None,
        "last_error": row.last_error,
        "consecutive_failures": int(row.consecutive_failures or 0),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def list_rss_subscriptions(db: Session) -> list[dict[str, Any]]:
    rows = db.scalars(select(RssSubscription).order_by(desc(RssSubscription.id))).all()
    return [serialize_rss_sub(r) for r in rows]


def list_rss_items(db: Session, sub_id: int, *, limit: int = 50) -> list[dict[str, Any]]:
    sub = db.get(RssSubscription, int(sub_id))
    if sub is None:
        raise not_found("RSS_SUB_NOT_FOUND", "RSS 订阅不存在")
    rows = db.scalars(
        select(RssItem)
        .where(RssItem.subscription_id == int(sub_id))
        .order_by(desc(RssItem.id))
        .limit(max(1, min(int(limit or 50), 200)))
    ).all()
    return [
        {
            "id": int(r.id),
            "guid": r.guid,
            "title": r.title,
            "link": r.link,
            "published_at": r.published_at,
            "matched_tmdb_id": r.matched_tmdb_id,
            "task_id": r.task_id,
            "status": r.status,
            "error_message": r.error_message,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


def _validate_safe_regex(pattern: str | None) -> str | None:
    from app.core.net_safety import safe_compile_regex

    text = str(pattern or "").strip()
    if not text:
        return None
    try:
        safe_compile_regex(text, max_length=2048)
    except ValueError as exc:
        raise bad_request("REGEX_UNSAFE", f"正则表达式不安全：{exc}")
    except re.error as exc:
        raise bad_request("INVALID_REGEX", f"正则表达式非法：{exc}")
    return text


def create_rss_subscription(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    feed_url = str(payload.get("feed_url") or "").strip()
    if not name:
        raise bad_request("RSS_SUB_NAME_REQUIRED", "请填写 RSS 订阅名称")
    try:
        validate_outbound_url(feed_url)
    except ValueError as exc:
        raise bad_request("RSS_FEED_URL_INVALID", str(exc))
    row = RssSubscription(
        name=name[:255],
        enabled=bool(payload.get("enabled", True)),
        feed_url=feed_url[:512],
        include_regex=_validate_safe_regex(payload.get("include_regex")),
        exclude_regex=_validate_safe_regex(payload.get("exclude_regex")),
        title_template=_validate_safe_regex(payload.get("title_template")),
        interval_minutes=max(15, min(10080, int(payload.get("interval_minutes") or 60))),
        auto_create_task=bool(payload.get("auto_create_task", False)),
        task_defaults_json=_dumps_json(payload.get("task_defaults") or {}),
    )
    db.add(row)
    db.flush()
    return serialize_rss_sub(row)


def update_rss_subscription(db: Session, sub_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    row = db.get(RssSubscription, int(sub_id))
    if row is None:
        raise not_found("RSS_SUB_NOT_FOUND", "RSS 订阅不存在")
    if "name" in payload and payload["name"] is not None:
        row.name = str(payload["name"]).strip()[:255] or row.name
    if "enabled" in payload and payload["enabled"] is not None:
        row.enabled = bool(payload["enabled"])
    if "feed_url" in payload and payload["feed_url"] is not None:
        try:
            validate_outbound_url(str(payload["feed_url"]))
        except ValueError as exc:
            raise bad_request("RSS_FEED_URL_INVALID", str(exc))
        row.feed_url = str(payload["feed_url"]).strip()[:512]
    if "include_regex" in payload:
        row.include_regex = _validate_safe_regex(payload.get("include_regex"))
    if "exclude_regex" in payload:
        row.exclude_regex = _validate_safe_regex(payload.get("exclude_regex"))
    if "title_template" in payload:
        row.title_template = _validate_safe_regex(payload.get("title_template"))
    if "interval_minutes" in payload and payload["interval_minutes"] is not None:
        row.interval_minutes = max(15, min(10080, int(payload["interval_minutes"])))
    if "auto_create_task" in payload and payload["auto_create_task"] is not None:
        row.auto_create_task = bool(payload["auto_create_task"])
    if "task_defaults" in payload and payload["task_defaults"] is not None:
        row.task_defaults_json = _dumps_json(payload["task_defaults"])
    db.flush()
    return serialize_rss_sub(row)


def delete_rss_subscription(db: Session, sub_id: int) -> None:
    row = db.get(RssSubscription, int(sub_id))
    if row is None:
        raise not_found("RSS_SUB_NOT_FOUND", "RSS 订阅不存在")
    db.delete(row)
    db.flush()


def parse_rss_or_atom(xml_text: str) -> list[dict[str, str]]:
    """使用 Python 标准库 xml.etree.ElementTree 解析 RSS 2.0 与 Atom Feed（零新增依赖）。"""
    root = ET.fromstring(xml_text.strip())
    entries: list[dict[str, str]] = []

    def _strip_ns(tag: str) -> str:
        return tag.split("}", 1)[-1].lower() if "}" in tag else tag.lower()

    root_tag = _strip_ns(root.tag)
    if root_tag == "feed":
        # Atom
        for elem in list(root):
            if _strip_ns(elem.tag) != "entry":
                continue
            title = ""
            link = ""
            guid = ""
            published = ""
            for child in list(elem):
                ct = _strip_ns(child.tag)
                if ct == "title":
                    title = (child.text or "").strip()
                elif ct == "id":
                    guid = (child.text or "").strip()
                elif ct in ("updated", "published") and not published:
                    published = (child.text or "").strip()
                elif ct == "link":
                    rel = (child.attrib.get("rel") or "alternate").lower()
                    href = (child.attrib.get("href") or "").strip()
                    if href and (rel == "alternate" or not link):
                        link = href
            if title:
                guid = guid or link or hashlib.sha1(title.encode("utf-8")).hexdigest()[:32]
                entries.append({"guid": guid[:255], "title": title[:512], "link": link[:512], "published_at": published[:64]})
    else:
        # RSS 2.0 / 1.0
        for item in root.iter():
            if _strip_ns(item.tag) != "item":
                continue
            title = ""
            link = ""
            guid = ""
            published = ""
            for child in list(item):
                ct = _strip_ns(child.tag)
                if ct == "title":
                    title = (child.text or "").strip()
                elif ct == "link":
                    link = (child.text or "").strip()
                elif ct == "guid":
                    guid = (child.text or "").strip()
                elif ct in ("pubdate", "date"):
                    published = (child.text or "").strip()
            if title:
                guid = guid or link or hashlib.sha1(title.encode("utf-8")).hexdigest()[:32]
                entries.append({"guid": guid[:255], "title": title[:512], "link": link[:512], "published_at": published[:64]})
    return entries


def sync_rss_subscription(db: Session, sub_id: int, *, trigger: str = "manual", xml_override: str | None = None) -> dict[str, Any]:
    row = db.get(RssSubscription, int(sub_id))
    if row is None:
        raise not_found("RSS_SUB_NOT_FOUND", "RSS 订阅不存在")

    row.last_fetched_at = _utc_naive_now()
    defaults: dict[str, Any] = _loads_json(row.task_defaults_json, {})

    try:
        if xml_override is not None:
            xml_text = xml_override
            not_modified = False
        else:
            from app.core.net_safety import safe_http_request_bounded

            headers = {"User-Agent": "cloudautostrm/2.7"}
            if row.etag:
                headers["If-None-Match"] = row.etag
            if row.last_modified:
                headers["If-Modified-Since"] = row.last_modified
            resp, body_bytes = safe_http_request_bounded(
                requests,
                "GET",
                row.feed_url,
                headers=headers,
                timeout=15,
                max_bytes=10 * 1024 * 1024,
                max_redirects=0,
            )
            if resp.status_code == 304:
                not_modified = True
                xml_text = ""
            else:
                resp.raise_for_status()
                not_modified = False
                xml_text = body_bytes.decode(resp.encoding or "utf-8", errors="replace")
                if resp.headers.get("ETag"):
                    row.etag = resp.headers["ETag"][:255]
                if resp.headers.get("Last-Modified"):
                    row.last_modified = resp.headers["Last-Modified"][:255]

        if not_modified:
            row.last_error = None
            row.consecutive_failures = 0
            db.flush()
            return {"ok": True, "not_modified": True, "added": 0, "created_tasks": 0, "subscription": serialize_rss_sub(row)}

        parsed_entries = parse_rss_or_atom(xml_text)
    except Exception as exc:
        err = humanize_adapter_error(exc)
        row.last_error = err[:1000]
        row.consecutive_failures = int(row.consecutive_failures or 0) + 1
        operation_logs.write_operation_log(
            db,
            module="rss_sub",
            action="sync",
            status="failed",
            trigger=trigger,
            target_type="rss_subscription",
            target_id=str(row.id),
            target_name=row.name,
            summary=f"RSS 订阅「{row.name}」抓取失败：{err}",
            error_message=err,
        )
        db.flush()
        return {"ok": False, "error": err, "added": 0, "created_tasks": 0, "subscription": serialize_rss_sub(row)}

    from app.core.net_safety import safe_compile_regex, safe_regex_search

    try:
        inc_re = safe_compile_regex(row.include_regex, re.I, max_length=2048) if row.include_regex else None
        exc_re = safe_compile_regex(row.exclude_regex, re.I, max_length=2048) if row.exclude_regex else None
        tpl_re = safe_compile_regex(row.title_template, re.I, max_length=2048) if row.title_template else None
    except (ValueError, re.error) as exc:
        logger.warning("RSS 订阅 #%s 正则编译失败（已拦截）：%s", row.id, exc)
        err = f"订阅正则规则不安全或非法：{exc}"
        row.last_error = err[:1000]
        row.consecutive_failures = int(row.consecutive_failures or 0) + 1
        operation_logs.write_operation_log(
            db,
            module="rss_sub",
            action="sync",
            status="failed",
            trigger=trigger,
            target_type="rss_subscription",
            target_id=str(row.id),
            target_name=row.name,
            summary=f"RSS 订阅「{row.name}」规则校验失败：{err}",
            error_message=err,
        )
        db.flush()
        return {"ok": False, "error": err, "added": 0, "created_tasks": 0, "subscription": serialize_rss_sub(row)}

    existing_guids = set(
        db.scalars(select(RssItem.guid).where(RssItem.subscription_id == int(row.id))).all()
    )
    added = 0
    created_tasks = 0

    for entry in parsed_entries:
        guid = entry["guid"]
        title = entry["title"]
        if guid in existing_guids:
            continue
        if inc_re and not safe_regex_search(inc_re, title):
            continue
        if exc_re and safe_regex_search(exc_re, title):
            continue

        extracted = title
        if tpl_re:
            m = safe_regex_search(tpl_re, title)
            if m:
                extracted = (m.groupdict().get("name") or (m.group(1) if m.groups() else title) or title).strip()
        from app.services.monitor_organize import identify

        parsed_media = identify.parse_media_name(extracted)
        media_title = parsed_media.title or extracted
        media_type = parsed_media.media_type or "tv"

        task_id: int | None = None
        status = "discovered"
        item_err: str | None = None
        if row.auto_create_task:
            task, action = subscription_task_linker.ensure_drama_task_for_media(
                db,
                title=media_title,
                media_type=media_type,
                savepath=defaults.get("savepath"),
                account_name=defaults.get("account_name"),
                auto_search_share=True,
            )
            if task is not None:
                task_id = int(task.id)
                status = "task_created" if action == "created" else "task_reused"
                if action == "created":
                    created_tasks += 1
            elif str(action).startswith("search_error:"):
                status = "search_failed"
                item_err = str(action)[len("search_error:") :]
            else:
                status = "no_shareurl"

        item_row = RssItem(
            subscription_id=int(row.id),
            guid=guid,
            title=title,
            link=entry["link"] or None,
            published_at=entry["published_at"] or None,
            task_id=task_id,
            status=status,
            error_message=item_err,
        )
        db.add(item_row)
        existing_guids.add(guid)
        added += 1

    row.last_error = None
    row.consecutive_failures = 0
    operation_logs.write_operation_log(
        db,
        module="rss_sub",
        action="sync",
        status="success",
        trigger=trigger,
        target_type="rss_subscription",
        target_id=str(row.id),
        target_name=row.name,
        summary=f"RSS 订阅「{row.name}」同步完成：解析 {len(parsed_entries)} 条，新增 {added} 条，新建任务 {created_tasks} 个",
        detail={"parsed": len(parsed_entries), "added": added, "created_tasks": created_tasks},
    )
    db.flush()
    return {
        "ok": True,
        "parsed": len(parsed_entries),
        "added": added,
        "created_tasks": created_tasks,
        "subscription": serialize_rss_sub(row),
    }


def run_due_rss_subscriptions(db: Session) -> dict[str, Any]:
    rows = db.scalars(select(RssSubscription).where(RssSubscription.enabled.is_(True))).all()
    checked = 0
    ok_cnt = 0
    failed_cnt = 0
    for row in rows:
        if not _is_due(row.last_fetched_at, row.interval_minutes):
            continue
        checked += 1
        res = sync_rss_subscription(db, int(row.id), trigger="schedule")
        if res.get("ok"):
            ok_cnt += 1
        else:
            failed_cnt += 1
    return {"checked": checked, "ok": ok_cnt, "failed": failed_cnt}


# =============================================================================
# F-064c: TMDB 榜单 / 公开列表 / 人物作品集订阅
# =============================================================================


def serialize_tmdb_sub(row: TmdbSubscription) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "name": row.name,
        "enabled": bool(row.enabled),
        "kind": row.kind or "discover",
        "media_type": row.media_type or "tv",
        "params": _loads_json(row.params_json, {}),
        "sort_by": row.sort_by or "popularity.desc",
        "min_vote": float(row.min_vote or 0.0),
        "min_vote_count": int(row.min_vote_count or 0),
        "year_from": row.year_from,
        "year_to": row.year_to,
        "top_n": int(row.top_n or 10),
        "interval_minutes": int(row.interval_minutes or 360),
        "auto_create_task": bool(row.auto_create_task),
        "task_defaults": _loads_json(row.task_defaults_json, {}),
        "last_synced_at": row.last_synced_at.isoformat() if row.last_synced_at else None,
        "last_error": row.last_error,
        "last_items": _loads_json(row.last_items_json, []),
        "consecutive_failures": int(row.consecutive_failures or 0),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def list_tmdb_subscriptions(db: Session) -> list[dict[str, Any]]:
    rows = db.scalars(select(TmdbSubscription).order_by(desc(TmdbSubscription.id))).all()
    return [serialize_tmdb_sub(r) for r in rows]


def create_tmdb_subscription(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    kind = str(payload.get("kind") or "discover").strip().lower()
    if not name:
        raise bad_request("TMDB_SUB_NAME_REQUIRED", "请填写 TMDB 订阅名称")
    if kind not in ("discover", "list", "person"):
        raise bad_request("TMDB_SUB_KIND_INVALID", "订阅类型仅支持 discover / list / person")
    media_type = str(payload.get("media_type") or "tv").strip().lower()
    if media_type not in ("tv", "movie", "all"):
        media_type = "tv"
    row = TmdbSubscription(
        name=name[:255],
        enabled=bool(payload.get("enabled", True)),
        kind=kind,
        media_type=media_type,
        params_json=_dumps_json(payload.get("params") or {}),
        sort_by=str(payload.get("sort_by") or "popularity.desc")[:64],
        min_vote=max(0.0, min(10.0, float(payload.get("min_vote") or 0.0))),
        min_vote_count=max(0, int(payload.get("min_vote_count") or 0)),
        year_from=int(payload["year_from"]) if payload.get("year_from") else None,
        year_to=int(payload["year_to"]) if payload.get("year_to") else None,
        top_n=max(1, min(50, int(payload.get("top_n") or 10))),
        interval_minutes=max(30, min(10080, int(payload.get("interval_minutes") or 360))),
        auto_create_task=bool(payload.get("auto_create_task", False)),
        task_defaults_json=_dumps_json(payload.get("task_defaults") or {}),
    )
    db.add(row)
    db.flush()
    return serialize_tmdb_sub(row)


def update_tmdb_subscription(db: Session, sub_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    row = db.get(TmdbSubscription, int(sub_id))
    if row is None:
        raise not_found("TMDB_SUB_NOT_FOUND", "TMDB 订阅不存在")
    for field in ("name", "enabled", "kind", "media_type", "sort_by", "min_vote", "min_vote_count", "year_from", "year_to", "top_n", "interval_minutes", "auto_create_task"):
        if field in payload and payload[field] is not None:
            setattr(row, field, payload[field])
    if "params" in payload and payload["params"] is not None:
        row.params_json = _dumps_json(payload["params"])
    if "task_defaults" in payload and payload["task_defaults"] is not None:
        row.task_defaults_json = _dumps_json(payload["task_defaults"])
    db.flush()
    return serialize_tmdb_sub(row)


def delete_tmdb_subscription(db: Session, sub_id: int) -> None:
    row = db.get(TmdbSubscription, int(sub_id))
    if row is None:
        raise not_found("TMDB_SUB_NOT_FOUND", "TMDB 订阅不存在")
    db.delete(row)
    db.flush()


def sync_tmdb_subscription(db: Session, sub_id: int, *, trigger: str = "manual", client_override: TMDBClient | None = None) -> dict[str, Any]:
    row = db.get(TmdbSubscription, int(sub_id))
    if row is None:
        raise not_found("TMDB_SUB_NOT_FOUND", "TMDB 订阅不存在")

    row.last_synced_at = _utc_naive_now()
    params: dict[str, Any] = _loads_json(row.params_json, {})
    defaults: dict[str, Any] = _loads_json(row.task_defaults_json, {})

    if client_override is not None:
        client = client_override
    else:
        setting = get_or_create_tmdb_setting(db)
        cfg = get_tmdb_runtime_config(setting)
        api_key = str(cfg.get("api_key") or "").strip()
        language = str(cfg.get("language") or "zh-CN")
        client = TMDBClient(api_key=api_key, language=language)
    if not str(getattr(client, "api_key", "") or "").strip():
        err = "未配置 TMDB API Key，请先在「系统设置 → TMDB 设置」填写"
        row.last_error = err
        row.consecutive_failures = int(row.consecutive_failures or 0) + 1
        db.flush()
        return {"ok": False, "error": err, "items": [], "created_tasks": 0, "subscription": serialize_tmdb_sub(row)}

    try:
        raw_items: list[dict[str, Any]] = []
        if row.kind == "list":
            list_id = str(params.get("list_id") or "").strip()
            if not list_id:
                raise ValueError("缺少 list_id")
            data = client.get_list(list_id) or {}
            raw_items = list(data.get("items") or [])
        elif row.kind == "person":
            person_id = int(params.get("person_id") or 0)
            if person_id <= 0:
                raise ValueError("缺少有效的 person_id")
            raw_items = client.get_person_credits(person_id, media_type=row.media_type or "all")
        else:
            filters: dict[str, Any] = {"sort_by": row.sort_by or "popularity.desc"}
            if row.min_vote and row.min_vote > 0:
                filters["vote_average.gte"] = row.min_vote
            if row.min_vote_count and row.min_vote_count > 0:
                filters["vote_count.gte"] = row.min_vote_count
            if row.year_from:
                date_key = "primary_release_date.gte" if row.media_type == "movie" else "first_air_date.gte"
                filters[date_key] = f"{int(row.year_from)}-01-01"
            if row.year_to:
                date_key = "primary_release_date.lte" if row.media_type == "movie" else "first_air_date.lte"
                filters[date_key] = f"{int(row.year_to)}-12-31"
            if isinstance(params.get("filters"), dict):
                filters.update(params["filters"])
            raw_items = client.discover(row.media_type or "tv", **filters)
    except Exception as exc:
        err = humanize_adapter_error(exc)
        row.last_error = err[:1000]
        row.consecutive_failures = int(row.consecutive_failures or 0) + 1
        operation_logs.write_operation_log(
            db,
            module="tmdb_sub",
            action="sync",
            status="failed",
            trigger=trigger,
            target_type="tmdb_subscription",
            target_id=str(row.id),
            target_name=row.name,
            summary=f"TMDB 订阅「{row.name}」同步失败：{err}",
            error_message=err,
        )
        db.flush()
        return {"ok": False, "error": err, "items": [], "created_tasks": 0, "subscription": serialize_tmdb_sub(row)}

    normalized: list[dict[str, Any]] = []
    created_tasks = 0
    for item in raw_items[: max(1, int(row.top_n or 10))]:
        tid = int(item.get("id") or 0)
        if tid <= 0:
            continue
        mt = str(item.get("media_type") or (row.media_type if row.media_type in ("movie", "tv") else "tv")).lower()
        title = str(item.get("title") or item.get("name") or item.get("original_title") or item.get("original_name") or "").strip()
        if not title:
            continue
        date_val = str(item.get("release_date") or item.get("first_air_date") or "")
        entry: dict[str, Any] = {
            "tmdb_id": tid,
            "media_type": mt,
            "title": title,
            "year": date_val[:4] if len(date_val) >= 4 else "",
            "vote_average": float(item.get("vote_average") or 0.0),
            "poster_path": item.get("poster_path"),
        }
        if row.auto_create_task:
            task, action = subscription_task_linker.ensure_drama_task_for_media(
                db,
                title=title,
                media_type=mt,
                tmdb_id=tid,
                savepath=defaults.get("savepath"),
                account_name=defaults.get("account_name"),
                auto_search_share=True,
            )
            if task is not None:
                entry["task_id"] = int(task.id)
                entry["task_action"] = action
                if action == "created":
                    created_tasks += 1
        normalized.append(entry)

    row.last_items_json = _dumps_json(normalized)
    row.last_error = None
    row.consecutive_failures = 0
    operation_logs.write_operation_log(
        db,
        module="tmdb_sub",
        action="sync",
        status="success",
        trigger=trigger,
        target_type="tmdb_subscription",
        target_id=str(row.id),
        target_name=row.name,
        summary=f"TMDB 订阅「{row.name}」同步完成：获取 {len(normalized)} 条，新建任务 {created_tasks} 个",
        detail={"kind": row.kind, "count": len(normalized), "created_tasks": created_tasks},
    )
    db.flush()
    return {
        "ok": True,
        "count": len(normalized),
        "created_tasks": created_tasks,
        "items": normalized,
        "subscription": serialize_tmdb_sub(row),
    }


def run_due_tmdb_subscriptions(db: Session) -> dict[str, Any]:
    rows = db.scalars(select(TmdbSubscription).where(TmdbSubscription.enabled.is_(True))).all()
    checked = 0
    ok_cnt = 0
    failed_cnt = 0
    for row in rows:
        if not _is_due(row.last_synced_at, row.interval_minutes):
            continue
        checked += 1
        res = sync_tmdb_subscription(db, int(row.id), trigger="schedule")
        if res.get("ok"):
            ok_cnt += 1
        else:
            failed_cnt += 1
    return {"checked": checked, "ok": ok_cnt, "failed": failed_cnt}
