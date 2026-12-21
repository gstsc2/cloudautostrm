"""v3.1.0 (Batch 3 · B-1): AI+TMDB 二次实证本地别名自学习词典（零 DB 迁移，五道防投毒铁闸）。

铁闸摘要（ALIAS-INV-1 ~ ALIAS-INV-3 & [P0-4] / [P1-4]）：
1. 仅限生产确认链路（persist_learned=True）且 stage=="ai"、needs_confirm==False、tmdb_id 有效、
   ai_verified_tmdb_score >= 0.78（输入带精确年份放宽至 0.72）、confidence >= max(min_conf, 0.82)；
2. 提取词干前先剥离目录尾 `Season xx / Sxx / 第x季`，准入遵循 [P1-4]：
   `cjk_cnt >= 2` 或 `(cjk_cnt == 1 and len(key) >= 2)` 或 `(cjk_cnt == 0 and len(key) >= 3 且非纯数字/技术词)`；
3. 同名异年/跨 tmdb_id 冲突置 `ambiguous=True`，无年份输入严禁盲绑；
4. 读命中仅更新内存统计并 `>=60s` 节流异步刷盘，GET 100% 零写库；
5. 一键升格 `tmdb_bind` 对纯 ASCII 自动包 `(?<![A-Za-z0-9])...(?![A-Za-z0-9])` 防 `EVA` 误锁 `Geneva`；
   删除禁学记墓碑并联动批量清 `identify_cache`；人工重匹配联动纠偏并清缓存。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
import re
import threading
import time
from typing import Any, Iterable
import uuid

from sqlalchemy.orm import Session

from app.db.session import after_session_commit, isolated_short_session, sqlite_session_holds_write_lock, worker_read_session
from app.services.media_parser import is_no_vote_collection_dir, parse_media_path
from app.services.media_parser._dirty_dict import DIRTY_CJK_NOISE_TOKENS
from app.services.media_parser.info_path import is_structural_or_library_dir, parse_dir_title
from app.services.media_parser.normalizers import (
    extract_homophone_dir_hint,
    normalize_title_key,
    strip_collection_dir_suffix,
)
from app.services.media_parser.types import STOP_ROOT_DIRS, TRANSPARENT_WRAPPER_DIRS, strip_known_media_ext
from app.services.monitor_organize import identify_cache, identify_words
from app.services.system_config_store import read_config_raw, write_config_raw

logger = logging.getLogger(__name__)

LEARNED_TITLE_ALIASES_KEY = "learned_title_aliases"
MAX_LEARNED_ALIAS_ITEMS = 1000
MAX_BLOCKED_ALIAS_KEYS = 200
_HITS_FLUSH_INTERVAL_S = 60.0

_RE_CJK = re.compile(r"[\u4e00-\u9fff]")
_RE_TRAILING_SEASON = re.compile(
    r"(?:[\s._\-/]+(?:season[\s._\-]*0*\d{1,2}|s0*\d{1,2}|第\s*[0-9一二两三四五六七八九十百]{1,4}\s*季)"
    r"|第\s*[0-9一二两三四五六七八九十百]{1,4}\s*季)\s*$",
    re.I,
)
_RE_EP_OR_DATE_RESIDUE = re.compile(
    r"(?:第\s*\d+\s*[集话話期]|(?<![a-z])s\d{1,2}e\d{1,4}|(?<![a-z])ep?\d{1,4}|(?:19|20)\d{6})",
    re.I,
)
_RE_PURE_SEASON_KEY = re.compile(r"^(?:season\d{1,2}|s\d{1,2}|第[0-9一二两三四五六七八九十百]{1,4}季)$", re.I)
_RE_GENERIC_SHARE_OR_COLLECTION_DIR = re.compile(
    r"(?:的分享|分享目录|资源合集|作品合集|合集|整理目录|下载目录|网盘资源|网盘分享)$",
    re.I,
)

_GENERIC_BLACKLIST: frozenset[str] = (
    STOP_ROOT_DIRS
    | TRANSPARENT_WRAPPER_DIRS
    | DIRTY_CJK_NOISE_TOKENS
    | frozenset(
        {
            "电影", "电视剧", "国产剧", "短剧", "动漫", "国漫", "综艺", "韩综", "纪录片",
            "合集", "全集", "正片", "花絮", "特辑", "未删减", "高清版", "完结", "新番", "剧场版",
            "预告", "预告片", "彩蛋", "特典", "番外", "特别篇", "总集篇", "中字", "中文字幕",
            "4k", "8k", "uhd", "hdr", "hdr10", "hdr10+", "dv", "dovi", "dolby", "sdr", "hlg",
            "bluray", "bdrip", "webrip", "webdl", "hdtv", "remux", "hevc", "avc", "x264", "x265",
            "h264", "h265", "av1", "10bit", "8bit", "aac", "ac3", "dts", "flac", "atmos", "max", "hq",
            "chs", "cht", "big5", "sub", "subs", "complete", "season", "full", "mp4", "mkv", "avi",
        }
    )
)

_CACHE_LOCK = threading.Lock()
# engine_id -> {"store": dict, "by_key": dict[str, list[dict]], "dirty": bool, "engine_bind": Any, "last_flush": float, "flushing": bool}
_ENGINE_CACHES: dict[str, dict[str, Any]] = {}


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_store() -> dict[str, Any]:
    return {
        "auto_learn_enabled": True,
        "total_saved_ai_calls": 0,
        "items": [],
        "blocked_keys": [],
    }


def _strip_trailing_season(text: str) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    prev = None
    while s and s != prev:
        prev = s
        s = _RE_TRAILING_SEASON.sub("", s).strip(" ._-/")
    return s


def _is_generic_share_or_collection_name(raw_name: str) -> bool:
    s = str(raw_name or "").strip()
    if not s:
        return True
    if is_structural_or_library_dir(s) or is_no_vote_collection_dir(s):
        return True
    if _RE_GENERIC_SHARE_OR_COLLECTION_DIR.search(s):
        return True
    return False


def build_safe_tmdb_bind_pattern(raw_pat: str) -> str:
    """将用户/自动沉淀的识别词转为安全正则（纯 ASCII 自动包单词边界防 EVA 误锁 Geneva）。"""
    clean = str(raw_pat or "").strip()
    if not clean:
        return ""
    escaped = re.escape(clean)
    return f"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])" if clean.isascii() else escaped


def derive_safe_identify_word_pattern(
    raw_pat: str | None,
    *,
    file_name: str = "",
    origin_path: str = "",
) -> str:
    """推导安全的全局识别词原始词干：显式填写直接采用；留空时仅允许非泛化片名/非泛化父目录，严禁把 Season 2/分享目录写进全局规则。"""
    explicit = str(raw_pat or "").strip()
    if explicit:
        return explicit
    candidates: list[str] = []
    if file_name:
        parsed_fn = parse_media_path(str(file_name), parent_dir="", treat_as_path=False)
        if parsed_fn.clean_title:
            candidates.append(str(parsed_fn.clean_title).strip())
        stem = strip_known_media_ext(os.path.basename(str(file_name))).strip()
        if stem:
            candidates.append(stem)
    if origin_path:
        segs = [s.strip() for s in str(origin_path).replace("\\", "/").strip("/").split("/") if s.strip()]
        if len(segs) >= 2:
            parent_leaf = segs[-2]
            if not _is_generic_share_or_collection_name(parent_leaf):
                candidates.append(parent_leaf)
    for cand in candidates:
        if _is_generic_share_or_collection_name(cand):
            continue
        ok, _k = can_learn_alias_key(cand)
        if ok:
            return cand
    return ""


def upsert_global_tmdb_bind_word(
    db: Session,
    *,
    raw_pat: str,
    tmdb_id: int,
    media_type: str = "tv",
    season: int | None = None,
    episode_group_id: str | None = None,
    note: str = "",
) -> str | None:
    """写入或更新全局 `tmdb_bind` 识别词（同 pattern 异 tmdb_id 原地更新，严禁静默跳过旧错绑）。"""
    pattern = build_safe_tmdb_bind_pattern(raw_pat)
    if not pattern or int(tmdb_id or 0) <= 0:
        return None
    existing = identify_words.get_global_identify_words(db)
    eff_mt = media_type if media_type in ("movie", "tv", "auto") else "tv"
    new_rule: dict[str, Any] = {
        "enabled": True,
        "rule_type": "tmdb_bind",
        "pattern": pattern,
        "replacement": "",
        "tmdb_id": int(tmdb_id),
        "media_type": eff_mt,
        "season": int(season) if (season is not None and eff_mt != "movie") else None,
        "episode_offset": 0,
        "note": note or f"沉淀→TMDB:{int(tmdb_id)}",
    }
    if episode_group_id is not None:
        new_rule["episode_group_id"] = episode_group_id

    updated = False
    for idx, r in enumerate(existing):
        if r.get("rule_type") == "tmdb_bind" and str(r.get("pattern") or "") == pattern:
            same_mt = str(r.get("media_type") or "tv") == eff_mt or eff_mt == "auto" or str(r.get("media_type") or "") == "auto"
            if same_mt:
                merged = dict(r)
                merged.update(new_rule)
                existing[idx] = merged
                updated = True
                break
    if not updated:
        existing.append(new_rule)
    identify_words.save_global_identify_words(db, existing)
    return pattern


def can_learn_alias_key(
    raw_alias: str,
    *,
    canonical_titles: Iterable[str] = (),
) -> tuple[bool, str]:
    """铁闸 ② ([P1-4] + F-05)：校验词干是否合法可沉淀，返回 `(ok, normalized_key)`。"""
    raw_clean = str(raw_alias or "").strip()
    if not raw_clean or _is_generic_share_or_collection_name(raw_clean):
        return False, ""
    cleaned = _strip_trailing_season(strip_collection_dir_suffix(strip_known_media_ext(raw_clean)))
    if not cleaned:
        return False, ""
    if _is_generic_share_or_collection_name(cleaned):
        return False, ""
    key = normalize_title_key(cleaned)
    if not key or key.isdigit():
        return False, ""
    if _RE_PURE_SEASON_KEY.fullmatch(key) or _RE_EP_OR_DATE_RESIDUE.search(key):
        return False, ""
    if key in _GENERIC_BLACKLIST or cleaned.lower() in _GENERIC_BLACKLIST:
        return False, ""

    cjk_cnt = len(_RE_CJK.findall(key))
    if cjk_cnt >= 2:
        if cjk_cnt > 24 or len(key) > 48:
            return False, ""
    elif cjk_cnt == 1:
        if len(key) < 2 or len(key) > 24:
            return False, ""
    else:
        if len(key) < 3 or len(key) > 48:
            return False, ""
        if re.fullmatch(r"(?:\d{3,4}[pi]|\d{1,2}bit|\d{2,3}fps|h26[45]|x26[45]|ddp?\d*)", key):
            return False, ""

    for ct in canonical_titles or ():
        ck = normalize_title_key(str(ct or ""))
        if ck and ck == key:
            return False, ""
    return True, key


def _normalize_item(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    raw_alias = str(raw.get("raw_alias") or raw.get("alias") or "").strip()[:120]
    alias_key = normalize_title_key(str(raw.get("alias_key") or raw_alias))
    if not alias_key:
        return None
    try:
        tmdb_id = int(raw.get("tmdb_id") or 0)
    except (TypeError, ValueError):
        tmdb_id = 0
    mt = str(raw.get("media_type") or "").strip().lower()
    if tmdb_id <= 0 or mt not in ("movie", "tv"):
        return None
    year_val: int | None = None
    if raw.get("year") not in (None, "") and not isinstance(raw.get("year"), bool):
        try:
            yv = int(raw["year"])
            if 1870 <= yv <= 2200:
                year_val = yv
        except (TypeError, ValueError):
            year_val = None
    now = _utcnow_iso()
    return {
        "id": str(raw.get("id") or "").strip()[:48] or f"la_{uuid.uuid4().hex[:12]}",
        "alias_key": alias_key[:80],
        "raw_alias": (raw_alias or alias_key)[:120],
        "tmdb_id": tmdb_id,
        "media_type": mt,
        "title": str(raw.get("title") or "").strip()[:200],
        "year": year_val,
        "hit_count": max(0, int(raw.get("hit_count") or 0)),
        "ambiguous": bool(raw.get("ambiguous", False)),
        "created_at": str(raw.get("created_at") or now)[:32],
        "updated_at": str(raw.get("updated_at") or now)[:32],
        "last_hit_at": str(raw.get("last_hit_at") or "")[:32] or None,
    }


def validate_learned_title_aliases_payload(raw: Any) -> dict[str, Any]:
    """严格校验声明式配置导入的 `learned_title_aliases`（所有布尔键严格 `isinstance(v, bool)`）。"""
    if not isinstance(raw, dict):
        raise ValueError("system_configs.learned_title_aliases 必须为 JSON 对象")
    if "auto_learn_enabled" in raw and not isinstance(raw["auto_learn_enabled"], bool):
        raise ValueError("system_configs.learned_title_aliases.auto_learn_enabled 必须为布尔值")
    if "items" in raw and not isinstance(raw["items"], list):
        raise ValueError("system_configs.learned_title_aliases.items 必须为数组")
    if "blocked_keys" in raw and not isinstance(raw["blocked_keys"], list):
        raise ValueError("system_configs.learned_title_aliases.blocked_keys 必须为数组")
    for it in raw.get("items") or []:
        if isinstance(it, dict) and "ambiguous" in it and not isinstance(it["ambiguous"], bool):
            raise ValueError("system_configs.learned_title_aliases.items[].ambiguous 必须为布尔值")
    return _normalize_store(raw)


def _normalize_store(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError) as exc:
            logger.debug("learned_aliases parse json skipped: %s", exc)
            raw = {}
    if not isinstance(raw, dict):
        return _default_store()
    auto_enabled = bool(raw.get("auto_learn_enabled", True))
    try:
        saved_calls = max(0, int(raw.get("total_saved_ai_calls") or 0))
    except (TypeError, ValueError):
        saved_calls = 0
    items: list[dict[str, Any]] = []
    seen_pair: set[tuple[str, str, int]] = set()
    for it in raw.get("items") or []:
        norm = _normalize_item(it)
        if norm is None:
            continue
        pair = (norm["alias_key"], norm["media_type"], norm["tmdb_id"])
        if pair in seen_pair:
            continue
        seen_pair.add(pair)
        items.append(norm)
    if len(items) > MAX_LEARNED_ALIAS_ITEMS:
        items.sort(key=lambda x: (x.get("last_hit_at") or "", int(x.get("hit_count") or 0), x.get("updated_at") or ""), reverse=True)
        items = items[:MAX_LEARNED_ALIAS_ITEMS]
    blocked: list[str] = []
    seen_blk: set[str] = set()
    for bk in raw.get("blocked_keys") or []:
        k = normalize_title_key(str(bk or ""))
        if k and k not in seen_blk:
            seen_blk.add(k)
            blocked.append(k[:80])
    if len(blocked) > MAX_BLOCKED_ALIAS_KEYS:
        blocked = blocked[-MAX_BLOCKED_ALIAS_KEYS:]
    return {
        "auto_learn_enabled": auto_enabled,
        "total_saved_ai_calls": saved_calls,
        "items": items,
        "blocked_keys": blocked,
    }


def _rebuild_index(store: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    by_key: dict[str, list[dict[str, Any]]] = {}
    for it in store.get("items") or []:
        by_key.setdefault(it["alias_key"], []).append(it)
    return by_key


def _get_or_load_cache(db: Session) -> tuple[str, dict[str, Any]]:
    eid = identify_cache._resolve_engine_id(db)
    transactional = sqlite_session_holds_write_lock(db) or db.in_nested_transaction()
    if not transactional:
        with _CACHE_LOCK:
            entry = _ENGINE_CACHES.get(eid)
            if entry is not None:
                return eid, entry
    try:
        with worker_read_session(db) as reader:
            raw = read_config_raw(reader, LEARNED_TITLE_ALIASES_KEY)
    except Exception as exc:
        logger.debug("read learned_title_aliases failed: %s", exc)
        raw = None
    store = _normalize_store(raw)
    new_entry = {
        "store": store,
        "by_key": _rebuild_index(store),
        "dirty": False,
        "engine_bind": identify_cache._resolve_engine_bind(db),
        "last_flush": time.monotonic(),
        "flushing": False,
    }
    if transactional:
        # 事务内可读到刚修改的别名，只供当前会话使用。
        return eid, new_entry
    with _CACHE_LOCK:
        return eid, _ENGINE_CACHES.setdefault(eid, new_entry)


def _persist_store(db: Session, store: dict[str, Any], *, commit_on_isolated: bool = True) -> None:
    eid = identify_cache._resolve_engine_id(db)
    if sqlite_session_holds_write_lock(db) or db.in_nested_transaction():
        with db.begin_nested():
            write_config_raw(db, LEARNED_TITLE_ALIASES_KEY, store, commit=False)

        def invalidate_engine():
            with _CACHE_LOCK:
                _ENGINE_CACHES.pop(eid, None)

        after_session_commit(db, invalidate_engine)
        return
    with isolated_short_session(db) as wdb:
        write_config_raw(wdb, LEARNED_TITLE_ALIASES_KEY, store, commit=commit_on_isolated)
    with _CACHE_LOCK:
        _ENGINE_CACHES[eid] = {
            "store": store,
            "by_key": _rebuild_index(store),
            "dirty": False,
            "engine_bind": identify_cache._resolve_engine_bind(db),
            "last_flush": time.monotonic(),
            "flushing": False,
        }


def invalidate_learned_aliases_cache() -> None:
    with _CACHE_LOCK:
        _ENGINE_CACHES.clear()


reset_learned_aliases_state_for_tests = invalidate_learned_aliases_cache


def flush_pending_learned_alias_hits() -> int:
    """将内存中节流累积的别名命中计数批量刷盘。"""
    to_flush: list[tuple[str, Any, dict[str, Any]]] = []
    with _CACHE_LOCK:
        for eid, entry in _ENGINE_CACHES.items():
            if entry.get("dirty") and entry.get("engine_bind") is not None:
                snapshot = json.loads(json.dumps(entry["store"], ensure_ascii=False))
                entry["dirty"] = False
                entry["last_flush"] = time.monotonic()
                entry["flushing"] = False
                to_flush.append((eid, entry["engine_bind"], snapshot))
    flushed = 0
    for _eid, bind, snap in to_flush:
        try:
            with Session(bind=bind, expire_on_commit=False) as wdb:
                write_config_raw(wdb, LEARNED_TITLE_ALIASES_KEY, snap, commit=True)
                flushed += 1
        except Exception as exc:
            logger.debug("learned_aliases flush hits skipped: %s", exc)
    return flushed


def extract_alias_candidates(
    *,
    file_name: str = "",
    parent_dir: str = "",
    directory_title: str = "",
    parsed_title: str = "",
    allow_parent_dir_when_file_titled: bool = True,
) -> list[tuple[str, str]]:
    """提取按优先级排序的 `(raw_alias, alias_key)` 候选：
    F-05: 文件名解析片名 `parsed_title` 优先级严格高于父目录 `segs[-1]`；严禁提取祖父目录 `segs[-2]` 防合集目录污染。
    """
    raws: list[str] = []
    fn_clean = ""
    if file_name:
        parsed_fn = parse_media_path(str(file_name), parent_dir="", treat_as_path=False)
        fn_clean = _strip_trailing_season(str(parsed_fn.clean_title or "").strip())
    pt_clean = _strip_trailing_season(str(parsed_title or "").strip())

    # 1. 文件名自身解析出的片名最高优先（绝不让混放/分享父目录名抢占别名）
    if pt_clean:
        raws.append(pt_clean)
    if fn_clean and fn_clean != pt_clean:
        raws.append(fn_clean)
    if not pt_clean and not fn_clean and file_name:
        raws.append(_strip_trailing_season(strip_known_media_ext(os.path.basename(str(file_name)))))

    # 2. 仅允许直接父目录 segs[-1]（严禁祖父目录 segs[-2]）及谐音目录提示
    has_independent_file_title = bool(fn_clean)
    if allow_parent_dir_when_file_titled or not has_independent_file_title:
        if parent_dir:
            homo = extract_homophone_dir_hint(parent_dir, skip_names=STOP_ROOT_DIRS)
            if homo and not _is_generic_share_or_collection_name(homo):
                raws.append(homo)
            segs = [s.strip() for s in str(parent_dir).replace("\\", "/").split("/") if s.strip()]
            if segs:
                leaf = segs[-1]
                if not _is_generic_share_or_collection_name(leaf):
                    stripped_seg = _strip_trailing_season(leaf)
                    if stripped_seg and not _is_generic_share_or_collection_name(stripped_seg):
                        raws.append(stripped_seg)
                        dt = parse_dir_title(stripped_seg)
                        if dt and dt != stripped_seg and not _is_generic_share_or_collection_name(dt):
                            raws.append(dt)
        if directory_title and not _is_generic_share_or_collection_name(directory_title):
            raws.append(_strip_trailing_season(directory_title))

    out: list[tuple[str, str]] = []
    seen_keys: set[str] = set()
    for r in raws:
        clean_r = str(r or "").strip()
        if not clean_r:
            continue
        ok, key = can_learn_alias_key(clean_r)
        if ok and key not in seen_keys:
            seen_keys.add(key)
            out.append((clean_r, key))
    return out


def lookup_learned_alias(
    db: Session | None,
    *,
    file_name: str = "",
    parent_dir: str = "",
    directory_title: str = "",
    parsed_title: str = "",
    year: int | None = None,
    media_type_hint: str | None = None,
    record_hit: bool = True,
) -> dict[str, Any] | None:
    """内存 O(1) 查询本地学习别名；读命中仅改内存并 `>=60s` 节流异步刷盘。"""
    if db is None:
        return None
    eid, cache_entry = _get_or_load_cache(db)
    store = cache_entry["store"]
    if not store.get("auto_learn_enabled", True) or not store.get("items"):
        return None
    blocked_set = set(store.get("blocked_keys") or ())
    cands = extract_alias_candidates(
        file_name=file_name, parent_dir=parent_dir, directory_title=directory_title, parsed_title=parsed_title
    )
    if not cands:
        return None

    matched_entry: dict[str, Any] | None = None
    with _CACHE_LOCK:
        by_key = cache_entry["by_key"]
        for _raw, key in cands:
            if key in blocked_set:
                continue
            entries = by_key.get(key)
            if not entries:
                continue
            mt_filtered = [
                e for e in entries
                if media_type_hint not in ("movie", "tv") or e["media_type"] == media_type_hint
            ]
            if not mt_filtered:
                continue
            is_ambig = len(mt_filtered) > 1 or any(bool(e.get("ambiguous")) for e in mt_filtered)
            if is_ambig:
                if year is None:
                    continue
                yr_hits = [e for e in mt_filtered if e.get("year") is not None and abs(int(e["year"]) - int(year)) <= 1]
                if len(yr_hits) == 1:
                    matched_entry = yr_hits[0]
                    break
                continue
            cand_e = mt_filtered[0]
            if year is not None and cand_e.get("year") is not None and abs(int(cand_e["year"]) - int(year)) > 1:
                continue
            matched_entry = cand_e
            break

        should_schedule = False
        if matched_entry is not None and record_hit:
            matched_entry["hit_count"] = int(matched_entry.get("hit_count") or 0) + 1
            matched_entry["last_hit_at"] = _utcnow_iso()
            store["total_saved_ai_calls"] = int(store.get("total_saved_ai_calls") or 0) + 1
            cache_entry["dirty"] = True
            now_m = time.monotonic()
            if (
                os.getenv("XXM_TESTING") != "1"
                and not os.environ.get("PYTEST_CURRENT_TEST")
                and (now_m - float(cache_entry.get("last_flush") or 0.0)) >= _HITS_FLUSH_INTERVAL_S
                and not cache_entry.get("flushing")
            ):
                cache_entry["flushing"] = True
                should_schedule = True
        result_copy = dict(matched_entry) if matched_entry is not None else None

    if should_schedule:
        try:
            from app.services.background_jobs import background_job_manager

            background_job_manager.submit_ephemeral(flush_pending_learned_alias_hits, name="learned-aliases-hits-flush")
        except Exception as exc:
            logger.debug("learned_aliases schedule flush skipped: %s", exc)
            with _CACHE_LOCK:
                if eid in _ENGINE_CACHES:
                    _ENGINE_CACHES[eid]["flushing"] = False
    return result_copy


def _upsert_alias_entry(
    db: Session,
    *,
    raw_alias: str,
    alias_key: str,
    tmdb_id: int,
    media_type: str,
    title: str,
    year: int | None,
) -> bool:
    _eid, cache_entry = _get_or_load_cache(db)
    store = json.loads(json.dumps(cache_entry["store"], ensure_ascii=False))
    if not store.get("auto_learn_enabled", True):
        return False
    if alias_key in set(store.get("blocked_keys") or ()):
        return False

    now = _utcnow_iso()
    items: list[dict[str, Any]] = list(store.get("items") or [])
    same_key_items = [it for it in items if it["alias_key"] == alias_key]
    exact = next((it for it in same_key_items if int(it["tmdb_id"]) == int(tmdb_id) and it["media_type"] == media_type), None)
    if exact is not None:
        exact["title"] = title[:200] or exact["title"]
        if year is not None:
            exact["year"] = int(year)
        exact["updated_at"] = now
    else:
        conflict = bool(same_key_items)
        if conflict:
            for existing in same_key_items:
                existing["ambiguous"] = True
                existing["updated_at"] = now
        items.append(
            {
                "id": f"la_{uuid.uuid4().hex[:12]}",
                "alias_key": alias_key[:80],
                "raw_alias": raw_alias[:120],
                "tmdb_id": int(tmdb_id),
                "media_type": media_type,
                "title": title[:200],
                "year": int(year) if year is not None else None,
                "hit_count": 0,
                "ambiguous": conflict,
                "created_at": now,
                "updated_at": now,
                "last_hit_at": None,
            }
        )
    if len(items) > MAX_LEARNED_ALIAS_ITEMS:
        items.sort(key=lambda x: (x.get("last_hit_at") or "", int(x.get("hit_count") or 0), x.get("updated_at") or ""), reverse=True)
        items = items[:MAX_LEARNED_ALIAS_ITEMS]
    store["items"] = items
    _persist_store(db, store)
    return True


def maybe_learn_alias_from_result(
    db: Session | None,
    result: Any,
    *,
    file_name: str,
    parent_dir: str = "",
    directory_title: str = "",
    persist_learned: bool = False,
    ai_min_confidence: float = 0.82,
) -> bool:
    """铁闸 ① ([P0-4])：仅在生产确认态且通过 AI+TMDB 二次实证后才写入本地别名词典。"""
    if not persist_learned or db is None:
        return False
    if str(getattr(result, "stage", "") or "") != "ai":
        return False
    if bool(getattr(result, "needs_confirm", True)):
        return False
    mt = str(getattr(result, "media_type", "") or "").strip().lower()
    raw_tid = getattr(result, "tmdb_id", None)
    try:
        tid = int(raw_tid or 0)
    except (TypeError, ValueError):
        tid = 0
    if tid <= 0 or mt not in ("movie", "tv"):
        return False

    conf = float(getattr(result, "confidence", 0.0) or 0.0)
    if conf < max(float(ai_min_confidence or 0.0), 0.82):
        return False

    parse_obj = getattr(result, "parse", None)
    parse_year = getattr(parse_obj, "year", None) if parse_obj is not None else None
    res_year = getattr(result, "year", None)
    has_exact_year = bool(parse_year is not None and res_year is not None and int(parse_year) == int(res_year))
    min_tmdb_score = 0.72 if has_exact_year else 0.78
    verified_score = float(getattr(result, "ai_verified_tmdb_score", 0.0) or 0.0)
    if verified_score < min_tmdb_score:
        return False

    title = str(getattr(result, "title", "") or "").strip()
    canonical = [title, str(getattr(result, "alt_title", "") or "").strip()]
    parsed_title = str(getattr(parse_obj, "title", "") or "").strip() if parse_obj is not None else ""
    cands = extract_alias_candidates(
        file_name=file_name,
        parent_dir=parent_dir,
        directory_title=directory_title,
        parsed_title=parsed_title,
        allow_parent_dir_when_file_titled=False,
    )
    for raw_alias, _k in cands:
        ok, key = can_learn_alias_key(raw_alias, canonical_titles=canonical)
        if ok:
            return _upsert_alias_entry(
                db, raw_alias=raw_alias, alias_key=key, tmdb_id=tid, media_type=mt, title=title, year=res_year
            )
    return False


def learn_alias_from_user_approval(
    db: Session,
    *,
    file_name: str,
    parent_dir: str,
    media_type: str,
    tmdb_id: int,
    title: str = "",
    year: int | None = None,
) -> bool:
    """用户在 STRM 刮削 AI 预览勾选确认应用后沉淀作品别名。"""
    if media_type not in ("movie", "tv") or int(tmdb_id or 0) <= 0:
        return False
    cands = extract_alias_candidates(
        file_name=file_name,
        parent_dir=parent_dir,
        allow_parent_dir_when_file_titled=False,
    )
    for raw_alias, _k in cands:
        ok, key = can_learn_alias_key(raw_alias, canonical_titles=[title])
        if ok:
            return _upsert_alias_entry(
                db, raw_alias=raw_alias, alias_key=key, tmdb_id=int(tmdb_id), media_type=media_type, title=title, year=year
            )
    return False


def get_learned_aliases_snapshot(db: Session) -> dict[str, Any]:
    """纯只读返回别名词典（合并内存未刷盘命中数，零写库）。"""
    _eid, cache_entry = _get_or_load_cache(db)
    with _CACHE_LOCK:
        store = json.loads(json.dumps(cache_entry["store"], ensure_ascii=False))
    items = sorted(
        store.get("items") or [],
        key=lambda x: (x.get("last_hit_at") or "", int(x.get("hit_count") or 0), x.get("updated_at") or ""),
        reverse=True,
    )
    return {
        "auto_learn_enabled": bool(store.get("auto_learn_enabled", True)),
        "total_saved_ai_calls": int(store.get("total_saved_ai_calls") or 0),
        "total_items": len(items),
        "max_items": MAX_LEARNED_ALIAS_ITEMS,
        "max_blocked": MAX_BLOCKED_ALIAS_KEYS,
        "items": items,
        "blocked_keys": list(store.get("blocked_keys") or []),
    }


def update_learned_aliases_settings(db: Session, *, auto_learn_enabled: bool) -> dict[str, Any]:
    if not isinstance(auto_learn_enabled, bool):
        raise ValueError("auto_learn_enabled 必须为布尔值")
    _eid, cache_entry = _get_or_load_cache(db)
    store = json.loads(json.dumps(cache_entry["store"], ensure_ascii=False))
    store["auto_learn_enabled"] = auto_learn_enabled
    _persist_store(db, store)
    return get_learned_aliases_snapshot(db)


def promote_learned_alias(db: Session, alias_id: str) -> dict[str, Any] | None:
    """一键将自动别名升格为手动 `tmdb_bind` 规则（纯 ASCII 自动包单词边界防 EVA 误锁 Geneva，闭合 [P1-4]）。"""
    _eid, cache_entry = _get_or_load_cache(db)
    store = json.loads(json.dumps(cache_entry["store"], ensure_ascii=False))
    items: list[dict[str, Any]] = list(store.get("items") or [])
    target = next((it for it in items if it.get("id") == alias_id), None)
    if target is None:
        return None
    raw_pat = str(target.get("raw_alias") or target.get("alias_key") or "").strip()
    escaped = re.escape(raw_pat)
    pattern = f"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])" if raw_pat.isascii() else escaped

    existing_rules = identify_words.get_global_identify_words(db)
    if not any(
        r.get("rule_type") == "tmdb_bind" and str(r.get("pattern") or "") == pattern and int(r.get("tmdb_id") or 0) == int(target["tmdb_id"])
        for r in existing_rules
    ):
        existing_rules.append(
            {
                "enabled": True,
                "rule_type": "tmdb_bind",
                "pattern": pattern,
                "replacement": "",
                "tmdb_id": int(target["tmdb_id"]),
                "media_type": target["media_type"],
                "season": None,
                "episode_offset": 0,
                "note": f"自动别名升格→{target.get('title') or raw_pat}",
            }
        )
        identify_words.save_global_identify_words(db, existing_rules)

    store["items"] = [it for it in items if it.get("id") != alias_id]
    _persist_store(db, store)
    return {"promoted": target, "pattern": pattern, "snapshot": get_learned_aliases_snapshot(db)}


def delete_learned_alias(db: Session, alias_id: str, *, block: bool = True) -> dict[str, Any] | None:
    """删除学习词条，默认写入禁学墓碑并同步清除对应 `identify_cache` 行与内存缓存。"""
    _eid, cache_entry = _get_or_load_cache(db)
    store = json.loads(json.dumps(cache_entry["store"], ensure_ascii=False))
    items: list[dict[str, Any]] = list(store.get("items") or [])
    target = next((it for it in items if it.get("id") == alias_id), None)
    if target is None:
        return None
    store["items"] = [it for it in items if it.get("id") != alias_id]
    if block:
        blocked = list(store.get("blocked_keys") or [])
        ak = target["alias_key"]
        if ak not in blocked:
            blocked.append(ak)
        store["blocked_keys"] = blocked[-MAX_BLOCKED_ALIAS_KEYS:]
    _persist_store(db, store)
    identify_cache.invalidate_identify_cache_by_tmdb_or_titles(
        db,
        tmdb_id=str(target["tmdb_id"]),
        titles=[target.get("raw_alias") or "", target.get("title") or ""],
    )
    return {"deleted": target, "blocked": bool(block), "snapshot": get_learned_aliases_snapshot(db)}


def unblock_learned_alias_key(db: Session, *, alias_key: str) -> dict[str, Any]:
    norm_key = normalize_title_key(alias_key)
    _eid, cache_entry = _get_or_load_cache(db)
    store = json.loads(json.dumps(cache_entry["store"], ensure_ascii=False))
    blocked = [k for k in (store.get("blocked_keys") or []) if k != norm_key and k != alias_key]
    store["blocked_keys"] = blocked
    _persist_store(db, store)
    return get_learned_aliases_snapshot(db)


def clear_all_learned_aliases(db: Session, *, clear_blocked: bool = False) -> dict[str, Any]:
    _eid, cache_entry = _get_or_load_cache(db)
    store = json.loads(json.dumps(cache_entry["store"], ensure_ascii=False))
    old_items = list(store.get("items") or [])
    store["items"] = []
    if clear_blocked:
        store["blocked_keys"] = []
    _persist_store(db, store)
    # GLM 5.4 P0-1: 清空全部别名时必须同步清除 DB identify_cache 行，防重启/淘汰后回填旧毒化结果
    affected_tids = {str(it.get("tmdb_id") or "").strip() for it in old_items if it.get("tmdb_id")}
    affected_titles: list[str] = []
    for it in old_items:
        for field_name in ("raw_alias", "title"):
            val = str(it.get(field_name) or "").strip()
            if val:
                affected_titles.append(val)
    if affected_tids:
        for tid_s in affected_tids:
            identify_cache.invalidate_identify_cache_by_tmdb_or_titles(db, tmdb_id=tid_s)
    if affected_titles:
        identify_cache.invalidate_identify_cache_by_tmdb_or_titles(db, titles=list(dict.fromkeys(affected_titles)))
    identify_cache.clear_memory_cache()
    return get_learned_aliases_snapshot(db)


def reconcile_learned_alias_on_manual_rematch(
    db: Session,
    *,
    account_id: int | None = None,
    fid: str = "",
    strm_rel_path: str = "",
    new_season: int | None = None,
    new_episode: int | None = None,
    file_name: str = "",
    parent_dir: str = "",
    old_tmdb_id: int | str | None = None,
    old_title: str | None = None,
    new_tmdb_id: int | str | None = None,
    new_media_type: str | None = None,
    new_title: str | None = None,
    new_year: int | None = None,
) -> int:
    """人工重匹配/改绑 TMDB 联动纠偏学习别名并清 `identify_cache`（闭合 [P1-4] & ALIAS-INV-3）。"""
    from app.services.monitor_organize.identity_revoke import revoke_identity_cascade

    return revoke_identity_cascade(
        db, account_id=account_id, fid=fid, strm_rel_path=strm_rel_path, file_name=file_name,
        parent_dir=parent_dir, old_tmdb_id=old_tmdb_id, old_title=old_title, new_tmdb_id=new_tmdb_id,
        new_media_type=new_media_type, new_title=new_title, new_year=new_year,
        new_season=new_season, new_episode=new_episode,
    ).aliases_changed


def _reconcile_aliases(db, *, file_name, parent_dir, old_tmdb_id, old_title, new_tmdb_id,
                       new_media_type, new_title, new_year, tombstone):
    from sqlalchemy import event

    parsed_title = ""
    if file_name:
        parsed_fn = parse_media_path(str(file_name), parent_dir=str(parent_dir or ""))
        parsed_title = str(parsed_fn.clean_title or "").strip()
    cands = extract_alias_candidates(file_name=file_name, parent_dir=parent_dir, parsed_title=parsed_title)
    cand_keys = {k for _r, k in cands}
    _eid, cache_entry = _get_or_load_cache(db)
    store = json.loads(json.dumps(cache_entry["store"], ensure_ascii=False))
    items: list[dict[str, Any]] = list(store.get("items") or [])
    new_tid_int = int(new_tmdb_id) if (new_tmdb_id not in (None, "") and str(new_tmdb_id).isdigit()) else 0
    old_tid_str = str(old_tmdb_id).strip() if old_tmdb_id not in (None, "") else ""
    eff_mt = str(new_media_type or "").strip().lower()
    changed = 0
    affected_titles: list[str] = [str(new_title or "").strip(), str(old_title or "").strip()]
    next_items: list[dict[str, Any]] = []
    blocked = list(store.get("blocked_keys") or [])

    for it in items:
        if it["alias_key"] not in cand_keys:
            next_items.append(it)
            continue
        if new_tid_int > 0 and int(it["tmdb_id"]) == new_tid_int:
            next_items.append(it)
            continue
        changed += 1
        affected_titles.extend([it.get("raw_alias") or "", it.get("title") or ""])
        if not tombstone and new_tid_int > 0 and eff_mt in ("movie", "tv"):
            norm_new_title = normalize_title_key(new_title or "")
            if norm_new_title and norm_new_title == it["alias_key"]:
                continue
            it["tmdb_id"] = new_tid_int
            it["media_type"] = eff_mt
            if new_title:
                it["title"] = str(new_title).strip()[:200]
            if new_year is not None:
                it["year"] = int(new_year)
            it["ambiguous"] = False
            it["updated_at"] = _utcnow_iso()
            next_items.append(it)
        else:
            if it["alias_key"] not in blocked:
                blocked.append(it["alias_key"])

    if changed:
        store["items"] = next_items
        store["blocked_keys"] = blocked[-MAX_BLOCKED_ALIAS_KEYS:]
        # Manual corrections must not commit through a separate session.
        write_config_raw(db, LEARNED_TITLE_ALIASES_KEY, store, commit=False)
        invalidate_learned_aliases_cache()
        after_session_commit(db, invalidate_learned_aliases_cache)
        event.listen(db, "after_rollback", lambda _: invalidate_learned_aliases_cache(), once=True)
    if changed or old_tid_str or cand_keys:
        identify_cache.invalidate_identify_cache_by_tmdb_or_titles(
            db,
            tmdb_id=old_tid_str or None,
            titles=[t for t in affected_titles if t] + [r for r, _k in cands],
        )
    return changed


def _safe_optional_int(val: Any) -> int | None:
    if val in (None, "") or isinstance(val, bool):
        return None
    try:
        return int(str(val).strip())
    except (TypeError, ValueError) as exc:
        logger.debug("learned_aliases ignore non-int value=%r: %s", val, exc)
        return None


def persist_manual_organize_word_and_reconcile(
    db: Session,
    payload: dict[str, Any],
    plan_res: dict[str, Any],
) -> None:
    """手动整理执行前：可选保存全局识别词，并同步纠偏学习别名与 identify_cache。"""
    tid = _safe_optional_int(payload.get("tmdb_id"))
    if payload.get("save_as_identify_word") and tid and tid > 0:
        first_item = (plan_res.get("items") or [{}])[0] if plan_res.get("items") else {}
        raw_pat = derive_safe_identify_word_pattern(
            payload.get("identify_word_pattern"),
            file_name=str(first_item.get("origin_name") or ""),
            origin_path=str(first_item.get("origin_path") or ""),
        )
        if raw_pat:
            upsert_global_tmdb_bind_word(
                db,
                raw_pat=raw_pat,
                tmdb_id=tid,
                media_type=str(payload.get("media_type") or "tv"),
                season=_safe_optional_int(payload.get("season")),
                note=f"手动整理沉淀→{payload.get('title') or raw_pat}",
            )
    account_id = payload.get("account_id") if plan_res.get("storage_kind") != "local" else None
    items = plan_res.get("items") or []
    for item in items if tid else ():
        if item.get("excluded") or item.get("needs_confirm") or item.get("conflict"):
            continue
        old_tid = item.get("tmdb_id")
        media_type = payload.get("media_type")
        reconcile_learned_alias_on_manual_rematch(
            db, account_id=account_id, fid=str(item.get("fid") or ""),
            file_name=str(item.get("origin_name") or ""),
            parent_dir=str(item.get("origin_path") or "").rpartition("/")[0],
            old_tmdb_id=old_tid if old_tid and str(old_tid) != str(tid) else None,
            old_title=item.get("title"), new_tmdb_id=tid,
            new_media_type=media_type if media_type in ("tv", "movie") else item.get("media_type") or "tv",
            new_title=str(payload.get("title") or item.get("title") or ""),
            new_year=_safe_optional_int(payload.get("year")),
            new_season=item.get("season"), new_episode=item.get("episode"),
        )
    if db.in_transaction():
        db.commit()

