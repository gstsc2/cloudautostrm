"""TMDB episode orders. Read snapshots, fetch without a transaction, then upsert."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import re
import threading
from typing import Any

from cachetools import TTLCache
import requests
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.tmdb_episode_group_cache import TmdbEpisodeGroupCache as GroupCache

from app.core.outbound import build_proxies
from app.core.subscription_http import safe_fetch
from app.services.outbound_probe_coordinator import (
    CircuitOpenError,
    NeutralProbeError,
    OutboundBusyError,
    outbound_probe_coordinator,
)

logger = logging.getLogger(__name__)

TMDB_API_BASE = "https://api.themoviedb.org/3"
_EPISODE_GROUP_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_EPISODE_GROUP_MAX_DECOMPRESSED_BYTES = 8 * 1024 * 1024
VALID_EPISODE_GROUP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_CACHE_LOCK = threading.Lock()
_CACHE = TTLCache(maxsize=512, ttl=6 * 3600)
LIST_KEY = "__list__"
MODES = ("aired", "dvd", "absolute", "episode_group")


def is_valid_episode_group_id(group_id: str | None) -> bool:
    s = str(group_id or "").strip()
    return bool(isinstance(group_id, str) and s and s.lower() != LIST_KEY and VALID_EPISODE_GROUP_ID_RE.fullmatch(s))


def clear_episode_group_cache_for_tests() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _resolve_engine_id(db: Session | None) -> str:
    if db is None:
        return "none"
    return str(id(db.get_bind()))


def _read_tmdb_key_and_lang(db: Session) -> tuple[bool, str, str]:
    from app.services.tmdb_cache import _get_runtime_tmdb_config

    configured, api_key, language, _poster_lang = _get_runtime_tmdb_config(db)
    return configured, api_key, language or "zh-CN"


def _tmdb_get_json(path: str, *, api_key: str, language: str) -> dict[str, Any]:
    url = f"{TMDB_API_BASE}{path}"
    proxies = build_proxies("tmdb", target_url=url)
    resp = safe_fetch(
        url,
        session=requests,
        params={"api_key": api_key, "language": language},
        proxies=proxies,
        timeout=(8, 15),
        redirects=0,
        max_bytes=_EPISODE_GROUP_MAX_RESPONSE_BYTES,
    )
    if resp.status_code == 404:
        if path.endswith("/episode_groups"):
            return {"results": []}
        raise NeutralProbeError(f"TMDB 分集组不存在（HTTP 404：{path}）", error_class="episode_group_not_found")
    if resp.status_code in (400, 401, 403):
        raise NeutralProbeError(
            f"TMDB 鉴权或参数异常（HTTP {resp.status_code}：{path}）",
            error_class=f"http_{resp.status_code}",
        )
    if resp.status_code >= 400:
        err = RuntimeError(f"TMDB 上游返回 HTTP {resp.status_code}（{path}）")
        setattr(err, "status_code", int(resp.status_code))
        ra = resp.headers.get("Retry-After")
        if ra:
            try:
                setattr(err, "retry_after_seconds", float(ra))
            except (TypeError, ValueError) as exc:
                logger.debug("ignore invalid Retry-After header %r: %s", ra, exc)
        raise err
    data = resp.json()
    return data if isinstance(data, dict) else {}


def convert_episode_group_payload_to_seasons(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """将 TMDB `/3/tv/episode_group/{group_id}` 响应转为标准 `seasons_full` 结构（`season_number = group.order`）。"""
    raw_groups = payload.get("groups") or []
    if not isinstance(raw_groups, list):
        return []
    sorted_groups = sorted((g for g in raw_groups if isinstance(g, dict)), key=lambda g: int(g.get("order") or 0))
    seasons: list[dict[str, Any]] = []
    zero_based = bool(sorted_groups and sorted_groups[0].get("order") == 0)
    for idx, grp in enumerate(sorted_groups, start=1):
        order_raw = grp.get("order")
        season_num = order_raw + int(zero_based) if isinstance(order_raw, int) and order_raw >= 0 else idx
        raw_eps = grp.get("episodes") if isinstance(grp.get("episodes"), list) else []
        norm_eps: list[dict[str, Any]] = []
        for ep_idx, ep in enumerate(raw_eps, start=1):
            if not isinstance(ep, dict):
                continue
            ep_order = ep.get("order")
            ep_num = (int(ep_order) + 1) if isinstance(ep_order, int) and ep_order >= 0 else ep_idx
            norm_eps.append(
                {
                    **{key: ep.get(key) for key in (
                        "id", "overview", "still_path", "vote_average", "vote_count", "runtime",
                        "production_code", "guest_stars", "show_id",
                    )},
                    "episode_number": ep_num,
                    "season_number": season_num,
                    "name": str(ep.get("name") or "").strip(),
                    "air_date": str(ep.get("air_date") or "").strip(),
                    "original_season_number": ep.get("season_number"),
                    "original_episode_number": ep.get("episode_number"),
                }
            )
        if not norm_eps:
            continue
        norm_eps.sort(key=lambda e: e["episode_number"])
        seasons.append(
            {
                "season_number": season_num,
                "name": str(grp.get("name") or f"Season {season_num}").strip(),
                "episode_count": len(norm_eps),
                "air_date": norm_eps[0].get("air_date") or "",
                "episodes": norm_eps,
            }
        )
    return seasons


@dataclass(frozen=True)
class GroupSource:
    bind: Any
    engine_id: str
    api_key: str = field(repr=False)
    language: str = "zh-CN"
    online: bool = True
    page: dict | None = field(default=None, repr=False, compare=False)


def group_source(db: Session | None = None, *, online: bool = True) -> GroupSource:
    from app.db.session import engine

    bind = db.get_bind() if db is not None else engine
    # An existing unit of work (e.g. identification) may own uncommitted
    # changes. Never commit it here. The planner resolves misses after that stage.
    online = online and (db is None or not db.in_transaction())
    with Session(bind) as reader:
        configured, key, lang = _read_tmdb_key_and_lang(reader)
        return GroupSource(bind, _resolve_engine_id(reader), key if configured else "", lang, online)


def _read_cache(src: GroupSource, tid: int, gid: str) -> tuple[str | None, bool]:
    key = (src.engine_id, tid, gid, src.language)
    now = datetime.now(timezone.utc)
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
    if hit and hit[1] > now:
        return hit[0], True
    if src.page is not None:
        return src.page.get((tid, gid)) or src.page.get((0, gid)), False
    if src.bind is None:
        return None, False
    stmt = select(GroupCache.payload_json, GroupCache.expires_at).where(
        GroupCache.group_id == gid, GroupCache.language == src.language,
    )
    # The detail endpoint accepts just the globally unique TMDB group ID.
    if tid or gid == LIST_KEY:
        stmt = stmt.where(GroupCache.tmdb_id == tid if gid == LIST_KEY else GroupCache.tmdb_id.in_([tid, 0]))
    try:
        with Session(src.bind) as reader:
            row = reader.execute(stmt.order_by(GroupCache.fetched_at.desc()).limit(1)).first()
    except SQLAlchemyError as exc:
        logger.warning("Episode group cache read unavailable (%s)", type(exc).__name__)
        return None, False
    if not row or not row.payload_json:
        return None, False
    expires = row.expires_at.replace(tzinfo=timezone.utc)
    if expires > now:
        with _CACHE_LOCK:
            _CACHE[key] = (row.payload_json, expires)
    return row.payload_json, expires > now


def _write_cache(src: GroupSource, tid: int, gid: str, payload: dict) -> None:
    now = datetime.now(timezone.utc)
    expires = now + timedelta(hours=6 if gid == LIST_KEY else 24)
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with _CACHE_LOCK:
        _CACHE[src.engine_id, tid, gid, src.language] = (raw, expires)
    if src.bind is None:
        return
    if not tid and gid != LIST_KEY:
        tid = next((int(ep["show_id"]) for g in payload["groups"] if isinstance(g, dict)
                    for ep in g.get("episodes") or [] if isinstance(ep, dict) and ep.get("show_id")), 0)
    if src.bind.dialect.name == "mysql" and len(raw.encode()) > 65535:
        # Keep MySQL TEXT within its byte limit, including long localized overviews.
        import base64
        import zlib
        raw = json.dumps({"zlib": base64.b64encode(zlib.compress(raw.encode())).decode()})
    values = dict(payload_json=raw, fetched_at=now, expires_at=expires)
    key = dict(tmdb_id=tid, group_id=gid, language=src.language)
    if src.bind.dialect.name == "mysql":
        from sqlalchemy.dialects.mysql import insert
        stmt = insert(GroupCache).values(**key, **values).on_duplicate_key_update(**values)
    else:
        from sqlalchemy.dialects.sqlite import insert
        stmt = insert(GroupCache).values(**key, **values).on_conflict_do_update(index_elements=list(key), set_=values)
    try:
        with Session(src.bind) as writer, writer.begin():
            writer.execute(stmt)
    except SQLAlchemyError as exc:
        logger.warning("Episode group cache write unavailable (%s)", type(exc).__name__)


def _normalize(payload: dict, tid: int, gid: str) -> dict:
    if gid == LIST_KEY:
        if not isinstance(payload.get("results"), list):
            raise ValueError("Invalid episode group list")
        results = []
        for group in payload["results"]:
            if not isinstance(group, dict) or not is_valid_episode_group_id(group.get("id")):
                raise ValueError("Invalid episode group entry")
            results.append({
                "id": str(group["id"]).strip(), "name": str(group.get("name") or "").strip(),
                "type": int(group.get("type") or 0), "episode_count": int(group.get("episode_count") or 0),
                "group_count": int(group.get("group_count") or 0), "description": str(group.get("description") or ""),
            })
        return {"results": results}
    if payload.get("id", gid) != gid:
        raise ValueError("Episode group ID mismatch")
    seasons = convert_episode_group_payload_to_seasons(payload)
    slots = set()
    for season in seasons:
        for ep in season["episodes"]:
            slot = (ep["season_number"], ep["episode_number"])
            if slot in slots or (tid and ep.get("show_id") and int(ep["show_id"]) != tid):
                raise ValueError("Ambiguous or unrelated episode group")
            slots.add(slot)
    if not slots or int(payload.get("episode_count") or len(slots)) != len(slots):
        raise ValueError("Missing or incomplete episode group")
    return {"groups": payload["groups"], "id": gid, "name": payload.get("name"), "type": payload.get("type")}


def _decode(raw: str) -> dict:
    import base64
    import zlib
    data = json.loads(raw)
    if isinstance(data, dict) and "zlib" in data:
        decomp = zlib.decompressobj()
        decompressed = decomp.decompress(base64.b64decode(data["zlib"]), _EPISODE_GROUP_MAX_DECOMPRESSED_BYTES)
        if decomp.unconsumed_tail:
            raise ValueError("Episode group cache payload exceeds decompressed size limit")
        data = json.loads(decompressed)
    if not isinstance(data, dict):
        raise ValueError("Bad cache payload")
    return data


class EpisodeOrderUnavailable(RuntimeError):
    pass


def _load(src: GroupSource, tid: int, gid: str) -> dict:
    import zlib
    raw, fresh = _read_cache(src, tid, gid)
    cached = None
    if raw:
        try:
            cached = _normalize(_decode(raw), tid, gid)
        except (KeyError, ValueError, TypeError, zlib.error) as exc:
            logger.warning("Ignoring invalid cached episode group %s (%s)", gid, type(exc).__name__)
    if fresh and cached:
        return cached
    if not src.online or not src.api_key:
        if cached:
            return cached
        raise EpisodeOrderUnavailable("upstream_unavailable")

    def fetch():
        path = f"/tv/{tid}/episode_groups" if gid == LIST_KEY else f"/tv/episode_group/{gid}"
        return _tmdb_get_json(path, api_key=src.api_key, language=src.language)

    try:
        raw_body = outbound_probe_coordinator.execute(
            domain="tmdb_episode_groups", source_key="tmdb", single_flight=True,
            request_key=f"{src.engine_id}:{tid}:{gid}:{src.language}", fn=fetch,
        )
        # 数据结构规范化放在 execute 之外，防止社区脏分集组 ValueError 误触发全局 TMDB 网络熔断
        payload = _normalize(raw_body, tid, gid)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, NeutralProbeError, CircuitOpenError, OutboundBusyError) as exc:
        if cached:
            return cached
        raise EpisodeOrderUnavailable("upstream_unavailable") from exc
    _write_cache(src, tid, gid, payload)
    return payload


def fetch_tv_episode_groups_with_key(
    *, engine_id: str, tmdb_id: int, api_key: str, language: str = "zh-CN", bind: Any = None,
) -> list[dict[str, Any]]:
    if tmdb_id <= 0 or not api_key and bind is None:
        return []
    return _load(GroupSource(bind, engine_id, api_key, language), int(tmdb_id), LIST_KEY)["results"]


def fetch_tv_episode_groups(db: Session, *, tmdb_id: int) -> list[dict[str, Any]]:
    return _load(group_source(db), int(tmdb_id), LIST_KEY)["results"] if tmdb_id > 0 else []


def fetch_tv_episode_group_seasons(
    db: Session | None = None, *, group_id: str, tmdb_id: int = 0, source: GroupSource | None = None,
) -> list[dict[str, Any]]:
    if not is_valid_episode_group_id(group_id):
        raise ValueError("Invalid TMDB episode_group_id")
    payload = _load(source or group_source(db), int(tmdb_id), group_id.strip())
    return convert_episode_group_payload_to_seasons(payload)


def value(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def parse_work_groups(raw: Any) -> dict:
    work = json.loads(raw) if isinstance(raw, str) and raw else raw or {}
    if not isinstance(work, dict):
        raise ValueError("Expected a TMDB ID to episode order mapping")
    for tid, cfg in work.items():
        if not str(tid).isdigit() or int(tid) < 1 or not isinstance(cfg, dict):
            raise ValueError("Invalid TMDB work")
        validate_order(cfg.get("mode", "episode_group"), cfg.get("group_id"))
        if cfg.get("group_id") and cfg.get("mode", "episode_group") != "episode_group":
            raise ValueError("Conflicting work order and group ID")
    return work


def validate_order(mode, gid):
    if mode not in MODES or ((mode == "episode_group" or gid) and not is_valid_episode_group_id(gid)):
        raise ValueError("Invalid TMDB episode order or group ID")


def choose_episode_order(*, task=None, override=None, tmdb_id=0, path="", global_group_id=None, words=None):
    """A null override inherits. A locked aired override or work entry explicitly resets the order."""
    from app.services.media_parser.words_bridge import extract_embedded_meta_tag

    if override is not None and value(override, "locked", True):
        mode, gid = value(override, "episode_order_mode"), value(override, "episode_group_id")
        if mode or gid:
            return mode or "episode_group", gid, "override"
    work = parse_work_groups(value(task, "work_episode_groups_json")).get(str(tmdb_id))
    if work:
        return work.get("mode", "episode_group"), work.get("group_id"), "work"
    mode = value(task, "episode_order_mode")
    gid = value(task, "tmdb_episode_group_id") or value(task, "episode_group_id")
    if gid or (mode and mode != "aired"):
        return (mode if mode and mode != "aired" else "episode_group"), gid, "task"
    parts = str(path or "").replace("\\", "/").split("/")
    for part in reversed(parts):
        tag = extract_embedded_meta_tag(part)
        if tag and tag.episode_group_id:
            return "episode_group", tag.episode_group_id, "directory"
    if words:
        from app.services.monitor_organize.identify_words import apply_global_identify_words
        outcome = apply_global_identify_words(file_name=parts[-1], parent_dir="/".join(parts[:-1]), rules=words)
        if not tmdb_id or outcome.bound_tmdb_id == int(tmdb_id):
            global_group_id = outcome.episode_group_id or global_group_id
    if global_group_id:
        return "episode_group", global_group_id, "word"
    return "aired", None, "default"


@dataclass(frozen=True)
class EpisodeOrder:
    mode: str = "aired"
    group_id: str | None = None
    seasons_full: list = field(default_factory=list)
    source: str = "default"
    error: str = ""
    notice: str = ""

    def details(self, original: dict | None) -> dict:
        if self.error:
            raise EpisodeOrderUnavailable(self.error)
        if not self.group_id:
            return original or {}
        return dict(original or {}, seasons_full=self.seasons_full, seasons=self.seasons_full,
                    episode_group_id=self.group_id, episode_order_mode=self.mode,
                    number_of_episodes=sum(s["episode_count"] for s in self.seasons_full))

    def slot(self, season, episode, *, pinned=False):
        from app.services.media_parser.season_resolver import convert_absolute_episode

        if self.error or not episode:
            return None
        if self.mode == "aired":
            return season, episode
        sn, ep = int(season if season is not None else 1), int(episode)
        if self.mode == "absolute" and not pinned and sn != 0:
            converted = convert_absolute_episode(self.seasons_full, ep)
            sn, ep = converted or (1, ep)
        if not self.group_id:
            if not self.seasons_full:
                return sn, ep
            return next(((sn, ep) for s in self.seasons_full if s["season_number"] == sn
                         and 0 < ep <= int(s.get("episode_count") or len(s.get("episodes", [])))), None)
        slots = {(s["season_number"], e["episode_number"]): e for s in self.seasons_full for e in s["episodes"]}
        if not pinned and self.mode != "absolute":
            mapped = [pair for pair, e in slots.items()
                      if (e.get("original_season_number"), e.get("original_episode_number")) == (sn, ep)]
            if mapped:
                return mapped[0] if len(mapped) == 1 else None
        return (sn, ep) if (sn, ep) in slots else None


def resolve_episode_order(
    db: Session | None = None, *, tmdb_id: int, task=None, override=None, path="", global_group_id=None,
    words=None, seasons=None, source: GroupSource | None = None, mode=None, group_id=None,
) -> EpisodeOrder:
    if mode == "aired" and not group_id and override is None:
        return EpisodeOrder(source="task")
    if mode or group_id:
        task = {"episode_order_mode": mode, "tmdb_episode_group_id": group_id}
    try:
        mode, gid, origin = choose_episode_order(task=task, override=override, tmdb_id=tmdb_id,
                                                path=path, global_group_id=global_group_id, words=words)
        validate_order(mode, gid)
    except (TypeError, ValueError):
        return EpisodeOrder(error="needs_confirm: invalid episode order")
    if mode == "aired":
        return EpisodeOrder(source=origin)
    if not tmdb_id:
        return EpisodeOrder(mode, gid, source=origin, error="needs_confirm: missing TMDB ID")
    try:
        src = source or group_source(db)
        if mode in ("dvd", "absolute"):
            groups = _load(src, int(tmdb_id), LIST_KEY)["results"]
            kind = 3 if mode == "dvd" else 2
            gid = next((g["id"] for g in groups if g["type"] == kind and g["episode_count"] > 0), None)
            if not gid and mode == "dvd":
                logger.info("TMDB %s has no DVD order, using aired order", tmdb_id)
                return EpisodeOrder(source=origin, notice="TMDB 无 DVD 剧集组，使用播出顺序")
            if not gid:
                return EpisodeOrder(mode, None, seasons or [], origin)
        rows = fetch_tv_episode_group_seasons(group_id=gid, tmdb_id=tmdb_id, source=src)
        if rows:
            return EpisodeOrder(mode, gid, rows, origin)
    except (OSError, RuntimeError, ValueError) as exc:
        logger.info("Episode order unavailable tmdb=%s (%s)", tmdb_id, type(exc).__name__)
    return EpisodeOrder(mode, gid, source=origin, error="upstream_unavailable")


def prepare_override_orders(db, task, items, changes):
    """Resolve a complete batch before modifying any locked rows."""
    from app.models.monitor_organize import MonitorOrganizeOverride
    from app.services.monitor_organize.identify_words import get_global_identify_words

    prior = {row.fid: row for row in db.scalars(select(MonitorOrganizeOverride).where(
        MonitorOrganizeOverride.task_id == task.id, MonitorOrganizeOverride.locked.is_(True),
        MonitorOrganizeOverride.fid.in_([item.fid for item in items]),
    ))}
    words = get_global_identify_words(db)
    pending = {}
    result = {}
    for item in items:
        result[item.id] = EpisodeOrder()
        if changes.get("skip") or (changes.get("media_type") or item.media_type) != "tv":
            continue
        tid = changes.get("tmdb_id", item.tmdb_id)
        current = prior.get(item.fid)
        if tid != item.tmdb_id or {"episode_order_mode", "episode_group_id"}.intersection(changes):
            current = changes
        mode, gid, _ = choose_episode_order(task=task, override=current, tmdb_id=tid,
                                             path=item.origin_path, words=words)
        if mode != "aired":
            pending.setdefault((tid, mode, gid), []).append(item.id)
    if pending:
        finish_read(db)
        src = group_source(db)
        for (tid, mode, gid), ids in pending.items():
            order = resolve_episode_order(tmdb_id=tid, mode=mode, group_id=gid, source=src)
            result.update(dict.fromkeys(ids, order))
    return result


def finish_read(db):
    """End a read stage only at explicit service transaction boundaries."""
    from sqlalchemy.orm import SessionTransactionOrigin
    transaction = db.get_transaction()
    if (transaction is not None and transaction.origin == SessionTransactionOrigin.AUTOBEGIN
            and not (db.new or db.dirty or db.deleted or db.in_nested_transaction())):
        db.commit()


def apply_override_order(order, item, override, fields, details, record):
    if not order or item.media_type != "tv" or override.skip:
        return ""
    if order.error:
        # No coordinates were confirmed when a group-only rematch timed out.
        if "episode" not in fields and fields.intersection({"episode_group_id", "episode_order_mode"}):
            override.season = override.episode = None
        return order.error
    if order.mode != "aired":
        if order.mode == "absolute" and not order.group_id:
            order = EpisodeOrder("absolute", seasons_full=(details or {}).get("seasons") or [])
        pinned = "episode" in fields or not fields.intersection({"episode_order_mode", "episode_group_id", "tmdb_id"})
        season, episode = item.season, item.episode
        if not pinned:
            from app.services.monitor_organize.identify import parse_media_name
            parsed = parse_media_name(item.origin_name)
            season, episode = parsed.season or season, parsed.episode or episode
        slot = order.slot(season, episode, pinned=pinned)
        if not slot:
            return "needs_confirm: unmatched group episode"
        item.season, item.episode = override.season, override.episode = slot
    if record is not None:
        try:
            meta = json.loads(record.identified_json or "{}")
        except ValueError as exc:
            logger.debug("Invalid previous episode metadata: %s", exc)
            meta = {}
        record.identified_json = json.dumps({**(meta or {}), "episode_group_id": order.group_id,
            "episode_order_mode": order.mode, "tmdb_id": item.tmdb_id, "season": item.season, "episode": item.episode})
    return ""


def task_order_snapshot(task):
    return {k: value(task, k) for k in ("episode_order_mode", "tmdb_episode_group_id", "work_episode_groups_json")}


def runtime_task_order(data):
    """The executor's legacy task snapshot only carries task_uid."""
    if data.get("episode_order_mode") or data.get("tmdb_episode_group_id") or not data.get("task_uid"):
        return data
    from app.db.session import session_scope
    from app.models.task import Task
    with session_scope() as db:
        row = db.execute(select(Task.episode_order_mode, Task.tmdb_episode_group_id).where(
            Task.task_uid == data["task_uid"])).mappings().first()
    return dict(row or {})


