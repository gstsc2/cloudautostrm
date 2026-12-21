"""多源自动订阅服务：豆瓣订阅（分类榜单 / 用户想看·在看 RSS / 豆列片单）与 MoviePilot 订阅对接。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html as html_mod
import logging
import re
from typing import Any
from xml.etree import ElementTree as ET

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.net_safety import scrub_sensitive_text
from app.core.outbound import build_proxies
from app.core.subscription_http import checked_list, count_raw, safe_fetch
from app.services._parts_b7_fix2.binding import PreviewUnavailable, preview_candidate
from app.services.subscription_source_health import run_sync, scope
from app.models.subscriptions import DoubanSubscription, DoubanSubscriptionItem, MoviePilotSubscription
from app.services import media_discovery, subscription_discovery
from app.services.subscription_task_linker import _search_shareurl_for_title, ensure_drama_task_for_media, release_preview_reader

logger = logging.getLogger(__name__)

_DOUBAN_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_DOUBAN_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Mobile/15E148 MicroMessenger/8.0.40"
)
_USER_INTEREST_CATEGORIES = {
    "user_wish": ("想看", "wish"),
    "user_do": ("在看", "doing"),
    "user_collect": ("看过", "done"),
    "user_all": (None, None),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _to_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(float(val))
    except (TypeError, ValueError) as exc:
        logger.debug("subscriptions _to_int skipped value=%r: %s", val, exc)
        return None


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError) as exc:
        logger.debug("subscriptions _to_float skipped value=%r: %s", val, exc)
        return None


# ---------------------------------------------------------------- 豆瓣订阅（榜单 / 用户想看·在看 / 豆列片单）


def _extract_douban_user_id(raw: str) -> str:
    s = str(raw or "").strip()
    m = re.search(r"douban\.com/(?:feed/)?people/([^/?#]+)", s)
    return m.group(1).strip() if m else s.strip("/")


def _extract_douban_doulist_id(raw: str) -> str:
    s = str(raw or "").strip()
    m = re.search(r"doulist/(\d+)", s)
    return m.group(1) if m else re.sub(r"[^\d]", "", s) or s


def _parse_douban_rss_interests(xml_text: str, *, action_prefix: str | None, top_n: int) -> list[dict[str, Any]]:
    """解析豆瓣用户 interests RSS (`https://www.douban.com/feed/people/{uid}/interests`)。"""
    items: list[dict[str, Any]] = []
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", xml_text, re.I):
        raise ValueError("豆瓣 RSS 含不安全的文档声明")
    root = ET.fromstring(xml_text.strip())
    if root.tag != "rss" or root.find("channel") is None:
        raise ValueError("豆瓣 RSS 缺少频道")
    nodes = root.findall(".//item")
    count_raw(nodes)
    for node in nodes:
        raw_title = (node.findtext("title") or "").strip()
        link = (node.findtext("link") or "").strip()
        if not link or not raw_title:
            raise ValueError("豆瓣 RSS 条目缺少标题或链接")
        desc = (node.findtext("description") or "").strip()
        # 仅保留影视条目（过滤书籍/音乐）
        m_id = re.search(r"movie\.douban\.com/subject/(\d+)", link)
        if not m_id:
            continue
        if action_prefix and not raw_title.startswith(action_prefix):
            continue
        douban_id = m_id.group(1)
        clean_title = re.sub(r"^(想看|在看|看过|最近在看|想读|在读|读过|想听|在听|听过)\s*", "", raw_title).strip()
        clean_title = clean_title.strip("《》\"' ")
        poster_m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', desc, re.IGNORECASE)
        rating_m = re.search(r"评分[:：]\s*([0-9]+(?:\.[0-9]+)?)", desc)
        year_m = re.search(r"\b(19\d{2}|20\d{2})\b", desc)
        items.append(
            {
                "id": douban_id,
                "title": clean_title or raw_title,
                "poster": poster_m.group(1) if poster_m else None,
                "rating": _to_float(rating_m.group(1)) if rating_m else None,
                "year": _to_int(year_m.group(1)) if year_m else None,
                "media_type": "tv" if re.search(r"第[一二三四五六七八九十0-9]+季|剧集|连续剧", desc) else None,
            }
        )
        if len(items) >= top_n:
            break
    return items


def fetch_douban_user_interests(user_input: str, *, mode: str = "user_wish", top_n: int = 20) -> list[dict[str, Any]]:
    """拉取豆瓣用户的想看/在看/看过影视条目（优先官方 RSS，失败时降级 Rexxar 接口）。"""
    uid = _extract_douban_user_id(user_input)
    if not uid:
        raise ValueError("豆瓣用户 ID 不能为空")
    action_prefix, rexxar_status = _USER_INTEREST_CATEGORIES.get(mode, ("想看", "wish"))

    rss_err: Exception | None = None
    try:
        rss_url = f"https://www.douban.com/feed/people/{uid}/interests"
        rss_proxies = build_proxies("subreq", target_url=rss_url)
        resp = safe_fetch(rss_url, session=requests, proxies=rss_proxies, redirects=3, headers={"User-Agent": _DOUBAN_UA}, timeout=15)
        if resp.status_code == 304:
            return []
        if resp.status_code == 200 and "<rss" in (resp.text or "")[:500].lower():
            parsed = _parse_douban_rss_interests(resp.text, action_prefix=action_prefix, top_n=top_n)
            return parsed
    except Exception as exc:
        rss_err = exc
        logger.warning("豆瓣用户 RSS 拉取失败 %s", scrub_sensitive_text(str(exc)))

    # 降级：豆瓣移动版 Rexxar interests 接口
    params: dict[str, Any] = {"type": "movie", "start": 0, "count": top_n}
    if rexxar_status:
        params["status"] = rexxar_status
    api_url = f"https://m.douban.com/rexxar/api/v2/user/{uid}/interests"
    api_proxies = build_proxies("subreq", target_url=api_url)
    resp = safe_fetch(
        api_url,
        proxies=api_proxies,
        params=params,
        headers={"User-Agent": _DOUBAN_MOBILE_UA, "Referer": "https://m.douban.com/mine/movie"},
        timeout=15,
    )
    if resp.status_code == 304:
        return []
    if resp.status_code != 200:
        raise RuntimeError(f"豆瓣用户兴趣获取失败(HTTP {resp.status_code})" + (f" / RSS: {rss_err}" if rss_err else ""))
    data = resp.json()
    out: list[dict[str, Any]] = []
    entries = checked_list(data, "interests")
    for entry in entries[:top_n]:
        subj = entry.get("subject") if isinstance(entry, dict) else None
        if not isinstance(subj, dict):
            continue
        sid = str(subj.get("id") or "").strip()
        title = str(subj.get("title") or "").strip()
        if not sid or not title:
            continue
        pic = subj.get("pic") if isinstance(subj.get("pic"), dict) else {}
        rating_obj = subj.get("rating") if isinstance(subj.get("rating"), dict) else {}
        subtype = str(subj.get("subtype") or subj.get("type") or "").lower()
        out.append(
            {
                "id": sid,
                "title": title,
                "year": _to_int(subj.get("year")),
                "rating": _to_float(rating_obj.get("value")),
                "poster": pic.get("normal") or pic.get("large") or subj.get("cover_url"),
                "media_type": "tv" if subtype in ("tv", "tv_show", "show") else "movie",
            }
        )
    if entries and not out:
        raise ValueError("豆瓣用户兴趣缺少有效条目")
    return out


def _parse_douban_doulist_html(html_text: str, *, top_n: int) -> list[dict[str, Any]]:
    """解析豆瓣公开片单/豆列 HTML 页面。"""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    # 按 doulist-item 分块解析
    blocks = re.split(r'<div[^>]+class=["\'][^"\']*doulist-item[^"\']*["\']', html_text, flags=re.IGNORECASE)[1:]
    for blk in blocks:
        m_link = re.search(
            r'<div[^>]+class=["\']title["\'][^>]*>.*?<a[^>]+href=["\']https?://movie\.douban\.com/subject/(\d+)/?["\'][^>]*>(.*?)</a>',
            blk,
            re.IGNORECASE | re.DOTALL,
        )
        if not m_link:
            continue
        sid = m_link.group(1)
        if sid in seen:
            continue
        seen.add(sid)
        raw_title = re.sub(r"<[^>]+>", "", m_link.group(2))
        title = html_mod.unescape(raw_title).strip().splitlines()[0].strip()
        # 去掉豆瓣豆列标题里常见外文副标题后面的空白
        title = re.sub(r"\s{2,}", " ", title)
        rating_m = re.search(r'<span[^>]+class=["\']rating_nums["\'][^>]*>([0-9.]+)</span>', blk, re.IGNORECASE)
        img_m = re.search(r'<div[^>]+class=["\']post["\'][^>]*>.*?<img[^>]+src=["\']([^"\']+)["\']', blk, re.IGNORECASE | re.DOTALL)
        year_m = re.search(r"年份[:：]\s*(19\d{2}|20\d{2})", blk)
        items.append(
            {
                "id": sid,
                "title": title,
                "rating": _to_float(rating_m.group(1)) if rating_m else None,
                "poster": img_m.group(1) if img_m else None,
                "year": _to_int(year_m.group(1)) if year_m else None,
            }
        )
        if len(items) >= top_n:
            break
    return items


def fetch_douban_doulist(doulist_input: str, *, top_n: int = 20) -> list[dict[str, Any]]:
    """拉取豆瓣片单/豆列（优先 Rexxar API，失败时降级解析公开豆列 HTML）。"""
    dl_id = _extract_douban_doulist_id(doulist_input)
    if not dl_id:
        raise ValueError("豆瓣片单/豆列 ID 不能为空")

    api_err: Exception | None = None
    try:
        api_url = f"https://m.douban.com/rexxar/api/v2/doulist/{dl_id}/items"
        api_proxies = build_proxies("subreq", target_url=api_url)
        resp = safe_fetch(
            api_url,
            proxies=api_proxies,
            params={"start": 0, "count": top_n},
            headers={"User-Agent": _DOUBAN_MOBILE_UA, "Referer": f"https://m.douban.com/doulist/{dl_id}/"},
            timeout=15,
        )
        if resp.status_code == 304:
            return []
        if resp.status_code == 200:
            data = resp.json()
            out: list[dict[str, Any]] = []
            rows = checked_list(data, "items")
            for row in rows[:top_n]:
                content = (row or {}).get("content") if isinstance(row, dict) else {}
                subj = (content or {}).get("subject") if isinstance(content, dict) else None
                if not isinstance(subj, dict):
                    subj = row if isinstance(row, dict) and row.get("title") else None
                if not isinstance(subj, dict):
                    continue
                sid = str(subj.get("id") or "").strip()
                title = str(subj.get("title") or "").strip()
                if not sid or not title:
                    continue
                pic = subj.get("pic") if isinstance(subj.get("pic"), dict) else {}
                rating_obj = subj.get("rating") if isinstance(subj.get("rating"), dict) else {}
                subtype = str(subj.get("subtype") or subj.get("type") or "").lower()
                out.append(
                    {
                        "id": sid,
                        "title": title,
                        "year": _to_int(subj.get("year")),
                        "rating": _to_float(rating_obj.get("value")),
                        "poster": pic.get("normal") or pic.get("large") or subj.get("cover_url"),
                        "media_type": "tv" if subtype in ("tv", "tv_show", "show") else "movie",
                    }
                )
            if out or not rows:
                return out
    except Exception as exc:
        api_err = exc
        logger.warning("豆瓣片单 Rexxar 拉取失败 %s", scrub_sensitive_text(str(exc)))

    html_url = f"https://www.douban.com/doulist/{dl_id}/"
    html_proxies = build_proxies("subreq", target_url=html_url)
    resp = safe_fetch(html_url, session=requests, proxies=html_proxies, redirects=3, headers={"User-Agent": _DOUBAN_UA}, timeout=15)
    if resp.status_code == 304:
        return []
    if resp.status_code != 200:
        raise RuntimeError(f"豆瓣片单拉取失败(HTTP {resp.status_code})" + (f" / API: {api_err}" if api_err else ""))
    items = _parse_douban_doulist_html(resp.text, top_n=top_n)
    if not items:
        raise ValueError("豆列页面缺少有效条目")
    return items


def _extract_douban_list_items(raw: Any, top_n: int) -> list[dict[str, Any]]:
    """兼容旧版扁平榜单，拒绝将客户端降级展示的模拟数据写入订阅。"""
    if not isinstance(raw, dict):
        raise ValueError("豆瓣榜单格式错误")
    if raw.get("success") is False:
        raise RuntimeError(str(raw.get("message") or "豆瓣榜单拉取失败"))
    data = raw.get("data", raw)
    if not isinstance(data, dict):
        raise ValueError("豆瓣榜单数据格式错误")
    if data.get("is_mock_data") or raw.get("is_mock_data"):
        raise RuntimeError(str(data.get("mock_reason") or raw.get("message") or "豆瓣返回占位演示数据，已跳过入库"))
    items = checked_list(data, "items", "subjects")
    valid = [item for item in items if isinstance(item, dict) and str(item.get("id") or item.get("douban_id") or "").strip()
             and str(item.get("title") or "").strip()]
    if items and not valid:
        raise ValueError("豆瓣榜单缺少有效条目")
    return valid[:top_n]


def _extract_douban_rating(entry: dict[str, Any]) -> float | None:
    rating = entry.get("rating")
    if isinstance(rating, dict):
        rating = rating.get("value")
    elif rating in (None, "") and isinstance(entry.get("rating_info"), dict):
        rating = entry["rating_info"].get("value")
    return _to_float(rating)


def _extract_douban_poster(entry: dict[str, Any]) -> str | None:
    cover = entry.get("cover")
    if isinstance(cover, dict):
        cover = cover.get("url")
    pic = entry["pic"] if isinstance(entry.get("pic"), dict) else {}
    for url in (entry.get("poster"), cover, pic.get("normal"), pic.get("large"), entry.get("cover_url")):
        if isinstance(url, str) and url.strip():
            return url.strip()
    return None


def sync_douban_subscription(
    db: Session | None,
    sub: DoubanSubscription | int,
    *,
    trigger: str = "manual",
) -> dict[str, Any]:
    sub_id = sub if isinstance(sub, int) else sub.id
    is_manual = str(trigger or "").strip().lower() == "manual"
    return run_sync(
        db,
        DoubanSubscription,
        sub_id,
        "douban",
        "豆瓣",
        lambda row, batch: _fetch_douban(db, row, batch, force_half_open=is_manual),
        _apply_douban,
        force_half_open=is_manual,
    )


def _fetch_douban(db, sub, batch, *, force_half_open: bool = False):
    top_n = max(1, min(int(sub.top_n or 20), 100))
    main_cat = str(sub.main_category or "").strip().lower()
    if main_cat in _USER_INTEREST_CATEGORIES:
        raw_items = fetch_douban_user_interests(sub.sub_category, mode=main_cat, top_n=top_n)
        enrich_cat = "tv_hot"
    elif main_cat == "doulist":
        raw_items = fetch_douban_doulist(sub.sub_category, top_n=top_n)
        enrich_cat = "movie_hot"
    else:
        raw = media_discovery.fetch_douban_list(
            main_category=sub.main_category,
            sub_category=sub.sub_category,
            start=0,
            limit=top_n,
            force_half_open=force_half_open,
        )
        raw_items = _extract_douban_list_items(raw, top_n)
        enrich_cat = sub.main_category
    subscription_discovery.prepare_douban(db, sub, batch, raw_items, enrich_cat, _extract_douban_rating)


def _apply_douban(db, sub, batch):
    if batch.error:
        return {"ok": False, "added": 0, "updated": 0, "skipped": 0, "message": f"豆瓣同步失败：{batch.error}"}
    main_cat = sub.main_category.lower()
    default_media_type = "movie" if main_cat.startswith("movie_") else "tv"
    existing = {
        row.douban_id: row
        for row in db.scalars(
            select(DoubanSubscriptionItem).where(DoubanSubscriptionItem.subscription_id == sub.id)
        ).all()
    }
    added = updated = 0
    skipped = batch.skipped
    for entry in batch.items:
        douban_id = str(entry.get("id") or entry.get("douban_id")).strip()
        title = str(entry["title"]).strip()
        rating = _extract_douban_rating(entry)
        tmdb_brief = entry.get("tmdb") if isinstance(entry.get("tmdb"), dict) else None
        tmdb_id = _to_int((tmdb_brief or {}).get("id"))
        item_media_type = str(
            (tmdb_brief or {}).get("media_type")
            or entry.get("media_type")
            or default_media_type
        ).strip().lower()
        if item_media_type not in ("movie", "tv"):
            item_media_type = default_media_type
        year = _to_int(entry.get("year"))
        poster = _extract_douban_poster(entry)

        row = existing.get(douban_id)
        if row is None:
            row = DoubanSubscriptionItem(
                subscription_id=sub.id,
                douban_id=douban_id,
                title=title[:500],
                year=year,
                rating=rating,
                media_type=item_media_type,
                tmdb_id=tmdb_id,
                poster_url=poster,
                status="matched" if tmdb_id else "discovered",
            )
            db.add(row)
            existing[douban_id] = row
            added += 1
        else:
            row.title = title[:500]
            row.rating = rating
            row.media_type = item_media_type
            if tmdb_id and not row.tmdb_id:
                row.tmdb_id = tmdb_id
                if row.status == "discovered":
                    row.status = "matched"
            if poster:
                row.poster_url = poster
            updated += 1

    sub.last_synced_at = _now()
    db.flush()

    created_tasks = 0
    share_errors: list[str] = []
    if sub.auto_create_task and batch.items:
        for item in existing.values():
            if item.linked_task_id:
                continue
            share_val, share_err = batch.shares.get(item.title, (None, None))
            task, action = ensure_drama_task_for_media(
                db,
                title=item.title,
                media_type=item.media_type,
                tmdb_id=item.tmdb_id,
                savepath=sub.savepath,
                account_name=sub.target_account_name,
                shareurl=share_val,
                auto_search_share=True, share_prepared=True,
                event_key=f"douban:{sub.id}:{item.id}",
                preferred_delivery_mode="direct" if sub.savepath else "staging",
                category_matched=bool(item.tmdb_id),
                library_root=sub.savepath,
            )
            if task is not None:
                item.linked_task_id = task.id
                item.status = "subscribed"
                if action == "created":
                    created_tasks += 1
            elif share_err:
                share_errors.append(str(share_err))
        if share_errors:
            batch.warning = scrub_sensitive_text("；".join(dict.fromkeys(e.strip() for e in share_errors if e.strip())), max_len=2000)
            sub.last_error = batch.warning
        db.flush()

    return {
        "ok": True,
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "created_tasks": created_tasks,
        "message": f"豆瓣同步完成：新增 {added} / 更新 {updated} / 过滤 {skipped}" + (f" / 自动建任务 {created_tasks}" if created_tasks else ""),
    }


def create_task_for_douban_item(
    db: Session,
    item: DoubanSubscriptionItem,
    *,
    shareurl: str | None = None,
    savepath: str | None = None,
    account_name: str | None = None,
) -> dict[str, Any]:
    sub = db.get(DoubanSubscription, item.subscription_id)
    eff_sp = savepath or (sub.savepath if sub else None)
    task, action = ensure_drama_task_for_media(
        db,
        title=item.title,
        media_type=item.media_type,
        tmdb_id=item.tmdb_id,
        shareurl=shareurl,
        savepath=eff_sp,
        account_name=account_name or (sub.target_account_name if sub else None),
        auto_search_share=True,
        event_key=f"douban_item:{item.id}",
        preferred_delivery_mode="direct" if eff_sp else "staging",
        category_matched=bool(item.tmdb_id),
        library_root=eff_sp,
    )
    if task is None:
        return {"ok": False, "action": action, "task_id": None, "message": "未提供或未搜索到可用网盘分享链接"}
    item.linked_task_id = task.id
    item.status = "subscribed"
    db.flush()
    return {"ok": True, "action": action, "task_id": task.id, "message": f"已关联追剧任务 #{task.id}（{action}）"}


def sync_due_source(db, sync, sub_id) -> bool:
    """定时入口走 run_sync 的无会话分支。显式绑定的批处理也逐源隔离提交。"""
    from app.db.session import session_scope

    try:
        if db is None:
            result = sync(None, sub_id, trigger="schedule")
        else:
            with session_scope(bind=db.get_bind()) as source_db:
                result = sync(source_db, sub_id, trigger="schedule")
        return bool(result.get("ok"))
    except Exception as exc:
        logger.warning("定时同步失败 source=%s id=%s error=%s", sync.__name__, sub_id, type(exc).__name__)
        return False


def run_due_douban_subscriptions(db: Session | None, *, default_interval_minutes: int = 360) -> dict[str, int]:
    """扫描到期且启用的豆瓣订阅并执行自动同步。"""
    now = _now()
    with scope(db) as reader:
        subs = reader.execute(
            select(DoubanSubscription.id, DoubanSubscription.last_synced_at).where(DoubanSubscription.enabled.is_(True))
        ).all()
    checked = 0
    synced = 0
    failed = 0
    for sub in subs:
        interval = max(10, int(default_interval_minutes))
        last = sub.last_synced_at
        if last is not None:
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if now - last < timedelta(minutes=interval):
                continue
        checked += 1
        if sync_due_source(db, sync_douban_subscription, sub.id):
            synced += 1
        else:
            failed += 1
    return {"checked": checked, "synced": synced, "failed": failed}


# ---------------------------------------------------------------- MoviePilot 订阅对接


def upsert_moviepilot_subscription(db: Session, payload: dict[str, Any]) -> tuple[MoviePilotSubscription, bool]:
    """按 mp_sub_id 或 (tmdb_id, media_type, season) 幂等写入/更新 MoviePilot 订阅。"""
    mp_sub_id = str(payload.get("mp_sub_id") or payload.get("id") or "").strip() or None
    tmdb_id = _to_int(payload.get("tmdb_id") or payload.get("tmdbid"))
    raw_type = str(payload.get("media_type") or payload.get("type") or "tv").strip().lower()
    media_type = "movie" if raw_type in ("movie", "电影") else "tv"
    season = _to_int(payload.get("season"))

    from app.services.subscription_moviepilot import match_origin, preserve_origin, business_state

    origin = payload.get("source_origin")
    row: MoviePilotSubscription | None = None
    if mp_sub_id:
        row = match_origin(db, select(MoviePilotSubscription).where(MoviePilotSubscription.mp_sub_id == mp_sub_id), origin)
    if row is None and tmdb_id:
        stmt = select(MoviePilotSubscription).where(
            MoviePilotSubscription.tmdb_id == tmdb_id,
            MoviePilotSubscription.media_type == media_type,
        )
        if season is not None:
            stmt = stmt.where(MoviePilotSubscription.season == season)
        row = match_origin(db, stmt, origin)

    created = row is None
    incoming_url = str(payload.get("shareurl") or payload.get("share_url") or "").strip() or None
    desired_state = business_state(payload["state"]) if payload.get("state") is not None else (row.state if row is not None else "active")
    cand_title = str(payload.get("title") or payload.get("name") or (row.title if row is not None else "")).strip()
    if row is not None:
        if payload.get("season") is None:
            season = row.season
        if not (payload.get("media_type") or payload.get("type")):
            media_type = row.media_type
    if (desired_state == "active" and not (row and row.linked_task_id)
            and (incoming_url or payload.get("auto_create_task")) and cand_title):
        account = payload.get("target_account_name", row.target_account_name if row else None)
        identity = dict(season=season, account_name=account, media_type=media_type,
                        tmdb_id=tmdb_id or (row.tmdb_id if row else None))
        try:
            release_preview_reader(db)
            if incoming_url:
                incoming_url = preview_candidate(None, [incoming_url], cand_title[:500], **identity)
            else:
                incoming_url, _ = _search_shareurl_for_title(None, cand_title[:500], **identity)
        except PreviewUnavailable as exc:
            logger.warning("MoviePilot 暂缓建单: %s", exc)
            incoming_url = None
    else:
        incoming_url = None

    if row is None:
        row = MoviePilotSubscription(
            mp_sub_id=mp_sub_id,
            title=str(payload.get("title") or payload.get("name") or "未命名")[:500],
            media_type=media_type,
            tmdb_id=tmdb_id,
            year=_to_int(payload.get("year")),
            season=season,
        )
        db.add(row)

    title = str(payload.get("title") or payload.get("name") or "").strip()
    if title:
        row.title = title[:500]
    if mp_sub_id:
        row.mp_sub_id = mp_sub_id
    if tmdb_id:
        row.tmdb_id = tmdb_id
    if payload.get("year") is not None:
        row.year = _to_int(payload.get("year"))
    if payload.get("season") is not None:
        row.season = season
    if payload.get("quality_profile_id") is not None:
        row.quality_profile_id = str(payload.get("quality_profile_id"))[:64]
    rules = payload.get("filter")
    if not isinstance(rules, dict):
        rules = payload.get("filter_json")
    if rules is not None:
        row.filter_json = preserve_origin(rules, row.filter_json, origin)
    if payload.get("state") is not None:
        row.state = business_state(payload["state"])
    if payload.get("target_account_name") is not None:
        row.target_account_name = str(payload["target_account_name"]).strip() or None
    if payload.get("savepath") is not None:
        row.savepath = str(payload["savepath"]).strip() or None
    row.last_synced_at = _now()
    db.flush()

    if row.state == "active" and not row.linked_task_id and incoming_url:
        task, _action = ensure_drama_task_for_media(
            db,
            title=row.title,
            media_type=row.media_type,
            tmdb_id=row.tmdb_id,
            shareurl=incoming_url,
            savepath=row.savepath,
            account_name=row.target_account_name,
            season=row.season, auto_search_share=True, share_prepared=True,
            event_key=f"mp_sub:{row.id}",
            preferred_delivery_mode="direct" if row.savepath else "staging",
            category_matched=bool(row.tmdb_id),
            library_root=row.savepath,
        )
        if task is not None:
            row.linked_task_id = task.id
            db.flush()

    return row, created


def create_task_for_moviepilot_sub(
    db: Session,
    sub: MoviePilotSubscription,
    *,
    shareurl: str | None = None,
    savepath: str | None = None,
    account_name: str | None = None,
) -> dict[str, Any]:
    eff_sp = savepath or sub.savepath
    task, action = ensure_drama_task_for_media(
        db,
        title=sub.title,
        media_type=sub.media_type,
        tmdb_id=sub.tmdb_id,
        shareurl=shareurl,
        savepath=eff_sp,
        account_name=account_name or sub.target_account_name,
        auto_search_share=True,
        season=sub.season,
        event_key=f"mp_sub_create:{sub.id}",
        preferred_delivery_mode="direct" if eff_sp else "staging",
        category_matched=bool(sub.tmdb_id),
        library_root=eff_sp,
    )
    if task is None:
        return {"ok": False, "action": action, "task_id": None, "message": "未提供或未搜索到可用网盘分享链接"}
    sub.linked_task_id = task.id
    db.flush()
    return {"ok": True, "action": action, "task_id": task.id, "message": f"已关联追剧任务 #{task.id}（{action}）"}


def list_douban_subscriptions(db: Session) -> list[DoubanSubscription]:
    return list(db.scalars(select(DoubanSubscription).order_by(DoubanSubscription.id.desc())).all())


def list_douban_subscription_items(db: Session, sub_id: int) -> list[DoubanSubscriptionItem]:
    return list(
        db.scalars(
            select(DoubanSubscriptionItem)
            .where(DoubanSubscriptionItem.subscription_id == int(sub_id))
            .order_by(DoubanSubscriptionItem.id.desc())
        ).all()
    )


def list_moviepilot_subscriptions(db: Session, *, state: str | None = None) -> list[MoviePilotSubscription]:
    stmt = select(MoviePilotSubscription)
    if state and state.strip():
        stmt = stmt.where(MoviePilotSubscription.state == state.strip())
    return list(db.scalars(stmt.order_by(MoviePilotSubscription.id.desc())).all())


def pull_moviepilot_subscriptions(
    db: Session | None, *, base_url: str, api_token: str, target_account_name: str | None = None,
    savepath: str | None = None,
) -> dict[str, Any]:
    from app.services.subscription_moviepilot import pull

    return pull(db, base_url, api_token, target_account_name, savepath, upsert_moviepilot_subscription)
