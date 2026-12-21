"""F-064a / F-064b / F-064c: 关键词订阅、RSS/Atom 订阅与 TMDB 榜单/列表订阅核心服务。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
from typing import Any
import xml.etree.ElementTree as ET

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.subscription_http import count_raw
from app.models.extended_subscriptions import KeywordSubscription, RssItem, RssSubscription, TmdbSubscription
from app.models.task import Task
from app.services import audit, operation_logs, resource_search, subscription_task_linker
from app.services.subscription_source_health import run_sync, scope
from app.services import subscription_discovery, subscription_rss, subscription_tmdb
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


def create_keyword_subscription(db: Session, payload: dict[str, Any], *, actor=None, ip=None) -> dict[str, Any]:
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
    audit.audit_log(db, actor=actor, action="keyword_subscription.create", target_type="keyword_subscription",
                    target_id=row.id, target_name=row.name, ip=ip)
    return serialize_keyword_sub(row)


def update_keyword_subscription(db: Session, sub_id: int, payload: dict[str, Any], *, actor=None, ip=None) -> dict[str, Any]:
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
    toggle = payload.keys() == {"enabled"} and payload["enabled"] is not None
    action = "keyword_subscription.toggle" if toggle else "keyword_subscription.update"
    db.flush()
    audit.audit_log(db, actor=actor, action=action, target_type="keyword_subscription",
                    target_id=row.id, target_name=row.name, enabled=row.enabled, ip=ip)
    return serialize_keyword_sub(row)


def delete_keyword_subscription(db: Session, sub_id: int, *, actor=None, ip=None) -> None:
    row = db.get(KeywordSubscription, int(sub_id))
    if row is None:
        raise not_found("KEYWORD_SUB_NOT_FOUND", "关键词订阅不存在")
    db.delete(row)
    db.flush()
    audit.audit_log(db, actor=actor, action="keyword_subscription.delete", target_type="keyword_subscription",
                    target_id=row.id, target_name=row.name, ip=ip)


def run_keyword_subscription(db: Session | None, sub_id: int, *, trigger: str = "manual") -> dict[str, Any]:
    return run_sync(
        db,
        KeywordSubscription,
        sub_id,
        "keyword",
        "关键词",
        lambda row, batch: subscription_task_linker.prepare_keywords(db, row, batch, subscription_discovery.fetch_keywords, resource_search.fetch_task_suggestions),
        lambda writer, row, batch: _apply_keywords(writer, row, batch, trigger),
        force_half_open=(str(trigger or "").strip().lower() == "manual"),
    )


def _apply_keywords(db, row, batch, trigger):
    row.last_run_at = _utc_naive_now()
    defaults = _loads_json(row.task_defaults_json, {})
    matched = batch.items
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
                shareurl=batch.shares.get(url, (None, None))[0],
                savepath=defaults.get("savepath"),
                account_name=defaults.get("account_name"),
                auto_search_share=True, share_prepared=True,
                event_key=f"kw_sub:{row.id}:{cand['taskname']}",
                preferred_delivery_mode=defaults.get("preferred_delivery_mode") or ("direct" if defaults.get("savepath") else "staging"),
                staging_root=defaults.get("staging_root"),
                category_matched=bool(defaults.get("category_matched")) if "category_matched" in defaults else False,
                library_root=defaults.get("library_root") or defaults.get("savepath"),
            )
            if task is not None and action == "created":
                extra = {"task_origin": f"keyword_sub:{row.id}"}
                task.extra_json = _dumps_json({**_loads_json(task.extra_json, {}), **extra})
                created_tasks += 1
                cand["task_id"] = int(task.id)

    op_status = "failed" if batch.error else ("partial" if batch.warning else "success")
    if not batch.error:
        if batch.status != 304:
            row.last_matches_json = _dumps_json(matched)
        row.last_success_at = _utc_naive_now()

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
        detail={"keywords": _loads_json(row.keywords_json, []), "matched": len(matched), "created_tasks": created_tasks,
                "errors": [row.last_error] if row.last_error else []},
        error_message=row.last_error if op_status == "failed" else None,
    )
    db.flush()
    return {
        "ok": op_status != "failed",
        "partial": op_status == "partial",
        "subscription": serialize_keyword_sub(row),
        "matched": len(matched),
        "created_tasks": created_tasks,
        "items": matched,
        "error": row.last_error,
    }


def _run_due(db, model, last_at, sync):
    from app.services.subscriptions import sync_due_source

    with scope(db) as reader:
        rows = reader.execute(select(model.id, last_at, model.interval_minutes).where(model.enabled.is_(True))).all()
    due = [sub_id for sub_id, last, interval in rows if _is_due(last, interval)]
    ok = sum(sync_due_source(db, sync, sub_id) for sub_id in due)
    return {"checked": len(due), "ok": ok, "failed": len(due) - ok}


def run_due_keyword_subscriptions(db: Session | None = None) -> dict[str, Any]:
    return _run_due(db, KeywordSubscription, KeywordSubscription.last_run_at, run_keyword_subscription)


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
        subscription_rss.validate_feed_url(feed_url)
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
            subscription_rss.validate_feed_url(str(payload["feed_url"]).strip())
        except ValueError as exc:
            raise bad_request("RSS_FEED_URL_INVALID", str(exc))
        if row.feed_url != str(payload["feed_url"]).strip()[:512]:
            row.etag = row.last_modified = None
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
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", xml_text, re.I):
        raise ValueError("订阅源含不安全的文档声明")
    root = ET.fromstring(xml_text.strip())
    entries: list[dict[str, str]] = []

    def _strip_ns(tag: str) -> str:
        return tag.split("}", 1)[-1].lower() if "}" in tag else tag.lower()

    root_tag = _strip_ns(root.tag)
    if root_tag not in ("rss", "rdf", "feed") or (root_tag != "feed" and not any(
            _strip_ns(node.tag) == "channel" for node in root)):
        raise ValueError("返回内容不是有效的 RSS 或 Atom 订阅")
    atom = root_tag == "feed"
    tag, id_tag = ("entry", "id") if atom else ("item", "guid")
    dates = ("updated", "published") if atom else ("pubdate", "date")
    nodes = [node for node in (root if atom else root.iter()) if _strip_ns(node.tag) == tag]
    count_raw(nodes)
    for node in nodes:
        title = link = guid = published = ""
        for child in node:
            ct = _strip_ns(child.tag)
            text = (child.text or "").strip()
            if ct == "title":
                title = text
            elif ct == id_tag:
                guid = text
            elif ct in dates and (not atom or not published):
                published = text
            elif ct == "link" and atom:
                rel = (child.attrib.get("rel") or "alternate").lower()
                href = (child.attrib.get("href") or "").strip()
                if href and (rel == "alternate" or not link):
                    link = href
            elif ct == "link":
                link = text
        if not title:
            continue
        guid = guid or link or hashlib.sha1(title.encode("utf-8")).hexdigest()[:32]
        entries.append({"guid": guid[:255], "title": title[:512], "link": link[:512], "published_at": published[:64]})
    if nodes and not entries:
        raise ValueError("订阅条目均缺少标题")
    return entries


def sync_rss_subscription(db: Session | None, sub_id: int, *, trigger: str = "manual", xml_override: str | None = None) -> dict[str, Any]:
    return run_sync(
        db,
        RssSubscription,
        sub_id,
        "rss",
        "RSS ",
        lambda row, batch: subscription_rss.fetch(db, row, batch, xml_override, parse_rss_or_atom),
        lambda writer, row, batch: _apply_rss(writer, row, batch, trigger),
        force_half_open=(str(trigger or "").strip().lower() == "manual"),
    )


def _apply_rss(db, row, batch, trigger):
    row.last_fetched_at = _utc_naive_now()
    defaults = _loads_json(row.task_defaults_json, {})
    if batch.error:
        _log_failed(db, row, trigger, "rss", batch.error)
        return {"ok": False, "error": batch.error, "added": 0, "created_tasks": 0, "subscription": serialize_rss_sub(row)}
    if batch.status == 304:
        return {"ok": True, "not_modified": True, "added": 0, "created_tasks": 0, "subscription": serialize_rss_sub(row)}

    existing_rows = {
        r.guid: r
        for r in db.scalars(select(RssItem).where(RssItem.subscription_id == int(row.id))).all()
    }
    added = 0
    created_tasks = 0
    search_failed_count = 0
    search_errors: list[str] = []

    for entry in batch.items:
        guid = entry["guid"]
        title = entry["title"]
        prev_row = existing_rows.get(guid)
        if prev_row is not None and (prev_row.status != "search_failed" or prev_row.task_id is not None):
            continue
        media_title, media_type = entry["media_title"], entry["media_type"]
        task_id: int | None = None
        status = "discovered"
        item_err: str | None = None
        if row.auto_create_task:
            shareurl, search_error = batch.shares.get(media_title, (None, None))
            task, action = subscription_task_linker.ensure_drama_task_for_media(
                db,
                title=media_title,
                media_type=media_type,
                savepath=defaults.get("savepath"),
                account_name=defaults.get("account_name"),
                shareurl=shareurl,
                auto_search_share=True, share_prepared=True,
                event_key=f"rss_sub:{row.id}:{guid}",
                preferred_delivery_mode=defaults.get("preferred_delivery_mode") or ("direct" if defaults.get("savepath") else "staging"),
                staging_root=defaults.get("staging_root"),
                category_matched=bool(defaults.get("category_matched")) if "category_matched" in defaults else False,
                library_root=defaults.get("library_root") or defaults.get("savepath"),
            )
            if task is not None:
                task_id = int(task.id)
                status = "task_created" if action == "created" else "task_reused"
                if action == "created":
                    created_tasks += 1
            elif search_error or action.startswith("search_error:"):
                search_error = search_error or action.partition(":")[2]
                search_failed_count += 1
                search_errors.append(str(search_error))
                if prev_row is not None:
                    prev_row.error_message = str(search_error)[:500]
                continue
            else:
                status = "no_shareurl"

        if prev_row is not None:
            prev_row.task_id = task_id
            prev_row.status = status
            prev_row.error_message = item_err
            added += 1
            continue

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
        existing_rows[guid] = item_row
        added += 1

    if search_failed_count > 0:
        batch.cursor = None
        warn_msg = "；".join(dict.fromkeys(e.strip() for e in search_errors if e.strip()))[:2000]
        batch.warning = warn_msg or "部分条目搜源失败，已保留待下轮重试"
        row.last_error = batch.warning
    else:
        subscription_rss.defer_cursor(db, row, batch)

    log_status = "partial" if search_failed_count > 0 else "success"
    summary_msg = f"RSS 订阅「{row.name}」同步完成：解析 {batch.raw} 条，新增 {added} 条，新建任务 {created_tasks} 个"
    if search_failed_count > 0:
        summary_msg += f"，搜源暂失败 {search_failed_count} 条（待下轮重试）"
    operation_logs.write_operation_log(
        db,
        module="rss_sub",
        action="sync",
        status=log_status,
        trigger=trigger,
        target_type="rss_subscription",
        target_id=str(row.id),
        target_name=row.name,
        summary=summary_msg,
        detail={
            "parsed": batch.raw,
            "added": added,
            "created_tasks": created_tasks,
            "search_failed": search_failed_count,
        },
        error_message=batch.warning if search_failed_count > 0 else None,
    )
    db.flush()
    all_search_failed = search_failed_count > 0 and added == 0 and created_tasks == 0
    out: dict[str, Any] = {
        "ok": not all_search_failed,
        "partial": bool(search_failed_count > 0),
        "parsed": batch.raw,
        "added": added,
        "created_tasks": created_tasks,
        "search_failed": search_failed_count,
        "subscription": serialize_rss_sub(row),
    }
    if search_failed_count > 0:
        out["warning"] = batch.warning
        if all_search_failed:
            out["error"] = batch.warning
    return out


def run_due_rss_subscriptions(db: Session | None = None) -> dict[str, Any]:
    return _run_due(db, RssSubscription, RssSubscription.last_fetched_at, sync_rss_subscription)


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


def _log_failed(db, row, trigger, kind, error):
    operation_logs.write_operation_log(
        db, module=f"{kind}_sub", action="sync", status="failed", trigger=trigger,
        target_type=f"{kind}_subscription", target_id=str(row.id), target_name=row.name,
        summary=f"订阅「{row.name}」同步失败：{error}", error_message=error,
    )
    db.flush()


def sync_tmdb_subscription(db: Session | None, sub_id: int, *, trigger: str = "manual", client_override: TMDBClient | None = None) -> dict[str, Any]:
    return run_sync(
        db,
        TmdbSubscription,
        sub_id,
        "tmdb",
        "TMDB ",
        lambda row, batch: subscription_tmdb.fetch(db, row, batch, client_override),
        lambda writer, row, batch: _apply_tmdb(writer, row, batch, trigger),
        force_half_open=(str(trigger or "").strip().lower() == "manual"),
    )


def _apply_tmdb(db, row, batch, trigger):
    row.last_synced_at = _utc_naive_now()
    defaults = _loads_json(row.task_defaults_json, {})
    if batch.error:
        _log_failed(db, row, trigger, "tmdb", batch.error)
        return {"ok": False, "error": batch.error, "items": [], "created_tasks": 0, "subscription": serialize_tmdb_sub(row)}
    normalized = batch.items
    created_tasks = 0
    share_errors: list[str] = []
    for entry in normalized:
        title, mt, tid = entry["title"], entry["media_type"], entry["tmdb_id"]
        if row.auto_create_task:
            share_val, share_err = batch.shares.get(title, (None, None))
            task, action = subscription_task_linker.ensure_drama_task_for_media(
                db,
                title=title,
                media_type=mt,
                tmdb_id=tid,
                savepath=defaults.get("savepath"),
                account_name=defaults.get("account_name"),
                shareurl=share_val,
                auto_search_share=True, share_prepared=True,
                event_key=f"tmdb_sub:{row.id}:{tid}",
                preferred_delivery_mode=defaults.get("preferred_delivery_mode") or ("direct" if defaults.get("savepath") else "staging"),
                staging_root=defaults.get("staging_root"),
                category_matched=bool(tid),
                library_root=defaults.get("library_root") or defaults.get("savepath"),
            )
            if task is not None:
                entry["task_id"] = int(task.id)
                entry["task_action"] = action
                if action == "created":
                    created_tasks += 1
            elif share_err:
                share_errors.append(str(share_err))
    if share_errors:
        batch.warning = "；".join(dict.fromkeys(e.strip() for e in share_errors if e.strip()))[:2000]
        row.last_error = batch.warning
    if batch.status != 304:
        row.last_items_json = _dumps_json(normalized)
    operation_logs.write_operation_log(
        db,
        module="tmdb_sub",
        action="sync",
        status="partial" if share_errors else "success",
        trigger=trigger,
        target_type="tmdb_subscription",
        target_id=str(row.id),
        target_name=row.name,
        summary=f"TMDB 订阅「{row.name}」同步完成：获取 {len(normalized)} 条，新建任务 {created_tasks} 个",
        detail={"kind": row.kind, "count": len(normalized), "created_tasks": created_tasks, "search_failed": len(share_errors)},
        error_message=batch.warning if share_errors else None,
    )
    db.flush()
    return {
        "ok": True,
        "count": len(normalized),
        "created_tasks": created_tasks,
        "items": normalized,
        "subscription": serialize_tmdb_sub(row),
    }


def run_due_tmdb_subscriptions(db: Session | None = None) -> dict[str, Any]:
    return _run_due(db, TmdbSubscription, TmdbSubscription.last_synced_at, sync_tmdb_subscription)


def create_task_for_extended_sub_item(
    db: Session,
    *,
    source: str,
    subscription_id: int,
    title: str,
    media_type: str = "tv",
    tmdb_id: int | None = None,
    shareurl: str | None = None,
    rss_item_id: int | None = None,
    match_index: int | None = None,
) -> dict[str, Any]:
    """将关键词 / RSS / TMDB 订阅预览中未建任务的条目一键转为追剧任务。"""
    src = str(source or "").strip().lower()
    clean_title = str(title or "").strip()
    if not clean_title:
        raise bad_request("SUB_ITEM_TITLE_REQUIRED", "条目名称不能为空")

    defaults: dict[str, Any] = {}
    kw_row: KeywordSubscription | None = None
    rss_row: RssSubscription | None = None
    rss_item: RssItem | None = None
    tmdb_row: TmdbSubscription | None = None

    if src == "keyword":
        kw_row = db.get(KeywordSubscription, int(subscription_id))
        if kw_row is None:
            raise not_found("KEYWORD_SUB_NOT_FOUND", "关键词订阅不存在")
        defaults = _loads_json(kw_row.task_defaults_json, {})
    elif src == "rss":
        rss_row = db.get(RssSubscription, int(subscription_id))
        if rss_row is None:
            raise not_found("RSS_SUB_NOT_FOUND", "RSS 订阅不存在")
        defaults = _loads_json(rss_row.task_defaults_json, {})
        if rss_item_id is not None:
            rss_item = db.get(RssItem, int(rss_item_id))
            if rss_item is not None and int(rss_item.subscription_id) != int(rss_row.id):
                rss_item = None
    elif src == "tmdb":
        tmdb_row = db.get(TmdbSubscription, int(subscription_id))
        if tmdb_row is None:
            raise not_found("TMDB_SUB_NOT_FOUND", "TMDB 订阅不存在")
        defaults = _loads_json(tmdb_row.task_defaults_json, {})
    else:
        raise bad_request("SUB_SOURCE_INVALID", "仅支持 keyword / rss / tmdb 订阅条目转追剧任务")

    mt = str(media_type or "tv").strip().lower()
    if mt not in ("tv", "movie"):
        mt = "tv"
    clean_share = str(shareurl or "").strip() or None
    task, action = subscription_task_linker.ensure_drama_task_for_media(
        db,
        title=clean_title,
        media_type=mt,
        tmdb_id=int(tmdb_id) if tmdb_id else None,
        shareurl=clean_share,
        savepath=defaults.get("savepath"),
        account_name=defaults.get("account_name"),
        auto_search_share=clean_share is None,
        event_key=f"ext_sub:{src}:{subscription_id}:{clean_title}",
        preferred_delivery_mode=defaults.get("preferred_delivery_mode") or ("direct" if defaults.get("savepath") else "staging"),
        staging_root=defaults.get("staging_root"),
        category_matched=bool(tmdb_id),
        library_root=defaults.get("library_root") or defaults.get("savepath"),
    )
    if task is None:
        return {"ok": False, "task_id": None, "action": action, "message": f"未能创建追剧任务（{action}）"}

    tid = int(task.id)
    if rss_item is not None:
        rss_item.task_id = tid
        rss_item.status = "linked"
    if kw_row is not None:
        matches = _loads_json(kw_row.last_matches_json, [])
        if isinstance(matches, list):
            updated = False
            if match_index is not None and 0 <= int(match_index) < len(matches) and isinstance(matches[int(match_index)], dict):
                matches[int(match_index)]["task_id"] = tid
                updated = True
            elif clean_share:
                for it in matches:
                    if isinstance(it, dict) and str(it.get("shareurl") or "").strip() == clean_share:
                        it["task_id"] = tid
                        updated = True
                        break
            if updated:
                kw_row.last_matches_json = _dumps_json(matches)
    if tmdb_row is not None:
        items = _loads_json(tmdb_row.last_items_json, [])
        if isinstance(items, list):
            updated = False
            for it in items:
                if not isinstance(it, dict):
                    continue
                if tmdb_id and int(it.get("tmdb_id") or 0) == int(tmdb_id):
                    it["task_id"] = tid
                    it["task_action"] = action
                    updated = True
                    break
                if str(it.get("title") or "").strip() == clean_title:
                    it["task_id"] = tid
                    it["task_action"] = action
                    updated = True
                    break
            if updated:
                tmdb_row.last_items_json = _dumps_json(items)

    db.flush()
    msg = f"已关联已有追剧任务 #{tid}" if action == "existing" else f"已创建追剧任务 #{tid}"
    return {"ok": True, "task_id": tid, "action": action, "message": msg}
