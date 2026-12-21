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
from typing import Any, Iterable, Mapping

from sqlalchemy.orm import Session

from app.core.net_safety import validate_safe_regex
from app.db.config_store import ConfigCorruptedError
from app.services.community_rules_bundle import get_compiled_community_rules
from app.services.media_parser.info_path import extract_parent_season_year as _mp_extract_parent_season_year
from app.services.media_parser.normalizers import normalize_title_key
from app.services.media_parser.words_bridge import (
    apply_mpv2_offset_word,
    extract_embedded_meta_tag,
    validate_mpv2_offset_rule,
)
from app.services.rules_bundle_tuf import assert_safe_regex_pattern
from app.services.system_config_store import read_config_raw, write_config_raw

logger = logging.getLogger(__name__)

GLOBAL_IDENTIFY_WORDS_KEY = "global_identify_words"
IDENTIFY_WORDS_SHARE_HEADER = "# cloudautostrm 识别词分享词表（兼容常见规则语法）"
MAX_IDENTIFY_WORDS_IMPORT_CHARS = 131_072
MAX_IDENTIFY_WORDS_IMPORT_LINES = 2_000
MAX_IDENTIFY_WORDS_RULES = 300
GLOBAL_RULE_TYPES: tuple[str, ...] = (
    "ignore",
    "replace",
    "regex_replace",
    "tmdb_bind",
    "ep_offset",
)

_RE_SIMPLE_EP_OFFSET = re.compile(r"^(.+?)\s*>>\s*(?:EP|E)?\s*([+-]?[0-9]{1,5})\s*$", re.I)
_RE_DISABLED_PREFIX = re.compile(r"^\[disabled\]\s+(.+)$", re.I)
_RE_LITERAL_PREFIX_RULE = re.compile(r"^literal\s*:\s*(.+?)\s*(?:=>|＝＞)(?: (.*)|())$", re.I)
_RE_IGNORE_PREFIX_RULE = re.compile(r"^ignore\s*:\s*(.+)$", re.I)
_RE_REGEX_PREFIX_RULE = re.compile(r"^re(?:gex)?\s*:\s*(.+?)\s*(?:=>|＝＞)(?: (.*)|())$", re.I)
_RE_ARROW_RULE = re.compile(r"^(.+?)\s*(?:=>|＝＞)\s*(.*)$")
_RE_HAS_META_BRACKET = re.compile(r"\{\[|\{\s*tmdb|\[\s*tmdb(?:id)?\s*[:=\-_]", re.I)
_RE_UNAMBIGUOUS_REGEX_LHS = re.compile(
    r"(?:\\[dDsSwWbBAZz()\[\]{}.*+?^$|\\]"
    r"|\(\?(?:[:=!]|<[=!]|P<|[imsx-]+[:)])"
    r"|\([^()\r\n]*\|[^()\r\n]*\)"
    r"|\[(?:\^|[0-9a-zA-Z]+-[0-9a-zA-Z]+)[^\]]*\]"
    r"|(?:\.\*|\.\+|\.\?|[\])][*+?]|\([^()\r\n]+\)[*+?])\??"
    r"|\{\d{1,3}(?:,\d{0,3})?\}"
    r"|^\^|(?<!\\)\$$)"
)
_RE_REGEX_REPL_BACKREF = re.compile(r"(?:\\[1-9]|\\g<[A-Za-z0-9_]+>)")


@dataclass(slots=True)
class IdentifyWordsOutcome:
    """应用全局自定义识别词后的结果。"""

    file_name: str
    parent_dir: str
    bound_tmdb_id: int | None = None
    bound_media_type: str | None = None
    bound_season: int | None = None
    episode_offset: int = 0
    episode_override: int | None = None
    episode_group_id: str | None = None
    matched_rules: list[str] = field(default_factory=list)
    pending_mpv2_rules: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class CommunityAnimeMatch:
    title: str
    season: int | None
    episode: int | None
    tmdb_id: int | None
    rule_id: str


