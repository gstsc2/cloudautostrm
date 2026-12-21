"""常规影视单遍顺序 Token 状态机解析通道（含红队 P1-5 双停机硬守卫与一等 content_variant 位置守卫）。"""

from __future__ import annotations

from dataclasses import dataclass
import os
import re

from app.services.media_parser._dirty_dict import (
    DIRTY_CJK_NOISE_TOKENS,
    RE_INNER_BRACKET,
    RE_PACK_COUNT,
    RE_POST_SE_YEAR,
    RE_QUALITY_CHAIN,
    RE_SOCIAL_PREFIX,
    has_substantive_outside_title,
    is_dirty_bracket_group,
    is_release_tag,
    strip_bracket_promos,
    strip_community_filename_tags,
)
from app.services.media_parser._edition_and_disc import (
    extract_explicit_edition,
    extract_trailing_edition,
    strip_crc32_brackets,
)
from app.services.media_parser._tech_tags import extract_arc_key, extract_tech_profile
from app.services.media_parser._video_markers import (
    RE_DATE_PREFIX,
    RE_NUMERIC_TITLE,
    RE_SE,
    RE_TITLE_SEASON_DOT_EP,
    RE_VARIETY_EXTRA,
    RE_VARIETY_PERIOD_DATE,
    RE_VERSION_DECIMAL,
    collect_episode_markers,
    extract_dates_and_strip,
)
from app.services.media_parser.normalizers import (
    clean_anti_censorship_text,
    extract_roman_or_english_season,
    normalize_title_key,
    rescue_obfuscated_bracket_title,
    strip_collection_dir_suffix,
    strip_leading_platform_prefix,
    unescape_media_name,
)
from app.services.media_parser.types import ParsedMedia, strip_known_media_ext
from app.services.media_parser.words_bridge import extract_embedded_meta_tag, strip_embedded_meta_tags
from app.services.monitor_organize import episode_seq

_MAX_PARSE_LEN = 512
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

_VERSION_TAGS = episode_seq.SHARED_VARIETY_VERSION_TAGS
_EDIT_VERSION_TAGS: tuple[str, ...] = ("导演剪辑版", "未删减版", "无删减版", "未删减", "加长版", "精编版", "完整版")

# 英文衍生词（位置硬守卫：仅允许出现在显式 SxxExx / EPxx / 期号 / 完整日期 Token 之后）
_EN_CONTENT_VARIANTS: tuple[str, ...] = (
    "Immersive", "Gathering", "Warm-Up", "Preview", "Extra", "Plus", "Pure", "Vlog",
)
_RE_EN_VARIANT_AFTER_SE = re.compile(
    r"(?:"
    r"(?:(?<![A-Za-z0-9])[Ss]\d{1,2}[\s._\-]*[Ee]\d{1,4}(?:[-~][Ee]?\d{1,4})?|"
    r"(?<![A-Za-z0-9])[Ee][Pp]\d{1,4}|"
    r"第\s*\d{1,8}\s*期|"
    r"(?<!\d)(?:19|20)\d{2}[-._]?\d{2}[-._]?\d{2}(?!\d))"
    r"[\s._\-]*)"
    r"(Immersive|Gathering|Warm-?Up|Preview|Extra|Plus|Pure|Vlog)(?=$|[\s._\-\])）】])",
    re.I,
)
_EN_VARIANT_CANON = {v.lower().replace("-", ""): v for v in _EN_CONTENT_VARIANTS}

