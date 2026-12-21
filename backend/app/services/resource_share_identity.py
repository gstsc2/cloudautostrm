"""v3.3.0 WP-1: 资源搜索分享链接身份规范化、去重合并、综合打分、TMDB 提权与季感知查询构造。

从 resource_search.py / resource_search_providers.py / drama_share_autoupdate.py 拆薄而出，
严守结构棘轮与 INV-46 不变量：
1. 保留非根子目录 fid 的规范化去重键 `(drive_type, share_code, subdir_fid)`；
2. 画质 × 集数/季覆盖 × 时效透明综合打分 `rank_score`（0-1000）；
3. 聚影本地 TMDB 提权（0 额外请求）与 RE0 TMDB 透传/详情页提权；
4. 进度索引季感知推导（严禁访问不存在的 `task.season`）与 `search_queries` / `match_names` 拆分。
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import html
import json
import logging
import re
from typing import Any, Iterable
import unicodedata
from urllib.parse import parse_qs, unquote, urlparse, urlunparse

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.extensions.adapters.adapter_factory import AdapterFactory
from app.models.drama_episode_progress_index import DramaEpisodeProgressIndex
from app.services.drama_quality_policy import parse_media_quality
from app.services.drama_update_progress import resolve_tmdb_latest_aired_episode
from app.services.media_parser import parse_media_path
from app.services.media_parser.normalizers import parse_cn_number

logger = logging.getLogger(__name__)

_ROOT_FID_TOKENS = frozenset({"", "0", "root"})
_MAGNET_BTIH_RE = re.compile(r"(?:^|[?&])xt=urn:btih:([A-Za-z0-9]+)", re.IGNORECASE)
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_BASE32_32_RE = re.compile(r"^[A-Z2-7]{32}$")
_LIST_SHARE_FID_RE = re.compile(r"/list/share/([^?#]+)", re.IGNORECASE)
_LIST_SHARE_FID_LABEL_RE = re.compile(r"^([A-Za-z0-9_]{2,128})-(.+)$")
_ALIYUN_FOLDER_RE = re.compile(r"/s/([A-Za-z0-9_-]+)/folder/([A-Za-z0-9_-]{2,128})", re.IGNORECASE)
_SHARE_CODE_S_RE = re.compile(r"/(?:s|ps|123pan)/([A-Za-z0-9_-]{3,128})", re.IGNORECASE)
_ALIYUN_SHARE_RE = re.compile(r"/(?:s|t)/([A-Za-z0-9_-]{3,128})", re.IGNORECASE)
_CLOUD189_T_RE = re.compile(r"/(?:t|s)/([A-Za-z0-9_-]{3,128})", re.IGNORECASE)
_CLOUD139_WI_RE = re.compile(r"/(?:(?:w|m)/i|share|s)/([A-Za-z0-9_-]{3,128})", re.IGNORECASE)

_SEASON_MARKER_RE = re.compile(
    r"(?:第\s*(?:\d{1,2}|[一二三四五六七八九十]+)\s*季|\bS0?\d{1,2}\b|\bSeason\s*\d{1,2}\b)", re.IGNORECASE,
)
_CN_SEASON_RE = re.compile(r"第\s*(\d{1,2}|[一二三四五六七八九十]+)\s*季")
_FULL_SERIES_RE = re.compile(r"(?:全\s*(\d{1,4})\s*[集话話期]|全集|完结|完結|complete|full\s*season)", re.IGNORECASE)
_UPDATED_TO_EP_RE = re.compile(r"(?:更(?:新)?至|连载至|已更)\s*第?\s*(\d{1,4})\s*[集话話期]?", re.IGNORECASE)
# 综艺日期更新线索：避免把 `更新至1217期` / `更至12.17` / `更新20261217期` / `2026-12-17` 误判成假集号
_UPDATED_DATE_FULL_RE = re.compile(
    r"(?:(更(?:新)?(?:至)?|连载至|已更)\s*)?((?:19|20)\d{2})[-./年](1[0-2]|0?[1-9])[-./月]([12]\d|3[01]|0?[1-9])(?![\d])日?\s*期?",
    re.IGNORECASE,
)
_UPDATED_DATE_COMPACT8_RE = re.compile(
    r"(?:(更(?:新)?(?:至)?|连载至|已更)\s*)?((?:19|20)\d{2})(1[0-2]|0[1-9])([12]\d|3[01]|0[1-9])\s*期?", re.IGNORECASE,
)
_UPDATED_DATE_DOT_RE = re.compile(
    r"(?:更(?:新)?(?:至)?|连载至|已更)\s*(1[0-2]|0?[1-9])[.\-/月]([12]\d|3[01]|0?[1-9])(?![\d集话話])日?\s*期?(?![集话話])",
    re.IGNORECASE,
)
_UPDATED_DATE_MMDD_RE = re.compile(
    r"(?:更(?:新)?(?:至)?|连载至|已更)\s*(1[0-2]|0[1-9])([12]\d|3[01]|0[1-9])\s*期(?![集话話])", re.IGNORECASE,
)
_EP_RANGE_RE = re.compile(r"\bE(?:P)?\s*(\d{1,4})\s*[-~～]\s*E?(?:P)?\s*(\d{1,4})\b", re.IGNORECASE)
_TRAILER_NOISE_RE = re.compile(
    r"(?:预告|預告|花絮|先导片|先導片|样片|樣片|片花|特辑|\btrailer\b|\bteaser\b|\bsample\b|\bpv\b|\bcm\b)",
    re.IGNORECASE,
)

_CN_DIGIT_MAP = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}

from app.services.drive_type_aliases import DRIVE_TYPE_ALIAS_MAP as _DRIVE_ALIAS_MAP, normalize_drive_type


def _canonical_drive(raw: str | None) -> str:
    norm = normalize_drive_type(raw) or str(raw or "").strip().lower()
    return "123" if norm == "123pan" else norm


def _clean_subdir_fid(raw: str | None, *, from_list_share: bool = False, drive_type: str = "") -> str:
    s = unquote(str(raw or "")).strip().strip("/")
    if not s or s.lower() in _ROOT_FID_TOKENS:
        return ""
    if "/" in s:
        parts = [p.strip() for p in s.split("/") if p.strip()]
        if not parts:
            return ""
        if from_list_share or parts[0].lower() in ("list", "share", "folder"):
            s = parts[-1]
        else:
            s = "/".join(parts)
    if from_list_share and (m_lbl := _LIST_SHARE_FID_LABEL_RE.match(s)):
        fid_part, label = m_lbl.groups()
        numeric_fid = drive_type in ("guangya", "115", "123", "123pan") and fid_part.isdigit() and len(fid_part) >= 4
        hex_fid = drive_type in ("", "quark", "uc") and re.fullmatch(r"[0-9a-fA-F]{32}", fid_part)
        # 夸克和 UC 的短目录编号仍可带明确的中文或带空格的显示名。
        display_label = drive_type in ("quark", "uc") and len(fid_part) < 32 and re.search(r"[^\x00-\x7f]|\s", label)
        if numeric_fid or hex_fid or display_label:
            s = fid_part
    return "" if s.lower() in _ROOT_FID_TOKENS else s


def _first_param(qs: dict[str, list[str]], keys: tuple[str, ...]) -> str:
    lower_map = {k.lower(): v for k, v in qs.items()}
    for key in keys:
        vals = lower_map.get(key.lower())
        if vals:
            val = str(vals[0] or "").strip()
            if val:
                return val
    return ""


def _parse_fragment_query(fragment: str) -> tuple[str, dict[str, list[str]]]:
    frag = str(fragment or "").strip()
    if "?" in frag:
        fpath, fq = frag.split("?", 1)
        return fpath, parse_qs(fq, keep_blank_values=False)
    return frag, {}


_INVISIBLE = str.maketrans("", "", "\u00ad\u200b\u200c\u200d\u200e\u200f\ufeff\u2060")
_PROBE_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u202a-\u202e\u2061-\u206f]")
_FULLWIDTH_SEPARATORS = {"？": "?", "＝": "=", "＆": "&", "＃": "#"}
_URL_SEPARATOR_RE = re.compile(r"[？＆](?=[\w.-]+[=＝]|提取码|访问码|密码|口令)|[＝＃](?=[A-Za-z0-9_/-])")
# 只在独立主机的边界补协议，不能截取用户信息、其他域名、路径或参数里的网盘域名。
_DRIVE_HOST = (
    r"(?<![a-z0-9.@/\\=+-])(?://)?(?:[a-z0-9-]+\.)*(?:"
    + "|".join(AdapterFactory.URL_PATTERNS) + r")\.?(?=[:/?#\s]|$)"
)
_SHARE_START_RE = re.compile(r"https?://|(?P<bare>" + _DRIVE_HOST + ")", re.I | re.ASCII)
_NEXT_URL_RE = re.compile(r"(?:https?|ftp)://|" + _DRIVE_HOST, re.I | re.ASCII)
_HASH_PWD_NOTE_RE = re.compile(r"#[A-Za-z0-9]{4,8}(?=[（(【\[，。；：、！《\u4e00-\u9fff])")
_PWD_NOISE = frozenset({"http", "https", "ftp", "www", "none", "null", "无", "暂无"})
_EXTRACT_CODE_INLINE_RE = re.compile(
    r"(?:提取码|访问码|密码|口令|pwd|passcode|password)[^\S\r\n]*(?:[:：=][^\S\r\n]*)?([A-Za-z0-9]{4,8})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# 从关键词起匹配，前导空白和左括号只在命中后向前剥离，避免反复尝试空白的不同切分。
_GLUED_OPEN_RE = re.compile(r"(?:%EF%BC%88|%28|%E3%80%90|%5B|[（(\[【])\Z", re.I)
_GLUED_PASSCODE_IN_URL_RE = re.compile(
    r"(?:%E8%AE%BF%E9%97%AE%E7%A0%81|%E6%8F%90%E5%8F%96%E7%A0%81|%E5%AF%86%E7%A0%81|%E5%8F%A3%E4%BB%A4|访问码|提取码|密码|口令)"
    r"(?:%EF%BC%9A|%3A|%3D|%20|\+|[：:=\t ])*+"
    r"([A-Za-z0-9]{4,8})(?![A-Za-z0-9])"
    r"(?:%20|\+)*+"
    r"(?:%EF%BC%89|%29|%E3%80%91|%5D|[)）\]】])?",
    re.IGNORECASE,
)
_MAGNET_IN_TEXT_RE = re.compile(r"""magnet:\?[^\s"'<>《》「」【】，,；;！!。？、（）]+""", re.I)
_HTTP_URL_BODY = r"""[^\x00-\x20\x7f-\U0010ffff"'<>;,!]+"""
_HTTP_URL_IN_TEXT_RE = re.compile(r"https?://" + _HTTP_URL_BODY, re.I | re.ASCII)
_GLUED_FRAGMENT_RE = re.compile("#" + _HTTP_URL_BODY)
_HTTP_AUTHORITY_RE = re.compile(r"https?://([^/?#\s]*)", re.I | re.ASCII)
_BARE_AUTHORITY_RE = re.compile(r"(?://)?([^/?#\s]+)(?=[/?#]|$)")
_SUBDIR_LABEL_RE = re.compile(r"(?:#/list/share/[^?#]*|[?&](?:path|dir)=[^&#]*)\Z", re.I)
_SUBDIR_TEXT_RE = re.compile(r"""[^\s"'<>《》「」【】，,；;！!]+""")
_LEADING_SCHEME_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9+.-]*)\s*:")
_SHARE_SCHEMES = frozenset({"http", "https", "magnet", "ed2k"})
_CHAT_LINK_LABEL_RE = re.compile(r"^(?:Link|URL|Pan):(?i:https?)://")
_KNOWN_URI_SCHEMES = frozenset({
    "javascript", "vbscript", "data", "file", "gopher", "blob", "about", "ftp", "ftps", "sftp",
    "ssh", "telnet", "mailto", "chrome", "edge", "view-source", "filesystem",
    "chrome-extension", "moz-extension", "tel", "sms", "ws", "wss", "intent", "ms-msdt",
    "smb", "ldap", "ldaps", "dict", "jar", "php", "expect", "itms", "itms-services",
    "market", "weixin", "alipays", "thunder",
})
_PWD_KEYS = ("pwd", "password", "passcode", "receive_code", "accesscode", "sharepwd", "passwd")
_QUERY_PWD_RE = re.compile(r"([?&](?:" + "|".join(_PWD_KEYS) + r")=)([^&#]*)", re.I)
_PWD_PREFIX_RE = re.compile(r"[A-Za-z0-9_-]{1,16}")