def apply_community_anime_rules_fallback(
    title: str,
    season: int | None,
    episode: int | None,
    *,
    file_name: str = "",
    parent_dir: str = "",
    words_outcome: IdentifyWordsOutcome | None = None,
    locked_tmdb_id: int | str | None = None,
    media_type: str | None = None,
) -> CommunityAnimeMatch | None:
    """Resolve a parsed title only after stronger identity sources have missed."""
    if not title or locked_tmdb_id or media_type == "movie" or season == 0:
        return None
    if words_outcome and (words_outcome.matched_rules or words_outcome.bound_tmdb_id
                          or words_outcome.episode_override is not None or words_outcome.episode_offset
                          or words_outcome.bound_season is not None):
        return None
    key = normalize_title_key(title).casefold()
    rule = get_compiled_community_rules().aliases.get(key)
    if not rule or extract_embedded_meta_tag(file_name, parent_dir):
        return None
    if words_outcome and extract_embedded_meta_tag(words_outcome.file_name, words_outcome.parent_dir):
        return None
    if season in (None, 1) and episode is not None and rule.min_ep <= episode <= rule.max_ep:
        season = rule.target_season
        episode += rule.episode_offset
    return CommunityAnimeMatch(rule.canonical_title, season, episode, rule.tmdb_id, rule.id)


def extract_explicit_tmdb_tag(file_name: str = "", parent_dir: str = "") -> tuple[int | None, str | None, str]:
    """从文件名或父目录提取显式 `{[tmdbid=...]}` / `{tmdb-12345}` 强锁定标记（委托 media_parser）。"""
    tag = extract_embedded_meta_tag(file_name=file_name, parent_dir=parent_dir)
    if tag is None or tag.tmdb_id is None:
        return None, None, ""
    return tag.tmdb_id, tag.media_type, tag.raw_tag


def extract_parent_season_year(parent_dir: str = "", directory_title: str = "") -> tuple[int | None, int | None]:
    """从多级父目录提取显式单季号与发行年份（委托 media_parser，跳过多季合集范围）。"""
    return _mp_extract_parent_season_year(parent_dir, directory_title)


def validate_identify_word_regex(rule_type: str, pattern: str) -> None:
    """结合 validate_safe_regex 与 sre_parse AST 检查，拦截嵌套量词、重复分支交替与反向引用 ReDoS。"""
    rtype = str(rule_type or "").strip().lower()
    if rtype not in ("ignore", "regex_replace", "tmdb_bind", "ep_offset"):
        return
    text = str(pattern or "").strip()
    if rtype == "ep_offset" and ">>" in text:
        if not validate_mpv2_offset_rule(text):
            raise ValueError("MPv2 定位偏移语法或算术表达式无效")
        locator_part = text.rsplit(">>", 1)[0]
        if "<>" in locator_part:
            front_pat, back_pat = locator_part.split("<>", 1)
            for sub_pat in (front_pat.strip(), back_pat.strip()):
                if sub_pat:
                    assert_safe_regex_pattern(sub_pat)
        elif locator_part.strip():
            assert_safe_regex_pattern(locator_part.strip())
        return
    validate_safe_regex(text)
    assert_safe_regex_pattern(text)


def _is_safe_regex(pattern: str, *, rule_type: str = "regex_replace") -> bool:
    try:
        validate_identify_word_regex(rule_type, pattern)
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
            if not _is_safe_regex(pattern, rule_type=rule_type):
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
        episode_group_id: str | None = None
        if rule_type == "tmdb_bind":
            raw_gid = str(item.get("episode_group_id") or "").strip()
            if raw_gid and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw_gid):
                episode_group_id = raw_gid
        ep_offset = 0
        if rule_type == "ep_offset":
            try:
                ep_offset = max(-5000, min(5000, int(item.get("episode_offset") or 0)))
            except (TypeError, ValueError):
                ep_offset = 0
            if ep_offset == 0 and ">>" not in pattern:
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
                "episode_group_id": episode_group_id,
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


