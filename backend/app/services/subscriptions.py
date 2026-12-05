"""多源自动订阅服务：豆瓣订阅（分类榜单 / 用户想看·在看 RSS / 豆列片单）与 MoviePilot 订阅对接。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html as html_mod
import json
import logging
import re
from typing import Any
from xml.etree import ElementTree as ET

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.subscriptions import DoubanSubscription, DoubanSubscriptionItem, MoviePilotSubscription
from app.services import media_discovery
from app.services.subscription_task_linker import ensure_drama_task_for_media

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
    root = ET.fromstring(xml_text.strip())
    for node in root.findall(".//item"):
        raw_title = (node.findtext("title") or "").strip()
        link = (node.findtext("link") or "").strip()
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
    """拉取豆瓣用户的想看/在看/看过影视条目（优先官方 RSS，失败/为空时降级 Rexxar 接口）。"""
    uid = _extract_douban_user_id(user_input)
    if not uid:
        raise ValueError("豆瓣用户 ID 不能为空")
    action_prefix, rexxar_status = _USER_INTEREST_CATEGORIES.get(mode, ("想看", "wish"))

    rss_err: Exception | None = None
    try:
        rss_url = f"https://www.douban.com/feed/people/{uid}/interests"
        resp = requests.get(rss_url, headers={"User-Agent": _DOUBAN_UA}, timeout=15)
        if resp.status_code == 200 and "<rss" in (resp.text or "")[:500].lower():
            parsed = _parse_douban_rss_interests(resp.text, action_prefix=action_prefix, top_n=top_n)
            if parsed:
                return parsed
    except Exception as exc:
        rss_err = exc
        logger.warning("豆瓣用户 RSS 拉取失败 uid=%s: %s", uid, exc)

    # 降级：豆瓣移动版 Rexxar interests 接口
    params: dict[str, Any] = {"type": "movie", "start": 0, "count": top_n}
    if rexxar_status:
        params["status"] = rexxar_status
    api_url = f"https://m.douban.com/rexxar/api/v2/user/{uid}/interests"
    resp = requests.get(
        api_url,
        params=params,
        headers={"User-Agent": _DOUBAN_MOBILE_UA, "Referer": "https://m.douban.com/mine/movie"},
        timeout=15,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"豆瓣用户兴趣获取失败(HTTP {resp.status_code})" + (f" / RSS: {rss_err}" if rss_err else ""))
    data = resp.json()
    out: list[dict[str, Any]] = []
    for entry in (data.get("interests") or [])[:top_n]:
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
        resp = requests.get(
            api_url,
            params={"start": 0, "count": top_n},
            headers={"User-Agent": _DOUBAN_MOBILE_UA, "Referer": f"https://m.douban.com/doulist/{dl_id}/"},
            timeout=15,
        )
        if resp.status_code == 200:
            data = resp.json()
            out: list[dict[str, Any]] = []
            for row in (data.get("items") or [])[:top_n]:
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
            if out:
                return out
    except Exception as exc:
        api_err = exc
        logger.warning("豆瓣片单 Rexxar 拉取失败 doulist=%s: %s", dl_id, exc)

    html_url = f"https://www.douban.com/doulist/{dl_id}/"
    resp = requests.get(html_url, headers={"User-Agent": _DOUBAN_UA}, timeout=15)
    if resp.status_code != 200:
        raise RuntimeError(f"豆瓣片单拉取失败(HTTP {resp.status_code})" + (f" / API: {api_err}" if api_err else ""))
    return _parse_douban_doulist_html(resp.text, top_n=top_n)


def sync_douban_subscription(db: Session, sub: DoubanSubscription) -> dict[str, Any]:
    """拉取豆瓣订阅条目（支持分类榜单、用户想看/在看/看过 RSS、公开豆列片单），做 TMDB 补全并入库。"""
    top_n = max(1, min(int(sub.top_n or 20), 100))
    main_cat = str(sub.main_category or "").strip().lower()
    try:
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
            )
            raw_items = list((raw or {}).get("items") or (raw or {}).get("subjects") or [])[:top_n]
            enrich_cat = sub.main_category
        _cfg, enriched = media_discovery.enrich_douban_items(db, main_category=enrich_cat, items=raw_items)
    except Exception as exc:
        sub.consecutive_failures = int(sub.consecutive_failures or 0) + 1
        sub.last_error = str(exc)[:2000]
        db.flush()
        return {"ok": False, "added": 0, "updated": 0, "skipped": 0, "message": f"豆瓣同步失败：{exc}"}

    default_media_type = "movie" if main_cat.startswith("movie_") else "tv"
    existing = {
        row.douban_id: row
        for row in db.scalars(
            select(DoubanSubscriptionItem).where(DoubanSubscriptionItem.subscription_id == sub.id)
        ).all()
    }
    added = updated = skipped = 0
    for entry in enriched:
        douban_id = str(entry.get("id") or entry.get("douban_id") or "").strip()
        title = str(entry.get("title") or "").strip()
        if not douban_id or not title:
            skipped += 1
            continue
        rating = _to_float(entry.get("rating") or (entry.get("rating_info") or {}).get("value"))
        if sub.min_rating and (rating is None or rating < float(sub.min_rating)):
            skipped += 1
            continue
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
        poster = str(entry.get("poster") or entry.get("cover") or "").strip() or None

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

    sub.consecutive_failures = 0
    sub.last_error = None
    sub.last_synced_at = _now()
    db.flush()

    created_tasks = 0
    if bool(sub.auto_create_task):
        for item in existing.values():
            if item.linked_task_id:
                continue
            task, action = ensure_drama_task_for_media(
                db,
                title=item.title,
                media_type=item.media_type,
                tmdb_id=item.tmdb_id,
                savepath=sub.savepath,
                account_name=sub.target_account_name,
                auto_search_share=True,
            )
            if task is not None:
                item.linked_task_id = task.id
                item.status = "subscribed"
                if action == "created":
                    created_tasks += 1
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
    task, action = ensure_drama_task_for_media(
        db,
        title=item.title,
        media_type=item.media_type,
        tmdb_id=item.tmdb_id,
        shareurl=shareurl,
        savepath=savepath or (sub.savepath if sub else None),
        account_name=account_name or (sub.target_account_name if sub else None),
        auto_search_share=True,
    )
    if task is None:
        return {"ok": False, "action": action, "task_id": None, "message": "未提供或未搜索到可用网盘分享链接"}
    item.linked_task_id = task.id
    item.status = "subscribed"
    db.flush()
    return {"ok": True, "action": action, "task_id": task.id, "message": f"已关联追剧任务 #{task.id}（{action}）"}


def run_due_douban_subscriptions(db: Session, *, default_interval_minutes: int = 360) -> dict[str, int]:
    """扫描到期且启用的豆瓣订阅并执行自动同步。"""
    now = _now()
    subs = list(db.scalars(select(DoubanSubscription).where(DoubanSubscription.enabled.is_(True))).all())
    checked = 0
    synced = 0
    failed = 0
    for sub in subs:
        interval = max(10, int(getattr(sub, "interval_minutes", None) or default_interval_minutes))
        last = sub.last_synced_at
        if last is not None:
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if now - last < timedelta(minutes=interval):
                continue
        checked += 1
        res = sync_douban_subscription(db, sub)
        if res.get("ok"):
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

    row: MoviePilotSubscription | None = None
    if mp_sub_id:
        row = db.scalars(select(MoviePilotSubscription).where(MoviePilotSubscription.mp_sub_id == mp_sub_id)).first()
    if row is None and tmdb_id:
        stmt = select(MoviePilotSubscription).where(
            MoviePilotSubscription.tmdb_id == tmdb_id,
            MoviePilotSubscription.media_type == media_type,
        )
        if season is not None:
            stmt = stmt.where(MoviePilotSubscription.season == season)
        row = db.scalars(stmt).first()

    created = row is None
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
    if payload.get("filter") is not None:
        row.filter_json = json.dumps(payload["filter"], ensure_ascii=False)
    elif payload.get("filter_json") is not None:
        row.filter_json = str(payload["filter_json"])
    if payload.get("state"):
        row.state = str(payload["state"]).strip().lower()[:32]
    if payload.get("target_account_name") is not None:
        row.target_account_name = str(payload["target_account_name"]).strip() or None
    if payload.get("savepath") is not None:
        row.savepath = str(payload["savepath"]).strip() or None
    row.last_synced_at = _now()
    db.flush()

    if row.state == "active" and not row.linked_task_id:
        incoming_url = str(payload.get("shareurl") or payload.get("share_url") or "").strip() or None
        if incoming_url or bool(payload.get("auto_create_task")):
            task, _action = ensure_drama_task_for_media(
                db,
                title=row.title,
                media_type=row.media_type,
                tmdb_id=row.tmdb_id,
                shareurl=incoming_url,
                savepath=row.savepath,
                account_name=row.target_account_name,
                auto_search_share=True,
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
    task, action = ensure_drama_task_for_media(
        db,
        title=sub.title,
        media_type=sub.media_type,
        tmdb_id=sub.tmdb_id,
        shareurl=shareurl,
        savepath=savepath or sub.savepath,
        account_name=account_name or sub.target_account_name,
        auto_search_share=True,
    )
    if task is None:
        return {"ok": False, "action": action, "task_id": None, "message": "未提供或未搜索到可用网盘分享链接"}
    sub.linked_task_id = task.id
    db.flush()
    return {"ok": True, "action": action, "task_id": task.id, "message": f"已关联追剧任务 #{task.id}（{action}）"}


def pull_moviepilot_subscriptions(
    db: Session,
    *,
    base_url: str,
    api_token: str,
    target_account_name: str | None = None,
    savepath: str | None = None,
) -> dict[str, Any]:
    """主动拉取 MoviePilot `/api/v1/subscribe/` 并同步到本地表。"""
    from app.core.net_safety import validate_outbound_url

    try:
        safe_base = validate_outbound_url(base_url).rstrip("/")
    except ValueError as exc:
        return {"ok": False, "created": 0, "updated": 0, "message": f"MoviePilot 地址不合法：{exc}"}
    url = f"{safe_base}/api/v1/subscribe/"
    try:
        resp = requests.get(
            url,
            headers={"X-API-KEY": api_token},
            params={"apikey": api_token},
            timeout=15,
            allow_redirects=False,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning("拉取 MoviePilot 订阅失败 url=%s: %s", url, exc)
        return {"ok": False, "created": 0, "updated": 0, "message": f"连接 MoviePilot 失败：{exc}"}

    rows = data if isinstance(data, list) else (data.get("data") if isinstance(data, dict) else [])
    created_cnt = updated_cnt = 0
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        payload = {
            "mp_sub_id": item.get("id"),
            "title": item.get("name") or item.get("title"),
            "media_type": item.get("type"),
            "tmdb_id": item.get("tmdbid") or item.get("tmdb_id"),
            "year": item.get("year"),
            "season": item.get("season"),
            "quality_profile_id": item.get("quality"),
            "filter": {k: item.get(k) for k in ("include", "exclude", "resolution", "effect") if item.get(k)},
            "state": "active" if str(item.get("state") or "R").upper() in ("R", "N", "ACTIVE") else "paused",
            "target_account_name": target_account_name,
            "savepath": savepath,
        }
        _, is_new = upsert_moviepilot_subscription(db, payload)
        if is_new:
            created_cnt += 1
        else:
            updated_cnt += 1

    out = {
        "ok": True,
        "created": created_cnt,
        "updated": updated_cnt,
        "message": f"MoviePilot 同步完成：新增 {created_cnt} / 更新 {updated_cnt}",
    }
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="subscription",
            action="moviepilot_pull",
            status="success",
            trigger="sync",
            target_type="moviepilot",
            summary=out["message"],
            detail=out,
        )
    except Exception as exc:
        logger.debug("subscriptions write moviepilot_pull oplog skipped: %s", exc)
    return out