def ordered_filename(order, origin, target, parent=""):
    """Map the source slot once. Render against the destination coordinate."""
    from app.services.media_parser import parse_media_path
    if order.error:
        raise EpisodeOrderUnavailable(order.error)
    if order.mode == "aired":
        return target
    parsed = parse_media_path(origin, parent_dir=parent)
    if order.group_id and order.seasons_full:
        m_tgt = re.search(r"(?i)S(\d{1,3})[ ._-]*E(\d{1,5})", str(target or ""))
        if m_tgt:
            t_slot = (int(m_tgt.group(1)), int(m_tgt.group(2)))
            slots = {
                (s["season_number"], e["episode_number"]): e
                for s in order.seasons_full
                for e in (s.get("episodes") or [])
            }
            if t_slot in slots:
                orig_pair = (int(parsed.season if parsed.season is not None else 1), int(parsed.ep_start or 0))
                air_date = str(slots[t_slot].get("air_date") or "").strip()
                origin_norm_dates = {
                    f"{dm.group(1)}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
                    for dm in re.finditer(r"(?<!\d)(20\d{2})[._-]?(\d{1,2})[._-](\d{1,2})(?!\d)", str(origin or ""))
                }
                if (bool(air_date) and air_date in origin_norm_dates) or not parsed.ep_start or t_slot != orig_pair:
                    return target
    slot = order.slot(parsed.season, parsed.ep_start)
    if not slot or parsed.ep_end and parsed.ep_end != parsed.ep_start:
        raise EpisodeOrderUnavailable("needs_confirm: unmatched group episode")
    sn, ep = slot
    token = f"S{sn:02d}E{ep:02d}"
    mapped, count = re.subn(r"(?i)S\d{1,3}[ ._-]*E\d{1,5}", token, target, count=1)
    if count:
        return mapped
    if (parsed.season or 1, parsed.ep_start) == slot:
        return target
    raise EpisodeOrderUnavailable("needs_confirm: missing season/episode token")


