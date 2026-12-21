"""Exclusive source boundaries shared by preview, planning and progress reads."""
from __future__ import annotations

from hashlib import sha256
import json
import logging
import re

from app.services.drama_migration_contracts import AnchorDecision, EpisodePair


def value(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def task_extra(task) -> dict:
    raw = value(task, "extra") or value(task, "extra_json")
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (ValueError, TypeError) as exc:
        logging.getLogger(__name__).debug("Invalid drama configuration: %s", type(exc).__name__)
        return {}
    return parsed if isinstance(parsed, dict) else {}


def positive(n):
    text = str(n)
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 19 else 0


def binding_version(task):
    auto = task_extra(task).get("auto_search")
    return positive(value(task, "binding_version", value(auto, "binding_version")))


def episode_floor(extra: dict, sn: int, anchor: AnchorDecision | None = None) -> int | None:
    if anchor is None and isinstance(extra.get("_verified_anchor"), AnchorDecision):
        anchor = extra["_verified_anchor"]
    target = positive(extra.get("target_season") if extra.get("target_season") is not None else extra.get("season"))
    start = positive(extra.get("only_after_season"))
    if sn <= 0 or (target and target != sn) or sn < start:
        return None
    cutoff = positive(extra.get("only_after_episode")) if not start or sn == start else 0
    if anchor and anchor.pair:
        season, episode = anchor.pair
        if sn < season:
            return None
        if sn == season:
            cutoff = max(cutoff, episode)
    return cutoff + 1


def anchor_hash(identity, fid):
    # Scope a source id to its link. Never export an id as a destination replica.
    payload = json.dumps([identity, str(fid).strip()], sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


def listing_rows(listing):
    if isinstance(listing, (list, tuple)):
        return listing if all(isinstance(r, dict) for r in listing) else None
    if not isinstance(listing, dict) or listing.get("complete") is False or listing.get("preview_complete") is False:
        return None
    from app.extensions.adapters._parts_a1b.ownership import complete_rows

    return complete_rows(listing)


def source_fid(item):
    return str(item.get("fid") or item.get("fs_id") or item.get("file_id") or item.get("id")
               or item.get("fileId") or "").strip()


def source_pair(item) -> EpisodePair | None:
    """Require unambiguous episode metadata or an explicit number on the actual file."""
    if item.get("is_dir") or item.get("dir") or item.get("isdir") in (1, "1", True):
        return None
    sn = positive(item.get("season") or item.get("season_number"))
    ep = positive(item.get("episode") or item.get("episode_number"))
    name = str(item.get("file_name") or item.get("fileName") or item.get("name") or item.get("server_filename") or "")
    if name:
        from app.services.task_savepath_snapshot import is_whole_episode

        if not is_whole_episode(name) or re.search(r"(?i)EP?\d+\s*(?:[-~至]+|E)\s*(?:S\d+)?E?P?\d+", name):
            return None
        explicit = re.findall(r"(?i)S(\d{1,3})[ ._-]*EP?(\d{1,4})(?!\d)", name)
        if explicit:
            season, number = map(int, explicit[0])
            if len(explicit) != 1 or (sn and season != sn) or (ep and number != ep):
                return None
            sn, ep = season, number
    if sn and ep and positive(item.get("episode_end")) in (0, ep):
        return sn, ep
    return None


def explicit_anchor_edit(payload, previous_fid):
    """Consume the one-shot clear request, including the API's free-form extra object."""
    extra = payload.get("extra")
    clear = payload.pop("clear_start_anchor", False) is True
    if isinstance(extra, dict) and "clear_start_anchor" in extra:
        payload["extra"] = dict(extra)
        clear |= payload["extra"].pop("clear_start_anchor") is True
        if not payload["extra"]:
            payload.pop("extra")
    if clear:
        payload["startfid"] = None
    return clear or ("startfid" in payload and str(payload["startfid"] or "").strip() != str(previous_fid or "").strip())


def resolve_start_anchor(task, active_share_identity, source_listing, prior_anchor=None) -> AnchorDecision:
    """A link change invalidates the physical binding. Retain only a proven logical range."""
    fid = str(value(task, "startfid") or "").strip()
    version = binding_version(task)
    prior = prior_anchor or AnchorDecision("none")
    if not fid and (prior.state == "none" or value(task, "clear_start_anchor") is True or value(task, "startfid_removed") is True):
        return AnchorDecision("none", binding_version=version)

    primary = value(task, "share_identity") or value(task, "shareurl")
    identity = active_share_identity or primary
    digest = anchor_hash(identity, fid) if fid and identity else None
    if (not fid or prior.state == "invalidated" or (primary and identity != primary)
            or (prior.binding_version is not None and prior.binding_version != version)
            or (prior.anchor_fid_hash and digest != prior.anchor_fid_hash)):
        return AnchorDecision("invalidated", pair=prior.pair, binding_version=version, reason="ANCHOR_INVALIDATED")

    rows = listing_rows(source_listing)
    hits = [item for item in rows or () if source_fid(item) == fid]
    if not digest or not hits:
        return AnchorDecision("unresolved", digest, prior.pair, version, "ANCHOR_UNRESOLVED")
    pair = source_pair(hits[0])
    if len(hits) != 1 or not pair or (prior.pair and prior.pair != pair):
        return AnchorDecision("ambiguous", digest, prior.pair, version, "ANCHOR_AMBIGUOUS")
    return AnchorDecision("verified", digest, pair, version)


def anchor_candidates(rows, anchor: AnchorDecision, extra: dict):
    """An inherited range permits only individually numbered files in the same season."""
    if anchor.state == "none":
        return rows
    if anchor.state not in {"verified", "invalidated"} or not anchor.pair:
        return []
    accepted = []
    for row in rows:
        pair = source_pair(row)
        if not pair or not source_fid(row):
            continue
        sn, ep = pair
        if anchor.state == "invalidated" and sn != anchor.pair[0]:
            continue
        floor = episode_floor(extra, sn, anchor)
        if floor and ep >= floor:
            accepted.append(row)
    return accepted
