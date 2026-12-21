"""F-066 / v3.3.1 (INV-54): 跨网盘资源搜索结果同内容聚合与 115 闭环方案 A 排序。"""

from __future__ import annotations

import re
from typing import Any

from app.services.media_parser import normalize_title_key, parse_media_path

DEFAULT_SOURCE_ORDER = (
    "juying",
    "re0",
    "pansou",
    "cloudsaver",
    "tg_user",
    "tg_web",
    "mikan",
    "torznab",
    "magnet_rss",
    "net",
)

MAGNET_SOURCE_ORDER = (
    "juying",
    "re0",
    "mikan",
    "torznab",
    "magnet_rss",
    "pansou",
    "cloudsaver",
    "tg_user",
    "tg_web",
    "net",
)


def _extract_title_season_ep(raw_name: str) -> tuple[str, str, str, str]:
    text = str(raw_name or "").strip()
    if not text:
        return ("unknown", "", "-", "-")
    parsed = parse_media_path(text, treat_as_path=False)
    season = str(parsed.season) if parsed.season is not None else "-"
    if parsed.ep_start is not None and parsed.ep_end is not None and parsed.ep_end > parsed.ep_start:
        ep = f"{parsed.ep_start}-{parsed.ep_end}"
    elif parsed.ep_start is not None:
        ep = str(parsed.ep_start)
    else:
        ep = "-"
    media_type = "tv" if (season != "-" or ep != "-" or parsed.media_type_hint == "tv") else "movie"
    norm = parsed.normalized_key or normalize_title_key(parsed.clean_title or text)
    if not norm:
        norm = re.sub(r"[\W_]+", "", text).lower()[:48]
    return (media_type, norm, season, ep)


def group_key(item: dict[str, Any]) -> str:
    """生成稳定聚合键：`modality|media_type|归一化标题|季|集区间`（强制磁力与网盘分享模态分桶隔离）。"""
    dt = str(item.get("drive_type") or "").strip().lower()
    url_low = str(item.get("shareurl") or "").strip().lower()
    modality = "magnet" if (dt == "magnet" or url_low.startswith("magnet:?")) else "share"
    raw_name = str(item.get("taskname") or item.get("content") or "").strip()
    media_type, norm_title, season, ep = _extract_title_season_ep(raw_name)
    if not norm_title:
        return f"{modality}|raw|{str(item.get('shareurl') or '')}"
    return f"{modality}|{media_type}|{norm_title}|{season}|{ep}"


