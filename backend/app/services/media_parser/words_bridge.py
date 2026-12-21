"""MPv2 内嵌标签 `{[tmdbid=...]}` 与 `前定位词 <> 后定位词 >> EP+偏移` 安全 AST 算术桥接（严禁 eval）。"""

from __future__ import annotations

import ast
from dataclasses import dataclass
import logging
import re
from typing import Iterable

logger = logging.getLogger(__name__)

# MPv2 内嵌元数据标签：{[tmdbid=12345;type=tv;g=abc123;s=2;e=5]}
_RE_MPV2_META_TAG = re.compile(r"\{\[\s*([^\]\}]{1,200})\s*\]\}")
# 兼容现有显式 TMDB 标记：{tmdb-12345} / {tmdbid-12345} / [tmdb=12345] / {tmdb-tv-12345}
_RE_LEGACY_TMDB_TAG = re.compile(
    r"[\{\[\(（]\s*tmdb(?:id)?[\s\-_:=]+(?:(?P<mtype>tv|movie)[\s\-_:=]+)?(?P<tid>\d{1,10})\s*[\}\]\）\)]",
    re.I,
)

# 安全 AST 求值硬边界（防深嵌套/超大数/恶意节点 DoS）
_MAX_EXPR_LEN = 64
_MAX_AST_NODES = 25
_MAX_AST_DEPTH = 8
_MAX_INTERMEDIATE_ABS = 100_000
_MIN_EP_RESULT = 1
_MAX_EP_RESULT = 9999
_ALLOWED_VAR_NAMES = frozenset({"EP", "ep", "E", "e"})


@dataclass(frozen=True, slots=True)
class EmbeddedMetaTag:
    """从文件名或父目录解析出的显式内嵌标签。"""

    tmdb_id: int | None = None
    media_type: str | None = None
    episode_group_id: str | None = None
    season: int | None = None
    episode: int | None = None
    raw_tag: str = ""


@dataclass(frozen=True, slots=True)
class OffsetWordResult:
    """执行 MPv2 定位偏移词后的结果。"""

    matched: bool = False
    new_episode: int | None = None
    new_season: int | None = None
    rule_text: str = ""


def _parse_int_bounded(raw: str | None, *, lo: int, hi: int) -> int | None:
    s = str(raw or "").strip()
    if not s or not (s.isascii() and s.isdigit()):
        return None
    val = int(s)
    return val if lo <= val <= hi else None


def extract_embedded_meta_tag(file_name: str = "", parent_dir: str = "") -> EmbeddedMetaTag | None:
    """提取 MPv2 `{[tmdbid=...;type=...;g=...;s=...;e=...]}` 或 `{tmdb-12345}` 标签（文件名优先于父目录）。"""
    candidates: list[str] = []
    if file_name:
        candidates.append(str(file_name))
    if parent_dir:
        segs = [s.strip() for s in str(parent_dir).replace("\\", "/").split("/") if s.strip()]
        candidates.extend(reversed(segs))

    for text in candidates:
        m_mp = _RE_MPV2_META_TAG.search(text)
        if m_mp:
            body = m_mp.group(1)
            kv: dict[str, str] = {}
            for part in re.split(r"[;；,，]+", body):
                seg = part.strip()
                if not seg or "=" not in seg:
                    continue
                k, v = seg.split("=", 1)
                kv[k.strip().lower()] = v.strip()
            tid = _parse_int_bounded(kv.get("tmdbid") or kv.get("tmdb"), lo=1, hi=9_999_999_999)
            raw_mt = str(kv.get("type") or kv.get("mtype") or "").strip().lower()
            mtype = raw_mt if raw_mt in ("tv", "movie") else None
            group_id = str(kv.get("g") or kv.get("group") or kv.get("episode_group") or "").strip() or None
            if group_id and not re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", group_id):
                group_id = None
            season = _parse_int_bounded(kv.get("s") or kv.get("season"), lo=0, hi=99)
            episode = _parse_int_bounded(kv.get("e") or kv.get("ep") or kv.get("episode"), lo=0, hi=9999)
            if any(x is not None for x in (tid, mtype, group_id, season, episode)):
                return EmbeddedMetaTag(
                    tmdb_id=tid,
                    media_type=mtype,
                    episode_group_id=group_id,
                    season=season,
                    episode=episode,
                    raw_tag=m_mp.group(0),
                )

        m_leg = _RE_LEGACY_TMDB_TAG.search(text)
        if m_leg:
            tid = _parse_int_bounded(m_leg.group("tid"), lo=1, hi=9_999_999_999)
            if tid is not None:
                raw_mt = str(m_leg.group("mtype") or "").strip().lower()
                mtype = raw_mt if raw_mt in ("tv", "movie") else None
                return EmbeddedMetaTag(
                    tmdb_id=tid,
                    media_type=mtype,
                    raw_tag=m_leg.group(0),
                )
    return None


