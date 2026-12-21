from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache

DEFAULT_MATCH_THRESHOLD = 0.85

_RE_EMOJI = re.compile(
    r"[\U0001F1E6-\U0001F1FF]"
    r"|[\U0001F300-\U0001F5FF]"
    r"|[\U0001F600-\U0001F64F]"
    r"|[\U0001F680-\U0001F6FF]"
    r"|[\U0001F700-\U0001F77F]"
    r"|[\U0001F780-\U0001F7FF]"
    r"|[\U0001F800-\U0001F8FF]"
    r"|[\U0001F900-\U0001F9FF]"
    r"|[\U0001FA00-\U0001FAFF]"
    r"|[\U00002600-\U000026FF]"
    r"|[\U00002700-\U000027BF]"
    r"|[\u200D\uFE0F]",
    re.UNICODE,
)
_RE_SOURCE_PREFIX = re.compile(
    r"^\s*[\(\[（【]?\s*(?:电视剧|剧集|连续剧|网剧|短剧|国剧|韩剧|日剧|美剧|英剧|台剧|泰剧|港剧|国产剧|动漫|动画|番剧|综艺|纪录片|国漫年番|国漫|日番)\s*[\)\]）】]?\s*(?:名称|片名|剧名)?\s*[:：]?\s*",
    re.IGNORECASE,
)
_RE_NAME_LABEL = re.compile(r"(?:资源名称|资源|名称|片名|剧名)\s*[:：]\s*")
_RE_YEAR_BRACKETS = re.compile(r"[\(\[（【]\s*(?:19|20)\d{2}\s*[\)\]）】]")
_RE_YEAR_BARE = re.compile(r"(?<![0-9])(?:19|20)\d{2}(?![0-9])")
_RE_SEASON_EPISODE = re.compile(r"\bS(\d{1,3})\s*E(\d{1,4})\b", re.IGNORECASE)
_RE_SEASON_CN = re.compile(r"第\s*([0-9一二两三四五六七八九十]{1,3})\s*季")
_RE_SEASON_EN = re.compile(r"\bSeason\s*0*(\d{1,2})\b", re.IGNORECASE)
_RE_SEASON_S = re.compile(r"\bS0*(\d{1,2})\b(?!\s*E\d)", re.IGNORECASE)
_CN_NUM_TOKEN = r"[0-9一二两三四五六七八九十百零〇]{1,6}"
_RE_EPISODE_RANGE_CN = re.compile(
    rf"(?:更新至|更至|连载至|已更新?至)\s*[\.\-·,:：/]*\s*(?:EP?\s*|第\s*)?0*({_CN_NUM_TOKEN})\s*[集期话話]?(?:[上下](?=\s|$))?"
    rf"|(?:已)?更新?\s*[\.\-·,:：/]*\s*第\s*0*({_CN_NUM_TOKEN})\s*[集期话話]"
    rf"|(?:已)?更新?\s*[\.\-·,:：/]*\s*0*({_CN_NUM_TOKEN})\s*[集期话話]",
    re.IGNORECASE,
)
_RE_EPISODE_SE_RANGE = re.compile(r"\bS(\d{1,3})E\d{1,4}\s*-\s*E?(\d{1,4})\b", re.IGNORECASE)
_RE_EPISODE_TOTAL_CN = re.compile(rf"(?:全|共)\s*0*({_CN_NUM_TOKEN})\s*[集期话話]|0*({_CN_NUM_TOKEN})\s*[集期话話]\s*全")
_RE_EPISODE_ONLY = re.compile(rf"(?:\bEP(?:ISODE)?\s*0*(\d{{1,4}})\b|第\s*0*({_CN_NUM_TOKEN})\s*[集期话話])", re.IGNORECASE)
_RE_EPISODE_BARE_CN = re.compile(rf"(?<![0-9第])0*({_CN_NUM_TOKEN})\s*[集期话話]")
_RE_EPISODE_BARE_NUM = re.compile(r"(?:(?<=\s)|^)(0*\d{1,4})(?=\s|$)")
_RE_NOISE_TOKEN = re.compile(
    r"(?<![a-z0-9])(?:4k|8k|2160p|1080p|720p|bluray|blu-?ray|bdrip|bd|remux|web-?dl|webrip|web|hdtv|hdr10\+|hdr(?:10|vivid)?|sdr|hd|hq|dv|dolby|vision|x264|x265|h\.?264|h\.?265|hevc|avc|aac|dts|truehd|atmos|flac|ddp?(?:\s*[257](?:\s*\.\s*|\s+)[01])?|uhd|60fps|10bit|mp4|mkv|nf|netflix|atvp|dsnp|amzn|hmax|baha)(?![a-z0-9])",
    re.IGNORECASE,
)
_RE_SIZE_TOKEN = re.compile(r"(?<![0-9a-z])\d+(?:\.\d+)?\s*(?:[gmt]i?b|[gmt])(?![a-z0-9])", re.IGNORECASE)
_RE_NOISE_CN = re.compile(
    r"帧绮映画MAX|帧绮映画|臻彩视听|臻彩MAX\+?|臻彩|菁彩影像|菁彩视听|菁彩HDR|菁彩声|菁彩|帧享超高清|帧享影音|帧享4K|帧享|奇异果4K|奇异果|酷喵4K|酷喵|爱奇艺|腾讯视频|腾讯|优酷|芒果TV|芒果"
    r"|SVIP加更|SVIP|夸克网盘分享|夸克网盘|夸克自存|夸克资源|夸克|115防失联|115网盘|百度网盘分享|百度网盘|123云盘|123网盘|天翼云盘|移动云盘|迅雷云盘|阿里网盘|网盘分享|防失联|改后缀观看|国漫年番|年番|简繁日|简繁内封|简繁|4K修复版|AI修复|AI超分|真彩4K|超高清"
    r"|全集打包|网盘合集|网盘资源|打包|竖屏短剧|红果短剧|抖音短剧|爆款短剧|"
    r"全集|完结|已完结|更新中|持续更新中?|每日更新|日更|连载中|未删减|完整版|修复版|典藏版|珍藏版|导演剪辑版|纯享版|加更版|抢先看|超前点映|高清版|合集|高清|超清|蓝光原盘|蓝光|原盘|杜比视界|杜比全景声|杜比音效|全景声|环绕声|杜比|多音轨|国语中字|中文字幕|双语字幕|简繁字幕|繁中|简中|国语|粤语|中字|双语|内封字幕|内嵌字幕|外挂字幕|内封|内嵌|外挂|字幕|无水印|独家|全网首发|首发|附|资源|已刮削|刮削|高码率?|高帧率?|无广告|防和谐|防封|所有季|全季|原声|国配"
)
_RE_FPS_TOKEN = re.compile(r"(?<![0-9])(?:4k|8k)?\s*\d{2,3}\s*(?:fps|帧)(?:高码率?|高帧率?)?(?![a-z0-9])", re.IGNORECASE)
_RE_SEASON_RANGE = re.compile(
    r"(?<![0-9])第?\s*[0-9一二两三四五六七八九十]{1,3}\s*[-~～至到]\s*[0-9一二两三四五六七八九十]{1,3}\s*季\s*全?"
    r"|(?:全|共)\s*[0-9一二两三四五六七八九十]{1,3}\s*季"
    r"|\bS\d{1,2}\s*[-~]\s*S?\d{1,2}\b",
    re.IGNORECASE,
)
_RE_CHANNEL_TAIL = re.compile(r"\s*[|｜]\s*[^|｜]{0,12}(?:夸克|115|网盘|阿里|百度|UC)[^|｜]{0,6}$|[（(]\s*(?:夸克|115|阿里|百度|UC)[^)）]{0,10}[)）]\s*$", re.IGNORECASE)
_RE_LONE_STOPWORD = re.compile(r"(?:(?<=\s)|^)(?:无|完|终|版|全|集)(?=\s|$)")
_RE_BRACKET_CONTENT = re.compile(r"[\(\[（【].*?[\)\]）】]")
_RE_UNCLOSED_TRAILING_BRACKET = re.compile(r"(?<=[^\s\(\[（【])\s*[\(\[（【][^)\]）】]*$")
_RE_PUNCT = re.compile(r"[:：\-_.,·，、!！?？~《》\"'“”]+")
_RE_SPACES = re.compile(r"\s+")
_RE_NON_WORD = re.compile(r"[\s\W_]+", re.UNICODE)
_RE_TRAILING_SEASON_DIGIT = re.compile(r"^(.{2,}?[\u4e00-\u9fff])0*([1-9])$")
_RE_TRAILING_SEQUEL_NUM = re.compile(r"^(.{2,}?[A-Za-z\u4e00-\u9fff])0*([1-9]\d?)$")
_RE_REV_ALLOWED_CJK_IMMEDIATE = re.compile(
    r"^(?:第\s*[0-9一二两三四五六七八九十]+\s*季|第\s*[0-9一二两三四五六七八九十百]+\s*[集期话話]|全\s*\d*\s*[集期话話]|共\s*\d+\s*[集期话話]|更新至|更至|连载至|合集|全集|完结|已完结)"
)
_RE_REV_ARABIC_SEQUEL = re.compile(r"^0*([1-9]\d?)(?![0-9A-Za-z集期话話季帧])")
_RE_REV_SEASON_RANGE_HEAD = re.compile(r"^\d{1,2}\s*[-~～至到]\s*\d{1,2}\s*季")
_RE_REV_ROMAN_SEQUEL = re.compile(r"^(?:(?:II|III|IV|VI|VII|VIII|IX)(?![A-Za-z0-9])|(?:V|X)(?![A-Za-z0-9]))")
_RE_REV_ROMAN_SEQUEL_CI = re.compile(r"^(?:ii|iii|iv|vi|vii|viii|ix)(?![A-Za-z0-9])", re.IGNORECASE)
_RE_REV_PART_SEQUEL = re.compile(
    r"^(?:第\s*[二三四五六七八九十2-9]\s*[部篇章]|Part\s+(?:Two|Three|Four|Five|Six|Seven|Eight|Nine|Ten|II|III|IV|V|VI|VII|VIII|IX|X|[2-9])(?![A-Za-z0-9])|Vol\.?\s*[2-9](?![0-9])|Chapter\s*[2-9](?![0-9]))",
    re.IGNORECASE,
)
_RE_REV_ALLOWED_AFTER_SEP = re.compile(
    r"^(?:(?:19|20)\d{2}(?![0-9])|S\d{1,3}E\d{1,4}\b|S\d{1,2}\b|EP?\s*\d+"
    r"|第\s*[0-9一二两三四五六七八九十]+\s*[季集期话話]"
    r"|全\s*\d*\s*[集期话話]?|共\s*\d+\s*[集期话話]|更新至|更至|连载至|已?更新|完结|已完结|合集|全集"
    r"|4K|8K|2160p|1080p|720p|HDR|UHD|HD|WEB|BluRay|REMUX|HEVC|AVC|Dolby|NF|国语|粤语|中字|双语|简繁|夸克|115|百度|阿里|123)",
    re.IGNORECASE,
)
_RE_CJK_PLUS_LATIN_TAIL = re.compile(
    r"^([\u4e00-\u9fff][\u4e00-\u9fff0-9\s，,：:·]*?[\u4e00-\u9fff0-9])\s+([A-Za-z][A-Za-z0-9\s'’\-:,&!?.]{2,})$"
)
_RE_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
_RE_ASCII_ARTICLE = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)