def ordered_tasks_out(db, outputs):
    """One query for a page, independent orders even when tasks share a TMDB ID."""
    from app.models.task import Task
    from app.services.drama_update_progress import (
        _progress_orders, apply_library_fallback, build_drama_update_progress,
        resolve_tasks_library_progress_batch, series_coverage_complete,
    )
    from app.services.task_drama_ops import load_savepath_snapshot_map
    from app.services.task_savepath_snapshot import matching_snapshot

    if not outputs:
        return []
    rows = db.execute(select(Task.id, Task.task_uid, Task.task_type, Task.taskname, Task.savepath,
                             Task.tmdb_media_type, Task.tmdb_id, Task.episode_order_mode, Task.account_name,
                             Task.tmdb_episode_group_id).where(Task.id.in_([x.id for x in outputs])))
    by_id = {r.id: r for r in rows}
    orders = _progress_orders(db, [r for r in by_id.values() if r.task_type == "drama"])
    grouped = [r for r in by_id.values() if r.id in orders]
    snaps = load_savepath_snapshot_map(db, grouped) if grouped else {}
    libraries = resolve_tasks_library_progress_batch(
        db, [r for r in grouped if orders[r.id].group_id and not orders[r.id].error],
        extra_by_task_id={out.id: out.extra or {} for out in outputs}, orders=orders,
    )
    result = []
    for out in outputs:
        data = out.model_dump()
        row = by_id.get(out.id)
        if row:
            data.update(episode_order_mode=row.episode_order_mode, tmdb_episode_group_id=row.tmdb_episode_group_id)
            if row.id in orders:
                order = orders[row.id]
                if order.error or order.group_id:
                    details = None if order.error else order.details(None)
                    snapshot = matching_snapshot(row, snaps.get(row.task_uid))
                    library = libraries.get(row.id, {})
                    progress = apply_library_fallback(
                        build_drama_update_progress(tmdb_details=details, snapshot=snapshot),
                        library=library,
                        library_episode_numbers=library.get("saved_episode_numbers"),
                        library_season_episodes=library.get("saved_season_episodes"),
                    )
                    if not library.get("slots_verified"):
                        progress.slots_verified = False
                    data["drama_update_progress"] = progress
                    if order.error:
                        progress.reason = order.error
                    ended = bool(data.get("tmdb_is_ended") or (data.get("extra") or {}).get("ended"))
                    data["subscription_completed"] = bool(ended and not order.error and series_coverage_complete(
                        progress, details=details, snapshot=snapshot, library=library, extra=data.get("extra") or {},
                    ))
        result.append(data)
    return result