_RE_HALF_SE_EP = re.compile(r"[Ss](\d{1,2})[\s._\-]*[Ee](\d{1,4})\.5(?![\d])")
_RE_HALF_EP_ONLY = re.compile(r"(?:(?<![A-Za-z0-9])(?:[Ee][Pp]?|EP)(\d{1,4})\.5(?![\d])|第\s*(\d{1,4})\.5\s*[集话話])")
_RE_SPECIAL_TAG_NUM = re.compile(
    r"(?:(?<![A-Za-z0-9])(OVA|OAD|SP)(?:[\s._\-]*(\d{1,3})(?![A-Za-z0-9]))?(?![A-Za-z0-9])|"
    r"[\[【(（]\s*(Special)(?:[\s._\-]*(\d{1,3}))?\s*[\]】)）]|"
    r"(?:(?<=\s-\s)|(?<=[Ss]00[\s._\-]))(Special)(?:[\s._\-]*(\d{1,3})(?![A-Za-z0-9]))?(?=$|[\s._\-\])）】])|"
    r"(番外篇?|总集篇|特别篇|特典)(?:[\s._\-]*(\d{1,3})(?![A-Za-z0-9]))?)",
    re.I,
)
_RE_POSITIVE_SE = re.compile(r"(?<![A-Za-z0-9])[Ss](?:0?[1-9]|[1-9]\d)[\s._\-]*[Ee][Pp]?\d{1,4}(?![\d])")
_RE_EXTRA_CN = re.compile(
    r"(?:^|[\s._\-\[\(（【/])(?:预告片?|未播花絮|后台reaction|花絮|制作特辑|特辑|彩蛋|访谈|发布会|幕后|片花|宣传片)"
    r"(?=$|[\s._\-\]\)）】/]|[-_第0-9])",
    re.I,
)
_RE_EXTRA_EN_BRACKET = re.compile(
    r"[\[【(（]\s*(?:teasers?|trailers?|featurettes?|behind[\s._\-]*the[\s._\-]*scenes?|promos?|extras?|specials?|bonus)\s*[\]】)）]",
    re.I,
)
_RE_EXTRA_EN_HARD = re.compile(
    r"(?:^|[\s._\-\[\(（【/])(?:teasers?|trailers?|featurettes?|behind[\s._\-]*the[\s._\-]*scenes?|promos?)"
    r"(?=$|[\s._\-\]\)）】/]|[-_0-9])",
    re.I,
)
_RE_EXTRA_EN_TRAILING_SOFT = re.compile(
    r"(?:(?:19|20)\d{2}|[Ss]00(?:[Ee]\d{1,4})?|\s-\s)[\s._\-]+(?:extras?|specials?|bonus)(?=$|[\s._\-\]\)）】]|[-_0-9])",
    re.I,
)
_RE_LEADING_BRACKET_YEAR = re.compile(r"^\s*[\[【(（]\s*((?:19|20)\d{2})\s*[\]】)）][\s._\-]+")
_RE_TITLE_EDITION_DECIMAL = re.compile(r"(?<!\d)\d\.\d{2}(?=$|[\s._\-\(\[（【])")
_RE_TOKEN_SPLIT_KEEP_HYPHEN = re.compile(
    r"[\s._]+|(?<![A-Za-z])-|-(?!(?:Man|Men|Woman|Verse|Fi|Ray|DL|HD)(?=$|[\s._\-\[\]()（）【】]))",
    re.I,
)
# 中文单字分段位置守卫：绝不误伤《上海滩》《中国好声音》《天下第一》
_RE_PART_TAG = re.compile(
    r"[（(\[【]\s*(上|中|下)[集期]?\s*[）)\]】]"
    r"|(?<![\u4e00-\u9fff])(上|中|下)[集期](?![\u4e00-\u9fff])"
    r"|(?:(?<=[0-9期集日片版更])|(?<=[0-9一二两三四五六七八九十百零〇][案回]))[\s._\-]*(上|中|下)(?![\u4e00-\u9fff])"
    r"|(?<=^)(上|中|下)(?=[\s._\-0-9（(\[【])"
    r"|(?<=[\s._\-])(上|中|下)(?=$|[\s._\-0-9（(\[【])"
)
_RE_DISC_PART = re.compile(r"(?<![A-Za-z0-9])((?:cd|disc|disk|part)\s*[0-9]{1,2})(?![A-Za-z0-9])", re.I)
_RE_PACK_KEYWORD = re.compile(r"COMPLETE|SEASON\s*\d+\s*COMPLETE|全集|全\s*\d+\s*集|\d\s*集\s*全|完结|整季|合集", re.I)
_RE_MICRO_DRAMA = re.compile(r"(?:^|[.\s_-])(?:竖屏|横屏)?微短剧(?=$|[.\s_-])")
_DECORATION = r"[\U0001f1e6-\U0001f1ff\U0001f300-\U0001faff\u2600-\u27bf\ufe0f\u200d]"
_RE_EDGE_EMOJI = re.compile(rf"^{_DECORATION}+|{_DECORATION}+$")
_RE_RELEASE_GROUP_SUFFIX = re.compile(
    r"(?<=[.\s_])(?:x264|x265|h\.?264|h\.?265|hevc|avc|av1|xvid|divx|bluray|blu-ray|bdrip|brrip|"
    r"web-?dl|webrip|hdtv|dvdrip|hdrip|remux|2160p|1080p|720p|480p|aac|ac3|eac3|dts(?:-hd)?|"
    r"truehd|flac|dd[p+]?\d(?:\.\d)?)-[A-Za-z0-9@._]+(?=$|[\s._])",
    re.I,
)
_RE_CHANNEL_AT_TAIL = re.compile(r"[\s._\-]*@(?:115|quark|夸克|ali|阿里|123pan|tg|telegram|\w*share\w*)(?=$|[\s._])", re.I)
_RE_S_SPACE_DASH_EP = re.compile(r"(?<![A-Za-z0-9])([Ss]\d{1,2})\s+-\s+(\d{1,4})(?!\d)")
_RE_KANA_VIDEO = re.compile(r"[\u3040-\u30ff]")
_RE_YEAR_4 = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_RE_LEADING_CJK_YEAR = re.compile(r"^\s*(19[5-9]\d|20[0-3]\d)(?=[\u4e00-\u9fff]{2})")
_RE_MOVIE_QUALITY_HINT = re.compile(
    r"(?<![A-Za-z0-9])(?:bluray|blu-?ray|bdrip|brrip|remux|web-?dl|webrip|hdtv|dvdrip|hdrip|uhd|imax|"
    r"2160p|1080p|720p|4k|x265|x264|h\.?265|h\.?264|hevc|av1|hdr10\+?|dovi|atmos)(?![A-Za-z0-9])",
    re.I,
)