_TITLE_SEGMENT_SEPARATORS = ("|", "｜", "/", "／")

_CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


@dataclass(slots=True, frozen=True)
class ParsedTitle:
    subjects: tuple[str, ...]
    season: int | None
    episode: int | None


def _cn_numeral_to_int(text: str) -> int | None:
    value = str(text or "").strip()
    if not value:
        return None
    if value.isdigit():
        return int(value)
    if "十" in value:
        head, _, tail = value.partition("十")
        tens = _CN_DIGIT.get(head, 1) if head else 1
        units = _CN_DIGIT.get(tail, 0) if tail else 0
        return tens * 10 + units
    if len(value) == 1:
        return _CN_DIGIT.get(value)
    return None


def _normalize_compact(value: str) -> str:
    return _RE_NON_WORD.sub("", unicodedata.normalize("NFKC", str(value or ""))).lower()


def _normalize_ascii_words(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).lower()
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return _RE_ASCII_ARTICLE.sub("", text).strip()


def _dedupe_preserve_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in values:
        value = str(raw or "").strip()
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _strip_emoji(text: str) -> str:
    try:
        import emoji as _emoji  # type: ignore

        return _emoji.replace_emoji(text, replace=" ")
    except Exception:
        return _RE_EMOJI.sub(" ", text)