def load_global_identify_words_strict(db: Session) -> list[dict[str, Any]]:
    """严格读取全局识别词（用于 merge 导入写前读取，绝不在 DB/JSON 异常时静默返回空列表覆盖存量规则）。"""
    raw = read_config_raw(db, GLOBAL_IDENTIFY_WORDS_KEY, strict=True)
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise ConfigCorruptedError(GLOBAL_IDENTIFY_WORDS_KEY, f"存量识别词 JSON 损坏: {exc}") from exc
    if not isinstance(raw, list):
        raise ConfigCorruptedError(GLOBAL_IDENTIFY_WORDS_KEY, "存量识别词结构不是列表，已阻止合并覆盖")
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
        elif rtype == "ep_offset" and ">>" in pattern:
            haystack = f"{cur_parent}/{cur_file}" if cur_parent else cur_file
            if "<>" in pattern:
                mp_res = apply_mpv2_offset_word(haystack, pattern)
                if mp_res.matched:
                    if mp_res.new_episode is not None:
                        outcome.episode_override = mp_res.new_episode
                    if mp_res.new_season is not None:
                        outcome.bound_season = mp_res.new_season
                    outcome.matched_rules.append(f"MPv2 定位偏移（{note or pattern}）")
            else:
                outcome.pending_mpv2_rules.append((pattern, note))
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
                    raw_gid = str(rule.get("episode_group_id") or "").strip()
                    if raw_gid and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw_gid):
                        outcome.episode_group_id = raw_gid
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


def apply_pending_mpv2_offset_words(
    outcome: IdentifyWordsOutcome,
    *,
    current_ep: int | None,
) -> tuple[int | None, int | None]:
    """对无 `<>` 的条件型 MPv2 偏移词（如 `千年血战篇-相克谭 >> EP+26`）代入基础集号延迟求值。"""
    if current_ep is None or not outcome.pending_mpv2_rules:
        return None, None
    haystack = f"{outcome.parent_dir}/{outcome.file_name}" if outcome.parent_dir else outcome.file_name
    for pattern, note in outcome.pending_mpv2_rules:
        mp_res = apply_mpv2_offset_word(haystack, pattern, current_ep=current_ep)
        if mp_res.matched:
            if mp_res.new_episode is not None:
                outcome.episode_override = mp_res.new_episode
            if mp_res.new_season is not None:
                outcome.bound_season = mp_res.new_season
            label = f"MPv2 条件偏移（{note or pattern}）"
            if label not in outcome.matched_rules:
                outcome.matched_rules.append(label)
            return mp_res.new_episode, mp_res.new_season
    return None, None


def identify_word_dedup_key(rule: Mapping[str, Any] | dict[str, Any]) -> tuple[Any, ...]:
    """计算识别词规则的语义去重键：包含 enabled 状态（防停用项吞掉同内容启用项），replace/regex_replace/ignore 保持大小写敏感。"""
    enabled = bool(rule.get("enabled", True))
    rtype = str(rule.get("rule_type") or "replace").strip().lower()
    pat_exact = str(rule.get("pattern") or "").strip()
    if rtype == "tmdb_bind":
        return (
            enabled,
            "tmdb_bind",
            pat_exact.casefold(),
            int(rule.get("tmdb_id") or 0),
            str(rule.get("media_type") or "auto").strip().lower(),
            rule.get("season"),
            str(rule.get("episode_group_id") or "").strip(),
        )
    if rtype == "ep_offset":
        return (enabled, "ep_offset", pat_exact.casefold(), int(rule.get("episode_offset") or 0))
    if rtype == "ignore":
        return (enabled, "ignore", pat_exact)
    return (enabled, rtype, pat_exact, str(rule.get("replacement") or ""))