class DramaOrders:
    """Execution-local lookup. Resolve directory and word bindings per source path."""

    def __init__(self, task, *, words=None, seasons=None, source=None, config=None):
        self.tid = int(value(task, "tmdb_id") or 0) if value(task, "tmdb_media_type") == "tv" else 0
        self.task = task_order_snapshot(config if config is not None else task)
        self.path = "/".join(str(value(task, k) or "") for k in ("savepath", "taskname"))
        self.words = words
        self.seasons = seasons
        self.source = source
        self.cache = {}

    def for_path(self, path):
        if not self.tid:
            return EpisodeOrder()
        mode, gid, _ = choose_episode_order(task=self.task, tmdb_id=self.tid, path=f"{self.path}/{path}", words=self.words)
        key = mode, gid
        if key not in self.cache:
            self.cache[key] = resolve_episode_order(tmdb_id=self.tid, mode=mode, group_id=gid,
                                                     seasons=self.seasons, source=self.source)
        return self.cache[key]


def manual_orders(db, payload, items):
    """Snapshot monitor associations before any per-work group lookup."""
    from app.models.execution_logs_v2 import TaskExecutionFile
    from app.models.task import Task
    from app.models.monitor_organize import MonitorOrganizeTask
    from app.models.monitor_organize_run import MonitorOrganizePlanItem as Item, MonitorOrganizeRun as Run
    from app.services.monitor_organize.identify_words import get_global_identify_words

    words = get_global_identify_words(db)
    choices = []
    explicit = payload.get("episode_order_mode") or payload.get("tmdb_episode_group_id") or payload.get("episode_group_id")
    for raw in items:
        path = raw.get("path") or raw.get("origin_path") or ""
        record_id = str(raw.get("record_id") or "")
        task, ov, tid = payload, None, payload.get("tmdb_id")
        if re.fullmatch(r"plan:[0-9]+", record_id):
            item = db.get(Item, int(record_id[5:]))
            if item:
                run = db.get(Run, item.run_id)
                monitor = db.get(MonitorOrganizeTask, run.task_id) if run else None
                if monitor and not explicit:
                    task = monitor
                    ov = next((o for o in monitor.overrides if o.locked and o.fid == item.fid
                               and (not tid or o.tmdb_id in (None, tid))), None)
                tid = tid or value(ov, "tmdb_id") or item.tmdb_id
        elif re.fullmatch(r"drama:[0-9]+", record_id):
            item = db.get(TaskExecutionFile, int(record_id[6:]))
            drama = db.get(Task, item.task_id) if item else None
            if drama and (not tid or tid == drama.tmdb_id):
                tid = tid or drama.tmdb_id
                if not explicit:
                    task = drama
        if explicit and payload.get("episode_order_mode") == "aired":
            choices.append((tid, "aired", None))
            continue
        mode, gid, _ = choose_episode_order(task=task, override=ov, tmdb_id=tid, path=path, words=words)
        choices.append((tid, mode, gid))
    if not any(mode != "aired" for _, mode, _ in choices):
        return [EpisodeOrder()] * len(items)
    finish_read(db)
    src = group_source(db)
    orders = {}
    for tid, mode, gid in set(choices):
        seasons = None
        if mode == "absolute" and tid:
            from app.models.tmdb_media_cache import TMDBMediaCache as Media
            with Session(src.bind) as reader:
                raw = reader.scalar(select(Media.payload_json).where(Media.tmdb_id == tid, Media.media_type == "tv")
                                    .order_by(Media.updated_at.desc()).limit(1))
            if raw:
                detail = json.loads(raw)
                seasons = detail.get("seasons_full") or detail.get("seasons")
        orders[tid, mode, gid] = resolve_episode_order(tmdb_id=tid, mode=mode, group_id=gid, source=src, seasons=seasons)
    return [orders[key] for key in choices]