def _pick_season(text: str) -> tuple[int | None, str]:
    if match := _RE_SEASON_CN.search(text):
        season = _cn_numeral_to_int(match.group(1))
        return season, _RE_SEASON_CN.sub(" ", text)
    if match := _RE_SEASON_EN.search(text):
        return int(match.group(1)), _RE_SEASON_EN.sub(" ", text)
    if match := _RE_SEASON_S.search(text):
        return int(match.group(1)), _RE_SEASON_S.sub(" ", text)
    return None, text


def _is_mmdd_period_date_token(raw_num: str, matched_text: str) -> bool:
    """识别 `更新至1217期` / `第1217期` 等 4 位/8 位日期型期号线索（不误杀 4 位长篇集号如 `第1150集` / `S01E1150`）。"""
    if "期" not in matched_text:
        return False
    digits = str(raw_num or "").strip()
    if not digits.isdigit():
        return False
    if len(digits) == 4:
        mm, dd = int(digits[:2]), int(digits[2:])
        return 1 <= mm <= 12 and 1 <= dd <= 31
    if len(digits) == 8 and digits.startswith(("19", "20")):
        mm, dd = int(digits[4:6]), int(digits[6:8])
        return 1 <= mm <= 12 and 1 <= dd <= 31
    return False


def _pick_episode(text: str) -> tuple[int | None, str]:
    from app.services.media_parser.normalizers import parse_cn_number

    for pat in (_RE_EPISODE_RANGE_CN, _RE_EPISODE_TOTAL_CN, _RE_EPISODE_ONLY, _RE_EPISODE_BARE_CN):
        if match := pat.search(text):
            raw_num = next((g for g in match.groups() if g), None)
            if raw_num and _is_mmdd_period_date_token(raw_num, match.group(0)):
                # 门② 最小契约：日期型期号（如 更新至1217期）仅作范围提示，剥离片名噪声但绝不产出 E1217
                return None, pat.sub(" ", text)
            num = parse_cn_number(raw_num) if raw_num else None
            if num is not None and num > 0:
                return int(num), pat.sub(" ", text)
    return None, text