def format_identify_word_line(rule: Mapping[str, Any] | dict[str, Any]) -> str | None:
    """将单条规范化识别词无损序列化为单行便携语法（保留 enabled=False、空字面替换与 media_type='auto'）。"""
    norm = normalize_global_identify_words([dict(rule)])
    if not norm:
        return None
    item = norm[0]
    rtype = item["rule_type"]
    pattern = item["pattern"]
    prefix = "" if item.get("enabled", True) else "[disabled] "
    body: str | None = None
    if rtype == "ignore":
        needs_ignore_prefix = (
            "=>" in pattern
            or "＝＞" in pattern
            or ">>" in pattern
            or bool(_RE_HAS_META_BRACKET.search(pattern))
            or pattern.lower().startswith(("regex:", "re:", "literal:", "ignore:"))
        )
        body = f"ignore: {pattern}" if needs_ignore_prefix else pattern
    elif rtype == "replace":
        repl = str(item.get("replacement") or "")
        needs_literal_prefix = (
            not repl
            or _looks_like_unprefixed_regex_pair(pattern, repl)
            or bool(_RE_HAS_META_BRACKET.search(repl))
            or pattern.lower().startswith(("regex:", "re:", "literal:", "ignore:"))
        )
        body = f"literal: {pattern} => {repl}" if needs_literal_prefix else f"{pattern} => {repl}"
    elif rtype == "regex_replace":
        body = f"regex: {pattern} => {item.get('replacement') or ''}"
    elif rtype == "tmdb_bind":
        tid = item.get("tmdb_id")
        if not tid:
            return None
        parts = [f"tmdbid={int(tid)}", f"type={item.get('media_type') or 'auto'}"]
        if item.get("season") is not None:
            parts.append(f"s={int(item['season'])}")
        if item.get("episode_group_id"):
            parts.append(f"g={item['episode_group_id']}")
        body = f"{pattern} => {{[{';'.join(parts)}]}}"
    elif rtype == "ep_offset":
        if ">>" in pattern:
            body = pattern
        else:
            off = int(item.get("episode_offset") or 0)
            if off == 0:
                return None
            expr = f"EP+{off}" if off > 0 else f"EP{off}"
            body = f"{pattern} >> {expr}"
    return f"{prefix}{body}" if body else None


def export_identify_words_text(words: Iterable[dict[str, Any]]) -> str:
    """将识别词列表导出为带注释头的便携文本（支持直接粘贴回导入接口或分享至其他实例）。"""
    normalized = normalize_global_identify_words(list(words or ()))
    lines: list[str] = []
    seen: set[tuple[Any, ...]] = set()
    for item in normalized:
        key = identify_word_dedup_key(item)
        if key in seen:
            continue
        line = format_identify_word_line(item)
        if line:
            seen.add(key)
            lines.append(line)
    if not lines:
        return ""
    return "\n".join([IDENTIFY_WORDS_SHARE_HEADER, *lines])


def _looks_like_unprefixed_regex_pair(lhs: str, rhs: str) -> bool:
    """仅当包含无歧义正则标记（与前端 identifyWordsCodec.ts 1:1 对齐）时才按正则替换解析，
    绝不将 `花儿与少年(2024)`、`Apple TV+`、`为什么?` 等字面片名误判为正则。"""
    if _RE_REGEX_REPL_BACKREF.search(rhs):
        return True
    without_plain_dots = re.sub(r"(?<!\\)\.(?![*+?{])", "", lhs)
    return bool(_RE_UNAMBIGUOUS_REGEX_LHS.search(without_plain_dots))


def _extract_explicit_type_from_tag(raw_tag: str) -> str | None:
    m = re.search(r"(?:^|[;；,，\s\[])m?type\s*=\s*(auto|tv|movie)\b", raw_tag, re.I)
    return m.group(1).lower() if m else None


def _validate_candidate_rule_dict(candidate: dict[str, Any]) -> dict[str, Any] | None:
    pat = str(candidate.get("pattern") or "").strip()
    repl = str(candidate.get("replacement") or "")
    if not pat or len(pat) > 256 or len(repl) > 256:
        return None
    normalized = normalize_global_identify_words([candidate])
    return normalized[0] if normalized else None