# 区分片名 Sample Movie 与末尾、括号内或技术标签前的独立样片标记。
_RE_SAMPLE = re.compile(
    r"(?:^|[\s._\-\[\(（【/])sample(?=$|[\]\)）】/]|[\s._\-]++" + _RE_MOVIE_QUALITY_HINT.pattern + r")",
    re.I,
)
_STRONG_STOP_TECH_TOKENS = frozenset(
    {
        "4k", "8k", "uhd", "hdr", "hdr10", "hdr10+", "dovi", "dolby", "sdr", "hlg",
        "bluray", "blu-ray", "bdrip", "brrip", "webrip", "web-dl", "webdl", "webdlrip",
        "hdtv", "dvdrip", "hdrip", "remux", "hdtc", "imax", "hybrid",
        "hevc", "avc", "x264", "x265", "h264", "h265", "xvid", "divx", "av1", "hi10p", "10bit", "8bit",
        "aac", "ac3", "eac3", "dts", "dts-hd", "truehd", "flac", "opus", "ddp", "ddpa", "dd+",
        "amzn", "nf", "dsnp", "hmax", "atvp", "pcok", "hulu", "itunes",
        "chs", "cht", "big5", "vostfr", "complete",
    }
)
# 红队 P1-5 守卫 2：易冲突短技术词（片名主干位绝不停机，保护 Mad Max / Max Payne）
_AMBIGUOUS_SHORT_TECH_TOKENS = frozenset(
    {
        "max", "hd", "ma", "hq", "dv", "dd", "ts", "tc", "cam", "rip", "web", "dl", "blu", "ray",
        "bd", "gb", "sub", "subs", "ass", "srt", "ssa", "mp3", "pq", "pcs", "fps",
        "proper", "repack", "extended", "uncut", "remastered", "internal", "limited", "multi", "dual",
        "vision", "atmos", "season", "full", "vol", "volume",
    }
)
_TECH_TOKEN_RE = re.compile(
    r"^(?:\d{3,4}[pi]|\d{1,2}bit|\d{2,3}fps|(?:480|576|720|1080|2160|4320)|dd[p+a]?\d(?:\.\d)?|aac\d(?:\.\d)?|h\.?26[45])$",
    re.I,
)
_CJK_NOISE_TOKENS = (
    frozenset(
        {
            "中字", "中文字幕", "中英字幕", "简繁", "简繁日", "简繁中", "字幕", "内封", "内嵌", "外挂", "内封字幕",
            "国语", "粤语", "日语", "英语", "双语", "国粤双语", "完整版", "导演剪辑版", "未删减", "修复版",
            "高清", "超清", "蓝光", "合集", "全集", "更新", "高清版", "无水印", "官方", "字幕组", "珍藏版",
            "重制版", "国语配音", "中英双字", "双字", "生肉", "熟肉", "mp4", "mkv", "臻彩", "高码率", "杜比视界",
        }
    )
    | DIRTY_CJK_NOISE_TOKENS
)
_GROUP_KEYWORDS = (
    "字幕", "subs", "sub", "fansub", "汉化", "压制", "译制", "lolihouse", "vcb", "studio",
    "house", "组", "社", "字幕組", "raws", "rip",
)


@dataclass(slots=True)
class _PreScanState:
    work: str
    is_extra: bool = False
    is_special: bool = False
    special_tag: str = ""
    special_ep_from_tag: int | None = None
    episode_fraction: str = ""
    season: int | None = None
    ep_start: int | None = None
    has_explicit_season: bool = False
    has_explicit_episode: bool = False
    en_variant: str = ""
    edit_version: str = ""
    variety_tag: str = ""
    part: str = ""
    edition: str = ""
    is_split: bool = False
    forced_title_dot_se: tuple[str, int, int] | None = None
    leading_bracket_year: int | None = None


def starts_with_extra_marker(title: str) -> bool:
    """无作品名前缀的花絮描述可从目录继承作品名。"""
    return bool(_RE_EXTRA_CN.match(title) or _RE_EXTRA_EN_HARD.match(title) or _RE_SAMPLE.fullmatch(title))


def _strip_brackets(text: str) -> str:
    src = str(text or "")

    def _repl(match: re.Match[str]) -> str:
        seg = match.group(0)
        inner = seg[1:-1].strip()
        low = inner.lower()
        if not inner:
            return " "
        if match.start() == 0 and seg[0] in ("[", "【") and len(inner) <= 28:
            if (
                not re.fullmatch(r"(?:19|20)\d{2}", inner)
                and has_substantive_outside_title(src, match.start(), match.end())
            ):
                return " "
        if (is_release_tag(inner) or any(kw in low for kw in _GROUP_KEYWORDS)) and has_substantive_outside_title(
            src, match.start(), match.end()
        ):
            return " "
        if is_dirty_bracket_group(inner, src=src, span_start=match.start(), span_end=match.end()):
            return " "
        toks = [t for t in re.split(r"[\s._\-+]+", low) if t]
        if toks and all(
            t in _STRONG_STOP_TECH_TOKENS
            or t in _AMBIGUOUS_SHORT_TECH_TOKENS
            or t in DIRTY_CJK_NOISE_TOKENS
            or _TECH_TOKEN_RE.match(t)
            for t in toks
        ):
            return " "
        return f" {inner} "

    for _ in range(6):
        src, count = RE_INNER_BRACKET.subn(_repl, src)
        if not count:
            break
    return src