def _normalize_separators(text: str) -> str:
    return _URL_SEPARATOR_RE.sub(lambda m: _FULLWIDTH_SEPARATORS[m[0]], text)


def _clean_password(value: str) -> str:
    # 显式参数是区分大小写的口令。聊天文案中的占位词由 _is_copy_passcode 排除。
    prefix = _PWD_PREFIX_RE.match(value)
    return prefix[0] if prefix and "://" not in value else ""


def is_short_share_passcode(fragment: str) -> bool:
    return fragment.lower() not in _PWD_NOISE and bool(re.fullmatch(r"[A-Za-z0-9]{4,8}", fragment))


def _is_copy_passcode(cand: str, *, structured: bool = False) -> bool:
    # 官方分享模板和紧贴链接的括号注记有明确的口令字段，允许恰好拼作占位词的短码。
    if structured and cand.lower() in {"none", "null"}:
        return True
    return is_short_share_passcode(cand) and not re.fullmatch(r"(?:19|20)\d{2}|\d{3,4}p", cand, re.I)


def _strip_glued_passcode_prefix(prefix: str) -> str:
    """只移动下标，避免每剥离一个 %20 就复制整段 URL。"""
    def skip_spaces(end: int) -> int:
        while end:
            if prefix[end - 1] == "+":
                end -= 1
            elif prefix.endswith("%20", 0, end):
                end -= 3
            else:
                break
        return end

    end = skip_spaces(len(prefix))
    if opener := _GLUED_OPEN_RE.search(prefix, 0, end):
        end = skip_spaces(opener.start())
    return prefix[:end]


def _detach_glued_passcode_from_url(url: str) -> tuple[str, str]:
    """拆离直接粘在 URL 路径或查询值尾部的中文/URL 编码「（访问码：xxxx）」「（提取码：xxxx）」。"""
    if note := _HASH_PWD_NOTE_RE.search(url):
        url = url[:note.end()]
    m = _GLUED_PASSCODE_IN_URL_RE.search(url)
    if not m:
        return url, ""
    prefix = _strip_glued_passcode_prefix(url[:m.start()])
    cand = m[1]
    if cand.lower() in _PWD_NOISE and url.startswith("://", m.end()):
        return prefix.rstrip("?&"), ""
    cleaned = (prefix + url[m.end():]).rstrip("?&")
    cleaned = re.sub(r"\?&+", "?", cleaned)
    cleaned = re.sub(r"&{2,}", "&", cleaned)
    if _is_copy_passcode(cand, structured=True):
        return cleaned, cand
    return cleaned, ""


def extract_share_url_from_text(raw_text: str | None) -> str:
    """从网盘官方复制的整段分享文案中抽取纯净链接，并将周边或尾部粘连的「提取码/访问码/密码/口令」合入 URL query。"""
    raw = str(raw_text or "").strip()
    text = html.unescape(raw).translate(_INVISIBLE).strip()
    if not text or text.lower().startswith(("magnet:", "ed2k:")):
        return text
    # 仅探测串移除控制符，保留原文换行用于区分提取码和下一条消息。
    probe = _PROBE_CONTROLS.sub("", text)
    # 仅兼容三种原样紧贴官方链接的群聊标签，不放行经混淆或嵌套的协议。
    if leading := _LEADING_SCHEME_RE.match(probe):
        scheme = leading[1].lower()
        pos = leading.end()
        if scheme not in _SHARE_SCHEMES:
            attached = pos < len(probe) and not probe[pos].isspace()
            if scheme in _KNOWN_URI_SCHEMES:
                return ""
            if attached and not (_CHAT_LINK_LABEL_RE.match(raw) and AdapterFactory.get_drive_type_by_url(raw[pos:])):
                return ""
    text = _normalize_separators(text)
    start = _SHARE_START_RE.search(text)
    if not start or start.start() > 0:
        # 无协议链接也拒绝用户信息，且不能从其他主机的路径或参数里截取链接。
        authority = _BARE_AUTHORITY_RE.match(text)
        if authority and (not start or authority.end() <= start.start()):
            if "@" in authority[1] or "\\" in authority[1]:
                return ""
            if start and ("." in authority[1] or text.startswith("//")):
                return ""
    if not start:
        magnet = _MAGNET_IN_TEXT_RE.search(text)
        return magnet[0] if magnet else text
    if start["bare"]:
        text = text[:start.start()] + "https://" + text[start.start():].removeprefix("//")
    # 在聊天标点截断前检查整个授权段，避免用户信息中的标点隐藏 @。
    authority = _HTTP_AUTHORITY_RE.match(text, start.start())
    if not authority or "@" in authority[1] or "\\" in authority[1]:
        return ""
    m_url = _HTTP_URL_IN_TEXT_RE.match(text, start.start())
    if not m_url:
        return ""
    head = text[:m_url.start()]
    tail = text[m_url.end():]
    url = m_url[0].rstrip(".,;!?()]>\"'")
    # 仅子目录的显示名允许中文和括号。保留群聊里的 fid-名称，普通参数在文案前截止。
    if _SUBDIR_LABEL_RE.search(url) and (label := _SUBDIR_TEXT_RE.match(tail)):
        url = m_url[0] + label[0]
        tail = tail[label.end():]
    if next_url := _NEXT_URL_RE.search(tail):
        tail = tail[:next_url.start()]
    # ASCII 链接在中文处截止。仅接回紧贴的提取码和子目录锚点，兼容 ?提取码%EF%BC%9Axxxx#/list/share/...
    offset = 1 if tail.startswith(("（", "【")) else 0
    if glued := _GLUED_PASSCODE_IN_URL_RE.match(tail, offset):
        fragment = _GLUED_FRAGMENT_RE.match(tail, glued.end())
        end = fragment.end() if fragment else glued.end()
        url += tail[:end]
        tail = tail[end:]
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
        if not host or ":" in host or re.fullmatch(r"[\d.]+", host):
            return ""
        if parsed.netloc.endswith(":") or parsed.port == 0:
            return ""
    except ValueError as exc:
        logger.debug("share url malformed during extraction: %s", type(exc).__name__)
        return ""
    if head and _NEXT_URL_RE.search(head):
        head = ""
    url, pwd = _detach_glued_passcode_from_url(url)
    if not pwd:
        for chunk in (tail, head):
            if not chunk:
                continue
            m_pwd = _EXTRACT_CODE_INLINE_RE.search(chunk)
            if m_pwd:
                cand = str(m_pwd.group(1) or "").strip()
                structured = chunk == tail and (
                    chunk.startswith(("（", "【", "(", "[")) or ("分享" in head and "链接" in head)
                )
                if _is_copy_passcode(cand, structured=structured):
                    pwd = cand
                    break
    if _QUERY_PWD_RE.search(url):
        url = _QUERY_PWD_RE.sub(lambda m: m[1] + _clean_password(unquote(m[2]).strip()), url)
    elif pwd and not extract_passcode_from_url_parts(url):
        before_hash, hash_sep, frag = url.partition("#")
        sep = "&" if "?" in before_hash else "?"
        url = f"{before_hash}{sep}pwd={pwd}{hash_sep}{frag}"
    return url