def _parse_single_identify_word_line(line: str, index: int) -> dict[str, Any] | None:
    rid = f"iw_imp_{index}_{uuid.uuid4().hex[:8]}"
    enabled = True
    m_dis = _RE_DISABLED_PREFIX.match(line)
    if m_dis:
        enabled = False
        line = m_dis.group(1).strip()
        if not line:
            return None

    # 0. 显式 `literal: pattern => replacement`（支持空字面替换与含特殊符号字面词无损往返）与 `ignore: pattern`
    m_lit = _RE_LITERAL_PREFIX_RULE.match(line)
    if m_lit:
        pattern = m_lit.group(1).strip()
        replacement = m_lit.group(2) if m_lit.group(2) is not None else (m_lit.group(3) or "")
        return _validate_candidate_rule_dict(
            {"id": rid, "enabled": enabled, "rule_type": "replace", "pattern": pattern, "replacement": replacement}
        )
    if re.match(r"^literal\s*:", line, re.I):
        return None

    m_ign = _RE_IGNORE_PREFIX_RULE.match(line)
    if m_ign:
        return _validate_candidate_rule_dict(
            {"id": rid, "enabled": enabled, "rule_type": "ignore", "pattern": m_ign.group(1).strip()}
        )

    # 1. 显式 `regex: pattern => replacement`
    m_re = _RE_REGEX_PREFIX_RULE.match(line)
    if m_re:
        pattern = m_re.group(1).strip()
        replacement = m_re.group(2) if m_re.group(2) is not None else (m_re.group(3) or "")
        return _validate_candidate_rule_dict(
            {"id": rid, "enabled": enabled, "rule_type": "regex_replace", "pattern": pattern, "replacement": replacement}
        )
    if re.match(r"^re(?:gex)?\s*:", line, re.I):
        return None

    # 2. 集号偏移（含简单 `关键词 >> EP+12` 与完整 MPv2 `前词 <> 后词 >> EP+12` / `词 >> S02:EP-12`）
    if ">>" in line and "=>" not in line and "＝＞" not in line:
        m_off = _RE_SIMPLE_EP_OFFSET.match(line)
        if m_off and "<>" not in m_off.group(1):
            pattern = m_off.group(1).strip()
            offset = int(m_off.group(2))
            if offset == 0 or not (-5000 <= offset <= 5000):
                return None
            return _validate_candidate_rule_dict(
                {"id": rid, "enabled": enabled, "rule_type": "ep_offset", "pattern": pattern, "episode_offset": offset}
            )
        if _is_safe_regex(line, rule_type="ep_offset"):
            return _validate_candidate_rule_dict(
                {"id": rid, "enabled": enabled, "rule_type": "ep_offset", "pattern": line, "episode_offset": 0}
            )
        return None

    # 3. `左项 => 右项`（直绑 TMDB / 右项为空屏蔽 / MoviePilot 正则替换 / 普通文本替换）
    if "=>" in line or "＝＞" in line:
        m_arr = _RE_ARROW_RULE.match(line)
        if not m_arr:
            return None
        pattern = m_arr.group(1).strip()
        rhs_raw = m_arr.group(2)
        rhs = rhs_raw.strip()
        if not pattern:
            return None
        if _RE_HAS_META_BRACKET.search(rhs):
            tag = extract_embedded_meta_tag(file_name=rhs)
            if tag is None or not tag.tmdb_id:
                return None
            leftover = rhs.replace(tag.raw_tag, "").strip()
            if leftover:
                return None
            explicit_mt = _extract_explicit_type_from_tag(tag.raw_tag) or tag.media_type or "auto"
            return _validate_candidate_rule_dict(
                {
                    "id": rid,
                    "enabled": enabled,
                    "rule_type": "tmdb_bind",
                    "pattern": pattern,
                    "tmdb_id": tag.tmdb_id,
                    "media_type": explicit_mt,
                    "season": tag.season,
                    "episode_group_id": tag.episode_group_id,
                }
            )
        if not rhs:
            if _looks_like_unprefixed_regex_pair(pattern, ""):
                if not _is_safe_regex(pattern, rule_type="regex_replace"):
                    return None
                return _validate_candidate_rule_dict(
                    {"id": rid, "enabled": enabled, "rule_type": "regex_replace", "pattern": pattern, "replacement": ""}
                )
            return _validate_candidate_rule_dict(
                {"id": rid, "enabled": enabled, "rule_type": "replace", "pattern": pattern, "replacement": ""}
            )
        if _looks_like_unprefixed_regex_pair(pattern, rhs):
            if not _is_safe_regex(pattern, rule_type="regex_replace"):
                return None
            return _validate_candidate_rule_dict(
                {"id": rid, "enabled": enabled, "rule_type": "regex_replace", "pattern": pattern, "replacement": rhs}
            )
        return _validate_candidate_rule_dict(
            {"id": rid, "enabled": enabled, "rule_type": "replace", "pattern": pattern, "replacement": rhs}
        )

    # 4. 单行内嵌 `{[tmdbid=...]}` / `{tmdb-...}` 直绑规则（无 `=>`）
    if _RE_HAS_META_BRACKET.search(line):
        tag = extract_embedded_meta_tag(file_name=line)
        if tag is None or not tag.tmdb_id or not tag.raw_tag:
            return None
        cleaned_pat = line.replace(tag.raw_tag, "").strip()
        if not cleaned_pat or _RE_HAS_META_BRACKET.search(cleaned_pat):
            return None
        explicit_mt = _extract_explicit_type_from_tag(tag.raw_tag) or tag.media_type or "auto"
        return _validate_candidate_rule_dict(
            {
                "id": rid,
                "enabled": enabled,
                "rule_type": "tmdb_bind",
                "pattern": cleaned_pat,
                "tmdb_id": tag.tmdb_id,
                "media_type": explicit_mt,
                "season": tag.season,
                "episode_group_id": tag.episode_group_id,
            }
        )

    if "<>" in line:
        return None

    # 5. 纯屏蔽词 / 安全屏蔽正则
    return _validate_candidate_rule_dict(
        {"id": rid, "enabled": enabled, "rule_type": "ignore", "pattern": line}
    )