def _extract_title_single_pass(
    head: str,
    *,
    has_episode_marker: bool,
    year_hint: int | None,
) -> tuple[str, str, int | None]:
    """MPv2 MetaVideo 单遍顺序 Token 状态机 + 红队 P1-5 双停机硬守卫。"""
    head = RE_PACK_COUNT.sub(" ", head)
    leading_bracket_year: int | None = None
    m_lead_yr = _RE_LEADING_BRACKET_YEAR.match(head)
    if m_lead_yr:
        rest_head = head[m_lead_yr.end() :].strip(" ._-")
        if rest_head:
            leading_bracket_year = int(m_lead_yr.group(1))
            head = rest_head

    # 连字符数字片名与小数版号均须整体保留，避免分词拆开。
    ver_matches = sorted(
        list(RE_NUMERIC_TITLE.finditer(head)) + list(RE_VERSION_DECIMAL.finditer(head))
        + list(_RE_TITLE_EDITION_DECIMAL.finditer(head)),
        key=lambda m: (m.start(), -(m.end() - m.start())),
    )
    protected_tokens: list[str] = []
    idx = 0
    for m in ver_matches:
        if m.start() < idx:
            continue
        if m.start() > idx:
            protected_tokens.extend(t for t in _RE_TOKEN_SPLIT_KEEP_HYPHEN.split(head[idx : m.start()]) if t)
        if protected_tokens and m.start() > 0 and head[m.start() - 1] not in " ._-\t":
            protected_tokens[-1] = protected_tokens[-1] + m.group(0)
        else:
            protected_tokens.append(m.group(0))
        idx = m.end()
    if idx < len(head):
        protected_tokens.extend(t for t in _RE_TOKEN_SPLIT_KEEP_HYPHEN.split(head[idx:]) if t)

    year_positions = [
        i for i, tok in enumerate(protected_tokens)
        if re.fullmatch(r"(?:19|20)\d{2}", tok.strip("()（）[]【】"))
    ]

    title_tokens: list[str] = []
    stop_name_flag = False
    seen_title_token = False
    detected_year: int | None = None

    for i, raw_tok in enumerate(protected_tokens):
        piece = _RE_EDGE_EMOJI.sub("", raw_tok).strip(" -_·．,，、[]【】()（）!！?？'\"")
        if not piece:
            continue
        low = piece.lower()
        if stop_name_flag:
            if detected_year is None and re.fullmatch(r"(?:19|20)\d{2}", piece):
                detected_year = int(piece)
            continue

        # 守卫 1：多年代片名（Blade Runner 2049 2017 / Wonder Woman 1984 2020 / 1917 2019 / 2001 A Space Odyssey 1968）
        # 保留前置年代；多合法四位年份时最后一个始终作为发行年，尚未消费有效标题词前严禁因年份停机
        if re.fullmatch(r"(?:19|20)\d{2}", piece):
            yr_val = int(piece)
            has_later_year = any(pos > i for pos in year_positions)
            is_last_of_multi_years = len(year_positions) >= 2 and i == year_positions[-1]
            differs_from_hint = (
                year_hint is not None
                and year_hint != yr_val
                and not is_last_of_multi_years
            )
            if has_later_year or differs_from_hint:
                title_tokens.append(piece)
                seen_title_token = True
                continue
            if not seen_title_token:
                if has_episode_marker or len(protected_tokens) == 1 or (i + 1 < len(protected_tokens)):
                    title_tokens.append(piece)
                    seen_title_token = True
                    continue
            detected_year = yr_val
            stop_name_flag = True
            continue

        if (
            not seen_title_token
            and i == 0
            and (low in _STRONG_STOP_TECH_TOKENS or _TECH_TOKEN_RE.match(low))
            and i + 1 < len(protected_tokens)
            and re.fullmatch(r"(?:19|20)\d{2}", protected_tokens[i + 1].strip(" -_.[]()"))
            and not any(
                (p := t.strip(" -_·．,，、[]【】()（）!！?？'\""))
                and not re.fullmatch(r"(?:19|20)\d{2}", p)
                and p.lower() not in _STRONG_STOP_TECH_TOKENS
                and p.lower() not in _AMBIGUOUS_SHORT_TECH_TOKENS
                and not _TECH_TOKEN_RE.match(p.lower())
                and p.lower() not in _CJK_NOISE_TOKENS
                for t in protected_tokens[i + 2 :]
            )
        ):
            title_tokens.append(piece)  # `HDR.2022.S01E01` / `4K.2023.1080p` 首词即片名，不退化为年份
            seen_title_token = True
            continue
        # 仅剩年份、技术词或季集号时，不能再把预扫描保留的片名当成引流词。
        if i == 0 and piece in ("免费分享", "防失联") and not has_substantive_outside_title(head, 0, len(raw_tok)):
            title_tokens.append(piece)
            seen_title_token = True
            continue
        if (
            low in _STRONG_STOP_TECH_TOKENS or _TECH_TOKEN_RE.match(low)
            or low in _CJK_NOISE_TOKENS or RE_QUALITY_CHAIN.fullmatch(low)
        ):
            if seen_title_token:
                stop_name_flag = True
            continue

        if piece in ("上", "中", "下", "上集", "中集", "下集", "上期", "下期"):
            continue

        # 守卫 2：易冲突短技术词（如 max / hd / ts）仅在明确技术上下文才停机（保护 Mad Max）
        if low in _AMBIGUOUS_SHORT_TECH_TOKENS:
            next_low = protected_tokens[i + 1].strip("()[]").lower() if i + 1 < len(protected_tokens) else ""
            prev_low = protected_tokens[i - 1].strip("()[]").lower() if i > 0 else ""
            in_tech_ctx = (
                prev_low in _STRONG_STOP_TECH_TOKENS
                or prev_low in ("hbo", "apple", "disney", "amazon", "臻彩", "4k")
                or (low in ("blu", "web", "dts") and next_low in ("ray", "dl", "hd", "ma"))
                or (low in ("dd", "aac") and re.fullmatch(r"\d(?:\.\d)?", next_low))
            )
            if in_tech_ctx:
                if seen_title_token:
                    stop_name_flag = True
                continue
            title_tokens.append(piece)
            seen_title_token = True
            continue

        if (
            seen_title_token
            and piece.isascii()
            and piece.isalpha()
            and piece.upper() == piece
            and 2 <= len(piece) <= 6
            and not re.search(r"[AEIOU]", piece)
            and i == len(protected_tokens) - 1
        ):
            continue

        title_tokens.append(piece)
        seen_title_token = True

    final_year = detected_year if detected_year is not None else leading_bracket_year
    # 双语 `/` 分隔且一侧含日文假名、一侧纯汉字（如 `章鱼噼的原罪 / タコピーの原罪`）时优先保留无假名中文
    if "/" in title_tokens or "／" in title_tokens:
        raw_joined = " ".join(title_tokens)
        slash_parts = [p.strip() for p in re.split(r"\s*[/／]\s*", raw_joined) if p.strip()]
        if len(slash_parts) >= 2:
            cn_only = [p for p in slash_parts if _CJK_RE.search(p) and not _RE_KANA_VIDEO.search(p)]
            kana_parts = [p for p in slash_parts if _RE_KANA_VIDEO.search(p)]
            if cn_only and kana_parts:
                return cn_only[0], kana_parts[0], final_year
            if len(cn_only) == 2:
                return cn_only[0], cn_only[1], final_year
    cjk_toks = [t for t in title_tokens if _CJK_RE.search(t) or RE_VERSION_DECIMAL.fullmatch(t)]
    latin_toks = [t for t in title_tokens if not _CJK_RE.search(t) and not RE_VERSION_DECIMAL.fullmatch(t)]
    if any(_CJK_RE.search(t) for t in title_tokens):
        return " ".join(cjk_toks).strip(), " ".join(latin_toks).strip(), final_year
    return " ".join(title_tokens).strip(), "", final_year