_RE_TAG_PART = re.compile(
    r"4K|8K|2160P|1080P|HDR10\+?|HDR|UHD|HD|DV|国漫年番|国产剧|电视剧|连续剧|纪录片|悬疑剧|古装剧|都市剧|爱情剧|短剧|国剧|韩剧|日剧|美剧|英剧|台剧|泰剧|港剧|网剧|剧集|电影|综艺|国漫|日漫|日番|动漫|动画|番剧"
    r"|热播|新剧|高分|经典|爆款|最新|热门|推荐|悬疑|古装|都市|奇幻|科幻|爱情|剧情|喜剧|动作|历史|战争|犯罪|冒险|惊悚|恐怖|家庭|现代"
    r"|芒果TV|芒果|爱奇艺|腾讯视频|腾讯|优酷|奇异果|酷喵|B站|哔哩哔哩|夸克|115|123云盘|123盘|123|阿里|百度|UC|迅雷|天翼|移动|PanSou|Telegram|TG|网盘资源|网盘|资源|完结|更新中|连载中|高码|超清|高清|无水印|双语|中字",
    re.IGNORECASE,
)


def _strip_leading_tag_brackets(text: str) -> str:
    """行首纯标签括号（如 `【4K国剧】`/`[热播]`/`【悬疑剧】`）先于行首符号清理剥离，且要求括号外仍有实质标题。"""
    while m := re.match(r"^[\s\W_]*?([\(\[（【])([^\)\]）】]{1,16})[\)\]）】]", text):
        inner = m.group(2).strip()
        rest = text[m.end() :]
        if not re.search(r"[A-Za-z0-9\u4e00-\u9fff]", rest):
            break
        leftover = re.sub(r"[\s\W_]+", "", _RE_TAG_PART.sub("", inner))
        if leftover:
            break
        text = rest
    return text