def checked_manual_orders(db, payload, rows):
    """Lock the original monitor scope before any manual TV override is written."""
    from app.core.errors import bad_request
    from app.models.monitor_organize import MonitorOrganizeTask
    from app.models.monitor_organize_run import MonitorOrganizePlanItem as Item, MonitorOrganizeRun as Run
    from .execution_boundary import check_override_scope

    explicit = payload.get("episode_order_mode") or payload.get("tmdb_episode_group_id") or payload.get("episode_group_id")
    if not explicit and not payload.get("tmdb_id"):
        return []
    checked = []
    for row in rows:
        key = str(row.get("record_id") or "")
        if not re.fullmatch("plan:[0-9]+", key) or row.get("media_type") != "tv":
            continue
        item = db.get(Item, int(key[5:]))
        run = db.get(Run, item.run_id) if item else None
        task = db.get(MonitorOrganizeTask, run.task_id) if run else None
        if not task:
            raise bad_request("MONITOR_SOURCE_PATH", "原整理计划不存在，请重新生成计划")
        check_override_scope(db, task, run, item)
        if item.fid and (not row.get("fid") or item.fid == row["fid"]):
            checked.append((row, item, run, explicit))
    return checked


def persist_manual_orders(db, payload, results):
    from app.models.monitor_organize import MonitorOrganizeOverride

    for row, item, run, explicit in checked_manual_orders(db, payload, results):
        if row.get("status") != "success" and not (row.get("status") == "skipped" and
                row.get("origin_path") == row.get("target_path") and not row.get("excluded") and not row.get("needs_confirm")):
            continue
        ov = db.scalar(select(MonitorOrganizeOverride).filter_by(task_id=run.task_id, fid=item.fid))
        if not explicit and ov and ov.locked and ov.tmdb_id in (None, payload.get("tmdb_id")):
            continue
        if ov is None:
            ov = MonitorOrganizeOverride(task_id=run.task_id, fid=item.fid, file_record_id=item.file_record_id,
                                         origin_name=item.origin_name)
            db.add(ov)
        ov.locked, ov.skip, ov.media_type = True, False, "tv"
        ov.tmdb_id, ov.title = payload.get("tmdb_id") or item.tmdb_id, row.get("title")
        ov.season, ov.episode = row.get("season"), row.get("episode")
        ov.episode_order_mode = payload.get("episode_order_mode") or row.get("episode_order_mode")
        ov.episode_group_id = row.get("episode_group_id") if ov.episode_order_mode == "episode_group" else None