def _prescan_variants_and_specials(base_clean: str, *, parent_dir: str) -> _PreScanState:
    """预处理防和谐/特别篇/英文衍生词/中文分版词/前置 `庆余年2.01` 季.集模式（含 B-4 正片位置硬守卫）。"""
    work = _RE_EDGE_EMOJI.sub("", base_clean).lstrip(" ._-")
    # 先识别带 @ 的水印，避免防和谐清洗把账号拼入片名。
    work = strip_bracket_promos(work)
    work = strip_community_filename_tags(work)
    contact = RE_SOCIAL_PREFIX.match(work)
    if contact and has_substantive_outside_title(work, *contact.span()):
        work = work[contact.end():].lstrip(" ._-")
    work = strip_leading_platform_prefix(work)
    work = work.replace(".剧版.", ".")
    work = strip_crc32_brackets(work)
    work, explicit_edition = extract_explicit_edition(work)
    work = rescue_obfuscated_bracket_title(work)
    work, _ = clean_anti_censorship_text(work)
    work = _RE_S_SPACE_DASH_EP.sub(r"\1E\2", _RE_CHANNEL_AT_TAIL.sub(" ", work))

    has_positive_se = bool(_RE_POSITIVE_SE.search(base_clean))
    has_special_kw = bool(not has_positive_se and _RE_SPECIAL_TAG_NUM.search(work))
    has_explicit_s00_pilot = bool(re.search(r"S\d{1,2}E00\b", base_clean, re.I))
    is_prefixed_pilot = bool(
        not has_explicit_s00_pilot
        and re.match(r"^\s*先导片?[\s._\-]+(?!4k|8k|2160p|1080p|720p|hdr|dv|uhd|web|hd|bd|h26[45]|hevc)[\u4e00-\u9fffA-Za-z]", base_clean, re.I)
    )
    hit_cn_extra = bool(_RE_EXTRA_CN.search(base_clean))
    hit_sample = bool(_RE_SAMPLE.search(base_clean))
    hit_en_extra = (
        not has_positive_se
        and bool(
            _RE_EXTRA_EN_BRACKET.search(base_clean)
            or _RE_EXTRA_EN_HARD.search(base_clean)
            or _RE_EXTRA_EN_TRAILING_SOFT.search(base_clean)
        )
    )
    st = _PreScanState(
        work=work,
        is_extra=bool((hit_cn_extra or hit_en_extra or hit_sample or is_prefixed_pilot) and not has_special_kw),
    )

    m_hse = _RE_HALF_SE_EP.search(st.work)
    m_hep = None if m_hse else _RE_HALF_EP_ONLY.search(st.work)
    if m_hse or m_hep:
        h_ep = int(m_hse.group(2)) if m_hse else int(m_hep.group(1) or m_hep.group(2))
        st.is_special, st.episode_fraction, st.special_tag = True, f"{h_ep}.5", "半集"
        st.season, st.has_explicit_season, st.ep_start, st.has_explicit_episode = 0, True, h_ep * 10 + 5, True
        span = m_hse.span() if m_hse else m_hep.span()
        st.work = f"{st.work[:span[0]]} {st.work[span[1]:]}"

    m_sp = None if has_positive_se else _RE_SPECIAL_TAG_NUM.search(st.work)
    if m_sp and not st.is_extra:
        raw_stag = (m_sp.group(1) or m_sp.group(3) or m_sp.group(5) or m_sp.group(7) or "").strip()
        raw_snum = (m_sp.group(2) or m_sp.group(4) or m_sp.group(6) or m_sp.group(8) or "").strip()
        is_var_path = any(seg.strip() == "综艺" for seg in str(parent_dir or "").replace("\\", "/").split("/"))
        if raw_stag and not (is_var_path and raw_stag.startswith("番外")):
            st.is_special = True
            st.special_tag = raw_stag.upper() if raw_stag.isascii() else raw_stag
            if raw_snum.isdigit():
                st.special_ep_from_tag = int(raw_snum)
            st.work = f"{st.work[:m_sp.start()]} {st.work[m_sp.end():]}"

    # 英文衍生词位置守卫（仅在显式 SxxExx / EPxx / 期号 / 完整日期之后）
    m_env = _RE_EN_VARIANT_AFTER_SE.search(st.work)
    if m_env:
        en_raw = m_env.group(1).strip()
        st.en_variant = _EN_VARIANT_CANON.get(en_raw.lower().replace("-", ""), en_raw)
        st.work = f"{st.work[:m_env.start(1)]} {st.work[m_env.end(1):]}"

    for etag in _EDIT_VERSION_TAGS:
        if etag in st.work:
            st.edit_version = etag
            break
    extra = RE_VARIETY_EXTRA.search(st.work)
    for vtag in ((extra[0],) if extra else _VERSION_TAGS):
        if vtag == "陪看" and not extra:
            continue
        if vtag in st.work:
            if vtag in _EDIT_VERSION_TAGS and RE_SE.search(st.work):
                st.edit_version = vtag
                st.work = st.work.replace(vtag, " ")
                break
            st.variety_tag = vtag
            st.work = st.work.replace(vtag, " ")
            break

    m_part = _RE_PART_TAG.search(st.work)
    if m_part:
        st.part = next((g for g in m_part.groups() if g), "")
        st.work = f"{st.work[:m_part.start()]} {st.work[m_part.end():]}"

    m_disc = _RE_DISC_PART.search(st.work)
    if m_disc:
        if not st.part:
            st.part = re.sub(r"\s+", "", m_disc.group(1)).upper()
        st.is_split = True
        st.work = f"{st.work[:m_disc.start()]} {st.work[m_disc.end():]}"

    st.work = _RE_RELEASE_GROUP_SUFFIX.sub(" ", st.work)
    m_lead_yr = _RE_LEADING_BRACKET_YEAR.match(st.work)
    if m_lead_yr:
        rest_after_yr = st.work[m_lead_yr.end() :].strip(" ._-")
        if rest_after_yr:
            st.leading_bracket_year = int(m_lead_yr.group(1))
            st.work = rest_after_yr
    st.work = _strip_brackets(st.work)
    if explicit_edition:
        st.edition = explicit_edition
    else:
        st.work, st.edition = extract_trailing_edition(st.work)

    # 庆余年2.01.4K.mp4 → S02E01（反向排除 2.5.1 / EVA 3.0+1.01 / 歌手 5.10）
    if not RE_VERSION_DECIMAL.search(st.work) and not RE_SE.search(st.work):
        m_dot = RE_TITLE_SEASON_DOT_EP.match(st.work.strip())
        if m_dot:
            cand_t, cand_s, cand_e = m_dot.group(1).strip(), int(m_dot.group(2)), int(m_dot.group(3))
            if cand_t and 1 <= cand_s <= 9 and 1 <= cand_e <= 999:
                st.forced_title_dot_se = (cand_t, cand_s, cand_e)
                st.work = f"{cand_t} S{cand_s:02d}E{cand_e:02d} {st.work.strip()[m_dot.end():]}"
    return st