@lru_cache(maxsize=2048)
def parse_title(value: str) -> ParsedTitle:
    """解析标题为「剧名主体变体 + 季号 + 集数」。"""
    text = str(value or "").strip()
    if not text:
        return ParsedTitle(subjects=(), season=None, episode=None)
    text = unicodedata.normalize("NFKC", text)
    # 搜索源标题常带 HTML 实体（如 &amp; 、&nbsp;），先还原避免污染主体
    text = html.unescape(text)
    text = _strip_emoji(text)
    text = _RE_CHANNEL_TAIL.sub(" ", text)
    text = _strip_leading_tag_brackets(text)
    text = re.sub(r"^[\s.,:：;；!！?？~#*\-_/\\|｜·、]+", "", text)
    text = _RE_SOURCE_PREFIX.sub("", text)
    # "名称：xxx" 这类标签可能出现在剔除前缀后（如"#剧集名称："），全文清理
    text = _RE_NAME_LABEL.sub(" ", text)
    text = re.sub(r"^[\s.,:：;；!！?？~#*\-_/\\|｜·、]+", "", text)
    text = _RE_YEAR_BRACKETS.sub(" ", text)

    season: int | None = None
    episode: int | None = None
    # SxxExx - Exx 区间形式先行，取区间上限为当前进度
    if match := _RE_EPISODE_SE_RANGE.search(text):
        season, episode = int(match.group(1)), int(match.group(2))
        text = _RE_EPISODE_SE_RANGE.sub(" ", text)
    if episode is None and (match := _RE_SEASON_EPISODE.search(text)):
        season, episode = int(match.group(1)), int(match.group(2))
        text = _RE_SEASON_EPISODE.sub(" ", text)
    text = _RE_SEASON_RANGE.sub(" ", text)
    picked_season, text = _pick_season(text)
    if picked_season is not None:
        season = season if season is not None else picked_season
    picked_episode, text = _pick_episode(text)
    if picked_episode is not None:
        episode = episode if episode is not None else picked_episode

    text = _RE_NOISE_TOKEN.sub(" ", text)
    text = _RE_FPS_TOKEN.sub(" ", text)
    text = _RE_SIZE_TOKEN.sub(" ", text)
    text = _RE_BRACKET_CONTENT.sub(" ", text)
    text = _RE_UNCLOSED_TRAILING_BRACKET.sub(" ", text)
    text = _RE_NOISE_CN.sub(" ", text)
    text = _RE_YEAR_BARE.sub(" ", text)
    text = _RE_PUNCT.sub(" ", text)
    text = _RE_LONE_STOPWORD.sub(" ", text)
    text = _RE_SPACES.sub(" ", text).strip()

    # 兼容裸集数 token（如"凡人修仙传 171" / "雁回时 08"）：严禁将紧贴片名的孤立无前导零一位数字 1..9（如"无心法师 2"/"沙丘 2"/"Dune 2"）剥成裸集号
    if episode is None and (match := _RE_EPISODE_BARE_NUM.search(text)):
        raw_digits = match.group(1)
        if len(raw_digits) >= 2:
            remaining = _RE_SPACES.sub(" ", text[: match.start()] + " " + text[match.end() :]).strip()
            if re.search(r"[A-Za-z\u4e00-\u9fff]", remaining):
                episode = int(raw_digits)
                text = remaining

    variants = [text] if text else []
    for separator in _TITLE_SEGMENT_SEPARATORS:
        if text and separator in text:
            variants.extend(part.strip() for part in text.split(separator) if part.strip())
    # 中文联合短剧/剧名（如 `十八岁太奶奶驾到 & 重整家族荣耀`）或中英双语（`庆余年 & Joy of Life`）
    if text and ("&" in text or "＆" in text):
        amp_parts = [p.strip() for p in re.split(r"\s*[&＆]\s*", text) if p.strip()]
        if len(amp_parts) >= 2:
            if all(len(_RE_CJK_CHAR.findall(p)) >= 2 for p in amp_parts):
                variants.extend(amp_parts)
            elif any(len(_RE_CJK_CHAR.findall(p)) >= 2 for p in amp_parts) and any(
                not _RE_CJK_CHAR.search(p) and re.search(r"[A-Za-z]{2,}", p) for p in amp_parts
            ):
                variants.extend(amp_parts)
    # 中英混排脏标题剥离（如 `繁花 Blossoms Shanghai` / `点燃我 温暖你 Lighter & Princess`），保住纯英文片名不受损
    bilingual_extras: list[str] = []
    for variant in list(variants):
        m_bi = _RE_CJK_PLUS_LATIN_TAIL.match(variant)
        if m_bi:
            cjk_head = m_bi.group(1).strip()
            latin_tail = m_bi.group(2).strip()
            if len(_RE_CJK_CHAR.findall(cjk_head)) >= 2:
                bilingual_extras.append(cjk_head)
            if len(re.findall(r"[A-Za-z]", latin_tail)) >= 3:
                bilingual_extras.append(latin_tail)
    variants.extend(bilingual_extras)
    # 尾部数字（2-9）仅用于提取缺失季号，绝不剥离变体以防 庆余年2 撞 庆余年1 / 无心法师 撞 无心法师2
    for variant in variants:
        compact = _normalize_compact(variant)
        if match := _RE_TRAILING_SEASON_DIGIT.match(compact):
            digit_val = int(match.group(2))
            if season is None and digit_val >= 2:
                season = digit_val
    subjects = tuple(_dedupe_preserve_order(variants)) or ((str(value or "").strip(),) if str(value or "").strip() else ())
    return ParsedTitle(subjects=subjects, season=season, episode=episode)


