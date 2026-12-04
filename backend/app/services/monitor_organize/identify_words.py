"""全局自定义识别词与显式 `{tmdb-ID}` 强锁定引擎（零数据库迁移，持久化于 SystemConfig）。

支持 5 种可视化规则（同时作用于父目录名与文件名）：
- `ignore`        : 屏蔽词/正则（命中即删除）
- `replace`       : 普通文本替换（如 `跑男12` -> `奔跑吧 S12`）
- `regex_replace` : 正则替换（支持分组回引，经 validate_safe_regex 防 ReDoS）
- `tmdb_bind`     : 命中关键词/正则直接强锁定 `tmdb_id` + `media_type` + 可选 `season`
- `ep_offset`     : 命中关键词/正则为识别出的集号叠加 `episode_offset`（支持正负偏移）
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import re
import uuid
from typing import Any, Iterable

from sqlalchemy.orm import Session

from app.core.net_safety import validate_safe_regex
from app.services.system_config_store import read_config_raw, write_config_raw

logger = logging.getLogger(__name__)

GLOBAL_IDENTIFY_WORDS_KEY = "global_identify_words"
GLOBAL_RULE_TYPES: tuple[str, ...] = (
    "ignore",
    "replace",
    "regex_replace",
    "tmdb_bind",
    "ep_offset",
)

# 显式 TMDB 标记：{tmdb-12345} / {tmdbid-12345} / [tmdb=12345] / {tmdb-tv-12345} / {tmdb-movie-12345}
_RE_EXPLICIT_TMDB = re.compile(
    r"[\{\[\(（]\s*tmdb(?:id)?[\s\-_:=]+(?:(?P<mtype>tv|movie)[\s\-_:=]+)?(?P<tid>\d{1,10})\s*[\}\]\）\)]",
    re.I,
)
_RE_PARENT_SEASON = re.compile(
    r"^(?:season[\s._\-]*(\d{1,2})|s(\d{1,2})|第\s*([0-9]{1,2}|[一二三四五六七八九十]{1,3})\s*季|specials?)$",
    re.I,
)
_RE_EMBEDDED_PARENT_SEASON = re.compile(
    r"(?:^|[\s._\-/])(?:season[\s._\-]*(\d{1,2})|(?<![A-Za-z0-9])s(\d{1,2})(?![Ee\d])|第\s*([0-9]{1,2}|[一二三四五六七八九十]{1,3})\s*季)(?=$|[\s._\-/])",
    re.I,
)
_RE_PARENT_YEAR = re.compile(r"[\(（\[【\s._\-]((?:19|20)\d{2})(?:[\)）\]】\s._\-]|$)")
_CN_SEASON_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _parse_cn_or_int_season(raw: str | None) -> int | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    total = 0
    cur = 0
    for ch in s:
        if ch == "十":
            total += (cur or 1) * 10
            cur = 0
        elif ch in _CN_SEASON_DIGITS:
            cur = _CN_SEASON_DIGITS[ch]
        else:
            return None
    total += cur
    return total if total > 0 else None


@dataclass(slots=True)
class IdentifyWordsOutcome:
    """应用全局自定义识别词后的结果。"""

    file_name: str
    parent_dir: str
    bound_tmdb_id: int | None = None
    bound_media_type: str | None = None
    bound_season: int | None = None
    episode_offset: int = 0
    matched_rules: list[str] = field(default_factory=list)


def extract_explicit_tmdb_tag(file_name: str = "", parent_dir: str = "") -> tuple[int | None, str | None, str]:
    """从文件名或父目录中提取显式 `{tmdb-12345}` / `[tmdbid=12345]` / `{tmdb-tv-12345}` 强锁定标记。

    优先级：文件名 > 父目录最内层段 → 外层段。
    """
    candidates: list[str] = []
    if file_name:
        candidates.append(str(file_name))
    if parent_dir:
        segs = [s.strip() for s in str(parent_dir).replace("\\", "/").split("/") if s.strip()]
        candidates.extend(reversed(segs))
    for text in candidates:
        m = _RE_EXPLICIT_TMDB.search(text)
        if not m:
            continue
        raw_tid = str(m.group("tid") or "")
        if not raw_tid.isdigit():
            continue
        tid = int(raw_tid)
        if tid <= 0:
            continue
        raw_mt = str(m.group("mtype") or "").strip().lower()
        mtype = raw_mt if raw_mt in ("tv", "movie") else None
        return tid, mtype, m.group(0)
    return None, None, ""


def extract_parent_season_year(parent_dir: str = "", directory_title: str = "") -> tuple[int | None, int | None]:
    """从多级父目录（如 `/宝珠 (2026)/Season 1`、`/庆余年 第二季`）中提取季号与发行年份。"""
    season_found: int | None = None
    year_found: int | None = None
    for raw in (parent_dir, directory_title):
        if not raw:
            continue
        segs = [s.strip() for s in str(raw).replace("\\", "/").split("/") if s.strip()]
        for seg in reversed(segs):
            if season_found is None:
                ms = _RE_PARENT_SEASON.match(seg)
                if ms:
                    if seg.lower().startswith("special"):
                        season_found = 0
                    else:
                        g = ms.group(1) or ms.group(2) or ms.group(3)
                        season_found = _parse_cn_or_int_season(g)
                    continue
                ms_emb = _RE_EMBEDDED_PARENT_SEASON.search(seg)
                if ms_emb:
                    g = ms_emb.group(1) or ms_emb.group(2) or ms_emb.group(3)
                    season_found = _parse_cn_or_int_season(g)
            if year_found is None:
                my = _RE_PARENT_YEAR.search(f" {seg} ")
                if my:
                    yr = int(my.group(1))
                    if 1900 <= yr <= 2099:
                        year_found = yr
    return season_found, year_found


def _is_safe_regex(pattern: str) -> bool:
    try:
        validate_safe_regex(pattern)
        return True
    except ValueError as exc:
        logger.debug("unsafe or invalid identify_word regex %r: %s", pattern, exc)
        return False


def normalize_global_identify_words(raw: Any) -> list[dict[str, Any]]:
    """规范化并校验全局自定义识别词列表（拒绝危险 ReDoS 正则）。"""
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception as exc:
            logger.debug("parse global_identify_words json failed: %s", exc)
            return []
    if not isinstance(raw, list):
        return []

    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        rule_type = str(item.get("rule_type") or "replace").strip().lower()
        if rule_type not in GLOBAL_RULE_TYPES:
            continue
        pattern = str(item.get("pattern") or "").strip()
        if not pattern:
            continue
        if rule_type in ("ignore", "regex_replace", "tmdb_bind", "ep_offset"):
            if not _is_safe_regex(pattern):
                continue
        rid = str(item.get("id") or "").strip() or f"iw_{uuid.uuid4().hex[:10]}"
        enabled = bool(item.get("enabled", True))
        replacement = str(item.get("replacement") or "") if rule_type in ("replace", "regex_replace") else ""
        tmdb_id: int | None = None
        if rule_type == "tmdb_bind":
            try:
                v = int(item.get("tmdb_id") or 0)
                if v > 0:
                    tmdb_id = v
            except (TypeError, ValueError):
                tmdb_id = None
            if tmdb_id is None:
                continue
        media_type = str(item.get("media_type") or "auto").strip().lower()
        if media_type not in ("auto", "tv", "movie"):
            media_type = "auto"
        season: int | None = None
        if item.get("season") not in (None, ""):
            try:
                sv = int(item.get("season"))
                if 0 <= sv <= 99:
                    season = sv
            except (TypeError, ValueError):
                season = None
        ep_offset = 0
        if rule_type == "ep_offset":
            try:
                ep_offset = max(-5000, min(5000, int(item.get("episode_offset") or 0)))
            except (TypeError, ValueError):
                ep_offset = 0
            if ep_offset == 0:
                continue
        note = str(item.get("note") or "").strip()[:120]
        out.append(
            {
                "id": rid,
                "enabled": enabled,
                "rule_type": rule_type,
                "pattern": pattern,
                "replacement": replacement,
                "tmdb_id": tmdb_id,
                "media_type": media_type,
                "season": season,
                "episode_offset": ep_offset,
                "note": note,
            }
        )
    return out


def get_global_identify_words(db: Session | None) -> list[dict[str, Any]]:
    """读取全部全局自定义识别词（统一走 system_config_store）。"""
    if db is None:
        return []
    try:
        raw = read_config_raw(db, GLOBAL_IDENTIFY_WORDS_KEY)
    except Exception as exc:
        logger.debug("load global_identify_words failed: %s", exc)
        return []
    if not raw:
        return []
    return normalize_global_identify_words(raw)


def save_global_identify_words(db: Session, rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """校验并持久化全局自定义识别词至 SystemConfig（统一走 system_config_store）。"""
    normalized = normalize_global_identify_words(rules)
    write_config_raw(db, GLOBAL_IDENTIFY_WORDS_KEY, normalized, commit=False)
    return normalized


def _apply_text_rule(text: str, rule_type: str, pattern: str, replacement: str) -> tuple[str, bool]:
    if not text:
        return text, False
    if rule_type == "replace":
        if pattern in text:
            return text.replace(pattern, replacement), True
        return text, False
    if not _is_safe_regex(pattern):
        return text, False
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        logger.debug("compile identify word regex %r failed: %s", pattern, exc)
        return text, False
    if not compiled.search(text):
        return text, False
    try:
        replaced = compiled.sub("" if rule_type == "ignore" else replacement, text)
        return replaced, replaced != text
    except re.error as exc:
        logger.debug("apply identify word regex %r failed: %s", pattern, exc)
        return text, False


def apply_global_identify_words(
    *,
    file_name: str,
    parent_dir: str = "",
    rules: Iterable[dict[str, Any]] = (),
) -> IdentifyWordsOutcome:
    """将全局自定义识别词同时作用于文件名与父目录名，并提取 TMDB 强绑定与集号偏移。"""
    cur_file = str(file_name or "")
    cur_parent = str(parent_dir or "")
    outcome = IdentifyWordsOutcome(file_name=cur_file, parent_dir=cur_parent)

    for rule in rules or ():
        if not isinstance(rule, dict) or not bool(rule.get("enabled", True)):
            continue
        rtype = str(rule.get("rule_type") or "").strip().lower()
        pattern = str(rule.get("pattern") or "").strip()
        if not pattern:
            continue
        note = str(rule.get("note") or "").strip()

        if rtype in ("ignore", "replace", "regex_replace"):
            repl = str(rule.get("replacement") or "")
            new_file, hit_f = _apply_text_rule(cur_file, rtype, pattern, repl)
            new_parent, hit_p = _apply_text_rule(cur_parent, rtype, pattern, repl)
            if hit_f or hit_p:
                cur_file = new_file
                cur_parent = new_parent
                label = note or f"{rtype}:{pattern}"
                outcome.matched_rules.append(label)
        elif rtype in ("tmdb_bind", "ep_offset"):
            if not _is_safe_regex(pattern):
                continue
            try:
                compiled = re.compile(pattern, re.I)
            except re.error as exc:
                logger.debug("compile identify word pattern %r failed: %s", pattern, exc)
                continue
            haystack = f"{cur_parent}/{cur_file}" if cur_parent else cur_file
            if not compiled.search(haystack):
                continue
            if rtype == "tmdb_bind" and outcome.bound_tmdb_id is None:
                tid = rule.get("tmdb_id")
                if tid and int(tid) > 0:
                    outcome.bound_tmdb_id = int(tid)
                    mt = str(rule.get("media_type") or "auto").strip().lower()
                    outcome.bound_media_type = mt if mt in ("tv", "movie") else None
                    if rule.get("season") is not None:
                        outcome.bound_season = int(rule["season"])
                    season_suffix = f" S{int(outcome.bound_season):02d}" if outcome.bound_season is not None else ""
                    outcome.matched_rules.append(
                        f"识别词强绑 TMDB:{outcome.bound_tmdb_id}{season_suffix}"
                        + (f"（{note}）" if note else "")
                    )
            elif rtype == "ep_offset":
                off = int(rule.get("episode_offset") or 0)
                if off != 0:
                    outcome.episode_offset += off
                    sign = "+" if off > 0 else ""
                    outcome.matched_rules.append(f"集号偏移 {sign}{off}" + (f"（{note}）" if note else ""))

    outcome.file_name = cur_file
    outcome.parent_dir = cur_parent
    return outcome


__all__ = [
    "GLOBAL_IDENTIFY_WORDS_KEY",
    "GLOBAL_RULE_TYPES",
    "IdentifyWordsOutcome",
    "apply_global_identify_words",
    "extract_explicit_tmdb_tag",
    "extract_parent_season_year",
    "get_global_identify_words",
    "normalize_global_identify_words",
    "save_global_identify_words",
]