def _fallback_year(work: str, clean_title: str, has_ep_marker: bool, parent_year_hint: int | None) -> int | None:
    """保留标题里的数字，明确发行年优先于紧贴中文片名的前缀年份。"""
    year_src = RE_VARIETY_PERIOD_DATE.sub(" ", work)
    year = None
    for cand in _RE_YEAR_4.finditer(year_src):
        yv = int(cand.group(1))
        if cand.start() > 0 and _CJK_RE.match(year_src[cand.start() - 1]):
            continue
        if cand.group(1) in clean_title and (
            has_ep_marker
            or (parent_year_hint is not None and parent_year_hint != yv)
            or year_src.count(cand.group(1)) == 1
        ):
            continue
        year = yv
    if year is None and parent_year_hint is None and (leading := _RE_LEADING_CJK_YEAR.match(work)):
        year = int(leading[1])
    return year


def parse_video_name(
    file_name: str,
    *,
    parent_dir: str = "",
    parent_year_hint: int | None = None,
) -> ParsedMedia:
    """常规影视/综艺/剧集单遍解析入口，返回不可变 ParsedMedia IR。"""
    raw = str(file_name or "")
    unescaped = unescape_media_name(raw).strip().replace("\\", "/")
    leaf = unescaped
    if "/" in unescaped:
        _h, _t = unescaped.rsplit("/", 1)
        if not any(_h.count(o) > _h.count(c) for o, c in (("【", "】"), ("[", "]"), ("（", "）"), ("(", ")"))) and not (_h.endswith(" ") and _t.startswith(" ")):
            leaf = _t
    embedded = extract_embedded_meta_tag(leaf, parent_dir)
    base = strip_known_media_ext(leaf)
    base_clean = strip_embedded_meta_tags(base or leaf)[:_MAX_PARSE_LEN]
    tech = extract_tech_profile(base_clean)

    st = _prescan_variants_and_specials(base_clean, parent_dir=parent_dir)
    parent_parts = {seg.strip().lower() for seg in str(parent_dir or "").replace("\\", "/").split("/") if seg}
    is_var_path = "综艺" in parent_parts
    work_before_date = st.work
    work, date_period, full_date_span, has_space_mmdd = extract_dates_and_strip(
        st.work, has_version_or_part=bool(st.part or st.variety_tag), is_variety_path=is_var_path
    )
    markers, ep_end, is_variety, period_no, variety_date_ov, explicit_long_ep = collect_episode_markers(
        work,
        date_period=date_period,
        has_parent_context=bool(parent_parts) and parent_parts.isdisjoint(("电影", "影片", "movies", "movie")),
        is_extra=st.is_extra,
        is_special=st.is_special,
        version_tag=st.variety_tag,
    )
    if variety_date_ov is not None:
        date_period = variety_date_ov

    if full_date_span is not None and period_no is None and not any(x[2] in ("se", "episode", "variety") for x in markers) and "更新" not in work_before_date:
        is_variety, period_no, date_period = True, full_date_span[2], full_date_span[2]
        st.ep_start, st.has_explicit_episode = full_date_span[2], True
        markers.append((full_date_span[0], full_date_span[1], "variety", ()))

    sorted_markers = sorted(markers)
    se_marker = next((m for m in sorted_markers if m[2] == "se"), None)
    if se_marker:
        st.season = 0 if st.is_special else se_marker[3][0]
        st.ep_start = se_marker[3][1]
        st.has_explicit_season, st.has_explicit_episode = True, True
        if st.variety_tag == "先导片" and st.ep_start == 0:
            is_variety, st.is_special, st.special_tag, st.variety_tag = False, True, "先导片", ""
    else:
        s_marks = [m for m in sorted_markers if m[2] == "season"]
        e_marks = [m for m in sorted_markers if m[2] == "episode"]
        v_marks = [m for m in sorted_markers if m[2] == "variety"]
        if s_marks and st.season is None:
            st.season, st.has_explicit_season = s_marks[0][3][0], True
        if e_marks and st.ep_start is None:
            st.ep_start, st.has_explicit_episode = e_marks[0][3][0], True
        elif v_marks and st.ep_start is None and v_marks[0][3]:
            st.ep_start, st.has_explicit_episode = v_marks[0][3][0], True
        elif is_variety and period_no == 0 and st.ep_start is None:
            st.ep_start, st.has_explicit_episode = 0, True

    if st.is_special and not st.is_extra:
        st.season, st.has_explicit_season, is_variety = 0, True, False
        if st.ep_start is None:
            st.ep_start = st.special_ep_from_tag if st.special_ep_from_tag is not None else 1
            st.has_explicit_episode = True

    has_ep_marker = any(x[2] in ("episode", "se", "variety") for x in markers) or st.ep_start is not None
    has_season_marker = any(x[2] in ("season", "se") for x in markers) or st.season is not None
    is_pack = bool(_RE_PACK_KEYWORD.search(work) or (has_season_marker and not has_ep_marker and not st.is_special))
    if st.part and not has_ep_marker and not is_variety and date_period is None:
        st.is_split = True

    head = st.forced_title_dot_se[0] if st.forced_title_dot_se else (work[: sorted_markers[0][0]] if sorted_markers else work)
    if st.season is None and not st.is_special:
        rom_s, head_no_rom = extract_roman_or_english_season(head, is_tv_context=has_ep_marker)
        if rom_s is not None:
            st.season, st.has_explicit_season, head = rom_s, True, head_no_rom

    # 季集号后紧跟的发行年优先，前面的年份可属于片名（Reply.1988.S01E20.2015）。
    post_se = RE_POST_SE_YEAR.match(work, se_marker[1]) if se_marker else None
    release_year = int(post_se[1]) if post_se else None
    clean_title, alt_title, year = _extract_title_single_pass(
        head, has_episode_marker=has_ep_marker, year_hint=release_year or parent_year_hint
    )
    year = release_year or year or st.leading_bracket_year
    if year is None:
        year = _fallback_year(head if se_marker else work, clean_title, has_ep_marker, parent_year_hint)

    if embedded is not None and not st.is_extra:
        if embedded.season is not None and st.season is None:
            st.season = embedded.season
            st.has_explicit_season = True
        if embedded.episode is not None and st.ep_start is None:
            st.ep_start = embedded.episode
            st.has_explicit_episode = True

    is_date_var = bool(RE_DATE_PREFIX.match(base_clean) or has_space_mmdd or st.part or st.variety_tag)
    has_q_hint = bool(tech.quality_tier or _RE_MOVIE_QUALITY_HINT.search(base_clean))
    media_type: str | None = None
    if st.is_extra:
        st.season, st.ep_start, ep_end, st.has_explicit_episode = None, None, None, False
    elif embedded is not None and embedded.media_type in ("tv", "movie"):
        media_type = embedded.media_type
    elif st.is_special or st.ep_start is not None or is_pack or is_variety or _RE_MICRO_DRAMA.search(work):
        media_type = "tv"
    elif date_period is not None and is_date_var:
        is_variety, media_type = True, "tv"
        if date_period >= 10000:
            period_no = date_period
    elif year is not None or (clean_title and (has_q_hint or st.is_split)):
        media_type = "movie"

    if st.ep_start is not None and st.ep_start > 500 and len(str(st.ep_start)) != 8 and not explicit_long_ep:
        st.ep_start, st.has_explicit_episode = None, False

    content_variant = ".".join(dict.fromkeys(p for p in (st.en_variant, st.variety_tag, st.part) if p))
    reason = (
        "检测到预告/花絮/制作特辑，已排除正片入库（需人工确认）" if st.is_extra
        else f"剧集特别篇（{st.special_tag or 'Special'}，归入 Season 00）" if st.is_special
        else "整季合集，需人工确认" if is_pack
        else "日期分片文件名（缺少明确期号/集号），需人工确认" if (is_variety and st.ep_start is None and date_period is not None)
        else "综艺期数" if is_variety
        else "规则阶未识别出类型" if media_type is None
        else ""
    )

    arc_key = extract_arc_key(base_clean)
    cleaned_name = f"{clean_title} {alt_title}".strip() if clean_title and alt_title else clean_title or alt_title
    # 篇章保留在主标题中。仅当上级目录确认了作品名，才补作别名供剧集检索。
    if arc_key and not alt_title and st.ep_start is not None and clean_title.endswith(" " + arc_key):
        series = clean_title.removesuffix(arc_key).strip()
        parent = str(parent_dir or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if len(series) >= 2 and normalize_title_key(strip_collection_dir_suffix(parent)) == normalize_title_key(series):
            alt_title = series
    return ParsedMedia(
        raw_name=raw,
        clean_title=clean_title,
        alt_title=alt_title,
        normalized_key=normalize_title_key(clean_title),
        media_type_hint=media_type,
        year=year,
        season=st.season,
        ep_start=st.ep_start,
        ep_end=ep_end,
        abs_ep=st.ep_start if (st.ep_start is not None and not st.has_explicit_season and not st.is_special and not is_variety and not st.is_extra) else None,
        is_special=st.is_special or st.variety_tag == "先导片",
        content_variant=content_variant,
        variety_date=date_period if (is_variety or is_date_var) else None,
        variety_tag=st.variety_tag,
        quality_tier=tech.quality_tier,
        quality_score=tech.quality_score,
        codec=tech.codec,
        hdr=tech.hdr,
        audio=tech.audio,
        source_tag=tech.source_tag,
        embedded_tmdb_id=embedded.tmdb_id if embedded else None,
        episode_group_id=embedded.episode_group_id if embedded else None,
        embedded_media_type=embedded.media_type if embedded else None,
        embedded_season=embedded.season if embedded else None,
        embedded_episode=embedded.episode if embedded else None,
        part=st.part,
        period_no=period_no,
        special_tag=st.special_tag, edit_version=st.edit_version, edition=st.edition,
        episode_fraction=st.episode_fraction,
        is_pack=is_pack,
        is_variety=is_variety,
        is_extra=st.is_extra,
        is_split=st.is_split,
        has_explicit_episode=st.has_explicit_episode,
        has_explicit_season=st.has_explicit_season,
        channel="video",
        arc_key=arc_key,
        cleaned_name=cleaned_name,
        reason=reason,
    )


__all__ = ["parse_video_name"]