def _metadata(item):
    try:
        parsed = json.loads(value(item, "metadata_json") or "{}")
    except (ValueError, TypeError) as exc:
        logger.debug("Invalid STRM binding: %s", exc)
        parsed = {}
    return parsed if isinstance(parsed, dict) else {}


def scrape_bindings(db, items, words, *, root=""):
    """Prefer the precise file association. Never bind a show solely by its TMDB ID."""
    from app.models.task import Task
    from app.models.monitor_file_record import MonitorFileRecord as Record
    from app.models.monitor_organize import MonitorOrganizeOverride as Override

    fids = list({value(x, "source_fid") for x in items if value(x, "source_fid")})
    by_fid = {}
    for offset in range(0, len(fids), 500):
        stmt = select(Record.fid, Record.identified_json, Override.tmdb_id, Override.episode_order_mode,
                      Override.episode_group_id).outerjoin(Override, (Override.file_record_id == Record.id)
                      & Override.locked.is_(True)).where(Record.fid.in_(fids[offset:offset + 500]))
        for row in db.execute(stmt):
            meta = _metadata({"metadata_json": row.identified_json})
            if row.episode_order_mode or row.episode_group_id:
                meta = dict(meta, locked=True, tmdb_id=row.tmdb_id or meta.get("tmdb_id"), episode_order_mode=row.episode_order_mode,
                            episode_group_id=row.episode_group_id)
            if meta.get("episode_group_id") or row.episode_order_mode:
                by_fid.setdefault(row.fid, []).append(meta)

    tasks = db.execute(select(Task.tmdb_id, Task.savepath, Task.episode_order_mode, Task.tmdb_episode_group_id)
                       .where(Task.tmdb_media_type == "tv", Task.episode_order_mode != "aired")).all()
    result = {}
    prefix = str(root).replace("\\", "/").strip("/")
    for item in items:
        if value(item, "media_type") == "movie":
            continue
        path = f"/{prefix}/" + str(value(item, "rel_path") or "").replace("\\", "/").strip("/")
        tid = value(item, "tmdb_id")
        matches = [r for r in by_fid.get(value(item, "source_fid"), []) if not tid or r.get("tmdb_id") in (None, tid, str(tid))]
        meta = _metadata(item)
        gid = value(item, "episode_group_id") or value(item, "tmdb_episode_group_id")
        config = {"episode_group_id": gid} if gid else meta
        if len(matches) == 1:
            config = matches[0]
        elif not gid:
            candidates = [r for r in tasks if (not tid or tid == r.tmdb_id) and r.savepath.strip("/")
                          and f"/{r.savepath.strip('/')}/" in path]
            if len(candidates) == 1:
                config = candidates[0]._asdict()
        tid = tid or config.get("tmdb_id")
        override = config if config.get("locked") else None
        mode, gid, _ = choose_episode_order(task=config, override=override, tmdb_id=tid, path=path, words=words)
        if mode != "aired" or override:
            result[value(item, "id")] = (tid, mode, gid)
    return result


