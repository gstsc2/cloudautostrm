"""识别：三阶识别（规则阶 → TMDB 阶 → AI 阶）。

规则阶负责「把文件名洗干净」，专门针对现网引擎的已知失败模式（见 notes/识别样本集.md）：
1. `[...]` / `【...】` 字幕组前缀剥离；
2. `第N期` / `第YYYYMMDD期` 综艺期数解析（不再被当成电影）；
3. `Sxx` 后面没有 `Exx` → 整季合集（不再被当成 S01E01）；
4. `8月31日` / `更新` 这类追更噪声剥离；
5. 标题为空时从目录名 / 任务名继承；
6. 中英混排标题优先取单一语言片段，另一段作为 alt_title 供 TMDB 兜底。

TMDB 阶做「精确 → original_title → 中/英片段」的降级搜索；AI 阶只兜最后一把，
且未配置/不可用时静默降级（不抛异常、不影响已有结果）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
import logging
import os
import re
from typing import Any

from sqlalchemy.orm import Session

from app.services.media_discovery import tmdb_search
from app.services.monitor_organize import ai_provider, identify_cache, naming
from app.services.tmdb_cache import get_tmdb_detail_cached

logger = logging.getLogger(__name__)

# 与 scanner 保持一致即可，这里只用于判断扩展名
_VIDEO_EXTS = {
    ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv",
    ".rmvb", ".rm", ".webm", ".mpg", ".mpeg", ".iso", ".m4v",
}

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")

# SxxExx / Sxx.Exx / 1x02（支持 1–6 位集号，兼容 Emby 综艺槽位 S01E0301 / S01E112601）
_RE_SEASON_EPISODE = re.compile(r"[Ss](\d{1,2})[\s._\-]*[Ee](\d{1,6})")
_RE_SEASON_EPISODE_ALT = re.compile(r"(?<![\d])(\d{1,2})x(\d{1,6})(?![\d])")
# 多集区间：S01E02E03 / S03E01-E08 / S01E01-03 / EP01-EP03 / 第1-3集
_RE_MULTI_SE_EPISODE = re.compile(
    r"[Ss](\d{1,2})[\s._\-]*[Ee](\d{1,4})(?:[\s._\-]*[Ee]|[\s]*[-~～–][\s]*[Ee]?)(\d{1,4})(?![\d])"
)
_RE_MULTI_EP_ONLY = re.compile(
    r"(?<![A-Za-z0-9])(?:[Ee][Pp]?|EP)(\d{1,4})(?:[\s._\-]*[Ee][Pp]?|[\s]*[-~～–][\s]*[Ee]?[Pp]?)(\d{1,4})(?![\d])"
)
_RE_MULTI_EP_CN = re.compile(r"第\s*(\d{1,4})\s*[-~～–至到]\s*(\d{1,4})\s*[集话話]")
# 动画常见「Title - 07 [1080p]」横杠集号
_RE_ANIME_DASH_EP = re.compile(r"(?<!\d)\s+[-–—]\s+(\d{1,4})(?![A-Za-z0-9])")
# 只有季没有集（整季包）
_RE_SEASON_ONLY = re.compile(r"(?<![A-Za-z0-9])[Ss](\d{1,2})(?![Ee\d])")
_RE_EPISODE_ONLY = re.compile(r"(?<![A-Za-z0-9])(?:[Ee][Pp]?|EP)(\d{1,4})(?![\d])")
# 中文季集
_RE_SEASON_CN = re.compile(r"第\s*([0-9]{1,2}|[一二三四五六七八九十]{1,3})\s*季")
_RE_EPISODE_CN = re.compile(r"第\s*([0-9]{1,4}|[一二三四五六七八九十]{1,4})\s*[集话話]")
# 综艺期数：第20240815期 / 第12期 / 20240815期
_RE_VARIETY_PERIOD_DATE = re.compile(r"第?\s*(\d{8})\s*期")
_RE_VARIETY_PERIOD = re.compile(r"第\s*(\d{1,4})\s*期")
# 完整日期（用于日期命名综艺：披荆斩棘 2024-08-15 1080p.mp4）
_RE_FULL_DATE = re.compile(r"(?<!\d)(20\d{2})[-._年](\d{1,2})[-._月](\d{1,2})日?(?!\d)")
# 年份
_RE_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
# 分辨率
_RE_SCREEN_SIZE = re.compile(r"(?<![A-Za-z0-9])(2160p|1080p|720p|480p|576p|4k|8k|uhd)(?![A-Za-z0-9])", re.I)
# 括号段
_RE_BRACKET_SEGMENT = re.compile(r"\[[^\]]*\]|【[^】]*】|\([^)]*\)|（[^）]*）")
# 追更日期噪声：8月31日 / 2024-08-31 / 2024.08.31
_RE_UPDATE_DATE_CN = re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*日")
_RE_UPDATE_DATE_ISO = re.compile(r"(?<!\d)\d{4}[-.]\d{1,2}[-.]\d{1,2}(?!\d)")
# 发布组后缀：紧跟在编码/画质/片源后的 -GROUP（如 x264-GROUP / 1080p-NTb）
_RE_RELEASE_GROUP_SUFFIX = re.compile(
    r"(?<=[.\s_])(?:x264|x265|h\.?264|h\.?265|hevc|avc|av1|xvid|divx|bluray|blu-ray|bdrip|brrip|"
    r"web-?dl|webrip|hdtv|dvdrip|hdrip|remux|2160p|1080p|720p|480p|aac|ac3|eac3|dts(?:-hd)?|"
    r"truehd|flac|dd[p+]?\d(?:\.\d)?)-[A-Za-z0-9@._]+(?=$|[\s._])",
    re.I,
)
# 分盘/分片标记：CD1 / CD2 / Disc1 / Part1
_RE_DISC_PART = re.compile(r"(?<![A-Za-z0-9])((?:cd|disc|disk|part)\s*[0-9]{1,2})(?![A-Za-z0-9])", re.I)
# 整季包关键词
_RE_PACK_KEYWORD = re.compile(r"COMPLETE|SEASON\s*\d+\s*COMPLETE|全集|全\s*\d+\s*集|完结|整季|合集", re.I)

# 综艺「多版本同期」标签：沉浸版/加更版/抢鲜版 都是同一期的另一个版本，
# 不保留的话会把同一期的多个文件算成同一个目标名（互相覆盖/去重丢文件）。
# 实测来源：/媒体库/电视剧/综艺/后会友期 下 34 个文件
_VERSION_TAGS = (
    "沉浸版", "加更版", "抢先版", "抢鲜版", "会员版", "超前版", "纯享版", "花絮版",
    "未删减", "加长版", "未播版", "舞台版", "加料版", "惊喜版", "彩蛋版", "精简版",
    "导演剪辑版", "完整版", "先导片",
)
# 分段标签：第3期（上）/ 第3期（下）/ 11.26上 / Movie 上 / 第3期.上
_RE_PART_TAG = re.compile(
    r"[（(]\s*(上|中|下)\s*[）)]|(?<=[0-9期集])[\s._\-]*(上|中|下)(?![\u4e00-\u9fff])|(?<=[\s._\-])(上|中|下)(?=$|[\s._\-])"
)
# 只有月日的日期（综艺期数）：11.26 / 11-26（避免误匹配「第1-3集」或 S01E03-04 里的 03-04）
_RE_MMDD = re.compile(r"(?<![0-9第EeSsPp])([0-9]{1,2})[.\-]([0-9]{1,2})(?![0-9集话話期])")
# 只有「名字开头就是日期」才当成综艺日期期数（`11.26上.mp4` 是，`DDP5.1` 不是）
_RE_DATE_PREFIX = re.compile(r"^\s*(?:[0-9]{4}[.\-_])?[0-9]{1,2}[.\-][0-9]{1,2}")

# 结构目录名：这类目录是「库/分类/季」层，不是作品名
_STRUCTURAL_DIR_RE = re.compile(
    r"^(?:season\s*[0-9]{1,2}|series\s*[0-9]{1,2}|s[0-9]{1,2}|第\s*[0-9一二三四五六七八九十]{1,3}\s*季"
    r"|specials?|sp|extras?|bonus|ova|oad|花絮|字幕|subs?|scans?|预告|先导|trailer|teaser|制作特辑|彩蛋|访谈|发布会|behind)$",
    re.I,
)
# R2-100: 预告/花絮/制作特辑/彩蛋/访谈/幕后等非正片内容检测（先导片纳入综艺第 0 期槽位，不归入杂项跳过）
_RE_EXTRA_OR_TRAILER = re.compile(
    r"(?:^|[\s._\-\[\(（【/])(?:预告片?|花絮|制作特辑|特辑|彩蛋|访谈|发布会|幕后|片花|宣传片"
    r"|teasers?|trailers?|featurettes?|behind[\s._\-]*the[\s._\-]*scenes?|promos?|extras?|specials?|bonus)"
    r"(?=$|[\s._\-\]\)）】/]|[-_第0-9])",
    re.I,
)
# R2-101: 无年份电影的画质/来源词兜底特征
_RE_MOVIE_QUALITY_HINT = re.compile(
    r"(?<![A-Za-z0-9])(?:bluray|blu-?ray|bdrip|brrip|remux|web-?dl|webrip|hdtv|dvdrip|hdrip|uhd|imax|"
    r"2160p|1080p|720p|4k|x265|x264|h\.?265|h\.?264|hevc|av1|hdr10\+?|dovi|atmos)(?![A-Za-z0-9])",
    re.I,
)
# R2-28: 带画质/编码/音轨后缀的季目录（如「第 1 季 - 2160p WEB-DL HDR DV H265 DDP 5.1」或「Season 01 4K HDR」）
_STRUCTURAL_SEASON_PREFIX_RE = re.compile(
    r"^\s*(?:season\s*[0-9]{1,2}|series\s*[0-9]{1,2}|s[0-9]{1,2}|第\s*[0-9一二三四五六七八九十]{1,3}\s*季)"
    r"(?:[\s._\-:：/|]+.*)?$",
    re.I,
)
# R2-28: 音轨声道残渣（5.1 / 7.1 / 2.0 / 5 1 / 7 1）
_RE_AUDIO_CHANNEL_RESIDUE = re.compile(r"(?<![A-Za-z0-9])(?:[257]\s*[.\s]\s*[01](?:\s*[.\s]\s*[24])?)(?![A-Za-z0-9])")
# 路径强先验：目录名直接决定类型（现网把 /综艺/ 下的综艺判成 movie，就是缺这层先验）
_PATH_TYPE_HINTS: tuple[tuple[str, str], ...] = (
    ("综艺", "tv"),
    ("电视剧", "tv"),
    ("剧集", "tv"),
    ("连续剧", "tv"),
    ("国漫", "tv"),
    ("日番", "tv"),
    ("动漫", "tv"),
    ("纪录片", "tv"),
    ("儿童", "tv"),
    ("电影", "movie"),
    ("影片", "movie"),
)
# 库/分类目录名：命中这些名字时不能当作品名（否则「外语电影」「下载」「转存目录」会变成作品名）
_LIBRARY_DIR_NAMES = {
    "电影", "电视剧", "剧集", "动漫", "动画", "纪录片", "综艺", "媒体库", "媒体", "影视", "影音", "影片", "视频",
    "动画电影", "国语电影", "外语电影", "华语电影", "未分类", "其他", "其它", "待整理", "未整理", "待分类", "整理", "待入库", "收件箱",
    "下载", "下载目录", "临时", "临时目录", "新文件", "新建文件夹", "新建", "转存", "转存目录", "保存", "分享", "默认", "默认目录",
    "网盘", "云盘", "本地", "资源", "合集", "根目录",
    "国漫", "日番", "韩剧", "日韩剧", "日剧", "欧美剧", "国产剧", "儿童", "动画剧集",
    "media", "movies", "movie", "tv", "tv shows", "shows", "series", "season", "seasons", "pack", "packs",
    "complete", "completed", "anime", "library", "video", "videos",
    "in", "out", "input", "output", "inbox", "incoming", "download", "downloads", "tmp", "temp", "staging",
    "misc", "other", "others", "unsorted", "new", "pending", "share", "shares", "save", "saved", "files", "root",
    "app", "backend", "data", "mnt", "home", "var", "srv", "opt", "strm", "nas", "storage",
    "vol1", "vol2", "volume1", "volume2",
    "_selftest", "selftest",
}
# 目录名里的装饰：{tmdb-123} / (2026) / [1080p] / 【xxx】
_RE_DIR_DECORATION = re.compile(r"\{[^}]*\}|[\(（]\s*(?:19|20)[0-9]{2}\s*[\)）]|\[[^\]]*\]|【[^】]*】")

_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

# 发布组/技术/字幕类噪声词（小写比较，纯 token 级别）
_TECH_TOKENS = {
    "4k", "8k", "uhd", "hdr", "hdr10", "hdr10+", "dv", "dovi", "dolby", "vision", "atmos", "sdr", "hlg", "pq",
    "bluray", "blu-ray", "blu", "ray", "bd", "bdrip", "brrip", "webrip", "web", "web-dl", "webdl", "webdlrip", "dl",
    "hdtv", "dvdrip", "hdrip", "remux", "hdtc", "tc", "ts", "cam", "rip", "imax", "hybrid",
    "hevc", "avc", "x264", "x265", "h264", "h265", "xvid", "divx", "av1", "hi10p", "10bit", "8bit",
    "aac", "ac3", "eac3", "dts", "dts-hd", "hd", "ma", "hq", "truehd", "flac", "mp3", "opus", "ddp", "ddpa", "dd", "dd+",
    "proper", "repack", "extended", "uncut", "remastered", "internal", "limited", "multi", "dual",
    "amzn", "nf", "dsnp", "hmax", "atvp", "pcok", "hulu", "itunes", "max", "pcs",
    "chs", "cht", "gb", "big5", "sub", "subs", "ass", "srt", "ssa", "vostfr",
    "complete", "season", "full", "vol", "volume", "fps",
}
_TECH_TOKEN_RE = re.compile(
    r"^(?:\d{3,4}[pi]|\d{1,2}bit|\d{2,3}fps|(?:480|576|720|1080|2160|4320)|dd[p+a]?\d(?:\.\d)?|aac\d(?:\.\d)?|h\.?26[45])$",
    re.I,
)
# 中文噪声词
_CJK_NOISE_TOKENS = {
    "中字", "中文字幕", "中英字幕", "简繁", "简繁日", "简繁中", "字幕", "内封", "内嵌", "外挂", "内封字幕",
    "国语", "粤语", "日语", "英语", "双语", "国粤双语", "完整版", "导演剪辑版", "未删减", "修复版",
    "高清", "超清", "蓝光", "合集", "全集", "更新", "高清版", "无水印", "官方", "字幕组", "珍藏版",
    "重制版", "国语配音", "中英双字", "双字", "生肉", "熟肉", "mp4", "mkv",
}
# 发布组关键词：出现在括号段里就直接整段丢掉
_GROUP_KEYWORDS = (
    "字幕", "subs", "sub", "fansub", "汉化", "压制", "译制", "lolihouse", "vcb", "studio",
    "house", "组", "社", "字幕組", "raws", "rip",
)


@dataclass(slots=True)
class ParseResult:
    """规则阶的解析结果（不依赖数据库与网络）。"""

    cleaned_name: str = ""
    title: str = ""
    alt_title: str = ""
    media_type: str | None = None  # movie / tv / None
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    episode_range: str | None = None  # 多集合并区间（如 "2-3" / "1-8"）
    screen_size: str | None = None
    is_pack: bool = False
    is_variety: bool = False
    is_split: bool = False  # 分盘/分段电影（CD1 / 上 / 下），需人工确认
    is_extra: bool = False  # R2-100: 预告/花絮/制作特辑等非正片内容
    title_from: str = "name"  # name / dir / task / none
    reason: str = ""
    # 综艺多版本文件的两个区分维度（用来做文件名后缀，避免同期多版本撞名）
    version_tag: str = ""  # 沉浸版 / 加更版 / 抢鲜版 …
    part: str = ""  # 上 / 中 / 下
    date_period: int | None = None  # 只有日期没有期号时的期数（1126 / 20261022）
    period_no: int | None = None  # 「第N期」里的 N（文件名后缀「第N期」用它，不是集号）
    has_explicit_episode: bool = False  # True 表示文件名里显式带了 SxxExx / 第N集 / EPxx / 第N期 / 第YYYYMMDD期

    @property
    def type_label(self) -> str:
        # 类型没判出来时留空，别谎报成 movie（前端/现网口径按 "movie"|"episode" 判断）
        if self.media_type == "tv":
            return "episode"
        if self.media_type == "movie":
            return "movie"
        return ""


@dataclass(slots=True)
class IdentifyResult:
    """三阶识别的最终结果。"""

    media_type: str | None = None
    title: str | None = None
    alt_title: str | None = None
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    episode_range: str | None = None
    tmdb_id: str | None = None
    stage: str = "none"  # rule / tmdb / ai / none
    confidence: float = 0.0
    needs_confirm: bool = False
    reason: str = ""
    is_pack: bool = False
    is_variety: bool = False
    is_extra: bool = False
    version_tag: str = ""
    part: str = ""
    period_no: int | None = None
    date_period: int | None = None
    has_explicit_episode: bool = False
    screen_size: str | None = None
    cleaned_name: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    parse: ParseResult | None = None
    cache_hit: bool = False
    cache_source: str | None = None  # "memory" | "db" | None

    @property
    def type_label(self) -> str:
        # 类型没判出来时留空，别谎报成 movie（前端/现网口径按 "movie"|"episode" 判断）
        if self.media_type == "tv":
            return "episode"
        if self.media_type == "movie":
            return "movie"
        return ""

    def to_payload(self) -> dict[str, Any]:
        """对齐现网 `POST /api/media-organize/rules/test` 的字段名，并附带扩展字段。"""
        return {
            "cleaned_name": self.cleaned_name,
            "title": self.title,
            "type": self.type_label,
            "year": self.year,
            "season": self.season,
            "episode": self.episode,
            "episode_range": self.episode_range,
            "screen_size": self.screen_size,
            # 以下为 fork 扩展字段
            "media_type": self.media_type,
            "alt_title": self.alt_title,
            "tmdb_id": self.tmdb_id,
            "stage": self.stage,
            "confidence": round(self.confidence, 3),
            "needs_confirm": self.needs_confirm,
            "is_pack": self.is_pack,
            "is_variety": self.is_variety,
            "is_extra": self.is_extra,
            "version_tag": self.version_tag,
            "part": self.part,
            "period_no": self.period_no,
            "date_period": self.date_period,
            "has_explicit_episode": self.has_explicit_episode,
            "reason": self.reason,
            "candidates": self.candidates,
            "cache": {
                "hit": bool(self.cache_hit),
                "source": self.cache_source,
            },
        }


def _cn_to_int(text: str) -> int | None:
    text = text.strip()
    if text.isdigit():
        return int(text)
    if text in _CN_DIGITS:
        return _CN_DIGITS[text]
    if text.startswith("十"):
        rest = text[1:]
        return 10 + (_CN_DIGITS.get(rest, 0) if rest else 0)
    return None


def _strip_brackets(text: str) -> str:
    """去掉字幕组/发布信息类括号段；纯文字标题的括号保留（只是去括号符号）。"""

    def _repl(match: re.Match[str]) -> str:
        segment = match.group(0)
        inner = segment[1:-1].strip()
        lower = inner.lower()
        if not inner:
            return " "
        # 发布日期信息 / 技术信息 / 发布组 → 整段丢弃
        if any(keyword in lower for keyword in _GROUP_KEYWORDS):
            return " "
        tokens = re.split(r"[\s._\-+]+", lower)
        if tokens and all(token in _TECH_TOKENS or _TECH_TOKEN_RE.match(token) or not token for token in tokens):
            return " "
        return f" {inner} "  # 保留内容，去掉括号本身

    return _RE_BRACKET_SEGMENT.sub(_repl, text)


def _tokenize(text: str) -> list[str]:
    return [token for token in re.split(r"[\s._\-+]+", text) if token]


def _is_noise_token(token: str) -> bool:
    lower = token.lower().strip()
    if not lower:
        return True
    if lower in _TECH_TOKENS or lower in _CJK_NOISE_TOKENS:
        return True
    if _TECH_TOKEN_RE.match(lower):
        return True
    # 全大写、无元音、无中文的短 token，基本是发布组名（如 NTb、CHD）
    if (
        lower.isalpha()
        and lower.isascii()
        and lower.upper() == token
        and 2 <= len(token) <= 6
        and not re.search(r"[AEIOU]", token.upper())
    ):
        return True
    return False


def _clean_tokens(tokens: list[str]) -> list[str]:
    """过滤噪声 token，并剥掉 token 两端的标点。"""
    result: list[str] = []
    for token in tokens:
        piece = token.strip(" -_·．,，、[]【】()（）!！?？'\"")
        if not piece:
            continue
        if _is_noise_token(piece):
            continue
        # 一个 token 内部可能还带着技术后缀，例如 1080p 已处理；这里只做最后的兜底
        result.append(piece)
    return result


def _split_languages(tokens: list[str]) -> tuple[str, str]:
    """把 token 序列拆成 (中文优先标题, 另一种语言标题)。"""
    cjk_tokens = [t for t in tokens if _CJK_RE.search(t)]
    latin_tokens = [t for t in tokens if not _CJK_RE.search(t)]
    primary = " ".join(cjk_tokens) if cjk_tokens else " ".join(tokens)
    alt = " ".join(latin_tokens)
    return primary.strip(), alt.strip()


def _find_mmdd(text: str) -> int | None:
    """在文件名里找出「月.日」形式的期数，返回 MMDD（11.26 → 1126）；不合法的跳过。"""
    for match in _RE_MMDD.finditer(text):
        month, day = int(match.group(1)), int(match.group(2))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return month * 100 + day
    return None


def parse_media_name(
    file_name: str,
    *,
    parent_dir: str = "",
    fallback_title: str = "",
    directory_title: str = "",
) -> ParseResult:
    """规则阶：把文件名解析成 title/type/year/season/episode 等。

    纯函数，不碰数据库、不联网，方便单测与 /identify/test 快速返回。

    `directory_title` 是「作品所在目录的名字」（由 runner 用 work_title_from_parent 推出来）：
    有它时作品名一律以目录名为准，文件名只负责集/季/版本信息——这是现网最大的硬伤
    （`2026.10.22_沉浸版第1期_4K.mp4` 会把「沉浸版」当作品名）。
    """
    origin = str(file_name or "").strip().replace("\\", "/")
    if "/" in origin:
        head_part, origin = origin.rsplit("/", 1)
        if not parent_dir:
            parent_dir = head_part
    base, ext = os.path.splitext(origin)
    if not base:
        base = origin
    result = ParseResult(cleaned_name=base)

    work = base
    # R2-100: 优先检测预告/花絮/制作特辑等非正片内容
    if _RE_EXTRA_OR_TRAILER.search(base):
        result.is_extra = True
    # 1. 分辨率
    screen = _RE_SCREEN_SIZE.search(work)
    if screen:
        result.screen_size = screen.group(1)
    # 2. 综艺多版本标签 / 上中下分段（放在「剥括号」之前：
    #    `第3期（上）` 里的（上）如果先剥括号就只剩「上」，分段信息会丢）
    for tag in _VERSION_TAGS:
        if tag in work:
            result.version_tag = tag
            work = work.replace(tag, " ")
            break
    part_match = _RE_PART_TAG.search(work)
    if part_match:
        result.part = part_match.group(1) or part_match.group(2) or part_match.group(3) or ""
        work = f"{work[:part_match.start()]} {work[part_match.end():]}"

    # 分盘标记（CD1/CD2/Disc1/Part1）剥离并标记待确认
    disc_match = _RE_DISC_PART.search(work)
    if disc_match:
        if not result.part:
            result.part = re.sub(r"\s+", "", disc_match.group(1)).upper()
        result.is_split = True
        work = f"{work[:disc_match.start()]} {work[disc_match.end():]}"

    # 发布组尾缀（紧跟编码/片源/画质的 -GROUP），避免泄漏进标题
    work = _RE_RELEASE_GROUP_SUFFIX.sub(" ", work)

    # 3. 括号段（组名/技术信息）
    work = _strip_brackets(work)

    # 3. 追更日期噪声 & 日期命名综艺检测（先记录有效 8 位日期及其位置，再剥离）
    date_period: int | None = None
    full_date_span: tuple[int, int, int] | None = None
    full_date_match = _RE_FULL_DATE.search(work)
    if full_date_match:
        fy, fm, fd = int(full_date_match.group(1)), int(full_date_match.group(2)), int(full_date_match.group(3))
        if 1 <= fm <= 12 and 1 <= fd <= 31:
            date_period = fy * 10000 + fm * 100 + fd
            full_date_span = (full_date_match.start(), full_date_match.end(), date_period)
    if date_period is None:
        iso_date = _RE_UPDATE_DATE_ISO.search(work)
        if iso_date:
            digits = re.sub(r"[^0-9]", "", iso_date.group(0))
            if len(digits) == 8:
                date_period = int(digits)
    if date_period is None:
        month_day = _find_mmdd(work)
        if month_day is not None:
            date_period = month_day
    work_before_date_strip = work
    work = _RE_UPDATE_DATE_CN.sub(" ", work)
    work = _RE_UPDATE_DATE_ISO.sub(" ", work)
    work = _RE_FULL_DATE.sub(" ", work)
    # 只有月日的日期本身也是噪声（11.26 上）；年/月/日的完整日期已在上面删掉
    work = _RE_MMDD.sub(" ", work)

    # 4. 集/季标记：找出「最早出现的那个」作为标题与集信息的切分点
    markers: list[tuple[int, int, str, tuple[int, ...]]] = []

    # 多集区间优先检测（BUG-R2-07：S01E02E03 / S03E01-E08 / 第1-3集）
    for match in _RE_MULTI_SE_EPISODE.finditer(work):
        s_val, ep_start, ep_end = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if ep_end > ep_start and (ep_end - ep_start) <= 200:
            result.episode_range = f"{ep_start}-{ep_end}"
            markers.append((match.start(), match.end(), "se", (s_val, ep_start)))
    if not result.episode_range:
        for match in _RE_MULTI_EP_ONLY.finditer(work):
            ep_start, ep_end = int(match.group(1)), int(match.group(2))
            if ep_end > ep_start and (ep_end - ep_start) <= 200:
                result.episode_range = f"{ep_start}-{ep_end}"
                markers.append((match.start(), match.end(), "episode", (ep_start,)))
    if not result.episode_range:
        for match in _RE_MULTI_EP_CN.finditer(work):
            ep_start, ep_end = int(match.group(1)), int(match.group(2))
            if ep_end > ep_start and (ep_end - ep_start) <= 200:
                result.episode_range = f"{ep_start}-{ep_end}"
                markers.append((match.start(), match.end(), "episode", (ep_start,)))

    for match in _RE_SEASON_EPISODE.finditer(work):
        markers.append((match.start(), match.end(), "se", (int(match.group(1)), int(match.group(2)))))
    for match in _RE_SEASON_EPISODE_ALT.finditer(work):
        markers.append((match.start(), match.end(), "se", (int(match.group(1)), int(match.group(2)))))
    for match in _RE_SEASON_CN.finditer(work):
        season_value = _cn_to_int(match.group(1))
        if season_value is not None:
            markers.append((match.start(), match.end(), "season", (season_value,)))
    for match in _RE_EPISODE_CN.finditer(work):
        episode_value = _cn_to_int(match.group(1))
        if episode_value is not None:
            markers.append((match.start(), match.end(), "episode", (episode_value,)))
    # 综艺期数优先于普通集数（第20240815期 这类不可能是电影）
    variety_match = _RE_VARIETY_PERIOD_DATE.search(work) or _RE_VARIETY_PERIOD.search(work)
    if variety_match:
        result.is_variety = True
        variety_value = int(variety_match.group(1))
        result.episode = variety_value
        result.has_explicit_episode = True
        # 显式「第N期 / 第YYYYMMDD期」统一记入 period_no（8 位日期同时记入 date_period）
        result.period_no = variety_value
        if len(str(variety_value)) == 8:
            result.date_period = variety_value
        markers.append((variety_match.start(), variety_match.end(), "variety", ()))
    elif result.version_tag == "先导片":
        # 先导片归入综艺第 0 期（slot 模式下映射为 S01E0001，排在第 1 期之前）
        result.is_variety = True
        result.period_no = 0
        result.episode = 0
        result.has_explicit_episode = True
    for match in _RE_SEASON_ONLY.finditer(work):
        markers.append((match.start(), match.end(), "season", (int(match.group(1)),)))
    for match in _RE_EPISODE_ONLY.finditer(work):
        markers.append((match.start(), match.end(), "episode", (int(match.group(1)),)))

    # BUG-R2-04：无显式 SxxExx / 第N集 / 第N期 时，识别动画常见的 `Title - 07` 横杠集号
    if not any(m[2] in ("se", "episode", "variety") for m in markers):
        for match in _RE_ANIME_DASH_EP.finditer(work):
            ep_val = int(match.group(1))
            if (1900 <= ep_val <= 2099) or ep_val in (480, 576, 720, 1080, 2160, 4320):
                continue
            markers.append((match.start(), match.end(), "episode", (ep_val,)))
            break

    # v2.39.10: 行首短集号（如 `26—老猫.iso`、`02-老猫.mkv`、`08_无水印.mp4`、`12 高清.mkv`）
    # 要求：行首 1–3 位数字后紧跟中文破折号/短横/下划线/空格/点号，且后缀非分辨率单位或纯数字
    if not any(m[2] in ("se", "episode", "variety") for m in markers) and not result.is_extra:
        m_lead = re.match(r"^\s*0*(\d{1,3})\s*(?:—+|–+|-+|_+|\s+|\.)\s*(.+)$", work)
        if m_lead:
            ep_val = int(m_lead.group(1))
            tail = m_lead.group(2).strip()
            is_unit_tail = bool(re.match(r"^(?:p|k|fps|bit|hz|mb|gb|tb|月|日|年)(?:\b|[\s._\-]|$)", tail, re.I))
            is_year_tail = bool(re.match(r"^(?:19|20)\d{2}(?:\b|[\s._\-]|$)", tail))
            if (
                1 <= ep_val <= 999
                and ep_val not in (480, 576, 720)
                and not is_unit_tail
                and not is_year_tail
                and not re.match(r"^\d", tail)
            ):
                markers.append((m_lead.start(), m_lead.end(), "episode", (ep_val,)))

    # BUG-R2-05：无显式集/期号但文件名包含完整 YYYY-MM-DD 日期（如 `披荆斩棘 2024-08-15 1080p.mp4`），
    # 视作日期命名综艺（period_no=YYYYMMDD, is_variety=True）
    if (
        full_date_span is not None
        and not any(m[2] in ("se", "episode", "variety") for m in markers)
        and "更新" not in work_before_date_strip
    ):
        result.is_variety = True
        result.period_no = full_date_span[2]
        result.date_period = full_date_span[2]
        result.episode = full_date_span[2]
        result.has_explicit_episode = True
        markers.append((full_date_span[0], full_date_span[1], "variety", ()))

    # 有 SxxExx 时优先用它的季/集
    se_marker = next((m for m in sorted(markers) if m[2] == "se"), None)
    if se_marker:
        result.season, result.episode = se_marker[3][0], se_marker[3][1]
        result.has_explicit_episode = True
    else:
        season_marks = [m for m in sorted(markers) if m[2] == "season"]
        episode_marks = [m for m in sorted(markers) if m[2] == "episode"]
        if season_marks and result.season is None:
            result.season = season_marks[0][3][0]
        if episode_marks and result.episode is None:
            result.episode = episode_marks[0][3][0]
            result.has_explicit_episode = True

    # 整季包：有季无集，或出现 COMPLETE/全集 之类关键词
    has_episode_marker = any(m[2] in ("episode", "se", "variety") for m in markers) or result.episode is not None
    has_season_marker = any(m[2] in ("season", "se") for m in markers) or result.season is not None
    if _RE_PACK_KEYWORD.search(work) or (has_season_marker and not has_episode_marker):
        result.is_pack = True

    # 有上/中/下分段但非剧集/综艺（如 `Movie 上.mp4`），标记分片待确认
    if result.part and not has_episode_marker and not result.is_variety:
        result.is_split = True

    # 5. 标题只取「最早集/季标记之前」的部分（之后一般是单集标题/噪声）
    head = work
    sorted_markers = sorted(markers)
    if sorted_markers:
        cut = sorted_markers[0][0]
        # 季/集标记前如果只剩技术信息，也照样切
        head = work[:cut]

    # BUG-R2-03：纯数字片名保护（如 `1917.2019.1080p.mkv` / `2012.2009.BluRay.mkv`）：
    # 若 head 内出现 >= 2 个年份样式数字，最后一个是发行年，保留前面的数字作为片名；
    # 同时也剥离发行年之后的纯技术噪声，避免尾缀污染标题。
    year_matches = list(_RE_YEAR.finditer(head))
    if len(year_matches) >= 2:
        rel_ym = year_matches[-1]
        head = head[: rel_ym.start()]
    elif len(year_matches) == 1:
        rel_ym = year_matches[0]
        before_year = head[: rel_ym.start()].strip(" ._-")
        head = before_year if before_year else (head[: rel_ym.start()] + " " + head[rel_ym.end() :])

    tokens = _clean_tokens(_tokenize(head))
    title, alt_title = _split_languages(tokens)

    # 6. 年份：整串里找（去掉综艺期数那种 8 位数字）；缺省时从多级父目录（如 `/宝珠 (2026)/Season 1`）继承年份与季号
    year_source = _RE_VARIETY_PERIOD_DATE.sub(" ", work)
    year_match = None
    for candidate in _RE_YEAR.finditer(year_source):
        year_match = candidate
    if year_match:
        result.year = int(year_match.group(1))

    from app.services.monitor_organize.identify_words import extract_parent_season_year

    parent_season, parent_year = extract_parent_season_year(parent_dir, directory_title)
    if result.year is None and parent_year is not None:
        result.year = parent_year
    if result.season is None and parent_season is not None and not result.is_extra:
        result.season = parent_season

    # 7. 类型判定（R2-99 分片词保留后判电影；R2-101 无年份用画质/片源词兜底判 movie）
    has_quality_hint = bool(result.screen_size or _RE_MOVIE_QUALITY_HINT.search(base))
    if result.is_extra:
        result.episode = None
        result.season = None
        result.has_explicit_episode = False
        result.media_type = None
    elif result.episode is not None or result.is_pack or result.is_variety or parent_season is not None:
        result.media_type = "tv"
    elif result.year is not None:
        result.media_type = "movie"
    elif title and (has_quality_hint or result.is_split):
        result.media_type = "movie"

    # 8. 标题：作品目录名优先（现网口径：有目录用目录名，散落文件才用文件名），
    #    目录名也没有时才退回「父目录 / 任务名」继承；
    #    BUG-R2-01 / BUG-R2-08：严禁把结构目录/分类目录/绝对路径整串当作品名。
    dir_title = work_title_from_parent(directory_title) if directory_title else ""
    if dir_title:
        title = dir_title
        result.title_from = "dir"
    elif not title:
        inherited = ""
        if parent_dir:
            inherited_dir = work_title_from_parent(parent_dir)
            if inherited_dir:
                inherited = inherited_dir
                result.title_from = "dir"
        if not inherited and fallback_title:
            inherited_fb = work_title_from_parent(fallback_title)
            if inherited_fb:
                inherited = inherited_fb
                result.title_from = "task"
        if inherited:
            title = inherited
    result.title = title
    result.alt_title = alt_title

    # 9. R2-98: 只有短月日（如 `11.26上.mp4`）、没有显式期号/集号的综艺单集：
    #    绝不把 MMDD（1126）拼进 episode（避免命名成 S01E1126），仅记录 date_period 并走人工确认。
    if (
        not result.is_extra
        and date_period is not None
        and result.episode is None
        and result.media_type != "movie"
        and _RE_DATE_PREFIX.match(base)
    ):
        result.date_period = date_period
        result.is_variety = True
        result.media_type = "tv"
        if date_period >= 10000:
            # 完整 8 位 YYYYMMDD 日期（如 20261022）可作为期号，但 4 位 MMDD（1126）不进入 episode
            result.period_no = date_period
        else:
            result.episode = None

    # R2-98: 非 8 位日期、非显式 SxxExx 的异常大集号（>500）置空并交给人工确认
    if (
        result.episode is not None
        and result.episode > 500
        and len(str(result.episode)) != 8
        and not se_marker
    ):
        result.episode = None
        result.has_explicit_episode = False

    result.cleaned_name = " ".join(_clean_tokens(_tokenize(head))) or title or ""
    if result.is_extra:
        result.reason = "检测到预告/花絮/制作特辑，已排除正片入库（需人工确认）"
    elif result.is_pack:
        result.reason = "整季合集，需人工确认"
    elif result.is_variety and result.episode is None and result.date_period is not None:
        result.reason = "日期分片文件名（缺少明确期号/集号），需人工确认"
    elif result.is_variety:
        result.reason = "综艺期数"
    elif result.media_type is None:
        result.reason = "规则阶未识别出类型"
    return result


def media_type_from_path(*paths: str) -> str | None:
    """路径强先验：`/综艺/`、`/电视剧/`、`/电影/` 这类目录名一出现就以它定类型。

    优先级高于规则阶推断——现网引擎把 `/电视剧/综艺/后会友期/2026.10.22_第1期_4K.mp4`
    判成 movie 就是没有这层先验。
    """
    for raw in paths:
        for segment in str(raw or "").replace("\\", "/").split("/"):
            key = segment.strip()
            if not key:
                continue
            for hint, media_type in _PATH_TYPE_HINTS:
                if key == hint:
                    return media_type
    return None


def parse_dir_title(dir_name: str) -> str:
    """把目录名洗成标题（用于「无标题时继承目录名/任务名」）。"""
    text = _strip_brackets(str(dir_name or ""))
    text = _RE_UPDATE_DATE_CN.sub(" ", text)
    text = _RE_UPDATE_DATE_ISO.sub(" ", text)
    text = _RE_YEAR.sub(" ", text)
    text = _RE_SEASON_EPISODE.sub(" ", text)
    text = _RE_SEASON_ONLY.sub(" ", text)
    text = _RE_SEASON_CN.sub(" ", text)
    text = _RE_EPISODE_CN.sub(" ", text)
    text = _RE_PACK_KEYWORD.sub(" ", text)
    text = _RE_AUDIO_CHANNEL_RESIDUE.sub(" ", text)
    tokens = _clean_tokens(_tokenize(text))
    title, _alt = _split_languages(tokens)
    return title.strip()


def _is_residue_title(text: str) -> bool:
    """R2-28: 清洗后仅剩声道残渣/短数字/分隔数字/单字符（如 `5 1`、`7 1`、`2 0`、`01`）不可当作品名，保留 `1917`/`2012`/`300` 等纯数字片名。"""
    cleaned = re.sub(r"[\s._\-]+", " ", str(text or "")).strip()
    if not cleaned:
        return True
    if _RE_AUDIO_CHANNEL_RESIDUE.fullmatch(cleaned):
        return True
    if re.fullmatch(r"\d+(?:\s+\d+)+", cleaned):
        return True
    if re.fullmatch(r"\d{1,2}", cleaned):
        return True
    if len(cleaned) == 1 and cleaned.isascii():
        return True
    return False


def work_title_from_parent(parent_rel: str, *, extra_skip: tuple[str, ...] = ()) -> str:
    """从「父目录相对路径」推出作品名，用于分组与命名。

    规则（对齐现网口径：有目录用目录名，散落文件才用文件名）：
    1. 从最里层目录往外找名字，去掉 `(2026)` / `{tmdb-…}` / `[1080p]` 这类装饰与画质/音轨/声道标签；
    2. 目录是 `Season 01` / `第1季` / `第 1 季 - 2160p WEB-DL ...` / `SP` 这类结构目录时，继续往上找；
    3. 目录是 `电影` / `电视剧/综艺` 这类分类层时，同样跳过（否则「外语电影」会变成作品名）；
    4. 清洗后只剩数字或声道残渣（如 `5 1`）时跳过并继续向上爬，找不到返回空串（回退文件名）。
    """
    parts = [p for p in str(parent_rel or "").replace("\\", "/").split("/") if p.strip()]
    skip = _LIBRARY_DIR_NAMES | {str(s).strip().lower() for s in extra_skip if str(s).strip()}
    while parts:
        raw = parts.pop().strip()
        decorated = _RE_DIR_DECORATION.sub(" ", raw)
        decorated_clean = re.sub(r"\s+", " ", decorated).strip(" ._-")
        # R2-28: 判定结构目录前先去装饰/画质/音轨标签（覆盖 `[4K] 第 1 季 - 2160p WEB-DL HDR DV H265 DDP 5.1`）
        if (
            _STRUCTURAL_DIR_RE.match(raw)
            or _STRUCTURAL_SEASON_PREFIX_RE.match(raw)
            or (decorated_clean and (_STRUCTURAL_DIR_RE.match(decorated_clean) or _STRUCTURAL_SEASON_PREFIX_RE.match(decorated_clean)))
        ):
            continue
        decorated_no_ch = _RE_AUDIO_CHANNEL_RESIDUE.sub(" ", decorated)
        name = parse_dir_title(decorated_no_ch)
        name = re.sub(r"\s+", " ", name).strip(" ._-")
        if not name or _is_residue_title(name):
            # 若 raw 本身是分类/库目录则终止上爬，否则当作结构/画质残渣继续上爬
            raw_clean = decorated_clean.lower()
            if raw.lower() in skip or raw_clean in skip:
                return ""
            continue
        # 结构目录（Season 01 / 第1季 / SP）继续往上找作品名；
        # 一旦命中库/分类目录（电影/外语电影/电视剧/下载/转存目录等），说明文件直接散落在分类层下，
        # 立即停止向上爬，防止误把更外层的宿主机挂载目录（如 /app/backend/data）当成作品名。
        if _STRUCTURAL_DIR_RE.match(name) or _STRUCTURAL_SEASON_PREFIX_RE.match(name):
            continue
        if name.lower() in skip or raw.lower() in skip:
            return ""
        if name.isdigit():  # 纯数字目录（`01`/`2026`）也不当作品名
            continue
        return name
    return ""


def _normalize_for_compare(text: str) -> str:
    return re.sub(r"[\s\-_:：,.·'\"!?！？()（）\[\]【】]+", "", str(text or "")).lower()


def _score_candidate(candidate: dict[str, Any], *, title: str, alt_title: str, year: int | None, media_type: str | None) -> float:
    """给 TMDB 候选打分：精确标题为主，避免短词包含关系误命中其它作品，年份与类型做加权。"""
    titles = [candidate.get("title"), candidate.get("name"), candidate.get("original_title"), candidate.get("original_name")]
    wanted = [t for t in (_normalize_for_compare(title), _normalize_for_compare(alt_title)) if t]
    best = 0.0
    exact_title_hit = False
    for raw in titles:
        if not raw:
            continue
        normalized = _normalize_for_compare(raw)
        if not normalized:
            continue
        for target in wanted:
            if normalized == target:
                best = max(best, 1.0)
                exact_title_hit = True
            elif target and (target in normalized or normalized in target):
                shorter = min(len(normalized), len(target))
                longer = max(len(normalized), len(target))
                ratio = shorter / longer if longer else 0.0
                # 包含关系按长度占比缩放，防止短词/带序号后缀的作品（如 "影片A" 误命中 "影片"）被盲给高分
                extra = (target[len(normalized):] if target.startswith(normalized) else normalized[len(target):] if normalized.startswith(target) else "")
                if extra and len(extra) <= 3 and re.fullmatch(r"[a-z0-9]+", extra):
                    score = min(0.42, 0.30 + 0.20 * ratio)
                elif shorter <= 2 and ratio < 0.85:
                    score = min(0.48, 0.35 + 0.25 * ratio)
                else:
                    score = 0.45 + 0.38 * ratio
                best = max(best, score)
            else:
                best = max(best, SequenceMatcher(None, normalized, target).ratio())

    if media_type and candidate.get("media_type") and candidate["media_type"] != media_type:
        best -= 0.25

    candidate_year = _candidate_year(candidate)
    if year and candidate_year:
        if year == candidate_year:
            best += 0.12
        elif abs(year - candidate_year) <= 1:
            # 标题精确一致时允许 ±1 年发行偏差；标题本身不是精确命中且年份不一致则扣分防误匹配
            best += 0.03 if exact_title_hit else -0.10
        else:
            best -= 0.12 if exact_title_hit else 0.20
    return best


def _candidate_year(candidate: dict[str, Any]) -> int | None:
    raw = candidate.get("year") or candidate.get("release_date") or candidate.get("first_air_date")
    if not raw:
        return None
    match = _RE_YEAR.search(str(raw))
    return int(match.group(1)) if match else None


def _to_candidate_brief(candidate: dict[str, Any]) -> dict[str, Any]:
    """对齐现网 `/media-organize/tmdb/search` 的候选结构（tmdb_id 统一字符串）。"""
    return {
        "media_type": candidate.get("media_type"),
        "tmdb_id": str(candidate.get("id") or candidate.get("tmdb_id") or ""),
        "title": candidate.get("title") or candidate.get("name"),
        "original_title": candidate.get("original_title") or candidate.get("original_name"),
        "year": _candidate_year(candidate),
    }


def is_structural_or_library_dir(name: str, *, extra_skip: tuple[str, ...] = ()) -> bool:
    """判断给定名称是否属于库/分类/结构目录或非法路径串（不可作为作品名或 TMDB 搜索词）。"""
    raw = str(name or "").strip()
    if not raw or "/" in raw or "\\" in raw:
        return True
    skip = _LIBRARY_DIR_NAMES | {str(s).strip().lower() for s in extra_skip if str(s).strip()}
    if raw.lower() in skip or _STRUCTURAL_DIR_RE.match(raw):
        return True
    cleaned = re.sub(r"\s+", " ", _RE_DIR_DECORATION.sub(" ", raw)).strip(" ._-")
    if not cleaned:
        return True
    if cleaned.lower() in skip or _STRUCTURAL_DIR_RE.match(cleaned):
        return True
    return False


def _is_exact_title_match(candidate: dict[str, Any], title: str, alt_title: str) -> bool:
    wanted = {t for t in (_normalize_for_compare(title), _normalize_for_compare(alt_title)) if t}
    if not wanted:
        return False
    for raw in (
        candidate.get("title"),
        candidate.get("name"),
        candidate.get("original_title"),
        candidate.get("original_name"),
    ):
        norm = _normalize_for_compare(raw or "")
        if norm and norm in wanted:
            return True
    return False


def _expand_bilingual_queries(title: str, alt_title: str) -> list[str]:
    """R2-29: 拆分双语标题（如 `夜曲 (Nocturne)` → `夜曲` / `Nocturne`）供二次检索。"""
    queries: list[str] = []

    def _add(val: str) -> None:
        v = str(val or "").strip()
        if not v or _is_residue_title(v) or is_structural_or_library_dir(v):
            return
        if v not in queries:
            queries.append(v)

    for raw in (title, alt_title):
        text = str(raw or "").strip()
        if not text:
            continue
        _add(text)
        # 提取括号内别名与括号外主名
        for inner in re.findall(r"[\(（]([^()（）]+)[\)）]", text):
            _add(inner)
        outer = re.sub(r"[\(（][^()（）]*[\)）]", " ", text).strip()
        if outer and outer != text:
            _add(outer)
        # 若中英混排且未分隔，拆出纯中文与纯英文片段
        cjk_part = "".join(re.findall(r"[\u4e00-\u9fff0-9\s]+", outer)).strip()
        latin_part = " ".join(re.findall(r"[A-Za-z][A-Za-z0-9'\-]*", outer)).strip()
        if cjk_part and latin_part:
            _add(cjk_part)
            _add(latin_part)
    return queries


def _search_candidates(
    db: Session,
    *,
    parse: ParseResult,
    media_type_hint: str = "auto",
) -> tuple[str, list[dict[str, Any]]]:
    """TMDB 候选搜索：精确标题 → alt/双语拆分 → 年份±1/去年代 + multi 双通道二次检索（R2-29）。

    返回 `(status, candidates)`，其中 status 为：
    - `"skipped_invalid"`：标题无效/残渣，无可用检索词（R2-59，不与「TMDB 未配置」混用）
    - `"unconfigured"`：TMDB API Key 未配置
    - `"ok"`：已完成 TMDB 检索（candidates 可能为空）
    """
    configured = False
    queries = _expand_bilingual_queries(parse.title, parse.alt_title)
    if not queries:
        return "skipped_invalid", []

    search_type = "auto"
    if media_type_hint in ("movie", "tv"):
        search_type = media_type_hint
    elif parse.media_type in ("movie", "tv"):
        search_type = parse.media_type

    best_pool: dict[str, dict[str, Any]] = {}

    def _run_round(search_queries: list[str], search_types: list[str], year_val: str | None, limit_pool: int = 8) -> bool:
        nonlocal configured
        for query in search_queries:
            for st in search_types:
                try:
                    ok, results, _page, _total_pages, _total = tmdb_search(
                        db, q=query, search_type=st, year=year_val
                    )
                except Exception as exc:
                    logger.warning("TMDB 搜索失败 q=%s type=%s year=%s: %s", query, st, year_val, exc)
                    continue
                if not ok:
                    return False
                configured = True
                for item in results:
                    key = f"{item.get('media_type')}:{item.get('id')}"
                    best_pool.setdefault(key, item)
                if len(best_pool) >= limit_pool:
                    return True
        return True

    primary_types = [search_type] if search_type != "auto" else ["multi", "movie", "tv"]
    if not _run_round(queries, primary_types, str(parse.year) if parse.year else None, limit_pool=6):
        return "unconfigured", []

    # R2-29 二次检索：当首轮无结果或最高分不足 0.75 时，放宽年份（±1 / 无年份）并补查 multi 双通道
    top_score = max(
        (
            _score_candidate(item, title=parse.title, alt_title=parse.alt_title, year=parse.year, media_type=parse.media_type)
            for item in best_pool.values()
        ),
        default=0.0,
    )
    if not best_pool or top_score < 0.75:
        fallback_types = list(dict.fromkeys([*primary_types, "multi"]))
        year_candidates: list[str | None] = [None]
        if parse.year:
            year_candidates = [str(parse.year - 1), str(parse.year + 1), None]
        for y_val in year_candidates:
            if not _run_round(queries, fallback_types, y_val, limit_pool=12):
                break
            cur_top = max(
                (
                    _score_candidate(item, title=parse.title, alt_title=parse.alt_title, year=parse.year, media_type=parse.media_type)
                    for item in best_pool.values()
                ),
                default=0.0,
            )
            if cur_top >= 0.85:
                break

    return ("ok" if configured else "unconfigured"), list(best_pool.values())


def _fetch_details(db: Session, *, media_type: str, tmdb_id: int) -> dict[str, Any] | None:
    try:
        _configured, details, _uw, _ew, _row = get_tmdb_detail_cached(db, media_type=media_type, tmdb_id=tmdb_id)  # type: ignore[arg-type]
    except Exception as exc:
        logger.warning("TMDB 详情失败 %s:%s -> %s", media_type, tmdb_id, exc)
        return None
    return details if isinstance(details, dict) else None


def _details_to_classify(details: dict[str, Any] | None) -> dict[str, Any]:
    if not details:
        return {}
    return {
        "genre_ids": [g.get("id") for g in details.get("genres") or [] if isinstance(g, dict)],
        "original_language": details.get("original_language"),
        "origin_country": details.get("origin_country"),
    }


def _apply_tmdb_stage(
    db: Session,
    result: IdentifyResult,
    parse: ParseResult,
    *,
    media_type_hint: str,
) -> None:
    cache_title = (parse.title or result.title or "").strip()
    cache_media_type = (
        media_type_hint
        if media_type_hint in ("movie", "tv")
        else (result.media_type or parse.media_type or "")
    )
    cache_year = parse.year if parse.year is not None else result.year
    cache_season = result.season if cache_media_type == "tv" else None
    cache_key = ""
    if cache_title and not _is_residue_title(cache_title) and not is_structural_or_library_dir(cache_title):
        cache_key = identify_cache.build_identify_cache_key(
            title=cache_title,
            media_type=cache_media_type,
            year=cache_year,
            season=cache_season,
        )
        cached = identify_cache.lookup_identify_cache(db, cache_key=cache_key)
        if cached is not None:
            payload = cached.payload
            no_year_ambiguous = bool(payload.get("no_year_ambiguous"))
            cached_details = payload.get("details")
            cached_candidates = payload.get("candidates")
            result.media_type = (cached.media_type or result.media_type)  # type: ignore[assignment]
            result.tmdb_id = cached.tmdb_id
            result.title = cached.title or result.title or parse.title
            result.year = cached.year if cached.year is not None else result.year
            result.stage = "tmdb"
            result.confidence = max(result.confidence, float(cached.confidence or 0.0))
            result.cache_hit = True
            result.cache_source = cached.source
            if isinstance(cached_details, dict):
                result.details = cached_details
            if isinstance(cached_candidates, list):
                result.candidates = cached_candidates
            if no_year_ambiguous:
                result.needs_confirm = True
                result.reason = (result.reason + "；" if result.reason else "") + (
                    f"identify_cache 命中({cached.source}) {result.title} ({cached.tmdb_id})，无年份多候选需人工确认"
                )
            else:
                if parse.media_type is None:
                    result.needs_confirm = False
                result.reason = (result.reason + "；" if result.reason else "") + (
                    f"identify_cache 命中({cached.source}) {result.title} ({cached.tmdb_id})"
                )
            return

    status, candidates = _search_candidates(db, parse=parse, media_type_hint=media_type_hint)
    if status == "skipped_invalid":
        raw_hint = (parse.title or parse.alt_title or "").strip()
        msg = f"标题无效（残留 `{raw_hint}`），已跳过 TMDB 检索" if raw_hint else "标题无效，已跳过 TMDB 检索"
        result.needs_confirm = True
        result.reason = (result.reason + "；" if result.reason else "") + msg
        return
    if status == "unconfigured" or not candidates:
        result.reason = (result.reason + "；" if result.reason else "") + ("TMDB 未配置" if status == "unconfigured" else "TMDB 无候选")
        return

    scored = [
        (_score_candidate(item, title=parse.title, alt_title=parse.alt_title, year=parse.year, media_type=parse.media_type), item)
        for item in candidates
    ]
    scored.sort(key=lambda pair: pair[0], reverse=True)
    result.candidates = [_to_candidate_brief(item) for _score, item in scored[:8]]

    best_score, best = scored[0]
    best_year = _candidate_year(best)
    exact_hit = _is_exact_title_match(best, parse.title, parse.alt_title)

    # BUG-R2-02：分层阈值 + 无年份歧义保护
    if best_score < 0.55:
        result.needs_confirm = True
        result.reason = (result.reason + "；" if result.reason else "") + f"TMDB 候选置信度不足({best_score:.2f})"
        return
    if best_score < 0.75:
        year_exact = parse.year is not None and best_year is not None and parse.year == best_year
        if not year_exact:
            result.needs_confirm = True
            result.reason = (result.reason + "；" if result.reason else "") + (
                f"TMDB 候选分值偏低({best_score:.2f})且年份未精确匹配，需人工确认"
            )
            return

    # 原文件名无年份时：非精确标题命中，或存在多个相近高分候选，一律保留待确认
    no_year_ambiguous = False
    if parse.year is None:
        if not exact_hit:
            no_year_ambiguous = True
        elif len(scored) >= 2 and scored[1][0] >= 0.75 and (best_score - scored[1][0]) < 0.15:
            no_year_ambiguous = True
    if no_year_ambiguous and not exact_hit:
        result.needs_confirm = True
        result.reason = (result.reason + "；" if result.reason else "") + (
            f"无年份且 TMDB 非精确命中({best.get('title') or best.get('name')} {best_score:.2f})，需人工确认"
        )
        return

    media_type = str(best.get("media_type") or parse.media_type or "movie")
    tmdb_id = str(best.get("id") or "")
    if not tmdb_id:
        return

    details = _fetch_details(db, media_type=media_type, tmdb_id=int(tmdb_id))
    title = None
    year = best_year
    if details:
        title = details.get("title") or details.get("name")
        raw_date = details.get("release_date") or details.get("first_air_date") or ""
        match = _RE_YEAR.search(str(raw_date))
        if match:
            year = int(match.group(1))

    result.media_type = media_type  # type: ignore[assignment]
    result.tmdb_id = tmdb_id
    result.title = title or result.title or parse.title
    result.year = year or result.year
    result.stage = "tmdb"
    result.confidence = max(result.confidence, min(0.98, 0.6 + best_score * 0.35))
    result.details = _details_to_classify(details)
    if no_year_ambiguous:
        result.needs_confirm = True
        result.reason = (result.reason + "；" if result.reason else "") + (
            f"无年份存在多个 TMDB 候选，默认匹配 {best.get('title') or best.get('name')} ({tmdb_id})，需人工确认"
        )
    else:
        if parse.media_type is None:
            result.needs_confirm = False
        result.reason = (result.reason + "；" if result.reason else "") + (
            f"TMDB 命中 {best.get('title') or best.get('name')} ({tmdb_id}) 分数{best_score:.2f}"
        )

    # F-046: 仅在 stage == "tmdb" 且有 tmdb_id 时写缓存（AI/规则兜底不写缓存）
    if cache_key and result.stage == "tmdb" and result.tmdb_id:
        identify_cache.save_identify_cache(
            db,
            cache_key=cache_key,
            media_type=str(result.media_type or ""),
            title=str(result.title or ""),
            year=result.year,
            tmdb_id=str(result.tmdb_id),
            season=cache_season,
            stage="tmdb",
            confidence=result.confidence,
            payload={
                "details": result.details,
                "candidates": result.candidates,
                "no_year_ambiguous": no_year_ambiguous,
            },
        )


def _apply_locked_tmdb_id(
    db: Session | None,
    result: IdentifyResult,
    *,
    tmdb_id: int,
    media_type_hint: str | None = None,
    forced_season: int | None = None,
    reason_label: str = "",
) -> bool:
    """防线 1 / 2：命中显式 `{tmdb-ID}` 或自定义识别词直绑时，直接拉取 TMDB 详情强锁定，跳过模糊搜索与 AI。"""
    if tmdb_id <= 0:
        return False
    prefer_mt = (
        media_type_hint
        if media_type_hint in ("tv", "movie")
        else (result.media_type if result.media_type in ("tv", "movie") else ("tv" if (result.season is not None or result.episode is not None or result.is_variety or forced_season is not None) else "movie"))
    )
    order = [prefer_mt, "movie" if prefer_mt == "tv" else "tv"]
    details: dict[str, Any] | None = None
    chosen_mt = prefer_mt
    if db is not None:
        for mt in order:
            fetched = _fetch_details(db, media_type=mt, tmdb_id=int(tmdb_id))
            if isinstance(fetched, dict) and fetched:
                details = fetched
                chosen_mt = mt
                break

    result.tmdb_id = str(int(tmdb_id))
    result.media_type = chosen_mt
    if details:
        detail_title = str(details.get("name") or details.get("title") or "").strip()
        if detail_title:
            result.title = detail_title
        date_str = str(details.get("first_air_date") or details.get("release_date") or "").strip()
        if len(date_str) >= 4 and date_str[:4].isdigit():
            result.year = int(date_str[:4])
        result.details = _details_to_classify(details)
    if chosen_mt == "tv" and forced_season is not None:
        result.season = int(forced_season)
    elif chosen_mt == "tv" and result.season is None and result.episode is not None:
        result.season = 1
    result.stage = "tmdb"
    result.confidence = 0.99
    if reason_label:
        result.reason = "；".join(filter(None, (result.reason, reason_label)))
    return True


def _apply_ai_stage(
    db: Session,
    result: IdentifyResult,
    parse: ParseResult,
    *,
    file_name: str,
    parent_dir: str,
    sibling_names: list[str] | None = None,
) -> None:
    config = ai_provider.load_ai_config(db)
    if not config.available:
        tip = "AI 未配置完成（缺少接口地址/模型/API Key）" if config.enabled else "AI 未启用"
        result.reason = (result.reason + "；" if result.reason else "") + tip
        return

    ai_result = ai_provider.identify_with_ai(
        file_name=file_name,
        parent_dir=parent_dir,
        candidates=result.candidates,
        config=config,
        sibling_names=sibling_names,
    )
    if not ai_result:
        result.reason = (result.reason + "；" if result.reason else "") + "AI 未给出可信结果"
        return

    media_type = ai_result.get("media_type") or result.media_type
    tmdb_id = ai_result.get("tmdb_id")
    details: dict[str, Any] | None = None
    if tmdb_id and media_type in ("movie", "tv"):
        details = _fetch_details(db, media_type=media_type, tmdb_id=int(tmdb_id))

    result.media_type = media_type
    result.tmdb_id = str(tmdb_id) if tmdb_id else result.tmdb_id
    result.title = ai_result.get("title") or (details.get("title") or details.get("name") if details else None) or result.title
    result.year = ai_result.get("year") or result.year
    if media_type == "tv":
        result.season = ai_result.get("season") if ai_result.get("season") is not None else result.season
        if ai_result.get("episode") is not None:
            result.episode = ai_result.get("episode")
            result.has_explicit_episode = True
    if ai_result.get("is_pack"):
        # 整季合集：集号必须留空，交给人工确认（现网就是因为硬套 S01E01 出错的）
        result.is_pack = True
        result.episode = None
    if ai_result.get("is_variety"):
        result.is_variety = True
    result.stage = "ai"
    result.confidence = float(ai_result.get("confidence") or result.confidence)
    result.needs_confirm = result.confidence < config.min_confidence
    if details:
        result.details = _details_to_classify(details)
    result.reason = (result.reason + "；" if result.reason else "") + f"AI 命中 {ai_result.get('title')} 置信度{result.confidence:.2f} {ai_result.get('reason') or ''}".strip()


def identify_file(
    db: Session,
    *,
    file_name: str,
    parent_dir: str = "",
    fallback_title: str = "",
    directory_title: str = "",
    path_hint: str = "",
    media_type_hint: str = "auto",
    use_tmdb: bool = True,
    ai_enabled: bool = True,
    period_tag: bool = True,
    global_words: list[dict[str, Any]] | None = None,
    sibling_names: list[str] | None = None,
) -> IdentifyResult:
    """三阶识别入口（增强 5 层防线）：`{tmdb-ID}` 强锁 → 全局自定义识别词 → 规则阶 → TMDB 阶 → AI 兜底。

    `period_tag=False` 时丢弃「第N期」信息（与任务级开关 period_tag 同义；命名阶段也看任务字段）。

    `directory_title` 是作品目录名（runner 用 `work_title_from_parent` 算出来），
    有它就优先当作品名，文件名只做集/季/版本信息——这是现网失败模式的根因修复。
    """
    from app.services.monitor_organize.identify_words import (
        apply_global_identify_words,
        extract_explicit_tmdb_tag,
        get_global_identify_words,
    )

    # 防线 1：先从原始文件名/父目录提取显式 {tmdb-12345} 强锁定标记（免受后续剥离影响）
    explicit_tmdb_id, explicit_mtype, explicit_tag = extract_explicit_tmdb_tag(
        file_name=file_name,
        parent_dir=parent_dir or directory_title,
    )

    # 防线 2：应用全局可视化自定义识别词（同时清洗父目录与文件名，并支持直绑 TMDB + 季号与集号偏移）
    eff_words = global_words if global_words is not None else get_global_identify_words(db)
    words_outcome = apply_global_identify_words(
        file_name=file_name,
        parent_dir=parent_dir,
        rules=eff_words,
    )
    eff_file_name = words_outcome.file_name or file_name
    eff_parent_dir = words_outcome.parent_dir if parent_dir else ""
    eff_dir_title = directory_title
    if directory_title and eff_words:
        dir_outcome = apply_global_identify_words(file_name=directory_title, parent_dir="", rules=eff_words)
        eff_dir_title = dir_outcome.file_name or directory_title

    parse = parse_media_name(
        eff_file_name,
        parent_dir=eff_parent_dir,
        fallback_title=fallback_title,
        directory_title=eff_dir_title,
    )
    if words_outcome.episode_offset and parse.episode is not None and not parse.is_extra:
        parse.episode = max(1, int(parse.episode) + int(words_outcome.episode_offset))
    if words_outcome.bound_season is not None and not parse.is_extra:
        parse.season = int(words_outcome.bound_season)
        if parse.media_type is None:
            parse.media_type = "tv"

    init_reason_parts = [parse.reason] if parse.reason else []
    if words_outcome.matched_rules:
        init_reason_parts.append("命中识别词：" + "、".join(words_outcome.matched_rules))

    result = IdentifyResult(
        media_type=parse.media_type,
        title=parse.title or None,
        alt_title=parse.alt_title or None,
        year=parse.year,
        season=parse.season,
        episode=parse.episode,
        episode_range=parse.episode_range,
        stage="rule" if parse.media_type else "none",
        confidence=0.0,
        needs_confirm=False,
        reason="；".join(init_reason_parts),
        is_pack=parse.is_pack,
        is_variety=parse.is_variety,
        is_extra=parse.is_extra,
        version_tag=parse.version_tag,
        part=parse.part,
        period_no=parse.period_no,
        date_period=parse.date_period,
        has_explicit_episode=parse.has_explicit_episode,
        screen_size=parse.screen_size,
        cleaned_name=parse.cleaned_name,
        parse=parse,
    )

    if not period_tag:
        # 任务关掉了「第N期」后缀：识别阶段就不保留期号，避免前端预览与落地命名不一致
        result.period_no = None
        result.date_period = None

    # R2-100: 预告/花絮/制作特辑直接标低置信度与待确认，不进 TMDB/AI 正片入库
    if parse.is_extra:
        result.confidence = 0.1
        result.needs_confirm = True
        result.stage = "rule"
        result.media_type = None
        result.episode = None
        result.season = None
        result.reason = parse.reason or "检测到预告/花絮/制作特辑，已排除正片入库（需人工确认）"
        return result

    # 规则阶置信度
    if parse.media_type == "tv" and parse.episode is not None and parse.title:
        result.confidence = 0.9
    elif parse.media_type == "movie" and parse.year and parse.title:
        result.confidence = 0.8
    elif parse.is_pack:
        result.confidence = 0.45
    elif parse.is_variety and parse.episode is None and parse.date_period is not None:
        result.confidence = 0.35
    elif parse.media_type and parse.title:
        result.confidence = 0.6
    else:
        result.confidence = 0.2

    # 路径强先验（/综艺/ /电视剧/ /电影/ …）：优先级高于规则阶与 TMDB 阶
    # BUG-R2-09：规则判 movie 但路径先验改判 tv 等类型冲突场景，一律标待确认
    path_type_conflict = False
    path_type = media_type_from_path(path_hint, parent_dir)
    if path_type:
        if result.media_type and result.media_type != path_type:
            path_type_conflict = True
            result.reason = "；".join(filter(None, (result.reason, f"路径先验纠正类型 {result.media_type}→{path_type}")))
        result.media_type = path_type
        if path_type == "movie" and result.episode is not None and not result.is_variety:
            result.episode = None  # 电影目录里的数字不是集号

    if media_type_hint in ("movie", "tv"):
        result.media_type = media_type_hint

    # 整季包 / 无类型 / 无标题 / 分片 / 多集合并 / 路径类型冲突 / 无集号日期分片 / 纯数字片名未过 TMDB 一律标待确认
    date_only_variety = bool(parse.is_variety and parse.episode is None and parse.date_period is not None)
    must_confirm = bool(
        parse.is_pack
        or parse.is_split
        or parse.episode_range
        or path_type_conflict
        or date_only_variety
    )
    if parse.episode_range:
        result.reason = "；".join(filter(None, (result.reason, f"多集合并文件（第 {parse.episode_range} 集），需人工确认")))
    if parse.is_split:
        result.reason = "；".join(filter(None, (result.reason, f"检测到分片标记（{parse.part}），需人工确认")))

    numeric_title_unverified = bool(parse.title and (parse.title.isdigit() or _is_residue_title(parse.title)))
    if must_confirm or parse.media_type is None or not parse.title or numeric_title_unverified:
        result.needs_confirm = True

    # 防线 1 / 2 强锁定 TMDB（显式 `{tmdb-ID}` 优先于识别词 `tmdb_bind`），直接跳过模糊搜索与 AI
    locked_tmdb_id = explicit_tmdb_id or words_outcome.bound_tmdb_id
    locked_mt = explicit_mtype or words_outcome.bound_media_type or (media_type_hint if media_type_hint in ("movie", "tv") else None)
    if locked_tmdb_id:
        lock_label = f"显式标记强锁 {explicit_tag}" if explicit_tmdb_id else f"全局识别词强锁 TMDB:{locked_tmdb_id}"
        _apply_locked_tmdb_id(
            db if use_tmdb else None,
            result,
            tmdb_id=int(locked_tmdb_id),
            media_type_hint=locked_mt,
            forced_season=words_outcome.bound_season,
            reason_label=lock_label,
        )
        result.needs_confirm = bool(must_confirm and not result.episode)
    else:
        # TMDB 阶：类型不明、分数不够、或还没拿到 tmdb_id 时都值得查一次
        if use_tmdb and result.title:
            _apply_tmdb_stage(db, result, parse, media_type_hint=media_type_hint)
            if result.stage == "tmdb":
                # 若 TMDB 自身已因无年份多候选标了 needs_confirm，保持 True；否则仅当存在硬性待确认项时为 True
                if must_confirm or not result.title:
                    result.needs_confirm = True
                elif "需人工确认" not in (result.reason or ""):
                    result.needs_confirm = False

        # AI 阶：只在「类型不明 / 置信度低 / 整季包 / 没命中 TMDB」时兜底（传入同目录兄弟文件名作参考）
        if ai_enabled and (result.needs_confirm or result.stage != "tmdb"):
            _apply_ai_stage(
                db,
                result,
                parse,
                file_name=eff_file_name,
                parent_dir=eff_parent_dir,
                sibling_names=sibling_names,
            )

    if result.tmdb_id:
        try:
            result.tmdb_id = str(int(float(result.tmdb_id)))
        except (TypeError, ValueError) as exc:
            logger.debug("规范化 tmdb_id 失败 %r: %s", result.tmdb_id, exc)

    # v2.38.3: 综艺精确对应 TMDB 播出日期/期数（优先用已缓存的 TMDB seasons_full 反查真实 SxxEyy）
    # 注意：若文件名已带显式 SxxExx（如已槽位编号的 `S01E0340.第3期.加更版.strm`），严禁被第3期倒灌覆盖回 3！
    if (
        db is not None
        and result.media_type == "tv"
        and result.is_variety
        and result.tmdb_id
        and str(result.tmdb_id).isdigit()
        and not _RE_SEASON_EPISODE.search(str(file_name or ""))
        and (parse.date_period is not None or (parse.period_no is not None and parse.period_no > 0))
    ):
        try:
            from datetime import date as _date
            from app.extensions.runtime.guessit_fallback import match_tmdb_episode_from_seasons_full
            from app.services.tmdb_cache import get_tmdb_detail_cached

            configured, detail, _uw, _ew, _row = get_tmdb_detail_cached(
                db,
                media_type="tv",
                tmdb_id=int(result.tmdb_id),
            )
            seasons_full = detail.get("seasons_full") if (configured and isinstance(detail, dict)) else None
            if isinstance(seasons_full, list) and seasons_full:
                air_dt = None
                short_mmdd = None
                dp = parse.date_period
                if dp is not None:
                    if dp >= 10000000:
                        try:
                            air_dt = _date(dp // 10000, (dp // 100) % 100, dp % 100)
                        except ValueError:
                            air_dt = None
                    elif 101 <= dp <= 1231:
                        short_mmdd = (dp // 100, dp % 100)
                pno = parse.period_no if (parse.period_no is not None and parse.period_no < 10000000) else None
                matched_ep = match_tmdb_episode_from_seasons_full(
                    seasons_full,
                    air_date=air_dt,
                    short_mmdd=short_mmdd,
                    cn_season=result.season,
                    period_no=pno,
                )
                if matched_ep is not None:
                    result.season = int(matched_ep["season"])
                    result.episode = int(matched_ep["episode"])
                    result.has_explicit_episode = True
                    # 日期精准命中 TMDB 真实 SxxEyy 后，不再因“缺集号日期分片”卡人工确认
                    if date_only_variety:
                        must_confirm = bool(parse.is_pack or parse.is_split or parse.episode_range or path_type_conflict)
                        if not must_confirm and result.title:
                            result.needs_confirm = False
                    result.reason = "；".join(
                        filter(
                            None,
                            (
                                result.reason,
                                f"TMDB 播出日期/期数命中 S{result.season:02d}E{result.episode:02d}（{matched_ep.get('match_source')}）",
                            ),
                        )
                    )
        except Exception as exc:
            logger.debug("综艺 TMDB 播出日期反查跳过（降级沿用规则/序集）：%s", exc)

    # 剧集/综艺没有季信息时按第一季处理（综艺目录里的 Season 01 就是这么来的）
    if result.media_type == "tv" and result.season is None and not result.is_pack:
        result.season = 1

    # BUG-R2-01 兜底断言：最终标题严禁包含路径分隔符；若标题来自目录继承且命中结构/分类目录表则置空待确认
    if result.title and (
        "/" in result.title
        or "\\" in result.title
        or (parse.title_from != "name" and is_structural_or_library_dir(result.title))
    ):
        result.title = None
        result.needs_confirm = True
        result.reason = "；".join(filter(None, (result.reason, "识别标题命中结构/分类目录，已置空待确认")))

    if not result.media_type or not result.title or must_confirm:
        result.needs_confirm = True
    return result


def parse_variety_tags(file_name: str) -> dict[str, Any]:
    """从文件名提取综艺期号 / 日期期号 / 上中下分段 / 版本词，供 nfo.py / scraper.py / renumber.py 共享。"""
    raw = str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    stem, ext = os.path.splitext(raw)
    base = stem if ext.lower() in (_VIDEO_EXTS | {".strm", ".nfo"}) else raw
    work = base

    version_tag = ""
    for tag in _VERSION_TAGS:
        if tag in work:
            version_tag = tag
            work = work.replace(tag, " ")
            break

    part = ""
    part_match = _RE_PART_TAG.search(work)
    if part_match:
        part = part_match.group(1) or part_match.group(2) or part_match.group(3) or ""
        work = f"{work[:part_match.start()]} {work[part_match.end():]}"

    period_no: int | None = None
    date_period: int | None = None
    m_pd = _RE_VARIETY_PERIOD_DATE.search(work)
    if m_pd:
        val = int(m_pd.group(1))
        period_no = val
        date_period = val
    else:
        m_p = _RE_VARIETY_PERIOD.search(work)
        if m_p:
            period_no = int(m_p.group(1))
        elif version_tag == "先导片":
            period_no = 0

    if date_period is None:
        m_full = _RE_FULL_DATE.search(work)
        if m_full:
            fy, fm, fd = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
            if 1 <= fm <= 12 and 1 <= fd <= 31:
                date_period = fy * 10000 + fm * 100 + fd
        elif _RE_DATE_PREFIX.match(base):
            mmdd = _find_mmdd(work)
            if mmdd is not None:
                date_period = mmdd

    is_variety_tagged = bool(
        period_no is not None
        or date_period is not None
        or bool(part)
        or bool(version_tag)
    )
    return {
        "period_no": period_no,
        "date_period": date_period,
        "part": part,
        "version_tag": version_tag,
        "is_variety_tagged": is_variety_tagged,
    }


def suffix_tags(result: IdentifyResult) -> list[str]:
    """综艺多版本 / 上下分段要落在文件名后缀上，否则同一期的多个版本会撞名。"""
    tags: list[str] = []
    if result.version_tag:
        tags.append(result.version_tag)
    if result.part:
        tags.append(result.part)
    return tags


def enrich_payload(result: IdentifyResult, *, db: Session | None = None, file_name: str = "") -> dict[str, Any]:
    """在 /identify/test 的返回里补上 folder_name / file_name（对齐现网字段）。"""
    payload = result.to_payload()
    # 扩展名取自真实文件名，这样 file_name 与真正落盘的名字一致
    ext = os.path.splitext(str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1])[1].lower()
    title = result.title or ""
    templates = naming.NamingTemplates()
    magic_regex_map: dict[str, dict[str, str]] | None = None
    if db is not None:
        try:
            from app.services.magic_regex import get_enabled_magic_regex_map

            templates = naming.resolve_templates(db)
            magic_regex_map = get_enabled_magic_regex_map(db)
        except Exception as exc:
            logger.debug("identify_preview load templates/magic_regex failed: %s", exc)
            templates = naming.NamingTemplates()
    if title and result.media_type in ("movie", "tv"):
        plan = naming.build_name_plan(
            media_type=result.media_type,
            title=title,
            year=result.year,
            season=result.season,
            episode=result.episode,
            ext=ext,
            tmdb_id=result.tmdb_id,
            templates=templates,
            suffix_tags=suffix_tags(result),
            period_no=getattr(result, "period_no", None),
            part=getattr(result, "part", "") or "",
            variant=getattr(result, "version_tag", "") or "",
            origin_name=str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1],
            magic_regex_map=magic_regex_map,
        )
        payload["folder_name"] = plan.folder_name
        payload["file_name"] = plan.file_name
    else:
        payload["folder_name"] = ""
        payload["file_name"] = ""
    return payload


identify_with_cache = identify_file


__all__ = [
    "IdentifyResult",
    "ParseResult",
    "enrich_payload",
    "identify_file",
    "identify_with_cache",
    "is_structural_or_library_dir",
    "media_type_from_path",
    "parse_dir_title",
    "parse_media_name",
    "suffix_tags",
    "work_title_from_parent",
]