def extract_progress(value: str) -> tuple[int | None, int | None]:
    """从标题提取（季, 集）进度，无法识别时对应位置返回 None。"""
    parsed = parse_title(str(value or ""))
    return parsed.season, parsed.episode


def _bigram_jaccard(a: str, b: str) -> float:
    set_a = {a[i : i + 2] for i in range(len(a) - 1)} if len(a) > 1 else {a}
    set_b = {b[i : i + 2] for i in range(len(b) - 1)} if len(b) > 1 else {b}
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def _extract_trailing_sequel_digit(compact: str) -> tuple[str, int | None]:
    m = _RE_TRAILING_SEQUEL_NUM.match(compact)
    if m:
        return m.group(1), int(m.group(2))
    return compact, None


def _pair_score(subject: str, name: str) -> float:
    if not subject or not name:
        return 0.0
    if subject == name:
        return 1.0
    s_base, s_num = _extract_trailing_sequel_digit(subject)
    n_base, n_num = _extract_trailing_sequel_digit(name)
    if s_base == n_base and s_num != n_num:
        # 续集/部数尾数字硬锁：彻底拦截 庆余年2 vs 庆余年1、三体 vs 三体2、无心法师 vs 无心法师2 等串剧
        return 0.0
    shorter, longer = (subject, name) if len(subject) <= len(name) else (name, subject)
    if shorter in longer:
        # 重复堆叠的剧名（如"凡人修仙传 凡人修仙传"）先整体消除再看残差
        residual = longer.replace(shorter, "")
        if not residual:
            return 0.95
        # 防串剧：残差含其他实词或续集数字（如"许我耀眼" vs "耀眼"、"三体2" vs "三体"）直接否决
        return 0.0
    return max(SequenceMatcher(None, subject, name).ratio(), _bigram_jaccard(subject, name))


def _preclean_for_reverse_anchor(raw_title: str) -> str:
    text = unicodedata.normalize("NFKC", str(raw_title or "").strip())
    if not text:
        return ""
    text = html.unescape(text)
    text = _strip_emoji(text)
    text = _RE_CHANNEL_TAIL.sub(" ", text)
    text = _strip_leading_tag_brackets(text)
    text = _RE_SOURCE_PREFIX.sub("", text)
    text = _RE_NAME_LABEL.sub(" ", text)
    return text.strip()


def _reverse_anchor_match_score(precleaned_title: str, target_name: str) -> float:
    """思路 1「已知片名反向白名单锚定」：在预清洗标题上按严格左右边界+续集数字/衍生副标题一致性直接锚定目标片名。"""
    if not precleaned_title or not target_name:
        return 0.0
    clean_target = unicodedata.normalize("NFKC", target_name).strip()
    if len(clean_target) < 2:
        return 0.0
    if not _RE_CJK_CHAR.search(clean_target) and len(clean_target) < 3:
        return 0.0
    starts_cjk = bool(_RE_CJK_CHAR.match(clean_target[0]))
    ends_cjk = bool(_RE_CJK_CHAR.match(clean_target[-1]))

    for m in re.finditer(re.escape(clean_target), precleaned_title, re.IGNORECASE):
        prefix = precleaned_title[: m.start()]
        suffix = precleaned_title[m.end() :]
        if starts_cjk:
            if prefix and _RE_CJK_CHAR.match(prefix[-1]):
                continue
            if re.search(r"[\u4e00-\u9fff][，,、·]\s*$", prefix):
                continue
        else:
            if prefix and re.match(r"[A-Za-z0-9]", prefix[-1]):
                continue

        if ends_cjk:
            if suffix and _RE_CJK_CHAR.match(suffix[0]) and not _RE_REV_ALLOWED_CJK_IMMEDIATE.match(suffix):
                continue
        else:
            if suffix and re.match(r"[A-Za-z0-9]", suffix[0]):
                continue

        m_sep = re.match(r"^([\s._\-:：·—,，、]*)", suffix)
        sep = m_sep.group(1) if m_sep else ""
        after = suffix[m_sep.end() :] if m_sep else suffix
        if after:
            if not _RE_REV_SEASON_RANGE_HEAD.match(after) and _RE_REV_ARABIC_SEQUEL.match(after):
                continue
            if _RE_REV_ROMAN_SEQUEL.match(after) or _RE_REV_ROMAN_SEQUEL_CI.match(after):
                continue
            if _RE_REV_PART_SEQUEL.match(after):
                continue
            if any(ch in sep for ch in ":：-—,，、"):
                if re.match(r"^[A-Za-z\u4e00-\u9fff]", after) and not _RE_REV_ALLOWED_AFTER_SEP.match(after):
                    continue
        return 0.96
    return 0.0