def strip_embedded_meta_tags(text: str | None) -> str:
    """从文本中剥离 `{[tmdbid=...]}` 与 `{tmdb-12345}` 标记，避免渗入标题。"""
    s = str(text or "")
    if not s:
        return ""
    s = _RE_MPV2_META_TAG.sub(" ", s)
    s = _RE_LEGACY_TMDB_TAG.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def _eval_ast_node(node: ast.AST, ep: int, depth: int) -> int:
    if depth > _MAX_AST_DEPTH:
        raise ValueError("AST depth exceeded")
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body, ep, depth + 1)
    if isinstance(node, ast.Constant):
        # 严格排除 bool（Python 中 isinstance(True, int) 为 True）及 float/str/bytes
        if type(node.value) is not int:
            raise ValueError("Non-integer constant")
        val = int(node.value)
        if abs(val) > _MAX_INTERMEDIATE_ABS:
            raise ValueError("Constant out of bounds")
        return val
    if isinstance(node, ast.Name):
        if node.id not in _ALLOWED_VAR_NAMES:
            raise ValueError(f"Unsupported identifier: {node.id}")
        return int(ep)
    if isinstance(node, ast.UnaryOp):
        operand = _eval_ast_node(node.operand, ep, depth + 1)
        if isinstance(node.op, ast.UAdd):
            return operand
        if isinstance(node.op, ast.USub):
            res = -operand
            if abs(res) > _MAX_INTERMEDIATE_ABS:
                raise ValueError("Overflow")
            return res
        raise ValueError(f"Unsupported unary op: {type(node.op).__name__}")
    if isinstance(node, ast.BinOp):
        left = _eval_ast_node(node.left, ep, depth + 1)
        right = _eval_ast_node(node.right, ep, depth + 1)
        if isinstance(node.op, ast.Add):
            res = left + right
        elif isinstance(node.op, ast.Sub):
            res = left - right
        elif isinstance(node.op, ast.Mult):
            res = left * right
        elif isinstance(node.op, ast.FloorDiv):
            if right == 0:
                raise ValueError("Division by zero")
            res = left // right
        elif isinstance(node.op, ast.Mod):
            if right == 0:
                raise ValueError("Modulo by zero")
            res = left % right
        else:
            # 显式拒绝 Pow (**), LShift (<<), RShift (>>), Div (/), BitOp 等
            raise ValueError(f"Unsupported binary op: {type(node.op).__name__}")
        if abs(res) > _MAX_INTERMEDIATE_ABS:
            raise ValueError("Intermediate value out of bounds")
        return res
    raise ValueError(f"Unsupported AST node: {type(node).__name__}")


