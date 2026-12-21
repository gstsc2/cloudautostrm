"""RSS 拉取与解析，游标只在条目所在事务提交后通过条件更新推进。"""
import re

from sqlalchemy import select, update

from app.core.net_safety import safe_compile_regex, safe_regex_search, validate_outbound_url
from app.core.outbound import build_proxies
from app.core.subscription_http import needs_local_dns, safe_fetch
from app.db.session import after_session_commit, session_scope
from app.models.extended_subscriptions import RssSubscription, RssItem
from app.services.subscription_source_health import scope
from app.services.subscription_task_linker import prepare_shares


def validate_feed_url(url):
    proxies = build_proxies("subreq", target_url=url)
    return validate_outbound_url(url, allow_loopback=False, resolve_dns=needs_local_dns(url, proxies))


def fetch(db, row, batch, xml, parse):
    if xml is None:
        headers = {"User-Agent": "cloudautostrm/2.7"}
        if row.etag:
            headers["If-None-Match"] = row.etag
        if row.last_modified:
            headers["If-Modified-Since"] = row.last_modified
        proxies = build_proxies("subreq", target_url=row.feed_url)
        resp = safe_fetch(row.feed_url, headers=headers, proxies=proxies, timeout=15, redirects=3)
        if resp.status_code == 304:
            return
        resp.raise_for_status()
        xml = resp.content.decode(resp.encoding or "utf-8")
        batch.cursor = tuple((resp.headers.get(key) or "")[:255] or None for key in ("ETag", "Last-Modified"))

    entries = parse(xml)
    batch.raw = len(entries)
    try:
        include, exclude, template = (
            safe_compile_regex(pattern, re.I, max_length=2048) if pattern else None
            for pattern in (row.include_regex, row.exclude_regex, row.title_template)
        )
    except (ValueError, re.error) as exc:
        raise ValueError(f"订阅正则规则不安全或非法：{exc}") from exc
    from app.services.monitor_organize import identify

    for entry in entries:
        title = entry["title"]
        if include and not safe_regex_search(include, title):
            continue
        if exclude and safe_regex_search(exclude, title):
            continue
        match = safe_regex_search(template, title) if template else None
        if match:
            title = (match.groupdict().get("name") or (match.group(1) if match.groups() else title) or title).strip()
        media = identify.parse_media_name(title)
        batch.items.append(dict(entry, media_title=media.title or title, media_type=media.media_type or "tv"))
    if row.auto_create_task and batch.items:
        with scope(db) as reader:
            seen = set(
                reader.scalars(
                    select(RssItem.guid).where(
                        RssItem.subscription_id == row.id,
                        RssItem.status != "search_failed",
                    )
                )
            )
        prepare_shares(db, batch, (e["media_title"] for e in batch.items if e["guid"] not in seen))


def defer_cursor(db, row, batch):
    if batch.cursor is None or batch.cursor == (row.etag, row.last_modified):
        return
    bind = db.get_bind()
    stmt = update(RssSubscription).where(
        RssSubscription.id == row.id, RssSubscription.feed_url == row.feed_url,
        RssSubscription.etag == row.etag, RssSubscription.last_modified == row.last_modified,
    ).values(etag=batch.cursor[0], last_modified=batch.cursor[1])

    def advance():
        with session_scope(bind=bind) as writer:
            writer.execute(stmt)
        if row in db and not db.expire_on_commit:
            db.expire(row, ["etag", "last_modified"])

    after_session_commit(db, advance)