def parse_identify_words_import(text: str) -> dict[str, Any]:
    """解析并校验导入的识别词内容（同时支持 JSON 结构化规则包与 MoviePilot 逐行语法，含去重与防滥用限制）。"""
    if not isinstance(text, str):
        raise ValueError("导入内容必须为文本字符串")
    if len(text) > MAX_IDENTIFY_WORDS_IMPORT_CHARS:
        raise ValueError(f"导入内容超过长度上限（最多 {MAX_IDENTIFY_WORDS_IMPORT_CHARS // 1024} KB），请精简后分批导入")

    trimmed = text.strip()
    if not trimmed:
        return {
            "format": "empty",
            "items": [],
            "rules": [],
            "duplicates": 0,
            "invalid_lines": [],
            "skipped": 0,
        }

    looks_like_json = (
        (trimmed.startswith("{") and not re.match(r"^\{(?:\[|\s*tmdb)", trimmed, re.I))
        or (trimmed.startswith("[") and ('":' in trimmed or trimmed.startswith("[{") or trimmed == "[]"))
    )
    if looks_like_json:
        try:
            parsed_obj = json.loads(trimmed)
        except ValueError as exc:
            raise ValueError("粘贴的 JSON 备份格式不完整或语法无效，请检查是否漏复制了括号") from exc
        raw_list: list[Any] | None = None
        if isinstance(parsed_obj, list):
            raw_list = parsed_obj
        elif isinstance(parsed_obj, dict):
            for list_key in ("items", "rules", "words"):
                if isinstance(parsed_obj.get(list_key), list):
                    raw_list = parsed_obj[list_key]
                    break
        if raw_list is None:
            raise ValueError("JSON 备份中未找到有效的识别词列表字段（items / rules）")
        if len(raw_list) > MAX_IDENTIFY_WORDS_IMPORT_LINES:
            raise ValueError(f"单次导入条目数超出上限（最多 {MAX_IDENTIFY_WORDS_IMPORT_LINES} 条）")

        items: list[dict[str, Any]] = []
        invalid_lines: list[str] = []
        duplicates = 0
        seen: set[tuple[Any, ...]] = set()
        for idx, entry in enumerate(raw_list, start=1):
            if not isinstance(entry, dict):
                invalid_lines.append(f"第 {idx} 项不是有效的规则对象")
                continue
            valid_item = _validate_candidate_rule_dict(entry)
            if valid_item is None:
                invalid_lines.append(f"第 {idx} 项字段不完整或包含不安全正则")
                continue
            key = identify_word_dedup_key(valid_item)
            if key in seen:
                duplicates += 1
                continue
            seen.add(key)
            items.append(valid_item)
        if len(items) > MAX_IDENTIFY_WORDS_RULES:
            raise ValueError(f"有效识别词数量超过上限（最多 {MAX_IDENTIFY_WORDS_RULES} 条）")
        return {
            "format": "json",
            "items": items,
            "rules": items,
            "duplicates": duplicates,
            "invalid_lines": invalid_lines,
            "skipped": duplicates + len(invalid_lines),
        }

    raw_lines = trimmed.splitlines()
    if len(raw_lines) > MAX_IDENTIFY_WORDS_IMPORT_LINES:
        raise ValueError(f"导入文本行数超过上限（最多 {MAX_IDENTIFY_WORDS_IMPORT_LINES} 行）")

    items = []
    invalid_lines = []
    duplicates = 0
    seen = set()
    for idx, raw_line in enumerate(raw_lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        parsed_rule = _parse_single_identify_word_line(line, idx)
        if parsed_rule is None:
            invalid_lines.append(line[:200])
            continue
        key = identify_word_dedup_key(parsed_rule)
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        items.append(parsed_rule)

    if len(items) > MAX_IDENTIFY_WORDS_RULES:
        raise ValueError(f"有效识别词数量超过上限（最多 {MAX_IDENTIFY_WORDS_RULES} 条）")
    return {
        "format": "text",
        "items": items,
        "rules": items,
        "duplicates": duplicates,
        "invalid_lines": invalid_lines,
        "skipped": duplicates + len(invalid_lines),
    }


def import_global_identify_words(
    db: Session,
    *,
    text: str,
    mode: str = "merge",
) -> dict[str, Any]:
    """解析便携识别词文本或 JSON，并按 merge（去重合并）或 replace（全量替换）落库。"""
    clean_mode = str(mode or "merge").strip().lower()
    if clean_mode not in ("merge", "replace"):
        raise ValueError("导入模式仅支持 merge（合并）或 replace（替换）")

    parsed = parse_identify_words_import(text)
    incoming = list(parsed["items"])
    if not incoming:
        if parsed["invalid_lines"]:
            raise ValueError("导入内容中没有可用的识别词规则，请检查语法或正则表达式是否安全")
        raise ValueError("请提供至少一条有效的识别词规则（禁止空内容覆盖清空）")

    if clean_mode == "replace":
        if len(incoming) > MAX_IDENTIFY_WORDS_RULES:
            raise ValueError(f"识别词总数不能超过 {MAX_IDENTIFY_WORDS_RULES} 条")
        saved = save_global_identify_words(db, incoming)
        return {
            "added": len(saved),
            "skipped": int(parsed["skipped"]),
            "total": len(saved),
            "items": saved,
        }

    existing = load_global_identify_words_strict(db)
    seen = {identify_word_dedup_key(r) for r in existing}
    merged = list(existing)
    added = 0
    dup_existing = 0
    for rule in incoming:
        key = identify_word_dedup_key(rule)
        if key in seen:
            dup_existing += 1
            continue
        seen.add(key)
        merged.append(rule)
        added += 1

    if len(merged) > MAX_IDENTIFY_WORDS_RULES:
        raise ValueError(f"合并后识别词总数超出上限（最多 {MAX_IDENTIFY_WORDS_RULES} 条）")
    saved = save_global_identify_words(db, merged) if added > 0 else existing
    return {
        "added": added,
        "skipped": int(parsed["skipped"]) + dup_existing,
        "total": len(saved),
        "items": saved,
    }


__all__ = [
    "GLOBAL_IDENTIFY_WORDS_KEY",
    "GLOBAL_RULE_TYPES",
    "IDENTIFY_WORDS_SHARE_HEADER",
    "MAX_IDENTIFY_WORDS_IMPORT_CHARS",
    "MAX_IDENTIFY_WORDS_RULES",
    "IdentifyWordsOutcome",
    "CommunityAnimeMatch",
    "apply_community_anime_rules_fallback",
    "apply_global_identify_words",
    "export_identify_words_text",
    "extract_explicit_tmdb_tag",
    "extract_parent_season_year",
    "format_identify_word_line",
    "get_global_identify_words",
    "identify_word_dedup_key",
    "import_global_identify_words",
    "load_global_identify_words_strict",
    "normalize_global_identify_words",
    "parse_identify_words_import",
    "save_global_identify_words",
    "validate_identify_word_regex",
]