def safe_eval_ep_expr(expr: str | None, ep: int) -> int | None:
    """纯 AST 安全集号算术求值（支持 EP+12 / EP-12 / 2*EP-1 / EP//2+1；绝不调用 eval）。"""
    if isinstance(ep, bool) or not isinstance(ep, int) or ep < 0 or ep > _MAX_EP_RESULT:
        return None
    raw = str(expr or "").strip()
    if not raw or len(raw) > _MAX_EXPR_LEN:
        return None
    # 快捷支持单偏移写法如 "+12" / "-12" → "EP+12" / "EP-12"
    if re.fullmatch(r"[+-]\s*\d{1,5}", raw):
        raw = f"EP{raw}"
    # 字符集白名单预检，快速拒掉非法/注入字符
    if not re.fullmatch(r"[0-9EPep+\-*/%\s()]+", raw):
        return None
    # 拒绝单 `/`（防止浮点除），允许 `//`；拒绝 `**`
    if "**" in raw or re.search(r"(?<!/)/(?!/)", raw):
        return None
    try:
        tree = ast.parse(raw, mode="eval")
    except SyntaxError as exc:
        logger.debug("safe_eval_ep_expr syntax error expr=%r: %s", raw, exc)
        return None
    node_count = sum(1 for _ in ast.walk(tree))
    if node_count > _MAX_AST_NODES:
        return None
    try:
        val = _eval_ast_node(tree, ep, 0)
    except (ValueError, ArithmeticError) as exc:
        logger.debug("safe_eval_ep_expr eval rejected expr=%r: %s", raw, exc)
        return None
    if not (_MIN_EP_RESULT <= val <= _MAX_EP_RESULT):
        return None
    return val


def _is_safe_pattern(pattern: str) -> bool:
    from app.core.net_safety import validate_safe_regex

    if not pattern or len(pattern) > 256:
        return False
    try:
        validate_safe_regex(pattern)
        return True
    except ValueError as exc:
        logger.debug("unsafe mpv2 offset pattern %r: %s", pattern, exc)
        return False


def _build_mpv2_locator_pattern(front_pat: str, back_pat: str) -> str:
    """用非捕获组安全包裹两侧定位词，并以具名分组提取集号（彻底免疫 `|` 交替与用户括号分组劫持）。"""
    front_part = rf"(?:{front_pat})\s*" if front_pat else ""
    back_part = rf"\s*(?:{back_pat})" if back_pat else ""
    return rf"{front_part}[EePp第]?\s*(?P<__mpv2_ep>\d{{1,4}})\s*[集话話期]?{back_part}"


def _parse_mpv2_expr_part(expr_raw: str) -> tuple[int | None, str]:
    m_se_expr = re.fullmatch(r"[Ss](\d{1,2})[\s:]*(?:[Ee](?![Pp]))?\{?\s*([^}]+?)\s*\}?", expr_raw)
    if m_se_expr:
        return int(m_se_expr.group(1)), m_se_expr.group(2).strip()
    return None, expr_raw.strip("{} ")


def validate_mpv2_offset_rule(rule_line: str) -> bool:
    """校验 MPv2 `>>` 定位/条件偏移词的正则安全性与 AST 表达式语法有效性。"""
    line = str(rule_line or "").strip()
    if not line or ">>" not in line:
        return False
    locator_part, expr_part = line.rsplit(">>", 1)
    expr_raw = expr_part.strip()
    if not expr_raw:
        return False
    _target_season, expr_clean = _parse_mpv2_expr_part(expr_raw)
    # R2-B1: 多采样点可满足性探测（放行 EP-12 / EP-2000 / 25-EP 等负偏移，同时拦 EP//0 / 0*EP / EP-99999 / 非法 AST）
    if not any(safe_eval_ep_expr(expr_clean, p) is not None for p in (1, 2, 13, 25, 50, 100, 500, 2000, 5000)):
        return False
    if "<>" in locator_part:
        front_pat, back_pat = locator_part.split("<>", 1)
        front_pat, back_pat = front_pat.strip(), back_pat.strip()
        if not front_pat and not back_pat:
            return False
        if front_pat and not _is_safe_pattern(front_pat):
            return False
        if back_pat and not _is_safe_pattern(back_pat):
            return False
        combined = _build_mpv2_locator_pattern(front_pat, back_pat)
        if not _is_safe_pattern(combined):
            return False
        try:
            re.compile(combined, re.I)
        except re.error as exc:
            logger.debug("invalid mpv2 locator regex %r: %s", combined, exc)
            return False
        return True
    cond_pat = locator_part.strip()
    if cond_pat:
        if not _is_safe_pattern(cond_pat):
            return False
        try:
            re.compile(cond_pat, re.I)
        except re.error as exc:
            logger.debug("invalid mpv2 condition regex %r: %s", cond_pat, exc)
            return False
    return True