def _compare_keys(values: tuple[str, ...]) -> set[str]:
    keys: set[str] = set()
    for value in values:
        compact = _normalize_compact(value)
        if compact:
            keys.add(compact)
        ascii_words = _normalize_ascii_words(value)
        if ascii_words:
            keys.add(_RE_NON_WORD.sub("", ascii_words))
    return keys


@lru_cache(maxsize=512)
def _name_compare_keys(name: str) -> frozenset[str]:
    parsed = parse_title(name)
    subjects = parsed.subjects or ((name.strip(),) if name.strip() else ())
    return frozenset(_compare_keys(subjects))


def title_match_score(title: str, names: tuple[str, ...] | list[str]) -> float:
    """计算标题与任一名称的最高匹配分（0.0~1.0），融合规范化清洗比对与已知片名反向白名单锚定。"""
    raw_title = str(title or "")
    parsed = parse_title(raw_title)
    title_keys = _compare_keys(parsed.subjects)
    precleaned = _preclean_for_reverse_anchor(raw_title)
    if not title_keys and not precleaned:
        return 0.0
    best = 0.0
    for raw_name in names or []:
        name = str(raw_name or "").strip()
        if not name:
            continue
        has_sequel_conflict = False
        for name_key in _name_compare_keys(name):
            n_base, n_num = _extract_trailing_sequel_digit(name_key)
            for title_key in title_keys:
                s_base, s_num = _extract_trailing_sequel_digit(title_key)
                if s_base == n_base and s_num != n_num:
                    has_sequel_conflict = True
                score = _pair_score(title_key, name_key)
                if score > best:
                    best = score
                if best >= 1.0:
                    return best
        if not has_sequel_conflict:
            anchor_score = _reverse_anchor_match_score(precleaned, name)
            if anchor_score > best:
                best = anchor_score
    return best


def share_identity_conflicts(title: str, names: list[str], detail: dict | None = None) -> bool:
    """显式年份冲突和带季集号的异剧不可被反向锚点或向量召回重新放行。"""
    text = _preclean_for_reverse_anchor(title)
    parsed = parse_title(title)
    if detail:
        years = {str(detail.get(k) or "")[:4] for k in ("first_air_date", "release_date", "year")}
        for item in detail.get("seasons") or ():
            if isinstance(item, dict) and str(item.get("season_number")) == str(parsed.season):
                years.add(str(item.get("air_date") or "")[:4])
        years = {y for y in years if _RE_YEAR_BARE.fullmatch(y)}
        if years:
            for match in _RE_YEAR_BRACKETS.finditer(text):
                if match.group()[1:-1].strip() not in years:
                    return True
    if not _RE_SEASON_EPISODE.search(text):
        return False
    # 结构化单集帖去掉规格后必须保留完整片名，不能用“包含片名”放行衍生剧。
    subjects = {_normalize_compact(x) for x in parsed.subjects}
    return not any(_normalize_compact(n) in subjects for n in names if n)


def title_matches_names(title: str, names: tuple[str, ...] | list[str], *, threshold: float = DEFAULT_MATCH_THRESHOLD) -> bool:
    """判定标题与任一名称是否同剧。"""
    return title_match_score(title, names) >= threshold