def sanitize_share_url(raw_url: str | None) -> str:
    """规范化搜索源/文本提取到的分享链接：支持整段分享文案抽取、还原 HTML 实体（如 &amp;#）、剥离尾部噪声标点与悬空 &/#。"""
    text = extract_share_url_from_text(raw_url)
    if not text:
        return ""
    text = text.rstrip(".,;!?）)】]>\"'")
    if not text or text.lower().startswith("magnet:"):
        return text
    try:
        parsed = urlparse(text)
        _ = parsed.hostname
    except ValueError as exc:
        logger.debug("share url malformed during sanitize: %s", type(exc).__name__)
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return text
    clean_query = (parsed.query or "").rstrip("&")
    clean_frag = parsed.fragment or ""
    # 清理类似 `https://115cdn.com/s/xxx?password=u353&amp;#...` 还原后的尾部空 `#` 或重复锚点噪声
    # 严禁误伤天翼 `#/t/...`/`#/s/...`、移动 `#/w/...`/`#/m/...`/`#/s/...`/`#/share/...` 及 21cn `#...?shareCode=` 必填路由
    _keep_frag = (
        clean_frag.startswith(("/list/share/", "/t/", "/s/", "/w/", "/m/", "/share/"))
        or any(k in clean_frag.lower() for k in ("list/share", "fid=", "folder", "sharecode="))
    )
    if clean_frag and not _keep_frag:
        low_q = clean_query.lower()
        has_q_pwd = any(k in low_q for k in ("password=", "pwd=", "passcode="))
        if has_q_pwd:
            clean_frag = ""
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, clean_query, clean_frag))


def extract_passcode_from_url_parts(query: str, fragment: str = "") -> str:
    """从 URL 的 query/fragment 提取提取码，兼容 `?pwd=`、`?password=` 及 `?提取码:XXXX` / `?提取码%EF%BC%9AXXXX`。"""
    for raw_part in (query, fragment):
        if not raw_part:
            continue
        decoded = _normalize_separators(unquote(html.unescape(str(raw_part))).translate(_INVISIBLE))
        m = _EXTRACT_CODE_INLINE_RE.search(decoded)
        if m and m[1].lower() not in _PWD_NOISE:
            return str(m.group(1) or "").strip()
    return ""


def normalize_share_identity(url: str, drive_type: str | None = None) -> tuple[str, str, str, str] | None:
    """规范化分享链接为 `(drive_type, share_code, subdir_fid, pwd)`。

    - 剥离 `entry`/`from`/`utm_*` 等噪声查询参数与裸锚点（`#`、`#/`、`#/list/share`）；
    - 严格保留非根子目录 `subdir_fid`（如 `#/list/share/<fid>`、`?fid=<fid>`、`/folder/<fid>`）；
    - 磁力链统一将 32 位 base32 / 40 位 hex BTIH 归一化为 40 位小写十六进制。
    """
    raw = sanitize_share_url(url)
    if not raw:
        return None
    dt = _canonical_drive(AdapterFactory.get_drive_type_by_url(raw))
    requested = _canonical_drive(drive_type)
    if not dt or (requested and dt != requested):
        return None
    if dt == "magnet":
        m = _MAGNET_BTIH_RE.search(raw)
        if not m:
            return None
        btih = m.group(1).strip()
        if _HEX40_RE.match(btih):
            norm_hash = btih.lower()
        elif _BASE32_32_RE.match(btih.upper()):
            try:
                norm_hash = base64.b32decode(btih.upper()).hex().lower()
            except Exception:
                norm_hash = btih.lower()
        else:
            norm_hash = btih
        return ("magnet", norm_hash, "", "")

    try:
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or "@" in parsed.netloc:
            return None
    except ValueError as exc:
        logger.debug("share url malformed during normalize: %s", type(exc).__name__)
        return None

    path = parsed.path or ""
    qs = parse_qs(parsed.query or "", keep_blank_values=False)
    frag_path, frag_qs = _parse_fragment_query(parsed.fragment or "")

    share_code = ""
    subdir_fid = ""
    pwd = _first_param(qs, _PWD_KEYS) or _first_param(frag_qs, _PWD_KEYS)
    if not pwd:
        pwd = extract_passcode_from_url_parts(parsed.query or "", parsed.fragment or "")
    if not pwd and dt in ("115", "baidu", "cloud189") and is_short_share_passcode(frag_path):
        pwd = frag_path

    if dt == "aliyun":
        m_folder = _ALIYUN_FOLDER_RE.search(path)
        if m_folder:
            share_code = m_folder.group(1)
            subdir_fid = _clean_subdir_fid(m_folder.group(2))
        else:
            m_s = _ALIYUN_SHARE_RE.search(path)
            if m_s:
                share_code = m_s.group(1)
    elif dt == "cloud189":
        m_t = _CLOUD189_T_RE.search(path) or _CLOUD189_T_RE.search(frag_path)
        if m_t:
            share_code = m_t.group(1)
            if not pwd:
                cand_c = _first_param(qs, ("code",)) or _first_param(frag_qs, ("code",))
                if cand_c and re.fullmatch(r"[A-Za-z0-9]{4,8}", cand_c):
                    pwd = cand_c
        else:
            share_code = _first_param(qs, ("code", "sharecode")) or _first_param(frag_qs, ("code", "sharecode"))
        subdir_fid = _clean_subdir_fid(
            _first_param(qs, ("fid", "folderid", "fileid")) or _first_param(frag_qs, ("fid", "folderid", "fileid"))
        )
    elif dt == "cloud139":
        m_wi = _CLOUD139_WI_RE.search(path) or _CLOUD139_WI_RE.search(frag_path)
        if m_wi:
            share_code = m_wi.group(1)
        else:
            share_code = _first_param(qs, ("linkid", "code")) or _first_param(frag_qs, ("linkid", "code"))
            if not share_code and path.rstrip("/").endswith("/m/i") and parsed.query:
                first_tok = parsed.query.split("&", 1)[0].strip()
                if first_tok and "=" not in first_tok:
                    share_code = first_tok
            if not share_code and frag_path.rstrip("/").endswith("/m/i") and "?" in (parsed.fragment or ""):
                first_ftok = (parsed.fragment or "").split("?", 1)[1].split("&", 1)[0].strip()
                if first_ftok and "=" not in first_ftok:
                    share_code = first_ftok
        subdir_fid = _clean_subdir_fid(_first_param(qs, ("fid", "catalogid")) or _first_param(frag_qs, ("fid", "catalogid")))
    elif dt == "baidu":
        m_s = _SHARE_CODE_S_RE.search(path)
        if m_s:
            share_code = m_s.group(1)
            if share_code.startswith("1") and len(share_code) > 6:
                share_code = share_code[1:]
        else:
            share_code = _first_param(qs, ("surl",))
        subdir_fid = _clean_subdir_fid(_first_param(qs, ("path", "dir", "fid", "pid")) or _first_param(frag_qs, ("path", "dir", "fid", "pid")))
    elif dt == "guangya":
        if not pwd:
            pwd = _first_param(qs, ("code",)) or _first_param(frag_qs, ("code",))
        share_code = _first_param(qs, ("shareid", "share_id", "id", "sid")) or _first_param(frag_qs, ("shareid", "share_id", "id", "sid"))
        if not share_code:
            m_gy = re.search(r"/(?:share|s|link|download)/([A-Za-z0-9_-]{3,128})", path, re.IGNORECASE)
            if m_gy:
                share_code = m_gy.group(1)
        subdir_fid = _clean_subdir_fid(_first_param(qs, ("parentid", "parent_id", "pdir_fid", "fid", "fileid")) or _first_param(frag_qs, ("parentid", "parent_id", "pdir_fid", "fid", "fileid")))
    else:
        m_s = _SHARE_CODE_S_RE.search(path)
        if m_s:
            share_code = m_s.group(1)
            if dt == "123" and share_code.lower().endswith(".html"):
                share_code = share_code[:-5]

    if not share_code:
        return None

    # 通用 `#/list/share/<subdir_fid>` 及显式 query fid 提取
    if not subdir_fid and (m_ls := _LIST_SHARE_FID_RE.search(frag_path)):
        subdir_fid = _clean_subdir_fid(m_ls.group(1), from_list_share=True, drive_type=dt)
    elif not subdir_fid and dt == "guangya":
        m_gy_f = re.search(r"(?:^|/)share/([A-Za-z0-9_-]{2,128})", frag_path, re.IGNORECASE)
        if m_gy_f:
            subdir_fid = _clean_subdir_fid(m_gy_f.group(1))
    if not subdir_fid:
        subdir_fid = _clean_subdir_fid(
            _first_param(qs, ("fid", "cid", "parentfileid", "parent_id"))
            or _first_param(frag_qs, ("fid", "cid", "parentfileid", "parent_id"))
        )

    return (dt, share_code, subdir_fid, _clean_password(pwd))