def _resolve_magnet_anchor_meta(
    accounts_by_type: dict[str, dict[str, Any]],
    offline_targets: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """解析磁力条目的离线承载账号顺位（优先 offline_targets 顺位第一，回退 accounts_by_type['115']）。"""
    best_meta: dict[str, Any] | None = None
    best_key: tuple[int, int, int] | None = None
    for target in offline_targets or []:
        if not isinstance(target, dict):
            continue
        tdt = str(target.get("drive_type") or "").strip().lower()
        acc_from_map = accounts_by_type.get(tdt) if tdt else None
        prio = int(target.get("priority", (acc_from_map or {}).get("priority", 100)) or 100)
        is_def = 0 if bool(target.get("is_default", (acc_from_map or {}).get("is_default", False))) else 1
        aid = int(target.get("id", (acc_from_map or {}).get("id", 0)) or 0)
        key = (prio, is_def, aid)
        if best_key is None or key < best_key:
            best_key = key
            best_meta = {
                "priority": prio,
                "is_default": is_def == 0,
                "id": aid,
                "name": str(target.get("name") or target.get("account_name") or (acc_from_map or {}).get("name") or "") or None,
            }
    if best_meta is not None:
        return best_meta
    if "115" in (accounts_by_type or {}):
        return accounts_by_type["115"] or {}
    return {}


def group_suggestions(
    items: list[dict[str, Any]],
    accounts_by_type: dict[str, dict[str, Any]],
    *,
    source_order: tuple[str, ...] | list[str] = DEFAULT_SOURCE_ORDER,
    magnet_source_order: tuple[str, ...] | list[str] = MAGNET_SOURCE_ORDER,
    offline_targets: list[dict[str, Any]] | None = None,
    max_alternatives: int = 3,
) -> list[dict[str, Any]]:
    """按 group_key 聚合跨网盘同内容条目；桶内与跨桶统一按账号完整顺位 + delivery_tier 同构排序。"""
    share_src_rank = {str(k).strip().lower(): idx for idx, k in enumerate(source_order)}
    magnet_src_rank = {str(k).strip().lower(): idx for idx, k in enumerate(magnet_source_order)}
    magnet_anchor = _resolve_magnet_anchor_meta(accounts_by_type or {}, offline_targets)

    enriched: list[tuple[int, dict[str, Any]]] = []
    for idx, raw in enumerate(items or []):
        dt = str(raw.get("drive_type") or "").strip().lower()
        url_low = str(raw.get("shareurl") or "").strip().lower()
        is_magnet = dt == "magnet" or url_low.startswith("magnet:?")
        if is_magnet and not dt:
            dt = "magnet"
        acc_meta = magnet_anchor if is_magnet else ((accounts_by_type or {}).get(dt) or {})
        priority = int(acc_meta.get("priority", 100) or 100)
        is_default_rank = 0 if bool(acc_meta.get("is_default", False)) else 1
        acc_id = int(acc_meta.get("id", 0) or 0)
        acc_name = str(acc_meta.get("name") or "") or None
        delivery_tier = 1 if is_magnet else 0
        src_key = str(raw.get("source_key") or raw.get("source") or "").strip().lower()
        eff_src_rank = (
            magnet_src_rank.get(src_key, 99) if is_magnet else share_src_rank.get(src_key, 99)
        )
        gk = group_key(raw)
        copy = dict(raw)
        copy["drive_type"] = dt or None
        copy["account_name"] = acc_name
        copy["priority"] = priority
        copy["group_key"] = gk
        copy["_sort_tuple"] = (
            priority,
            is_default_rank,
            acc_id,
            delivery_tier,
            -int(raw.get("rank_score") or 0),
            eff_src_rank,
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

    output_pairs: list[tuple[tuple[int, ...], dict[str, Any]]] = []
    for gk in bucket_order:
        group = buckets[gk]
        group.sort(key=lambda x: x["_sort_tuple"])
        primary_tuple = tuple(group[0]["_sort_tuple"])
        primary = dict(group[0])
        primary.pop("_sort_tuple", None)
        alts: list[dict[str, Any]] = []
        seen_urls = {str(primary.get("shareurl") or "").strip()}
        for cand in group[1:]:
            u = str(cand.get("shareurl") or "").strip()
            if not u or u in seen_urls:
                continue
            seen_urls.add(u)
            fields = ("shareurl", "drive_type", "account_name", "priority", "source", "source_key",
                      "channel", "channel_name", "taskname", "content", "datetime", "group_key",
                      "share_pwd", "password", "passcode", "quality_label", "episode_hint", "rank_score",
                      "season", "season_number", "target_season",
                      "requires_offline", "offline_targets")
            alts.append({k: cand[k] for k in fields if k in cand})
            if len(alts) >= max_alternatives:
                break
        primary["group_size"] = len(group)
        primary["alternatives"] = alts
        output_pairs.append((primary_tuple, primary))

    output_pairs.sort(key=lambda pair: pair[0])
    return [pair[1] for pair in output_pairs]


def expand_suggestions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """展开同组候选，保留各自的频道、账号与提取码。"""
    expanded = []
    for item in items:
        for row in [item, *(item.get("alternatives") or [])]:
            if isinstance(row, dict) and row.get("shareurl"):
                expanded.append({k: v for k, v in row.items() if k != "alternatives"})
    return expanded


def filter_cached_groups(db, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from app.services.invalid_share_links import list_invalid_shareurls

    groups = [expand_suggestions([item]) for item in items]
    invalid = list_invalid_shareurls(db, shareurls=[row["shareurl"] for group in groups for row in group])
    output = []
    for item, group in zip(items, groups):
        live = [row for row in group if row["shareurl"] not in invalid]
        if live:
            head = live[0]
            head["alternatives"] = live[1:]
            head["group_size"] = int(item.get("group_size") or len(group)) - (len(group) - len(live))
            output.append(head)
    return output