def episode_details(item, details, *, order=None, source=None, path=""):
    """Select the already-renamed slot. Do not map original coordinates a second time."""
    if order is None:
        meta = _metadata(item)
        gid = value(item, "episode_group_id") or value(item, "tmdb_episode_group_id") or details.get("episode_group_id")
        if gid:
            meta = dict(episode_group_id=gid)
        if details.get("episode_group_id") == gid and gid and details.get("seasons_full"):
            order = EpisodeOrder("episode_group", gid, details["seasons_full"])
        else:
            order = resolve_episode_order(tmdb_id=value(item, "tmdb_id") or details.get("id"), task=meta,
                                          path=path or value(item, "rel_path"), source=source)
    mapped = order.details(details)
    if order.group_id:
        slot = order.slot(value(item, "season"), value(item, "episode"), pinned=True)
        if not slot:
            raise EpisodeOrderUnavailable("needs_confirm: unmatched group episode")
        # A period label in a variety filename must not redirect thumb/plot lookup.
        season = next(s for s in order.seasons_full if s["season_number"] == slot[0])
        ep = next(e for e in season["episodes"] if e["episode_number"] == slot[1])
        tid = details.get("id") or value(item, "tmdb_id")
        if tid and ep.get("show_id") and int(ep["show_id"]) != int(tid):
            raise EpisodeOrderUnavailable("needs_confirm: episode group belongs to another show")
        mapped["seasons_full"] = [dict(season, episodes=[ep])]
    return mapped


def ordered_work_group(group, *, orders, process, **kwargs):
    """Keep shared show cache pristine even when two files use different orders."""
    from dataclasses import replace
    from app.services.strm_scrape.batch_engine import ScrapeItemOutcome

    if not any(it.id in orders for it in group.items):
        return process(group, **kwargs)
    result = {"outcomes": [], "cache_hits": 0, "api_calls": 0, "stopped": False}
    for it in group.items:
        order = orders.get(it.id)
        options = dict(kwargs)
        if order:
            if order.error or order.group_id and not order.slot(it.season, it.episode, pinned=True):
                result["outcomes"].append(ScrapeItemOutcome(item_id=it.id, rel_path=it.rel_path, outcome="failed",
                    status="failed", error=order.error or "needs_confirm: unmatched group episode"))
                continue

            def get_detail(db, *, media_type, tmdb_id):
                cfg, details, uw, ew, row = kwargs["get_detail_fn"](db, media_type=media_type, tmdb_id=tmdb_id)
                if media_type == "tv" and details:
                    details = episode_details(it, details, order=order)
                return cfg, details, uw, ew, row

            options.update(get_detail_fn=get_detail, detail_mem_cache={})
        try:
            part = process(replace(group, items=[it]), **options)
        except EpisodeOrderUnavailable as exc:
            result["outcomes"].append(ScrapeItemOutcome(item_id=it.id, rel_path=it.rel_path, outcome="failed",
                status="failed", error=str(exc)))
            continue
        for outcome in part["outcomes"]:
            if order and order.group_id and outcome.metadata_json:
                outcome.metadata_json = json.dumps(dict(json.loads(outcome.metadata_json), episode_group_id=order.group_id))
            result["outcomes"].append(outcome)
        for counter in ("cache_hits", "api_calls"):
            result[counter] += part[counter]
        if part["stopped"]:
            result["stopped"] = True
            break
    return result


