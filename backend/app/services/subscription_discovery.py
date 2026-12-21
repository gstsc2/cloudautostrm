"""关键词检索、豆瓣补全与过滤。外网请求前关闭所有自有读会话。"""
from dataclasses import dataclass
import json
from typing import Any

from sqlalchemy import select

from app.core.net_safety import scrub_sensitive_text
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.subscriptions import DoubanSubscriptionItem
from app.services import media_discovery
from app.services.drive_type_aliases import normalize_drive_type
from app.services.subscription_source_health import scope
from app.services.subscription_task_linker import prepare_shares


@dataclass
class SearchReport:
    raw_count: int = 0
    status: int | None = None
    failed: bool = False
    active_count: int = 0
    succeeded_count: int = 0
    timed_out: bool = False
    account_unavailable: bool = False
    scope_skipped: bool = False

    def observe(self, result):
        self.raw_count += len(result.items)
        if result.error:
            self.failed = True
        else:
            self.succeeded_count += 1
        if result.status_code and (result.error or not self.status or result.items):
            self.status = result.status_code


def fetch_keywords(db, row, batch, search):
    keywords: list[str] = json.loads(row.keywords_json or "[]")
    excludes: list[str] = [x.lower() for x in json.loads(row.exclude_json or "[]")]
    drive_types: list[str] = [
        dt for dt in (normalize_drive_type(x) for x in json.loads(row.drive_types_json or "[]")) if dt
    ]
    qualities: list[str] = [x.lower() for x in json.loads(row.quality_json or "[]")]
    if not keywords:
        raise ValueError("关键词列表为空")
    raw_pool: dict[str, dict[str, Any]] = {}
    source_errors: list[str] = []

    for kw in keywords:
        report = SearchReport()
        items, _changed, msg = search(
            db,
            keyword=kw,
            deep=1,
            drive_types=drive_types or None,
            source_report=report,
        )
        if not isinstance(items, list):
            raise ValueError("搜索结果不是列表")
        batch.raw += max(len(items), report.raw_count)
        if report.status is not None and (batch.status is None or items or report.failed):
            batch.status = report.status
        if report.failed or (msg and any(x in msg for x in ("搜索源异常", "超时", "没有可用", "已按适用网盘跳过"))):
            source_errors.append(scrub_sensitive_text(msg or "搜索源未能完成请求"))
        if items and not any(isinstance(i, dict) and str(i.get("shareurl") or "").strip() for i in items):
            raise ValueError("搜索条目缺少分享链接")
        for item in items:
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
            dt = normalize_drive_type(item.get("drive_type") or AdapterRegistry.detect_drive_type(url)) or ""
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
    batch.items = matched[: max(1, int(row.top_n or 5))]
    if source_errors:
        batch.warning = scrub_sensitive_text("；".join(dict.fromkeys(source_errors)), max_len=2000)
        if not batch.items:
            raise ValueError(batch.warning)


def prepare_douban(db, sub, batch, raw_items, category, rating_of):
    batch.raw = len(raw_items)
    if not raw_items:
        return
    _, enriched = media_discovery.enrich_douban_items(db, main_category=category, items=raw_items)
    for item in enriched:
        rating = rating_of(item)
        if sub.min_rating and (rating is None or rating < float(sub.min_rating)):
            batch.skipped += 1
        else:
            batch.items.append(item)
    if not sub.auto_create_task or not batch.items:
        return
    model = DoubanSubscriptionItem
    with scope(db) as reader:
        rows = reader.execute(select(model.douban_id, model.title, model.linked_task_id).where(
            model.subscription_id == sub.id
        )).all()
    linked = {r.douban_id for r in rows if r.linked_task_id}
    pending = {r.douban_id: r.title for r in rows if not r.linked_task_id}
    for item in batch.items:
        key = str(item.get("id") or item.get("douban_id")).strip()
        if key not in linked:
            pending[key] = str(item["title"]).strip()[:500]
    prepare_shares(db, batch, pending.values())