def apply_mpv2_offset_word(
    text: str,
    rule_line: str,
    *,
    current_ep: int | None = None,
) -> OffsetWordResult:
    """解析并执行单条 MPv2 定位偏移词：`前定位词 <> 后定位词 >> EP+12`（可选前置目标季 `S02 >> EP-12`）。"""
    line = str(rule_line or "").strip()
    if not line or ">>" not in line:
        return OffsetWordResult()

    locator_part, expr_part = line.rsplit(">>", 1)
    expr_raw = expr_part.strip()
    if not expr_raw:
        return OffsetWordResult()

    target_season, expr_clean = _parse_mpv2_expr_part(expr_raw)
    src = str(text or "")
    extracted_ep: int | None = current_ep

    if "<>" in locator_part:
        front_pat, back_pat = locator_part.split("<>", 1)
        front_pat = front_pat.strip()
        back_pat = back_pat.strip()
        if not front_pat and not back_pat:
            return OffsetWordResult()
        if front_pat and not _is_safe_pattern(front_pat):
            return OffsetWordResult()
        if back_pat and not _is_safe_pattern(back_pat):
            return OffsetWordResult()
        combined = _build_mpv2_locator_pattern(front_pat, back_pat)
        if not _is_safe_pattern(combined):
            return OffsetWordResult()
        try:
            m_loc = re.search(combined, src, re.I)
        except re.error as exc:
            logger.debug("mpv2 locator search failed %r: %s", combined, exc)
            return OffsetWordResult()
        if not m_loc:
            return OffsetWordResult()
        raw_ep = m_loc.groupdict().get("__mpv2_ep")
        if not raw_ep or not raw_ep.isdigit():
            return OffsetWordResult()
        extracted_ep = int(raw_ep)
    else:
        cond_pat = locator_part.strip()
        if cond_pat:
            if not _is_safe_pattern(cond_pat):
                return OffsetWordResult()
            try:
                if not re.search(cond_pat, src, re.I):
                    return OffsetWordResult()
            except re.error as exc:
                logger.debug("mpv2 condition search failed %r: %s", cond_pat, exc)
                return OffsetWordResult()

    if extracted_ep is None:
        return OffsetWordResult()
    new_ep = safe_eval_ep_expr(expr_clean, extracted_ep)
    if new_ep is None:
        return OffsetWordResult()
    return OffsetWordResult(
        matched=True,
        new_episode=new_ep,
        new_season=target_season,
        rule_text=line,
    )


def apply_mpv2_offset_rules(
    text: str,
    rules: Iterable[str],
    *,
    current_ep: int | None = None,
) -> OffsetWordResult:
    """顺序执行多条 MPv2 定位偏移词，命中第一条有效规则即返回。"""
    for rule in rules or ():
        res = apply_mpv2_offset_word(text, str(rule or ""), current_ep=current_ep)
        if res.matched:
            return res
    return OffsetWordResult()


__all__ = [
    "EmbeddedMetaTag",
    "OffsetWordResult",
    "apply_mpv2_offset_rules",
    "apply_mpv2_offset_word",
    "extract_embedded_meta_tag",
    "safe_eval_ep_expr",
    "strip_embedded_meta_tags",
    "validate_mpv2_offset_rule",
]
