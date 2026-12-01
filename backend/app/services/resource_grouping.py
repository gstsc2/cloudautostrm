"""F-066: 跨网盘资源搜索结果同内容聚合与按账号优先级择优。"""

from __future__ import annotations

import re
from typing import Any

from app.services.monitor_organize import identify

_SEASON_RE = re.compile(r"(?:S(\d{1,2})|第\s*(\d{1,2})\s*季)", re.IGNORECASE)
_EPISODE_RE = re.compile(r"(?:E(\d{1,3})(?:[-~]E?(\d{1,3}))?|第\s*(\d{1,3})\s*(?:[-~到至]\s*(\d{1,3}))?\s*[集话期])", re.IGNORECASE)
_QUALITY_NOISE_RE = re.compile(
    r"(?<![a-z0-9])(?:2160p|1080p|720p|480p|4k|8k|uhd|fhd|hd|hdr10\+?|hdr|dv|dolby\s*vision|hlg|"
    r"hevc|avc|h\.?265|h\.?264|x265|x264|av1|10bit|8bit|"
    r"web[-.\s]?dl|webrip|blu[-.\s]?ray|bdrip|remux|hdtv|dvdrip|"
    r"aac|ddp?5\.?1|atmos|dts(?:-hd)?|truehd|flac|"
    r"高码率?|杜比视界|臻彩|国粤双语|国语|粤语|中字|简繁|双语|内嵌|内封|外挂字幕|无水印|完整版|未删减|全集|更至\d+)(?![a-z0-9])",
    re.IGNORECASE,
)

DEFAULT_SOURCE_ORDER = ("pansou", "cloudsaver", "net")


def _extract_title_season_ep(raw_name: str) -> tuple[str, str, str, str]:
    text = str(raw_name or "").strip()
    if not text:
        return ("unknown", "", "-", "-")
    season = "-"
    ep = "-"
    sm = _SEASON_RE.search(text)
    if sm:
        season = str(int(sm.group(1) or sm.group(2) or 0))
    em = _EPISODE_RE.search(text)
    if em:
        a = em.group(1) or em.group(3)
        b = em.group(2) or em.group(4)
        ep = f"{int(a)}-{int(b)}" if (a and b) else (str(int(a)) if a else "-")
    media_type = "tv" if (season != "-" or ep != "-") else "movie"

    # 剥离季集、画质/编码/字幕噪声后再归一化，确保跨网盘同内容条目稳定命中同一 group_key
    cleaned = _SEASON_RE.sub(" ", text)
    cleaned = _EPISODE_RE.sub(" ", cleaned)
    cleaned = _QUALITY_NOISE_RE.sub(" ", cleaned)
    clean_fn = getattr(identify, "clean_title", None)
    cleaned = clean_fn(cleaned) if callable(clean_fn) else cleaned
    norm_fn = getattr(identify, "_normalize_for_compare", None)
    norm = norm_fn(cleaned) if callable(norm_fn) else re.sub(r"[\W_]+", "", cleaned).lower()
    if not norm:
        norm = re.sub(r"[\W_]+", "", text).lower()[:48]
    return (media_type, norm, season, ep)


def group_key(item: dict[str, Any]) -> str:
    """生成稳定聚合键：`media_type|归一化标题|季|集区间`。"""
    raw_name = str(item.get("taskname") or item.get("content") or "").strip()
    media_type, norm_title, season, ep = _extract_title_season_ep(raw_name)
    if not norm_title:
        return f"raw|{str(item.get('shareurl') or '')}"
    return f"{media_type}|{norm_title}|{season}|{ep}"


def group_suggestions(
    items: list[dict[str, Any]],
    accounts_by_type: dict[str, dict[str, Any]],
    *,
    source_order: tuple[str, ...] | list[str] = DEFAULT_SOURCE_ORDER,
    max_alternatives: int = 3,
) -> list[dict[str, Any]]:
    """按 group_key 聚合跨网盘同内容条目，按账号 priority 升序择优并保留 alternatives。"""
    src_rank = {str(k).strip().lower(): idx for idx, k in enumerate(source_order)}

    enriched: list[tuple[int, dict[str, Any]]] = []
    for idx, raw in enumerate(items or []):
        dt = str(raw.get("drive_type") or "").strip().lower()
        acc_meta = accounts_by_type.get(dt) or {}
        priority = int(acc_meta.get("priority", 100) or 100)
        is_default = 0 if bool(acc_meta.get("is_default", False)) else 1
        acc_id = int(acc_meta.get("id", 0) or 0)
        acc_name = str(acc_meta.get("name") or "") or None
        gk = group_key(raw)
        copy = dict(raw)
        copy["drive_type"] = dt or None
        copy["account_name"] = acc_name
        copy["priority"] = priority
        copy["group_key"] = gk
        copy["_sort_tuple"] = (
            priority,
            is_default,
            acc_id,
            src_rank.get(str(raw.get("source_key") or raw.get("source") or "").strip().lower(), 99),
            idx,
        )
        enriched.append((idx, copy))

    buckets: dict[str, list[dict[str, Any]]] = {}
    bucket_order: list[str] = []
    for _, item in enriched:
        gk = item["group_key"]
        if gk not in buckets:
            buckets[gk] = []
            bucket_order.append(gk)
        buckets[gk].append(item)

    output: list[dict[str, Any]] = []
    for gk in bucket_order:
        group = buckets[gk]
        group.sort(key=lambda x: x["_sort_tuple"])
        primary = dict(group[0])
        primary.pop("_sort_tuple", None)
        alts: list[dict[str, Any]] = []
        seen_urls = {str(primary.get("shareurl") or "").strip()}
        for cand in group[1:]:
            u = str(cand.get("shareurl") or "").strip()
            if not u or u in seen_urls:
                continue
            seen_urls.add(u)
            alts.append(
                {
                    "shareurl": u,
                    "drive_type": cand.get("drive_type"),
                    "account_name": cand.get("account_name"),
                    "priority": cand.get("priority", 100),
                    "source": cand.get("source"),
                    "taskname": cand.get("taskname"),
                }
            )
            if len(alts) >= max_alternatives:
                break
        primary["group_size"] = len(group)
        primary["alternatives"] = alts
        output.append(primary)

    # 组间按首选账号优先级轻微提升，同时保持原时序稳定性
    output.sort(key=lambda x: (int(x.get("priority", 100) or 100),))
    return output