_QUARK_PATH_SEG_RE = re.compile(r"/(\w{32})-?([^/?#]+)?")
_BARE_LINK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def extract_share_url_for_adapter(
    url: str | None,
    *,
    drive_type: str,
    default_pdir_fid: Any = "0",
    include_quark_paths: bool = False,
    baidu_keep_leading_one: bool = False,
    pdir_fid_as_int: bool = False,
    allow_bare_code: bool = False,
) -> tuple[str | None, str, Any, list[dict[str, str]]]:
    """单一真相源适配器桥接：供全 10 盘 `extract_url()` 统一复用 `sanitize_share_url` + `normalize_share_identity`。

    统一收口 query + fragment + 大小写无关密码键 + 整段文案/编码括号粘连，消除适配器各自手写正则漂移。
    """
    raw = str(url or "").translate(_INVISIBLE).strip()
    if not raw:
        return None, "", default_pdir_fid, []

    canon_dt = _canonical_drive(drive_type)
    if allow_bare_code and "/" not in raw and _BARE_LINK_ID_RE.fullmatch(raw):
        return raw, "", default_pdir_fid, []

    clean_url = sanitize_share_url(raw)
    ident = normalize_share_identity(clean_url, drive_type=canon_dt)
    if not ident:
        return None, "", default_pdir_fid, []

    _, share_code, subdir_fid, passcode = ident
    if baidu_keep_leading_one and canon_dt == "baidu" and share_code:
        if len(share_code) >= 6 or "surl=" in clean_url.lower():
            share_code = f"1{share_code}"

    pdir_fid: Any = subdir_fid if subdir_fid else default_pdir_fid
    if pdir_fid_as_int:
        if isinstance(pdir_fid, str) and pdir_fid.isdigit():
            pdir_fid = int(pdir_fid)
        elif not isinstance(pdir_fid, int):
            pdir_fid = default_pdir_fid

    paths: list[dict[str, str]] = []
    if include_quark_paths:
        for fid_m, name_m in _QUARK_PATH_SEG_RE.findall(clean_url):
            name_clean = unquote(name_m).replace("*101", "-") if name_m else ""
            paths.append({"fid": fid_m, "name": name_clean})
        if (pdir_fid in (0, "0", "", None) or pdir_fid == default_pdir_fid) and paths:
            pdir_fid = paths[-1]["fid"]

    return (share_code or None), passcode, pdir_fid, paths


def _merge_item_metadata(target: dict[str, Any], incoming: dict[str, Any], *, prefer_incoming_url: bool) -> None:
    sources = list(target.get("merged_sources") or [])
    for src_val in (target.get("source"), incoming.get("source")):
        s = str(src_val or "").strip()
        if s and s not in sources:
            sources.append(s)
    if sources:
        target["merged_sources"] = sources

    if prefer_incoming_url and str(incoming.get("shareurl") or "").strip():
        target["shareurl"] = str(incoming.get("shareurl") or "").strip()

    inc_dt = str(incoming.get("datetime") or "").strip()
    cur_dt = str(target.get("datetime") or "").strip()
    if inc_dt and (not cur_dt or inc_dt > cur_dt):
        target["datetime"] = inc_dt

    inc_name = str(incoming.get("taskname") or "").strip()
    cur_name = str(target.get("taskname") or "").strip()
    if len(inc_name) > len(cur_name):
        target["taskname"] = inc_name

    inc_content = str(incoming.get("content") or "").strip()
    cur_content = str(target.get("content") or "").strip()
    if len(inc_content) > len(cur_content):
        target["content"] = inc_content