def load_scrape_orders(db, bindings):
    if not bindings:
        return {}
    finish_read(db)
    src = group_source(db)
    resolved = {}
    for tid, mode, gid in set(bindings.values()):
        if not tid and mode == "episode_group" and is_valid_episode_group_id(gid):
            # The scraper can discover the show's ID later, during identification.
            try:
                seasons = fetch_tv_episode_group_seasons(group_id=gid, source=src)
                order = EpisodeOrder(mode, gid, seasons)
            except EpisodeOrderUnavailable as exc:
                order = EpisodeOrder(mode, gid, error=str(exc))
        else:
            order = resolve_episode_order(tmdb_id=tid, mode=mode, group_id=gid, source=src)
        resolved[tid, mode, gid] = order
    return {k: resolved[v] for k, v in bindings.items()}


def run_ordered_post_actions(db, *, task, run, items, log, actions, pipeline, context, checkpoints=None):
    import inspect

    kwargs = dict(task=task, run=run, items=items, log=log)
    if checkpoints and "checkpoints" in inspect.signature(pipeline).parameters:
        kwargs["checkpoints"] = checkpoints
    bound = [it for it in items if getattr(it, "episode_group_id", None) and it.status == "applied"]
    if "nfo" in actions and bound:
        def write_ordered():
            return _write_ordered_nfo(db, task, items, bound, context, log)

        if run is None and actions == ["nfo"]:
            result = write_ordered()
            return {"nfo": result, "ok": result["ok"]}
        kwargs["ordered_nfo"] = write_ordered
    return pipeline(db, **kwargs)


def _write_ordered_nfo(db, task, items, bound, context, log):
    """只在轮到 NFO 步骤时解析剧集组，已写完的批次无需重复取数。"""
    from app.services.media_post import nfo
    from app.services.strm_scrape.scraper import resolve_strm_root
    from app.services.tmdb_cache import get_tmdb_detail_cached

    local, account = context.is_local, context.source.account_name
    root = None if local else resolve_strm_root(db)
    other = [it for it in items if it not in bound]
    stats = dict(written=0, skipped=0, unchanged=0, failed=0, images_downloaded=0)
    if other:
        stats.update(nfo.write_nfo_for_items(db, other, log=log, target_root=task.target_root,
                                            account_name=account, is_local=local))
    written, shows, orders = set(), {}, {}
    source = group_source(db, online=False)
    for it in bound:
        try:
            tid = int(it.tmdb_id)
            if tid not in shows:
                shows[tid] = get_tmdb_detail_cached(db, media_type="tv", tmdb_id=tid)[1] or {"name": it.title}
            # Already fetched during planning. On eviction the next scan can retry.
            key = (tid, it.episode_group_id)
            if key not in orders:
                orders[key] = resolve_episode_order(tmdb_id=tid, group_id=it.episode_group_id, source=source)
            details = episode_details(it, shows[tid], order=orders[key])
            target = it.target_dir or ""
            if local:
                from pathlib import Path
                base = Path(context.plan_config.apply_root).resolve()
                directory = (base / target).resolve()
                if directory != base and base not in directory.parents:
                    raise ValueError("Invalid episode target")
                local_dir = nfo._safe_local_dir(str(directory))
                rel = None
                if not local_dir:
                    raise ValueError("Invalid local directory")
            else:
                local_dir = None
                rel = nfo.resolve_strm_rel_dir(root, target, task.target_root, account_name=account)
                if rel is None:
                    raise ValueError("Invalid STRM directory")
            nfo._write_nfo_for_single_item(
                it, details=details, media_type="tv", tmdb_id=tid, is_local=local, local_dir=local_dir,
                root=root, rel_dir=rel, target_dir=target, target_name=it.target_name,
                download_images=True, written_tvshow=written, stats=stats, log=log)
        except (OSError, ValueError, RuntimeError, SQLAlchemyError) as exc:
            stats["failed"] += 1
            log.append(f"剧集组 NFO 写入失败 {it.target_name}: {type(exc).__name__}")
    stats["ok"] = not stats["failed"]
    return stats


def record_order_fields(db, items, runs, tasks):
    """Expose the current work or locked selection without fetching TMDB for a history page."""
    from app.models.monitor_organize import MonitorOrganizeOverride as Override
    from app.services.monitor_organize.identify_words import get_global_identify_words

    tv = [item for item in items if item.media_type == "tv" and item.run_id in runs]
    if not tv:
        return {}
    words = get_global_identify_words(db)
    locked = {}
    for start in range(0, len(tv), 500):
        fids = [item.fid for item in tv[start:start + 500]]
        for ov in db.scalars(select(Override).where(Override.locked.is_(True), Override.fid.in_(fids))):
            locked[ov.task_id, ov.fid] = ov
    result = {}
    for item in tv:
        task_id = runs[item.run_id].task_id
        ov = locked.get((task_id, item.fid))
        mode, gid, source = choose_episode_order(task=tasks.get(task_id), override=ov,
            tmdb_id=value(ov, "tmdb_id") or item.tmdb_id, path=item.origin_path, words=words)
        result[item.id] = dict(episode_order_mode=mode, episode_group_id=gid, episode_order_source=source)
    return result
