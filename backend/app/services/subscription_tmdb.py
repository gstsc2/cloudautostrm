"""TMDB 订阅在写事务前完成协议校验、归一化和分享检索。"""
import json
from typing import Any

from app.core.subscription_http import checked_list, trace_fetch
from app.services.media_discovery import _load_tmdb_cfg_short
from app.services.subscription_task_linker import prepare_shares
from app.thirdparty.tmdb_client import TMDBClient


def fetch(db, row, batch, client):
    if client is None:
        key, language = _load_tmdb_cfg_short(db)
        client = TMDBClient(api_key=key, language=language, raise_on_error=True)
    if not str(getattr(client, "api_key", "") or "").strip():
        raise ValueError("未配置 TMDB API Key，请先在「系统设置 → TMDB 设置」填写")
    with trace_fetch() as trace:
        try:
            raw_items = _request(row, client, trace)
        finally:
            batch.status = trace.status
            batch.raw = trace.raw_count
    if not isinstance(raw_items, list):
        raise ValueError("TMDB 未返回有效列表")
    batch.raw = max(batch.raw, len(raw_items))
    for item in raw_items:
        tid = int(item.get("id") or 0)
        if tid <= 0:
            raise ValueError("TMDB 条目缺少标识或标题")
        mt = str(item.get("media_type") or (row.media_type if row.media_type in ("movie", "tv") else "tv")).lower()
        title = str(item.get("title") or item.get("name") or item.get("original_title") or item.get("original_name") or "").strip()
        if not title:
            raise ValueError("TMDB 条目缺少标识或标题")
        date_val = str(item.get("release_date") or item.get("first_air_date") or "")
        entry: dict[str, Any] = {
            "tmdb_id": tid,
            "media_type": mt,
            "title": title,
            "year": date_val[:4] if len(date_val) >= 4 else "",
            "vote_average": float(item.get("vote_average") or 0.0),
            "poster_path": item.get("poster_path"),
        }
        batch.items.append(entry)
        if len(batch.items) >= max(1, int(row.top_n or 10)):
            break
    if row.auto_create_task:
        prepare_shares(db, batch, (i["title"] for i in batch.items))


def _request(row, client, trace):
    params = json.loads(row.params_json or "{}")
    if row.kind == "list":
        list_id = str(params.get("list_id") or "").strip()
        if not list_id:
            raise ValueError("缺少 list_id")
        data = client.get_list(list_id)
        raw_items = [] if data is None and trace.status == 404 else checked_list(data, "items")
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
        filters.pop("raise_on_error", None)
        raw_items = client.discover(row.media_type or "tv", **filters)
    return raw_items