def dedupe_search_results(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 `(drive_type, share_code, subdir_fid)` 规范化去重合并多来源结果。

    - 同 `(drive_type, share_code, subdir_fid)`：一有 pwd 一无 pwd 合并并保留带 pwd 的 URL；
      两条带不同非空 pwd 分别保留绝不误合并；
    - 合并时汇总 `merged_sources` 并保留较新 `datetime` 与更完整标题。
    """
    sorted_items = sorted(
        (dict(x) for x in (items or []) if isinstance(x, dict)),
        key=lambda x: str(x.get("datetime") or ""),
        reverse=True,
    )
    results: list[dict[str, Any]] = []
    # base_key -> list of (pwd, item_ref)
    by_base: dict[tuple[str, str, str], list[tuple[str, dict[str, Any]]]] = {}
    fallback_urls: set[str] = set()

    for item in sorted_items:
        url = str(item.get("shareurl") or "").strip()
        if not url:
            continue
        item["shareurl"] = url
        src = str(item.get("source") or "").strip()
        if src:
            item["merged_sources"] = [src]
        ident = normalize_share_identity(url, drive_type=str(item.get("drive_type") or item.get("type") or ""))
        if ident is None:
            if url in fallback_urls:
                continue
            fallback_urls.add(url)
            results.append(item)
            continue

        dt, code, subdir_fid, pwd = ident
        base_key = (dt, code, subdir_fid)
        bucket = by_base.setdefault(base_key, [])

        matched_idx: int | None = None
        for idx, (ex_pwd, _ex_item) in enumerate(bucket):
            if ex_pwd == pwd or (not ex_pwd) or (not pwd):
                # 同 pwd 或其中一方缺 pwd 时允许合并；不同非空 pwd 不合并
                if ex_pwd and pwd and ex_pwd != pwd:
                    continue
                matched_idx = idx
                break

        if matched_idx is None:
            bucket.append((pwd, item))
            results.append(item)
        else:
            ex_pwd, ex_item = bucket[matched_idx]
            prefer_incoming = bool(pwd and not ex_pwd)
            _merge_item_metadata(ex_item, item, prefer_incoming_url=prefer_incoming)
            if prefer_incoming:
                bucket[matched_idx] = (pwd, ex_item)

    return results


def _parse_cn_or_int_season(token: str) -> int | None:
    t = str(token or "").strip()
    if t.isdigit():
        val = int(t)
        return val if 0 <= val <= 50 else None
    if t in _CN_DIGIT_MAP:
        return _CN_DIGIT_MAP[t]
    if t.startswith("十") and len(t) == 2 and t[1] in _CN_DIGIT_MAP:
        return 10 + _CN_DIGIT_MAP[t[1]]
    return None


def _parse_datetime_utc(raw: str | None) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    norm = s.replace("Z", "+00:00").replace("/", "-")
    for candidate in (norm, norm[:19], norm[:10]):
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
            return dt.astimezone(timezone.utc)
        except ValueError as exc:
            logger.debug("resource_share_identity skip datetime candidate=%r: %s", candidate, exc)
            continue
    return None


def compute_suggestion_rank_score(
    item: dict[str, Any],
    *,
    target_season: int | None = None,
    now_utc: datetime | None = None,
) -> tuple[int, str, str]:
    """计算搜索条目的透明综合排序分（0–1000）与展示标签 `(rank_score, quality_label, episode_hint)`。"""
    title = str(item.get("taskname") or "").strip()
    content = str(item.get("content") or "").strip()
    combined = f"{title} {content}".strip()

    # 1. 画质分（0-400）
    qinfo = parse_media_quality(title or content, context_hint=content if title else None)
    rank_to_score = {0: 0, 1: 80, 2: 140, 3: 240, 4: 340, 5: 375}
    quality_score = rank_to_score.get(int(qinfo.rank), 80)
    if qinfo.is_cam_ts:
        quality_score = 0
    elif qinfo.rank >= 3:
        if qinfo.has_dv and qinfo.has_hdr:
            quality_score = min(400, quality_score + 40)
        elif qinfo.has_dv or qinfo.has_hdr:
            quality_score = min(400, quality_score + 25)
    quality_label = ""
    if qinfo.label and qinfo.label != "unknown":
        quality_label = qinfo.label
        if qinfo.has_dv and qinfo.has_hdr:
            quality_label += " DV/HDR"
        elif qinfo.has_dv:
            quality_label += " DV"
        elif qinfo.has_hdr:
            quality_label += " HDR"

    # 2. 集数与季覆盖分（0-350）
    parsed = parse_media_path(title or content, treat_as_path=False)
    detected_season = parsed.season
    if detected_season is None:
        m_cn = _CN_SEASON_RE.search(combined)
        if m_cn:
            detected_season = _parse_cn_or_int_season(m_cn.group(1))

    ep_score = 30
    episode_hint = ""
    m_full = _FULL_SERIES_RE.search(combined)
    m_date_full = _UPDATED_DATE_FULL_RE.search(combined)
    m_date_c8 = _UPDATED_DATE_COMPACT8_RE.search(combined)
    m_date_dot = _UPDATED_DATE_DOT_RE.search(combined)
    m_date_mmdd = _UPDATED_DATE_MMDD_RE.search(combined)
    m_upd = _UPDATED_TO_EP_RE.search(combined)
    m_rng = _EP_RANGE_RE.search(combined)

    prefixed_date_hint = ""
    bare_date_hint = ""
    if m_date_full:
        fmt = f"更至 {int(m_date_full.group(3)):02d}.{int(m_date_full.group(4)):02d}"
        if m_date_full.group(1):
            prefixed_date_hint = fmt
        else:
            bare_date_hint = fmt
    elif m_date_c8:
        fmt = f"更至 {int(m_date_c8.group(3)):02d}.{int(m_date_c8.group(4)):02d}"
        if m_date_c8.group(1):
            prefixed_date_hint = fmt
        else:
            bare_date_hint = fmt
    elif m_date_dot:
        prefixed_date_hint = f"更至 {int(m_date_dot.group(1)):02d}.{int(m_date_dot.group(2)):02d}"
    elif m_date_mmdd:
        prefixed_date_hint = f"更至 {int(m_date_mmdd.group(1)):02d}.{int(m_date_mmdd.group(2)):02d}"

    if m_full:
        ep_score = 210
        cnt = m_full.group(1)
        episode_hint = f"全{cnt}集" if cnt else "全集"
    elif prefixed_date_hint:
        ep_score = 130
        episode_hint = prefixed_date_hint
    elif m_upd:
        ep_num = int(m_upd.group(1))
        ep_score = min(220, 100 + min(120, ep_num * 3))
        episode_hint = f"更至{ep_num}集"
    elif m_rng:
        e1, e2 = int(m_rng.group(1)), int(m_rng.group(2))
        ep_score = min(220, 100 + min(120, max(e1, e2) * 3))
        episode_hint = f"E{e1:02d}-E{e2:02d}"
    elif bare_date_hint and (detected_season is not None or "期" in combined or "综艺" in combined):
        ep_score = 130
        episode_hint = bare_date_hint
    elif parsed.ep_end is not None and parsed.ep_start is not None and parsed.ep_end > parsed.ep_start:
        ep_score = min(220, 100 + min(120, parsed.ep_end * 3))
        episode_hint = f"E{parsed.ep_start:02d}-E{parsed.ep_end:02d}"
    elif parsed.ep_start is not None and not (1900 <= int(parsed.ep_start) <= 2099):
        ep_score = min(180, 80 + min(100, parsed.ep_start * 2))
        episode_hint = f"E{parsed.ep_start:02d}"

    if detected_season is not None and episode_hint:
        episode_hint = f"S{detected_season:02d} {episode_hint}"
    elif detected_season is not None:
        episode_hint = f"S{detected_season:02d}"

    if target_season is not None:
        if detected_season == target_season:
            ep_score += 120
        elif detected_season is not None and detected_season != target_season:
            ep_score -= 80

    ep_score = max(0, min(350, ep_score))

    # 3. 时效新鲜度分（0-150）
    ref_now = now_utc or datetime.now(timezone.utc)
    dt_val = _parse_datetime_utc(str(item.get("datetime") or ""))
    if dt_val is None:
        fresh_score = 10
    else:
        age_days = max(0.0, (ref_now - dt_val).total_seconds() / 86400.0)
        if age_days <= 7.0:
            fresh_score = 150
        elif age_days <= 30.0:
            fresh_score = 100
        elif age_days <= 180.0:
            fresh_score = 50
        else:
            fresh_score = 10

    # 4. 预告/花絮/样片惩罚（-200）与非精确相关标题降权（-220，保证精确同剧永远高于衍生/续作）
    penalty = 300 if re.search(r"\.(?:exe|apk|bat)\b", combined, re.I) else 0
    if _TRAILER_NOISE_RE.search(combined) and not m_full and not m_upd and not m_rng:
        penalty += 200
    if str(item.get("title_match_tier") or "").strip().lower() == "related":
        penalty += 220

    total = max(0, min(1000, quality_score + ep_score + fresh_score - penalty))
    return (total, quality_label, episode_hint)


_RELATED_SHORT_TITLE_TAIL_RE = re.compile(
    r"^(?:"
    r"\d{1,2}(?:[\u4e00-\u9fff]{1,6})?"
    r"|(?:ii|iii|iv|v|vi|vii|viii|ix|x)"
    r"|之[\u4e00-\u9fff0-9a-z]{1,10}"
    r"|[\u4e00-\u9fff]{0,4}(?:季|篇|部)"
    r"|[\u4e00-\u9fff]{0,4}(?:番外|特别篇|特辑|大电影|电影版|剧场版|动画版?|真人版|前传|后传|外传|续集|重[制置]版)"
    r")$",
    re.IGNORECASE,
)


def _compact_title_token(val: str) -> str:
    return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", str(val or ""))).lower()


def _is_series_related_compact(nk: str, sc: str) -> bool:
    """判定紧凑标题是否属同系列续作/分篇（严防短片名前后缀串剧，如 大侦探→大侦探波洛/民国大侦探、奔跑吧→奔跑吧医生）。"""
    if not nk or not sc or len(nk) < 2:
        return False
    if sc.startswith(nk):
        tail = sc[len(nk) :]
        if not tail:
            return True
        if len(nk) >= 4:
            return True
        return bool(_RELATED_SHORT_TITLE_TAIL_RE.match(tail))
    if len(sc) >= 4 and nk.startswith(sc):
        return bool(_RELATED_SHORT_TITLE_TAIL_RE.match(nk[len(sc) :]))
    return False


def filter_and_annotate_suggestions_by_title(
    items: list[dict[str, Any]],
    *,
    keyword: str,
    match_names: Iterable[str] | None = None,
    tmdb_id: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """用 title_match 过滤 tg_user/PanSou 等全文检索混入的完全无关异剧，并区分 exact / related 梯度。

    - Tier 1 (`exact`): `title_match_score >= 0.85` 或条目携带精确匹配的 `tmdb_id`；
    - Tier 2 (`related`): 系列/副标题前缀相关（如搜「唐朝诡事录」保留「唐朝诡事录之西行」）或高相似度 `>= 0.60`，排名低于 Tier 1；
    - 其余标题无关的全文噪声（如搜「三体」混入《风生水起》《星期三》《任贤齐》，搜「藏海传」混入《幻想水浒传》）直接过滤。
    """
    from app.services.title_match import parse_title, title_match_score

    names: list[str] = []
    seen_names: set[str] = set()
    for raw in [keyword, *(match_names or ())]:
        s = str(raw or "").strip()
        if s and s.lower() not in seen_names:
            seen_names.add(s.lower())
            names.append(s)

    target_compacts: list[str] = []
    for n in names:
        parsed_n = parse_title(n)
        for sub in (parsed_n.subjects or (n,)):
            c = _compact_title_token(sub)
            if len(c) >= 2 and c not in target_compacts:
                target_compacts.append(c)
        c_raw = _compact_title_token(n)
        if len(c_raw) >= 2 and c_raw not in target_compacts:
            target_compacts.append(c_raw)

    from app.services.resource_search_builtin import is_hard_spam_search_entry

    clean = [x for x in items if isinstance(x, dict) and not is_hard_spam_search_entry(x.get("taskname"), x.get("content"))]
    removed = len(items) - len(clean)
    if not target_compacts:
        return clean, removed

    kept: list[dict[str, Any]] = []
    tid_int = int(tmdb_id) if (tmdb_id is not None and int(tmdb_id) > 0) else None

    for item in clean:
        item_tid = item.get("tmdb_id") or item.get("tmdbId")
        if tid_int is not None and item_tid is not None:
            try:
                if int(item_tid) == tid_int:
                    item["title_match_tier"] = "exact"
                    item["title_match_score"] = 1.0
                    kept.append(item)
                    continue
            except (TypeError, ValueError) as exc:
                logger.debug("filter_and_annotate_suggestions skip non-int tmdb_id=%r: %s", item_tid, exc)

        title = str(item.get("taskname") or "").strip()
        if not title:
            removed += 1
            continue

        score = title_match_score(title, names)
        if score >= 0.85:
            item["title_match_tier"] = "exact"
            item["title_match_score"] = round(score, 3)
            kept.append(item)
            continue

        parsed_t = parse_title(title)
        sub_compacts = [_compact_title_token(s) for s in (parsed_t.subjects or (title,))]
        sub_compacts = [c for c in sub_compacts if c]
        is_related = score >= 0.60
        if not is_related and sub_compacts:
            for nk in target_compacts:
                if any(_is_series_related_compact(nk, sc) for sc in sub_compacts):
                    is_related = True
                    break

        if is_related:
            item["title_match_tier"] = "related"
            item["title_match_score"] = round(score, 3)
            kept.append(item)
        else:
            removed += 1

    return kept, removed


def collect_tmdb_suggestion_match_names(
    open_db: Any,
    *,
    keyword: str,
    tmdb_id: int | None,
    media_type: str | None,
) -> list[str]:
    """基于本地 TMDBMediaCache 补齐中英别名（0 外网请求），避免合法英文/原名候选被标题清洗误杀。"""
    names: list[str] = [keyword] if keyword else []
    if not tmdb_id or int(tmdb_id) <= 0:
        return names
    try:
        from app.models.tmdb_media_cache import TMDBMediaCache

        with open_db() as tdb:
            stmt = select(TMDBMediaCache).where(TMDBMediaCache.tmdb_id == int(tmdb_id))
            if media_type in ("tv", "movie"):
                stmt = stmt.where(TMDBMediaCache.media_type == media_type)
            row = tdb.execute(stmt).scalars().first()
            if row is None:
                return names
            for attr_val in (getattr(row, "display_title", None), getattr(row, "original_title", None)):
                v = str(attr_val or "").strip()
                if v and v not in names:
                    names.append(v)
            raw_payload = getattr(row, "payload_json", None)
            if not raw_payload:
                return names
            detail = json.loads(raw_payload) if isinstance(raw_payload, str) else {}
            if not isinstance(detail, dict):
                return names
            for k in ("title", "name", "original_title", "original_name"):
                v = str(detail.get(k) or "").strip()
                if v and v not in names:
                    names.append(v)
            alt = detail.get("alternative_titles") or detail.get("aliases") or []
            if isinstance(alt, dict):
                alt = alt.get("titles") or alt.get("results") or []
            if isinstance(alt, list):
                for entry in alt[:12]:
                    val = str(entry.get("title") or entry.get("name") or "") if isinstance(entry, dict) else str(entry or "")
                    val = val.strip()
                    if val and val not in names:
                        names.append(val)
    except Exception as exc:
        logger.debug("collect suggestion tmdb aliases skipped tmdb_id=%s err=%s", tmdb_id, exc)
    return names


def apply_suggestion_title_filter(
    items: list[dict[str, Any]],
    *,
    open_db: Any,
    keyword: str,
    tmdb_id: int | None,
    media_type: str | None,
    message: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    if not items:
        return items, message
    names = collect_tmdb_suggestion_match_names(open_db, keyword=keyword, tmdb_id=tmdb_id, media_type=media_type)
    kept, removed = filter_and_annotate_suggestions_by_title(items, keyword=keyword, match_names=names, tmdb_id=tmdb_id)
    if removed > 0:
        extra_t = f"已过滤不相关标题：{removed}"
        message = f"{message}; {extra_t}" if message else extra_t
    return kept, message


def score_and_annotate_suggestions(
    items: list[dict[str, Any]],
    *,
    target_season: int | None = None,
) -> list[dict[str, Any]]:
    now_utc = datetime.now(timezone.utc)
    for item in items:
        score, q_label, ep_hint = compute_suggestion_rank_score(item, target_season=target_season, now_utc=now_utc)
        item["rank_score"] = score
        if q_label:
            item["quality_label"] = q_label
        if ep_hint:
            item["episode_hint"] = ep_hint
    return items


def boost_juying_tmdb_matches(movies: list[Any], tmdb_id: Any) -> list[Any]:
    """聚影本地 TMDB 提权：单次响应内把 `tmdb_id` 精确命中项排到最前（0 额外配额/请求）。"""
    if not isinstance(movies, list) or len(movies) <= 1:
        return movies if isinstance(movies, list) else []
    try:
        tid = int(tmdb_id or 0)
    except (TypeError, ValueError):
        return movies
    if tid <= 0:
        return movies
    matched: list[Any] = []
    others: list[Any] = []
    for mv in movies:
        if isinstance(mv, dict):
            try:
                mv_tid = int(mv.get("tmdb_id") or mv.get("tmdbId") or 0)
            except (TypeError, ValueError):
                mv_tid = 0
            if mv_tid == tid:
                matched.append(mv)
                continue
        others.append(mv)
    return matched + others


def build_re0_openapi_params(keyword: str, deep: int, cfg: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
    """构造 RE0 OpenAPI 查询参数；若配置透传 `_tmdb_id` 则附带 `tmdb_id`/`media_type`。"""
    params: dict[str, Any] = {"q": keyword, "query": keyword, "page": 1, "page_size": 20 if deep else 10}
    has_tmdb = False
    c = cfg or {}
    try:
        tid = int(c.get("_tmdb_id") or 0)
    except (TypeError, ValueError):
        tid = 0
    if tid > 0:
        params["tmdb_id"] = tid
        has_tmdb = True
        mt = str(c.get("_media_type") or "").strip().lower()
        if mt in ("tv", "movie"):
            params["media_type"] = mt
    return params, has_tmdb


def prioritize_re0_detail_paths(
    html_search: str, detail_paths: list[str], *,
    tmdb_id: Any = None, keyword: str = "",
) -> list[str]:
    """RE0 Cookie 网页检索模式优先挑选附近包含目标 `tmdb_id` 或精确片名的详情链接。"""
    if not detail_paths or len(detail_paths) <= 1:
        return detail_paths
    tid_str = ""
    try:
        tid_val = int(tmdb_id or 0)
        if tid_val > 0:
            tid_str = str(tid_val)
    except (TypeError, ValueError):
        tid_str = ""
    kw_low = str(keyword or "").strip().lower()
    html_low = str(html_search or "").lower()

    def _score_path(dp: str) -> tuple[int, int]:
        pos = html_low.find(dp.lower())
        if pos < 0:
            return (0, 0)
        start = html_low.rfind("<a", max(0, pos - 120), pos)
        if start < 0:
            start = max(0, pos - 60)
        end_tag = html_low.find("</a>", pos + len(dp))
        next_a = html_low.find("<a", pos + len(dp))
        candidates = [p for p in (end_tag + 4 if end_tag >= 0 else -1, next_a) if p > pos]
        end = min(candidates) if candidates else min(len(html_low), pos + len(dp) + 160)
        win = html_low[start:end]
        s_tmdb = 1 if (tid_str and tid_str in win) else 0
        s_kw = 1 if (kw_low and len(kw_low) >= 2 and kw_low in win) else 0
        return (s_tmdb, s_kw)

    scored = sorted(enumerate(detail_paths), key=lambda pair: (_score_path(pair[1]), -pair[0]), reverse=True)
    return [dp for _idx, dp in scored]


def _parse_task_extra(task: Any) -> dict[str, Any]:
    raw = getattr(task, "extra_json", None)
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except (TypeError, ValueError) as exc:
            logger.debug("resource_share_identity skip malformed extra_json: %s", exc)
    return {}


def derive_target_season_for_task(
    db: Session,
    task: Any,
    *,
    tmdb_detail: dict[str, Any] | None = None,
) -> int | None:
    """推导追剧任务当前目标季号（严禁访问不存在的 `task.season` 列）。"""
    extra = _parse_task_extra(task)
    locked = _configured_target_season(extra)
    if locked is not None:
        return locked
    floor = extra.get("only_after_season")
    if floor is not None and not isinstance(floor, bool):
        try:
            if int(floor) > 0:
                return int(floor)
        except (TypeError, ValueError) as exc:
            logger.debug("resource_share_identity skip non-int only_after_season: %s", exc)

    task_id = int(getattr(task, "id", 0) or 0)
    max_season: int | None = None
    max_ep: int = 0
    if task_id > 0:
        try:
            row = db.execute(
                select(
                    DramaEpisodeProgressIndex.season,
                    func.max(DramaEpisodeProgressIndex.episode),
                )
                .where(DramaEpisodeProgressIndex.task_id == task_id)
                .group_by(DramaEpisodeProgressIndex.season)
                .order_by(DramaEpisodeProgressIndex.season.desc())
                .limit(1)
            ).first()
            if row and row[0] is not None:
                max_season = int(row[0])
                max_ep = int(row[1] or 0)
        except Exception as exc:
            logger.debug("derive_target_season_for_task progress query skipped: %s", exc)

    tmdb_s, tmdb_e, _reason = resolve_tmdb_latest_aired_episode(tmdb_detail)
    if max_season is not None and max_season > 0:
        # 若该季在 TMDB 已完结/已追平且 TMDB 最新已播季更高，切到最新季
        if tmdb_s is not None and tmdb_s > max_season:
            seasons_list = tmdb_detail.get("seasons") if isinstance(tmdb_detail, dict) else None
            cur_season_total = 0
            if isinstance(seasons_list, list):
                for s_obj in seasons_list:
                    if isinstance(s_obj, dict) and int(s_obj.get("season_number") or 0) == max_season:
                        cur_season_total = int(s_obj.get("episode_count") or 0)
                        break
            if cur_season_total <= 0 or max_ep >= cur_season_total:
                return int(tmdb_s)
        return max_season

    if tmdb_s is not None and tmdb_s > 0:
        return int(tmdb_s)
    return None


def build_season_aware_search_queries(base_names: list[str], target_season: int | None) -> list[str]:
    """为 `target_season >= 2` 构造季感知检索词，保留原名兜底（与 `match_names` 严格拆分）。"""
    clean_base = [str(x or "").strip() for x in (base_names or []) if str(x or "").strip()]
    if not clean_base:
        return []
    if target_season is None or int(target_season) < 2:
        return clean_base
    s_num = int(target_season)
    out: list[str] = []
    seen: set[str] = set()
    for name in clean_base:
        if not _SEASON_MARKER_RE.search(name):
            season_kw = f"{name} 第{s_num}季"
            if season_kw.lower() not in seen:
                seen.add(season_kw.lower())
                out.append(season_kw)
        if name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out


_RE_EXPLICIT_SEASON_RANGE_S = re.compile(
    r"(?<![A-Za-z0-9])S0*(\d{1,2})\s*[-~～至到]\s*S?0*(\d{1,2})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RE_EXPLICIT_SEASON_RANGE_EN = re.compile(
    r"\bSeason\s*0*(\d{1,2})\s*[-~～至到]\s*(?:Season\s*)?0*(\d{1,2})\b",
    re.IGNORECASE,
)
_RE_EXPLICIT_SEASON_RANGE_CN = re.compile(
    r"第\s*([0-9一二两三四五六七八九十百零〇]{1,4})\s*[-~～至到]\s*第?\s*([0-9一二两三四五六七八九十百零〇]{1,4})\s*季"
)
_RE_EXPLICIT_SEASON_ALL_N_CN = re.compile(r"全\s*([0-9一二两三四五六七八九十]{1,3})\s*季")
_RE_EXPLICIT_SEASON_SINGLE_S = re.compile(r"(?<![A-Za-z0-9])S0*(\d{1,2})(?:E\d{1,4})?(?![A-Za-z0-9])", re.IGNORECASE)
_RE_JOINED_SEASON_EPISODE = re.compile(r"(?<=[a-z0-9])S(\d{1,2})E\d{1,4}(?!\d)", re.I)
# 与媒体解析器的 2x01 季集标记一致，禁止截取 1920x1080 的末两位作为季号。
_RE_X_SEASON_EPISODE = re.compile(r"(?<!\d)(\d{1,2})x\d{1,6}(?!\d)", re.I)
_RE_EXPLICIT_SEASON_SINGLE_EN = re.compile(r"(?<![a-z])Season[ ._-]*0*(\d{1,2})(?!\d)", re.IGNORECASE)
_RE_SPECIALS = re.compile(r"(?<![a-z])Specials(?![a-z])|特别篇|特別篇", re.I)
_RE_EXPLICIT_SEASON_SINGLE_CN = re.compile(r"第\s*([0-9一二两三四五六七八九十百零〇]{1,4})\s*季")


def extract_explicit_target_season(task: Any) -> int | None:
    """INV-67 (Issue #11): 仅提取用户显式锁定的目标季（`extra['target_season']` / `extra['season']`），绝不把 `only_after_season` 当死锁。"""
    return _configured_target_season(_parse_task_extra(task))


def _configured_target_season(extra: dict[str, Any]) -> int | None:
    for key in ("target_season", "season"):
        val = extra.get(key)
        if isinstance(val, bool):
            return None  # 配置类型错误，不能将开关或其旧字段解释为季号。
        if val is not None:
            try:
                iv = int(val)
                if iv >= 0:
                    return iv
            except (TypeError, ValueError) as exc:
                logger.debug("extract_explicit_target_season skip non-int key=%s: %s", key, exc)
                continue
    return None


def extract_max_tmdb_season(tv_seasons: list[dict[str, Any]] | None) -> int | None:
    """提取 TMDB 季表最大常规季号（忽略 Season 0 特辑）。"""
    if not isinstance(tv_seasons, list) or not tv_seasons:
        return None
    nums: list[int] = []
    for item in tv_seasons:
        if not isinstance(item, dict):
            continue
        raw_sn = item.get("season_number")
        try:
            sn = int(raw_sn)
        except (TypeError, ValueError) as exc:
            logger.debug("extract_max_tmdb_season skip non-int season_number=%r: %s", raw_sn, exc)
            continue
        if sn > 0:
            nums.append(sn)
    return max(nums) if nums else None


def extract_explicit_seasons_from_texts(texts: Iterable[str]) -> set[int]:
    """从标题/目录/样本名集合提取全部显式季号（支持 `S01-S02` / `第1-3季` / `全两季` 多季合集包展开）。"""
    seasons: set[int] = set()
    for raw in texts or ():
        txt = str(raw or "").strip()
        if not txt:
            continue
        if _RE_SPECIALS.search(txt):
            seasons.add(0)
        for pat in (_RE_EXPLICIT_SEASON_RANGE_S, _RE_EXPLICIT_SEASON_RANGE_EN):
            for m in pat.finditer(txt):
                a, b = int(m.group(1)), int(m.group(2))
                if 0 <= a <= b <= 99 and (b - a) <= 30:
                    seasons.update(range(a, b + 1))
        for m in _RE_EXPLICIT_SEASON_RANGE_CN.finditer(txt):
            a, b = parse_cn_number(m.group(1)), parse_cn_number(m.group(2))
            if a is not None and b is not None and 0 <= a <= b <= 99 and (b - a) <= 30:
                seasons.update(range(a, b + 1))
        for m in _RE_EXPLICIT_SEASON_ALL_N_CN.finditer(txt):
            n = parse_cn_number(m.group(1))
            if n and 2 <= n <= 30:
                seasons.update(range(1, n + 1))
        for pat in (_RE_EXPLICIT_SEASON_SINGLE_S, _RE_JOINED_SEASON_EPISODE,
                    _RE_X_SEASON_EPISODE, _RE_EXPLICIT_SEASON_SINGLE_EN):
            for m in pat.finditer(txt):
                v = int(m.group(1))
                if 0 <= v <= 99:
                    seasons.add(v)
        for m in _RE_EXPLICIT_SEASON_SINGLE_CN.finditer(txt):
            v = parse_cn_number(m.group(1))
            if v is not None and 0 <= v <= 99:
                seasons.add(v)
    return seasons


def is_foreign_explicit_season_candidate(
    texts: Iterable[str],
    explicit_target_season: int | None,
    *,
    max_tmdb_season: int | None = None,
) -> bool:
    """无季标可继续预览，S00 拒绝混季，常规季保留包含目标季的合集。"""
    seasons = extract_explicit_seasons_from_texts(texts)
    if not seasons:
        return False
    if explicit_target_season is not None:
        target = int(explicit_target_season)
        if target not in seasons or (target == 0 and seasons != {0}):
            return True
    if max_tmdb_season is not None and int(max_tmdb_season) > 0:
        if min(seasons) > int(max_tmdb_season):
            return True
    return False


def _lookup_tv_season_episode_count(
    tv_seasons: list[dict[str, Any]] | None,
    season_number: int | None,
) -> int | None:
    if not isinstance(tv_seasons, list) or season_number is None or int(season_number) <= 0:
        return None
    target = int(season_number)
    for item in tv_seasons:
        if not isinstance(item, dict):
            continue
        try:
            sn = int(item.get("season_number") or 0)
            ep_cnt = int(item.get("episode_count") or 0)
        except (TypeError, ValueError) as exc:
            logger.debug("_lookup_tv_season_episode_count skip invalid season item err=%s", exc)
            continue
        if sn == target and ep_cnt > 0:
            return ep_cnt
    return None


def adjust_multi_season_title_progress(
    title: str,
    season: int | None,
    episode: int | None,
    *,
    explicit_target_season: int | None = None,
    tv_seasons: list[dict[str, Any]] | None = None,
) -> tuple[int | None, int | None]:
    """INV-67 ([P1-4]): 修正多季合集包标题（如 `S01-S02 更新至15集`）的季集归属。

    - 多季合集标题中的连载集号归属 `max(explicit_seasons)`，防止 `target_season=2` 时被误判为 `(1, 15)` 提前丢弃；
    - 当 `explicit_target_season < max(explicit_seasons)`（前序已完结季）时，查 `tv_seasons` 目标季总集数，
      无 `tv_seasons` 时返回 `(None, None)` 送入 `unknown_candidates` 交由目录预览确认。
    """
    explicit_seasons = extract_explicit_seasons_from_texts([title])
    if explicit_target_season == 0:
        return (0, episode) if explicit_seasons == {0} else (None, None)
    if len(explicit_seasons) < 2:
        return season, episode
    max_s = max(explicit_seasons)
    if explicit_target_season is not None:
        target_s = int(explicit_target_season)
        if target_s in explicit_seasons and target_s < max_s:
            ep_cnt = _lookup_tv_season_episode_count(tv_seasons, target_s)
            if ep_cnt is not None:
                return target_s, ep_cnt
            m_full = _FULL_SERIES_RE.search(str(title or ""))
            if m_full and m_full.group(1) and episode is not None and not _UPDATED_TO_EP_RE.search(str(title or "")):
                return target_s, episode
            return None, None
        if target_s == max_s:
            return (max_s, episode) if episode is not None else (None, None)
    if episode is not None:
        return max_s, episode
    return season, episode


def confirmed_special_episodes(preview: Any) -> dict[str, int]:
    """只取文件或其所属目录明确标为 S00 的集号，不借用帖子、任务或默认季号。"""
    from app.services import drama_variety as variety
    from app.services.library_episode_dedup import extract_episode_signature
    from app.services.media_parser import is_video_filename
    from app.services.task_savepath_snapshot import is_whole_episode

    latest = getattr(preview, "latest_video", None)
    read = latest.get if isinstance(latest, dict) else lambda key: getattr(latest, key, None)
    roots = getattr(preview, "root_dir_names", None) or []
    paths = getattr(preview, "sample_directories", None) or {}
    names = dict.fromkeys(filter(None, [read("name"), *(getattr(preview, "sample_names", None) or []), *paths]))
    texts = [getattr(preview, "share_title", ""), *roots, *names, *(d for dirs in paths.values() for d in dirs)]
    if (extract_explicit_seasons_from_texts(texts) != {0} or read("season") not in (None, 0)
            or any(sn != 0 for sn, _ in getattr(preview, "episode_pairs", None) or ())):
        return {}
    confirmed = {}
    for name in names:
        dirs = paths.get(name, roots if len(roots) == 1 else [])
        if extract_explicit_seasons_from_texts([name, *dirs]) != {0}:
            continue
        # 仅在明确锁定第 0 季时将“特别篇”视为季标。预告、花絮与分段仍不放行。
        clean = _RE_SPECIALS.sub("S00", name)
        if (not is_video_filename(name) or not is_whole_episode(clean) or variety.period_of(name)
                or variety.excluded(clean, [_RE_SPECIALS.sub("S00", d) for d in dirs])):
            continue
        ep = extract_episode_signature(clean).get("episode")
        if ep is None and name == read("name"):
            ep = read("episode")
        if ep is not None and int(ep) > 0:
            confirmed[name] = int(ep)
    return confirmed


def resolve_explicit_season_candidate_progress(
    *,
    title: str,
    title_season: int | None,
    title_episode: int | None,
    latest_season: int | None,
    latest_episode: int | None,
    fallback_season: int | None,
    preview: Any,
    explicit_target_season: int | None,
    tv_seasons: list[dict[str, Any]] | None = None,
) -> tuple[int | None, int | None]:
    """INV-67 ([P1-4]): 提取候选源中真实属于 `explicit_target_season` 的 `(season, episode)`，严禁跨季嫁接集号。"""
    if explicit_target_season == 0:
        if is_foreign_explicit_season_candidate([title], 0):
            return None, None
        ep = max(confirmed_special_episodes(preview).values(), default=None)
        return (0, ep) if ep is not None else (None, None)
    if explicit_target_season is None:
        adj_ts, adj_te = adjust_multi_season_title_progress(
            title, title_season, title_episode, explicit_target_season=None, tv_seasons=tv_seasons
        )
        if latest_season == 0:
            return 0, latest_episode
        sn = adj_ts if adj_ts is not None else latest_season
        return (sn if sn is not None else fallback_season), (adj_te or latest_episode)

    from app.services.library_episode_dedup import extract_episode_signature

    target_s = int(explicit_target_season)
    latest = getattr(preview, "latest_video", None)
    root_dirs = [str(x or "").strip() for x in (getattr(preview, "root_dir_names", None) or ()) if str(x or "").strip()]
    sample_names: list[str] = []
    if latest is not None and getattr(latest, "name", None):
        sample_names.append(str(getattr(latest, "name", "") or ""))
    for s in (getattr(preview, "sample_names", None) or ()):
        txt = str(s or "").strip()
        if txt and txt not in sample_names:
            sample_names.append(txt)

    cand_seasons = extract_explicit_seasons_from_texts(
        [title, str(getattr(preview, "share_title", "") or ""), *root_dirs, *sample_names]
    )

    sample_target_ep: int | None = None
    for nm in sample_names:
        try:
            sig = extract_episode_signature(nm)
            ep = sig.get("episode")
            sig_sn = sig.get("season")
            if ep is not None and int(ep) > 0 and sig_sn is not None and int(sig_sn) == target_s:
                if sample_target_ep is None or int(ep) > sample_target_ep:
                    sample_target_ep = int(ep)
        except Exception as exc:
            logger.debug("resolve_explicit_season_candidate_progress skip name=%s err=%s", nm, exc)
    if latest is not None:
        try:
            raw_season = getattr(latest, "season", None)
            ls_raw = int(raw_season) if raw_season is not None else None
            le_raw = int(getattr(latest, "episode", None) or 0)
            if ls_raw == target_s and le_raw > 0 and (sample_target_ep is None or le_raw > sample_target_ep):
                sample_target_ep = le_raw
        except (TypeError, ValueError) as exc:
            logger.debug("resolve_explicit_season_candidate_progress skip latest int err=%s", exc)

    if sample_target_ep is None and (latest_season == 0 or getattr(latest, "season", None) == 0):
        return None, None
    if len(cand_seasons) >= 2:
        max_s = max(cand_seasons)
        if target_s < max_s and target_s in cand_seasons:
            if sample_target_ep is not None:
                return target_s, sample_target_ep
            if latest_season == target_s and latest_episode is not None and int(latest_episode) > 0:
                return target_s, int(latest_episode)
            has_dedicated_season_dirs = (
                len(root_dirs) >= 2
                and any(extract_explicit_seasons_from_texts([d]) == {target_s} for d in root_dirs)
            )
            title_explicit_seasons = extract_explicit_seasons_from_texts([title])
            if has_dedicated_season_dirs or (
                preview is None and target_s in title_explicit_seasons and len(title_explicit_seasons) >= 2
            ):
                ep_cnt = _lookup_tv_season_episode_count(tv_seasons, target_s)
                if ep_cnt is not None:
                    return target_s, ep_cnt
            return None, None
        if target_s == max_s:
            adj_ts, adj_te = adjust_multi_season_title_progress(
                title, title_season, title_episode, explicit_target_season=target_s, tv_seasons=tv_seasons
            )
            ep = sample_target_ep or (adj_te if adj_ts == target_s else None)
            return (target_s, ep) if ep is not None else (None, None)
        return None, None

    if sample_target_ep is not None:
        return target_s, (title_episode or sample_target_ep)
    if title_season == target_s and title_episode is not None:
        return target_s, title_episode
    if latest_season == target_s and latest_episode is not None:
        return target_s, latest_episode
    if not cand_seasons or cand_seasons == {target_s}:
        ep = title_episode or latest_episode
        if ep is not None:
            return target_s, ep
    return None, None
