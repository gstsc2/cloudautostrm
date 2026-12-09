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
from datetime import date as _date
from difflib import SequenceMatcher
import logging
import os
import re
from typing import Any

from sqlalchemy.orm import Session

from app.services.media_discovery import tmdb_search
from app.services.monitor_organize import ai_provider, episode_seq, identify_cache, naming
from app.services.monitor_organize.identify_normalizers import (
    clean_anti_censorship_text,
    convert_absolute_episode_via_seasons,
    extract_homophone_dir_hint,
    extract_roman_or_english_season,
    read_tmdbid_from_local_nfo,
    rescue_obfuscated_bracket_title,
    strip_collection_dir_suffix,
    strip_leading_platform_prefix,
    trad_to_simp,
)
from app.services.tmdb_cache import (
    classify_tmdb_detail_result,
    fetch_tmdb_detail_lightweight,
    get_tmdb_detail_cached,
)

_DEFAULT_GET_TMDB_DETAIL_CACHED = get_tmdb_detail_cached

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
# 综艺期数：第20240815期 / 20240815期 / 1204期 / 第0315期 / 第12期
_RE_VARIETY_PERIOD_DATE = re.compile(r"第?\s*(\d{8})\s*期")
_RE_VARIETY_PERIOD_MMDD = re.compile(r"(?<!\d)(?:第\s*)?(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])\s*期(?!\d)")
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

# 综艺/分版共享词表（单一事实来源，引自 episode_seq.SHARED_VARIETY_VERSION_TAGS）
_VERSION_TAGS = episode_seq.SHARED_VARIETY_VERSION_TAGS

# 电视剧/动漫同集多剪辑版本词（保留当季同集号并附版本后缀，不视为综艺）
_EDIT_VERSION_TAGS: tuple[str, ...] = ("导演剪辑版", "未删减版", "无删减版", "未删减", "加长版", "精编版", "完整版")

# 电视剧/动漫独立衍生特别篇（归属 Season 00，不误判为电影，也不误触发 is_variety）
_RE_SPECIAL_TAG_NUM = re.compile(
    r"(?:(?<![A-Za-z0-9])(OVA|OAD|SP|Special)[\s._\-]*(\d{1,3})?(?![A-Za-z0-9])|"
    r"(番外篇?|前传|总集篇|特别篇)[\s._\-]*(\d{1,3})?)",
    re.I,
)
# 半集 / 小数集号（如 EP12.5 / S01E12.5 / 第12.5集）
_RE_HALF_SE_EP = re.compile(r"[Ss](\d{1,2})[\s._\-]*[Ee](\d{1,4})\.5(?![\d])")
_RE_HALF_EP_ONLY = re.compile(r"(?:(?<![A-Za-z0-9])(?:[Ee][Pp]?|EP)(\d{1,4})\.5(?![\d])|第\s*(\d{1,4})\.5\s*[集话話])")
# 紧凑「季-集」格式：S1-01 / S2_05 / 第一季01 / 2-08
_RE_COMPACT_S_DASH_E = re.compile(r"(?<![A-Za-z0-9])[Ss](\d{1,2})[\-_](\d{1,4})(?!\d)")
_RE_COMPACT_CN_S_E = re.compile(r"第\s*([0-9]{1,2}|[一二三四五六七八九十]{1,3})\s*季[\s._\-]*0*(\d{1,3})(?=$|[\s._\-])")
_RE_COMPACT_NUM_DASH_E = re.compile(r"^\s*(\d{1,2})[\-_](\d{1,3})(?=$|[\s._\-])")
# 紧凑 8 位日期 `20261115` 与中文 `11月15日` 与 4 位月日 `1115`
_RE_COMPACT_DATE8 = re.compile(r"(?<!\d)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)")
_RE_CN_MONTH_DAY = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_RE_COMPACT_MMDD4 = re.compile(r"(?<!\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)")

# 分段标签（双向不限顺序）：(上)/(下)/[下]/上集/下集/上期/下期/11.26上/上 2026.11.15/下_2026-11-15
_RE_PART_TAG = re.compile(
    r"[（(\[【]\s*(上|中|下)[集期]?\s*[）)\]】]"
    r"|(?<![\u4e00-\u9fff])(上|中|下)[集期](?![\u4e00-\u9fff])"
    r"|(?<=[0-9期集日片版更])[\s._\-]*(上|中|下)(?![\u4e00-\u9fff])"
    r"|(?<=^)(上|中|下)(?=[\s._\-0-9（(\[【])"
    r"|(?<=[\s._\-])(上|中|下)(?=$|[\s._\-0-9（(\[【])"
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
    is_special: bool = False  # v2.39.11: 剧集/动漫独立特别篇（OVA/OAD/SP/番外/前传/总集篇/半集）
    special_tag: str = ""  # OVA / SP / 番外 / 前传 / 总集篇 / 半集 …
    episode_fraction: str = ""  # 半集标记（如 "12.5"）
    edit_version: str = ""  # 同集剪辑版本（导演剪辑版 / 未删减版 / 加长版 …）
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
    is_special: bool = False
    special_tag: str = ""
    episode_fraction: str = ""
    edit_version: str = ""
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
            "is_special": self.is_special,
            "special_tag": self.special_tag,
            "episode_fraction": self.episode_fraction,
            "edit_version": self.edit_version,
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
    """去掉字幕组/发布信息类括号段（含行首短字母番剧字幕组如 `[ANi]`）；纯文字标题的括号保留（只去括号符号）。"""
    src = str(text or "")

    def _repl(match: re.Match[str]) -> str:
        segment = match.group(0)
        inner = segment[1:-1].strip()
        lower = inner.lower()
        if not inner:
            return " "
        # 行首 `[ANi]` / `[VCB-Studio]` / `【极影】` 等典型字幕组前缀：后面还有实质标题时直接剥离
        if match.start() == 0 and segment[0] in ("[", "【"):
            after = src[match.end() :].strip()
            if after and len(inner) <= 28 and not re.fullmatch(r"(?:19|20)\d{2}", inner):
                return " "
        # 发布日期信息 / 技术信息 / 发布组 → 整段丢弃
        if any(keyword in lower for keyword in _GROUP_KEYWORDS):
            return " "
        tokens = re.split(r"[\s._\-+]+", lower)
        if tokens and all(token in _TECH_TOKENS or _TECH_TOKEN_RE.match(token) or not token for token in tokens):
            return " "
        return f" {inner} "  # 保留内容，去掉括号本身

    return _RE_BRACKET_SEGMENT.sub(_repl, src)


def tokenize(text: str) -> list[str]:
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


def clean_tokens(tokens: list[str]) -> list[str]:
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


# 兼容旧私有符号别名
_tokenize = tokenize
_clean_tokens = clean_tokens


def _split_languages(tokens: list[str]) -> tuple[str, str]:
    """把 token 序列拆成 (中文优先标题, 另一种语言标题)。"""
    cjk_tokens = [t for t in tokens if _CJK_RE.search(t)]
    latin_tokens = [t for t in tokens if not _CJK_RE.search(t)]
    primary = " ".join(cjk_tokens) if cjk_tokens else " ".join(tokens)
    alt = " ".join(latin_tokens)
    return primary.strip(), alt.strip()


def _is_valid_mmdd(month: int, day: int) -> bool:
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return False
    try:
        _date(2024, month, day)
        return True
    except ValueError as exc:
        logger.debug("忽略非法 MMDD (%s-%s): %s", month, day, exc)
        return False


_rescue_obfuscated_bracket_title = rescue_obfuscated_bracket_title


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

    work = strip_leading_platform_prefix(base)
    work = _rescue_obfuscated_bracket_title(work)
    work, _obf_cleaned = clean_anti_censorship_text(work)
    # R2-100: 优先检测预告/花絮/制作特辑等非正片内容（但 OVA/OAD/SP/番外/前传/总集篇 归属剧集特别篇而非杂项）
    # 对于「先导片」：若为 `先导片-作品名.4K.mp4` 形式且无显式 SxxE00，按非正片花絮处理；
    # 若为纯 `先导片.mp4` 或 `先导片 4K.mp4`（无附带片名），归入综艺第 0 期槽位；若含 SxxE00 则归剧集特别篇。
    has_special_kw = bool(_RE_SPECIAL_TAG_NUM.search(work))
    has_explicit_s00_pilot = bool(re.search(r"S\d{1,2}E00\b", base, re.I))
    is_prefixed_pilot_extra = bool(
        not has_explicit_s00_pilot
        and re.match(r"^\s*先导片?[\s._\-]+(?!4k|8k|2160p|1080p|720p|hdr|dv|uhd|web|hd|bd|h26[45]|hevc)[\u4e00-\u9fffA-Za-z]", base, re.I)
    )
    if (_RE_EXTRA_OR_TRAILER.search(base) or is_prefixed_pilot_extra) and not has_special_kw:
        result.is_extra = True
    # 1. 分辨率
    screen = _RE_SCREEN_SIZE.search(work)
    if screen:
        result.screen_size = screen.group(1)

    # 1.5 半集/小数集号检测（EP12.5 / S01E12.5 / 第12.5集）与剧集/动漫独立特别篇（OVA/OAD/SP/番外/前传/总集篇）
    half_se_m = _RE_HALF_SE_EP.search(work)
    half_ep_m = _RE_HALF_EP_ONLY.search(work) if not half_se_m else None
    if half_se_m:
        h_ep = int(half_se_m.group(2))
        result.is_special = True
        result.episode_fraction = f"{h_ep}.5"
        result.season = 0
        result.episode = h_ep * 10 + 5
        result.has_explicit_episode = True
        result.media_type = "tv"
        work = f"{work[:half_se_m.start()]} {work[half_se_m.end():]}"
    elif half_ep_m:
        h_ep = int(half_ep_m.group(1) or half_ep_m.group(2))
        result.is_special = True
        result.episode_fraction = f"{h_ep}.5"
        result.season = 0
        result.episode = h_ep * 10 + 5
        result.has_explicit_episode = True
        result.media_type = "tv"
        work = f"{work[:half_ep_m.start()]} {work[half_ep_m.end():]}"

    special_m = _RE_SPECIAL_TAG_NUM.search(work)
    special_ep_from_tag: int | None = None
    if special_m and not result.is_extra:
        raw_stag = (special_m.group(1) or special_m.group(3) or "").strip()
        raw_snum = (special_m.group(2) or special_m.group(4) or "").strip()
        # 避免把综艺目录中的「番外」强行与普通剧集特别篇混淆：若父目录为综艺，留给综艺版本词表处理
        is_variety_path = any(seg.strip() == "综艺" for seg in str(parent_dir or "").replace("\\", "/").split("/"))
        if raw_stag and not (is_variety_path and raw_stag.startswith("番外")):
            result.is_special = True
            result.special_tag = raw_stag.upper() if raw_stag.isascii() else raw_stag
            if raw_snum.isdigit():
                special_ep_from_tag = int(raw_snum)
            work = f"{work[:special_m.start()]} {work[special_m.end():]}"
    elif result.episode_fraction and not result.special_tag:
        result.special_tag = "半集"

    # 2. 综艺多版本标签 / 同集剪辑版本 / 上中下双向分段（放在「剥括号」之前：
    #    `第3期（上）` / `1115(下)` / `抢鲜版_下集_11月15日` 如果先剥括号分段信息会丢）
    for etag in _EDIT_VERSION_TAGS:
        if etag in work:
            result.edit_version = etag
            break
    for tag in _VERSION_TAGS:
        if tag in work:
            # 已有显式 SxxExx 的普通剧集若命中「导演剪辑版/未删减版/加长版/完整版」，记为 edit_version 而非综艺 version_tag
            if tag in _EDIT_VERSION_TAGS and _RE_SEASON_EPISODE.search(work):
                result.edit_version = tag
                work = work.replace(tag, " ")
                break
            result.version_tag = tag
            work = work.replace(tag, " ")
            break
    part_match = _RE_PART_TAG.search(work)
    if part_match:
        result.part = (
            part_match.group(1)
            or part_match.group(2)
            or part_match.group(3)
            or part_match.group(4)
            or part_match.group(5)
            or ""
        )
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

    # 3. 追更日期噪声 & 双向日期命名综艺检测（兼容 20261115 / 2026.11.15 / 11月15日 / 1115 / 11.26）
    date_period: int | None = None
    full_date_span: tuple[int, int, int] | None = None
    full_date_match = _RE_FULL_DATE.search(work)
    if full_date_match:
        fy, fm, fd = int(full_date_match.group(1)), int(full_date_match.group(2)), int(full_date_match.group(3))
        if 1 <= fm <= 12 and 1 <= fd <= 31:
            date_period = fy * 10000 + fm * 100 + fd
            full_date_span = (full_date_match.start(), full_date_match.end(), date_period)
    if date_period is None:
        compact8 = _RE_COMPACT_DATE8.search(work)
        if compact8:
            fy, fm, fd = int(compact8.group(1)), int(compact8.group(2)), int(compact8.group(3))
            date_period = fy * 10000 + fm * 100 + fd
            full_date_span = (compact8.start(), compact8.end(), date_period)
    if date_period is None:
        iso_date = _RE_UPDATE_DATE_ISO.search(work)
        if iso_date:
            digits = re.sub(r"[^0-9]", "", iso_date.group(0))
            if len(digits) == 8:
                date_period = int(digits)
    if date_period is None:
        cn_md = _RE_CN_MONTH_DAY.search(work)
        if cn_md:
            mm, dd = int(cn_md.group(1)), int(cn_md.group(2))
            if 1 <= mm <= 12 and 1 <= dd <= 31:
                date_period = mm * 100 + dd
    if date_period is None:
        month_day = _find_mmdd(work)
        if month_day is not None:
            date_period = month_day
    if date_period is None and (result.part or result.version_tag) and not _RE_VARIETY_PERIOD_MMDD.search(work):
        cm4 = _RE_COMPACT_MMDD4.search(work)
        if cm4:
            mm, dd = int(cm4.group(1)), int(cm4.group(2))
            val4 = mm * 100 + dd
            if not (1900 <= val4 <= 2099) and val4 not in (1080, 2160):
                date_period = val4
                work = f"{work[:cm4.start()]} {work[cm4.end():]}"
    work_before_date_strip = work
    work = _RE_UPDATE_DATE_CN.sub(" ", work)
    work = _RE_UPDATE_DATE_ISO.sub(" ", work)
    work = _RE_FULL_DATE.sub(" ", work)
    work = _RE_COMPACT_DATE8.sub(" ", work)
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
    for match in _RE_COMPACT_S_DASH_E.finditer(work):
        markers.append((match.start(), match.end(), "se", (int(match.group(1)), int(match.group(2)))))
    for match in _RE_COMPACT_CN_S_E.finditer(work):
        sv = _cn_to_int(match.group(1))
        if sv is not None:
            markers.append((match.start(), match.end(), "se", (sv, int(match.group(2)))))
    if date_period is None and not any(m[2] == "se" for m in markers):
        m_num_se = _RE_COMPACT_NUM_DASH_E.match(work)
        if m_num_se:
            sv, ev = int(m_num_se.group(1)), int(m_num_se.group(2))
            if 1 <= sv <= 20 and 1 <= ev <= 200:
                markers.append((m_num_se.start(), m_num_se.end(), "se", (sv, ev)))
    for match in _RE_SEASON_CN.finditer(work):
        season_value = _cn_to_int(match.group(1))
        if season_value is not None:
            markers.append((match.start(), match.end(), "season", (season_value,)))
    for match in _RE_EPISODE_CN.finditer(work):
        episode_value = _cn_to_int(match.group(1))
        if episode_value is not None:
            markers.append((match.start(), match.end(), "episode", (episode_value,)))
    # 综艺期数优先于普通集数（第20240815期 / 1204期 / 第12期 这类不可能是电影）
    variety_match = _RE_VARIETY_PERIOD_DATE.search(work)
    variety_mmdd_match = None if variety_match else _RE_VARIETY_PERIOD_MMDD.search(work)
    if variety_mmdd_match:
        mm_val, dd_val = int(variety_mmdd_match.group(1)), int(variety_mmdd_match.group(2))
        if not _is_valid_mmdd(mm_val, dd_val):
            variety_mmdd_match = None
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
    elif variety_mmdd_match:
        mm_val, dd_val = int(variety_mmdd_match.group(1)), int(variety_mmdd_match.group(2))
        mmdd_val = mm_val * 100 + dd_val
        result.is_variety = True
        result.media_type = "tv"
        result.date_period = mmdd_val
        result.has_explicit_episode = True
        markers.append((variety_mmdd_match.start(), variety_mmdd_match.end(), "variety", ()))
    elif (variety_period_match := _RE_VARIETY_PERIOD.search(work)) is not None:
        result.is_variety = True
        variety_value = int(variety_period_match.group(1))
        result.episode = variety_value
        result.has_explicit_episode = True
        result.period_no = variety_value
        markers.append((variety_period_match.start(), variety_period_match.end(), "variety", ()))
    elif result.version_tag == "先导片":
        # 若文件名带显式 SxxE00（如 `庆余年.S01E00.先导片.mkv`），属剧集特别篇而非综艺
        has_se00 = any(m[2] == "se" and m[3][1] == 0 for m in markers)
        if has_se00:
            result.is_variety = False
            result.is_special = True
            result.special_tag = "先导片"
            result.version_tag = ""
        else:
            # 综艺目录/纯先导片归入综艺第 0 期（slot 模式下映射为 S01E0001，排在第 1 期之前）
            result.is_variety = True
            result.period_no = 0
            result.episode = 0
            result.has_explicit_episode = True
    for match in _RE_SEASON_ONLY.finditer(work):
        markers.append((match.start(), match.end(), "season", (int(match.group(1)),)))
    for match in _RE_EPISODE_ONLY.finditer(work):
        markers.append((match.start(), match.end(), "episode", (int(match.group(1)),)))

    # BUG-R2-04 & Item 3.1：无显式 SxxExx / 第N集 / 第N期 时，识别动画常见的 `Title - 07` / `One Piece - 1102` 横杠集号
    explicit_ep_from_anime = False
    if not any(m[2] in ("se", "episode", "variety") for m in markers):
        for match in _RE_ANIME_DASH_EP.finditer(work):
            ep_val = int(match.group(1))
            if (1900 <= ep_val <= 2099) or ep_val in (480, 576, 720, 1080, 2160, 4320):
                continue
            markers.append((match.start(), match.end(), "episode", (ep_val,)))
            explicit_ep_from_anime = True
            break

    # v2.39.10 + v2.39.11: 纯数字集号（`01.mkv`、`26.mp4`、`03.2160p.HDR.mkv`）与行首短集号（`26—老猫.iso`、`02-老猫.mkv`）
    if not any(m[2] in ("se", "episode", "variety") for m in markers) and not result.is_extra and not result.is_special:
        m_pure_num = re.match(r"^\s*0*(\d{1,3})\s*$", work)
        if m_pure_num:
            ep_val = int(m_pure_num.group(1))
            if 1 <= ep_val <= 999 and ep_val not in (480, 576, 720):
                markers.append((m_pure_num.start(), m_pure_num.end(), "episode", (ep_val,)))
        else:
            # v2.39.13: 扩展网盘伪横杠/中文分隔符（— / – / - / － / ― / ─ / ━ / _ / · / 、 / ： / 空格 / .，以及汉字「一」）
            # 汉字「一」加量词/数词防误伤守卫，且优先支持父目录已有剧名或季号的上下文（如 /宝珠(2026)/Season1/25一老猎.iso）
            m_lead = re.match(
                r"^\s*0*(\d{1,3})\s*(—+|–+|-+|－+|―+|─+|━+|_+|·+|、+|：+|:+|\s+|\.|一)\s*(.+)$",
                work,
            )
            if m_lead:
                ep_val = int(m_lead.group(1))
                sep_tok = m_lead.group(2)
                tail = m_lead.group(3).strip()
                is_unit_tail = bool(re.match(r"^(?:p|k|fps|bit|hz|mb|gb|tb|月|日|年)(?:\b|[\s._\-]|$)", tail, re.I))
                is_year_tail = bool(re.match(r"^(?:19|20)\d{2}(?:\b|[\s._\-]|$)", tail))
                # 当分隔符是汉字「一」时，防止「3一万」「12一个月」等量词/数字短语被误拆为集号
                is_yi_quantifier = sep_tok == "一" and bool(
                    re.match(
                        r"^(?:个|次|天|年|月|日|季|集|期|部|万|千|百|亿|十|二|三|四|五|六|七|八|九|零|分|秒|点|折|倍|元|块|毛|斤|米|岁|代|步|层|楼|排|路|街|区|线)",
                        tail,
                    )
                )
                has_parent_context = bool(str(parent_dir or "").strip() or str(directory_title or "").strip())
                yi_allowed = sep_tok != "一" or (not is_yi_quantifier and (has_parent_context or len(tail) >= 2))
                if (
                    yi_allowed
                    and 1 <= ep_val <= 999
                    and ep_val not in (480, 576, 720)
                    and not is_unit_tail
                    and not is_year_tail
                    and not re.match(r"^\d", tail)
                ):
                    markers.append((m_lead.start(), m_lead.end(), "episode", (ep_val,)))
                elif (
                    sep_tok != "一"
                    and 1 <= ep_val <= 999
                    and ep_val not in (480, 576, 720)
                    and re.match(r"^(?:2160p|1080p|720p|4k|uhd|hdr|dv|sdr|hevc|x265|x264)", tail, re.I)
                ):
                    markers.append((m_lead.start(), m_lead.end(), "episode", (ep_val,)))

    # BUG-R2-05：无显式集/期号但文件名包含完整 YYYY-MM-DD / YYYYMMDD 日期（如 `披荆斩棘 2024-08-15`、`上 2026.11.15`、`20261115 上 抢鲜版`），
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
        if result.is_special:
            # 剧集独立特别篇（如 `某剧.S01E12.前传.mkv` / `庆余年.S01E00.先导片.mkv`）统一归属 Season 00 防撞正片
            result.season = 0
            result.episode = se_marker[3][1]
            result.has_explicit_episode = True
        else:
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

    # Item 2: 独立特别篇收尾（OVA01 / SP02 / 莲花楼.番外 / EP40.番外篇 → Season 00，绝不误判 movie 或 variety）
    if result.is_special and not result.is_extra:
        result.season = 0
        if result.episode is None:
            result.episode = special_ep_from_tag if special_ep_from_tag is not None else 1
            result.has_explicit_episode = True
        result.media_type = "tv"
        result.is_variety = False

    # 整季包：有季无集，或出现 COMPLETE/全集 之类关键词
    has_episode_marker = any(m[2] in ("episode", "se", "variety") for m in markers) or result.episode is not None
    has_season_marker = any(m[2] in ("season", "se") for m in markers) or result.season is not None
    if _RE_PACK_KEYWORD.search(work) or (has_season_marker and not has_episode_marker and not result.is_special):
        result.is_pack = True

    # 有上/中/下分段但非剧集/综艺且无日期（如 `Movie 上.mp4`），标记分片待确认
    if result.part and not has_episode_marker and not result.is_variety and date_period is None:
        result.is_split = True

    # 5. 标题只取「最早集/季标记之前」的部分（之后一般是单集标题/噪声）
    head = work
    sorted_markers = sorted(markers)
    if sorted_markers:
        cut = sorted_markers[0][0]
        head = work[:cut]

    # Item 3.2: 罗马/英文季号提取（`Shingeki no Kyojin II` / `2nd Season` / `Season 2`）
    if result.season is None and not result.is_special:
        rom_season, head_without_rom = extract_roman_or_english_season(head, is_tv_context=has_episode_marker)
        if rom_season is not None:
            result.season = rom_season
            head = head_without_rom

    # 先提取父目录季号与年份，用于保护「年份即片名」（如 `/1923 (2022)/Season 1/1923.S01E01.mkv`）
    from app.services.monitor_organize.identify_words import extract_parent_season_year

    parent_season, parent_year = extract_parent_season_year(parent_dir, directory_title)

    # BUG-R2-03 & Item 3.3：纯数字/年份片名保护（`1917.2019.1080p.mkv`、`1923.S01E01.2160p.mkv`）
    year_is_title = False
    year_matches = list(_RE_YEAR.finditer(head))
    if len(year_matches) >= 2:
        rel_ym = year_matches[-1]
        head = head[: rel_ym.start()]
    elif len(year_matches) == 1:
        rel_ym = year_matches[0]
        before_year = head[: rel_ym.start()].strip(" ._-")
        after_year = head[rel_ym.end() :].strip(" ._-")
        if not before_year and not after_year and (se_marker is not None or (parent_year is not None and parent_year != int(rel_ym.group(1)))):
            # 整个标题段就是 4 位年份（如《1923》《1883》《1917》），保留作片名，绝不吃空！
            year_is_title = True
        else:
            head = before_year if before_year else (head[: rel_ym.start()] + " " + head[rel_ym.end() :])

    tokens = _clean_tokens(_tokenize(head))
    # 孤立的「上/中/下」绝不当片名（如 `上 2026.11.15.mkv` 剥完日期后残余）
    tokens = [t for t in tokens if t not in ("上", "中", "下", "上集", "中集", "下集", "上期", "下期")]
    title, alt_title = _split_languages(tokens)

    # 6. 年份：整串里找（去掉综艺期数那种 8 位数字）；缺省时从多级父目录继承年份与季号
    year_source = _RE_VARIETY_PERIOD_DATE.sub(" ", work)
    year_match = None
    for candidate in _RE_YEAR.finditer(year_source):
        if year_is_title and candidate.group(1) == title and parent_year is not None and parent_year != int(candidate.group(1)):
            continue
        year_match = candidate
    if year_match:
        result.year = int(year_match.group(1))

    if result.year is None and parent_year is not None:
        result.year = parent_year
    if result.season is None and parent_season is not None and not result.is_extra and not result.is_special:
        result.season = parent_season

    # 7. 类型判定（R2-99 分片词保留后判电影；R2-101 无年份用画质/片源词兜底判 movie）
    has_quality_hint = bool(result.screen_size or _RE_MOVIE_QUALITY_HINT.search(base))
    if result.is_extra:
        result.episode = None
        result.season = None
        result.has_explicit_episode = False
        result.media_type = None
    elif result.is_special or result.episode is not None or result.is_pack or result.is_variety or parent_season is not None:
        result.media_type = "tv"
    elif result.year is not None:
        result.media_type = "movie"
    elif title and (has_quality_hint or result.is_split):
        result.media_type = "movie"

    # 8. 标题：作品目录名优先，目录名也没有时退回「父目录 / 任务名」继承
    file_derived_title = title
    dir_title = work_title_from_parent(directory_title) if directory_title else ""
    if dir_title:
        title = dir_title
        result.title_from = "dir"
        if (
            not alt_title
            and file_derived_title
            and _normalize_for_compare(file_derived_title) != _normalize_for_compare(dir_title)
            and not _is_residue_title(file_derived_title)
            and not is_structural_or_library_dir(file_derived_title)
        ):
            alt_title = file_derived_title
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

    # 9. R2-98 & Item 5.3: 双向日期+分段/版本词综艺（`11.26上.mp4`、`抢鲜版_下集_11月15日.mp4`、`1115(下).mkv`）
    #    绝不把 4 位 MMDD 拼进 episode（避免命名成 S01E1126），仅记录 date_period 供 TMDB air_date 或 slot 槽位使用。
    is_date_variety_signal = bool(
        _RE_DATE_PREFIX.match(base) or result.part or result.version_tag
    )
    if (
        not result.is_extra
        and date_period is not None
        and result.episode is None
        and result.media_type != "movie"
        and is_date_variety_signal
    ):
        result.date_period = date_period
        result.is_variety = True
        result.media_type = "tv"
        if date_period >= 10000:
            result.period_no = date_period
        else:
            result.episode = None

    # R2-98 & Item 3.1: 非 8 位日期、非显式 SxxExx/动画横杠/EP 集号的异常大集号（>500）置空；
    # 显式动画绝对集号（如 `One Piece - 1102`、`EP1102`）允许到 9999（仍排除年份与分辨率）
    has_explicit_long_ep = bool(
        se_marker
        or explicit_ep_from_anime
        or any(m[2] == "episode" and _RE_EPISODE_ONLY.search(work[m[0]:m[1]]) for m in markers)
        or any(m[2] == "episode" and _RE_EPISODE_CN.search(work[m[0]:m[1]]) for m in markers)
    )
    if (
        result.episode is not None
        and result.episode > 500
        and len(str(result.episode)) != 8
        and not has_explicit_long_ep
    ):
        result.episode = None
        result.has_explicit_episode = False

    result.cleaned_name = " ".join(_clean_tokens(_tokenize(head))) or title or ""
    if result.is_extra:
        result.reason = "检测到预告/花絮/制作特辑，已排除正片入库（需人工确认）"
    elif result.is_special:
        result.reason = f"剧集特别篇（{result.special_tag or 'Special'}，归入 Season 00）"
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
    raw_dir = _rescue_obfuscated_bracket_title(str(dir_name or ""))
    raw_dir, _ = clean_anti_censorship_text(raw_dir)
    # 同步剥离发布组尾缀（如 .H.265-HiveWeb / .WEB-DL-Group），防止泄漏进目录标题
    text = _RE_RELEASE_GROUP_SUFFIX.sub(" ", raw_dir)
    text = _strip_brackets(text)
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
    # 若路径末尾为防和谐谐音/符号拆段目录（如 `厚毁/油期-` → `厚毁油期`、`庆-鱼-年` → `庆鱼年`），优先返回完整拼合串
    homophone_combined = extract_homophone_dir_hint(parent_rel, skip_names=skip)
    if homophone_combined:
        return homophone_combined
    def _extract_dir_candidate(raw_seg: str) -> tuple[str, bool, bool]:
        """解析单个目录段 -> (清洗后作品名, 是否可继续上爬, 是否遇到分类/库目录须立即终止)。"""
        rescued_raw = _rescue_obfuscated_bracket_title(raw_seg)
        cleaned_raw, _ = clean_anti_censorship_text(rescued_raw)
        decorated = _RE_DIR_DECORATION.sub(" ", cleaned_raw)
        decorated_clean = re.sub(r"\s+", " ", decorated).strip(" ._-")
        if (
            _STRUCTURAL_DIR_RE.match(raw_seg)
            or _STRUCTURAL_SEASON_PREFIX_RE.match(raw_seg)
            or (decorated_clean and (_STRUCTURAL_DIR_RE.match(decorated_clean) or _STRUCTURAL_SEASON_PREFIX_RE.match(decorated_clean)))
        ):
            return "", True, False
        decorated_no_ch = _RE_AUDIO_CHANNEL_RESIDUE.sub(" ", decorated)
        cand_name = parse_dir_title(decorated_no_ch)
        cand_name = strip_leading_platform_prefix(strip_collection_dir_suffix(cand_name))
        cand_name = re.sub(r"\s+", " ", cand_name).strip(" ._-")
        if not cand_name or _is_residue_title(cand_name):
            raw_clean = decorated_clean.lower()
            if raw_seg.lower() in skip or raw_clean in skip:
                return "", False, True
            return "", True, False
        if _STRUCTURAL_DIR_RE.match(cand_name) or _STRUCTURAL_SEASON_PREFIX_RE.match(cand_name):
            return "", True, False
        if cand_name.lower() in skip or raw_seg.lower() in skip:
            return "", False, True
        if cand_name.isdigit():
            return "", True, False
        return cand_name, False, False

    while parts:
        raw = parts.pop().strip()
        name, should_continue, should_stop = _extract_dir_candidate(raw)
        if should_stop:
            return ""
        if should_continue or not name:
            continue
        # 若最里层是「片名+季号压制包目录」（如 `斗破苍穹 (2017)/Fights.Break.Sphere.S01.2160p.WEB-DL.H.265-HiveWeb`），
        # 且紧邻上一级目录是干净的独立作品目录（非库/分类层），优先继承外层作品目录名
        is_season_pack_dir = bool(_RE_SEASON_ONLY.search(raw) or _RE_SEASON_CN.search(raw))
        if is_season_pack_dir and parts:
            outer_raw = parts[-1].strip()
            outer_name, outer_cont, outer_stop = _extract_dir_candidate(outer_raw)
            if outer_name and not outer_cont and not outer_stop:
                return outer_name
        return name
    return ""


def _normalize_for_compare(text: str) -> str:
    return re.sub(r"[\s\-_:：,.·'\"!?！？()（）\[\]【】]+", "", trad_to_simp(str(text or ""))).lower()


def _extract_candidate_titles(candidate: dict[str, Any]) -> list[str]:
    titles: list[str] = []
    for key in ("title", "name", "original_title", "original_name"):
        val = candidate.get(key)
        if val:
            titles.append(str(val))
    alt_raw = candidate.get("alternative_titles")
    if isinstance(alt_raw, list):
        for item in alt_raw:
            if isinstance(item, dict) and item.get("title"):
                titles.append(str(item["title"]))
            elif isinstance(item, str) and item.strip():
                titles.append(item.strip())
    elif isinstance(alt_raw, dict):
        for sub_key in ("titles", "results"):
            sub = alt_raw.get(sub_key)
            if isinstance(sub, list):
                for item in sub:
                    if isinstance(item, dict) and item.get("title"):
                        titles.append(str(item["title"]))
    trans_raw = candidate.get("translations")
    if isinstance(trans_raw, dict):
        for tr in trans_raw.get("translations") or []:
            if not isinstance(tr, dict):
                continue
            tr_data = tr.get("data")
            if isinstance(tr_data, dict):
                for tk in ("title", "name"):
                    tv = str(tr_data.get(tk) or "").strip()
                    if tv:
                        titles.append(tv)
    return titles


def _score_candidate(candidate: dict[str, Any], *, title: str, alt_title: str, year: int | None, media_type: str | None) -> float:
    """给 TMDB 候选打分：精确标题为主（支持繁简归一与 TMDB alternative_titles），年份与类型做加权。"""
    titles = _extract_candidate_titles(candidate)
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
    for raw in _extract_candidate_titles(candidate):
        norm = _normalize_for_compare(raw or "")
        if norm and norm in wanted:
            return True
    return False


def _expand_bilingual_queries(title: str, alt_title: str) -> list[str]:
    """R2-29 + v2.39.11: 拆分双语标题并补入繁转简查询词（如 `進擊的巨人` → `进击的巨人`）供二次检索。"""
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
        simp = trad_to_simp(text)
        if simp and simp != text:
            _add(simp)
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
        # 冒号副标题降级：如 `侏罗纪世界3：统治霸权` → 补查 `侏罗纪世界3` / `统治霸权`；`暗夜博士：莫比亚斯` → `莫比亚斯`
        if ":" in outer or "：" in outer:
            colon_parts = [p.strip() for p in re.split(r"[:：]", outer, maxsplit=1)]
            if len(colon_parts) == 2:
                head_p, tail_p = colon_parts
                if len(head_p) >= 2:
                    _add(head_p)
                    head_simp = trad_to_simp(head_p)
                    if head_simp and head_simp != head_p:
                        _add(head_simp)
                if len(tail_p) >= 2:
                    _add(tail_p)
                    tail_simp = trad_to_simp(tail_p)
                    if tail_simp and tail_simp != tail_p:
                        _add(tail_simp)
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


def _fetch_details_with_status(
    db: Session, *, media_type: str, tmdb_id: int
) -> tuple[bool, dict[str, Any] | None, bool]:
    """返回 `(configured, details, had_error)`，区分 TMDB 未配置、上游异常/刷新忙与明确 404 不存在。"""
    try:
        configured, details, _uw, _ew, row = get_tmdb_detail_cached(
            db, media_type=media_type, tmdb_id=tmdb_id  # type: ignore[arg-type]
        )
    except Exception as exc:
        logger.warning("TMDB 详情失败 %s:%s -> %s", media_type, tmdb_id, exc)
        return True, None, True
    status, err_msg, _exc = classify_tmdb_detail_result(bool(configured), details, row)
    if status == "unconfigured":
        return False, None, False
    if status == "ok":
        return True, (details if isinstance(details, dict) and details else None), False
    if status in ("upstream_error", "busy"):
        logger.warning("TMDB 详情异常/忙 %s:%s status=%s err=%s", media_type, tmdb_id, status, err_msg)
        return True, None, True
    return True, None, False


def _fetch_details(db: Session, *, media_type: str, tmdb_id: int) -> dict[str, Any] | None:
    _configured, details, _had_error = _fetch_details_with_status(db, media_type=media_type, tmdb_id=tmdb_id)
    return details


def _parse_positive_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw in (None, "", "null", "None"):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    text = str(raw).strip()
    if not text or not (text.isascii() and text.isdigit()):
        return None
    val = int(text)
    return val if val > 0 else None


def _fetch_details_with_aliases(db: Session, *, media_type: str, tmdb_id: int) -> dict[str, Any] | None:
    """获取含 alternative_titles / translations 的轻量 TMDB 详情（首次 404/空直接返回，绝不发二次 force_refresh 或放大全季请求）。"""
    if get_tmdb_detail_cached is _DEFAULT_GET_TMDB_DETAIL_CACHED:
        try:
            return fetch_tmdb_detail_lightweight(db, media_type=media_type, tmdb_id=int(tmdb_id))  # type: ignore[arg-type]
        except Exception as exc:
            logger.debug("TMDB 轻量别名详情获取跳过 %s:%s -> %s", media_type, tmdb_id, exc)
            return None
    details = _fetch_details(db, media_type=media_type, tmdb_id=tmdb_id)
    if details is None:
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


def _clean_special_subtitle_for_match(file_name: str, show_title: str = "") -> str:
    """剥离片名、扩展名、画质/编码噪声与日期，仅保留特别篇子标题用于与 TMDB Season 0 比对。"""
    stem = os.path.splitext(str(file_name or "").strip())[0]
    if not stem:
        return ""
    s = stem
    if show_title:
        st_clean = str(show_title).strip()
        if st_clean and len(st_clean) >= 2:
            s = re.sub(re.escape(st_clean), " ", s, flags=re.I)
    # 剥离常见日期、SxxExx、分辨率、编码、帧率、音轨、压制组标签
    s = re.sub(r"(?:19|20)\d{2}[.\-_年]?\d{1,2}[.\-_月]?\d{1,2}日?", " ", s)
    s = re.sub(r"\bS\d{1,2}E\d{1,4}\b", " ", s, flags=re.I)
    s = re.sub(
        r"\b(?:2160p|1080p|720p|480p|4K|8K|HDR\d*|DV|DoVi|HLG|60fps|120fps|WEB-?DL|WEBRip|BluRay|BDRip|REMUX|H\.?26[45]|x26[45]|HEVC|AVC|AAC|AC3|DTS|FLAC|Atmos|10bit|8bit|HQ|EDR)\b",
        " ",
        s,
        flags=re.I,
    )
    # 剥离仅表达「特别篇/OVA/SP」本身的通用词，保留真实副标题（若剥空则退回保留关键词）
    s_norm = re.sub(r"[\s._\-\[\]()（）【】「」『』:：/\\]+", "", s).strip().lower()
    return s_norm


def match_tmdb_special_episode(
    seasons_full: list[dict[str, Any]] | None,
    *,
    file_name: str,
    show_title: str = "",
    air_date: Any = None,
    short_mmdd: tuple[int, int] | None = None,
    explicit_sp_ep: int | None = None,
) -> dict[str, Any] | None:
    """v2.41.4 Item 2: 三级反查 TMDB Season 0（特别篇官方剧集表）。

    1) 首播日期精确匹配（air_date 或唯一 short_mmdd）；
    2) 子标题高相似度匹配（SequenceMatcher >= 0.72，防短词误配成 S00E131）；
    3) 未收录时返回安全避冲突集号（避开 TMDB Season 0 已有集号，防撞号）。
    """
    if not isinstance(seasons_full, list) or not seasons_full:
        return None
    s0 = None
    for sec in seasons_full:
        if isinstance(sec, dict):
            raw_sn = sec.get("season_number")
            if raw_sn is not None and not isinstance(raw_sn, bool) and str(raw_sn).strip().lstrip("-").isdigit():
                if int(raw_sn) == 0:
                    s0 = sec
                    break
    if not isinstance(s0, dict):
        return None
    episodes = [ep for ep in (s0.get("episodes") or []) if isinstance(ep, dict)]
    if not episodes:
        return None

    existing_ep_nums: set[int] = set()
    for ep in episodes:
        raw_en = ep.get("episode_number")
        if raw_en is not None and not isinstance(raw_en, bool) and str(raw_en).strip().isdigit():
            en = int(raw_en)
            if en > 0:
                existing_ep_nums.add(en)

    # 1) 首播日期精确匹配
    if air_date is not None:
        air_str = air_date.strftime("%Y-%m-%d") if hasattr(air_date, "strftime") else str(air_date).strip()
        date_hits = [ep for ep in episodes if str(ep.get("air_date") or "").strip() == air_str]
        if len(date_hits) == 1:
            return {
                "season": 0,
                "episode": int(date_hits[0]["episode_number"]),
                "name": str(date_hits[0].get("name") or ""),
                "match_source": "tmdb_s00_air_date",
            }
        if len(date_hits) > 1:
            # 同日多集（如先导片上/下）：先在同日候选中做标题优选
            episodes_for_title = date_hits
        else:
            episodes_for_title = episodes
    elif short_mmdd is not None:
        mm, dd = short_mmdd
        suffix = f"-{mm:02d}-{dd:02d}"
        mmdd_hits = [ep for ep in episodes if str(ep.get("air_date") or "").strip().endswith(suffix)]
        if len(mmdd_hits) == 1:
            return {
                "season": 0,
                "episode": int(mmdd_hits[0]["episode_number"]),
                "name": str(mmdd_hits[0].get("name") or ""),
                "match_source": "tmdb_s00_air_date",
            }
        episodes_for_title = mmdd_hits if len(mmdd_hits) > 1 else episodes
    else:
        episodes_for_title = episodes

    # 2) 子标题高相似度匹配（>= 0.72）
    cand_sub = _clean_special_subtitle_for_match(file_name, show_title=show_title)
    if cand_sub and len(cand_sub) >= 2:
        from difflib import SequenceMatcher

        scored: list[tuple[float, dict[str, Any]]] = []
        for ep in episodes_for_title:
            ep_name_raw = str(ep.get("name") or "").strip()
            ep_norm = re.sub(r"[\s._\-\[\]()（）【】「」『』:：/\\]+", "", ep_name_raw).strip().lower()
            if not ep_norm:
                continue
            ratio = SequenceMatcher(None, cand_sub, ep_norm).ratio()
            # 包含加权：仅当较短串 >= 4 字符且占较长串 >= 60% 时给高分，避免短词误配
            shorter, longer = (cand_sub, ep_norm) if len(cand_sub) <= len(ep_norm) else (ep_norm, cand_sub)
            if len(shorter) >= 4 and shorter in longer and (len(shorter) / max(len(longer), 1)) >= 0.60:
                ratio = max(ratio, 0.85)
            scored.append((ratio, ep))
        scored.sort(key=lambda x: x[0], reverse=True)
        if scored and scored[0][0] >= 0.72:
            best_score, best_ep = scored[0]
            second_score = scored[1][0] if len(scored) > 1 else 0.0
            if best_score >= 0.85 or (best_score - second_score) >= 0.08:
                return {
                    "season": 0,
                    "episode": int(best_ep["episode_number"]),
                    "name": str(best_ep.get("name") or ""),
                    "match_source": f"tmdb_s00_title({best_score:.2f})",
                }

    # 3) TMDB Season 0 未收录该特别篇：若文件名没有显式指定 SPxx 集号，返回安全顺延集号（避开 TMDB 已有集号防撞号）
    if explicit_sp_ep is None and existing_ep_nums:
        safe_next = max(existing_ep_nums) + 1
        return {
            "season": 0,
            "episode": safe_next,
            "name": "",
            "match_source": "tmdb_s00_safe_fallback",
        }
    return None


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
    prefetched_details: dict[tuple[str, int], dict[str, Any]] = {}

    # 异语别名核验兜底：如搜 `暗夜博士：莫比亚斯 (2022)` 时 TMDB 返回英文主标题 `Morbius (2022)`，
    # 对年份匹配的 Top 1-2 候选拉取含 alternative_titles/translations 的详情重算分数，杜绝中英异语误杀
    if best_score < 0.75 and scored:
        alias_targets: list[int] = []
        if parse.year is not None:
            for idx_s, (_sc, cand_item) in enumerate(scored):
                cy = _candidate_year(cand_item)
                if cy is not None and abs(cy - parse.year) <= 1:
                    alias_targets.append(idx_s)
                    if len(alias_targets) >= 2:
                        break
        if not alias_targets and len(scored) <= 3:
            alias_targets = list(range(min(2, len(scored))))
        if alias_targets:
            updated_scored = list(scored)
            any_enriched = False
            for idx_s in alias_targets:
                _sc, cand_item = updated_scored[idx_s]
                cid_raw = cand_item.get("id")
                cmt = str(cand_item.get("media_type") or parse.media_type or (media_type_hint if media_type_hint in ("movie", "tv") else ""))
                if not cid_raw or cmt not in ("movie", "tv"):
                    continue
                try:
                    cid_int = int(cid_raw)
                except (TypeError, ValueError) as exc:
                    logger.debug("TMDB 别名核验跳过非法候选 ID cid=%r err=%s", cid_raw, exc)
                    continue
                det = _fetch_details_with_aliases(db, media_type=cmt, tmdb_id=cid_int)
                if not isinstance(det, dict):
                    continue
                prefetched_details[(cmt, cid_int)] = det
                enriched = dict(cand_item)
                if det.get("alternative_titles") is not None:
                    enriched["alternative_titles"] = det.get("alternative_titles")
                if det.get("translations") is not None:
                    enriched["translations"] = det.get("translations")
                new_sc = _score_candidate(
                    enriched,
                    title=parse.title,
                    alt_title=parse.alt_title,
                    year=parse.year,
                    media_type=parse.media_type,
                )
                if new_sc > _sc:
                    updated_scored[idx_s] = (new_sc, enriched)
                    any_enriched = True
            if any_enriched:
                updated_scored.sort(key=lambda pair: pair[0], reverse=True)
                scored = updated_scored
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

    details = prefetched_details.get((media_type, int(tmdb_id))) or _fetch_details(
        db, media_type=media_type, tmdb_id=int(tmdb_id)
    )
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
    any_configured = False
    had_error = False
    if db is not None:
        for mt in order:
            configured, fetched, err = _fetch_details_with_status(db, media_type=mt, tmdb_id=int(tmdb_id))
            if configured:
                any_configured = True
            if err:
                had_error = True
            if isinstance(fetched, dict) and fetched:
                details = fetched
                chosen_mt = mt
                break
        # v2.58.1: 当 TMDB 已配置且 movie/tv 均明确返回 404（非网络异常）时，说明目录/NFO 携带的
        # TMDB ID 已被删除或失效，放弃硬锁并回退到常规片名+年份检索，避免卡死 404 失败。
        if details is None and any_configured and not had_error:
            stale_note = f"{reason_label or f'TMDB:{int(tmdb_id)}'} 在 TMDB 无效或已删除，已回退按片名重搜"
            result.reason = "；".join(filter(None, (result.reason, stale_note)))
            return False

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


def prepare_ai_stage_inputs(
    result: IdentifyResult,
    *,
    parent_dir: str,
) -> tuple[str, str, list[dict[str, Any]]]:
    """纯内存构造 AI 兜底请求上下文（零 DB 依赖），返回 `(homophone_hint, ai_parent, ai_candidates)`。"""
    homophone_hint = extract_homophone_dir_hint(parent_dir, skip_names=_LIBRARY_DIR_NAMES)
    ai_parent = f"{parent_dir}（去符号合并为完整谐音词：{homophone_hint}）" if homophone_hint else parent_dir
    # 防噪声误导：当目录触发谐音合并提示且 TMDB 阶未命中时，不喂入无关低分候选（如「油期」误搜出「同期酱」），
    # 让 AI 专心按完整中文读音反推真实片名，再由程序拿反推正名去 TMDB 二次精确核验
    ai_candidates = [] if (homophone_hint and result.stage != "tmdb") else result.candidates
    return homophone_hint, ai_parent, ai_candidates


def apply_ai_result_with_tmdb(
    db: Session | None,
    result: IdentifyResult,
    *,
    ai_result: dict[str, Any] | None,
    config: ai_provider.AIConfig,
    homophone_hint: str = "",
    input_candidates: list[dict[str, Any]] | None = None,
) -> None:
    """将 AI 返回结果与 TMDB 二次检索/别名核验合并写入 `IdentifyResult`（供 `_apply_ai_stage` 与 `ai_assist` 共享）。"""
    if not ai_result:
        result.reason = (result.reason + "；" if result.reason else "") + "AI 未给出可信结果"
        return

    media_type = ai_result.get("media_type") or result.media_type
    raw_ai_tid = _parse_positive_int(ai_result.get("tmdb_id"))
    ai_title = str(ai_result.get("title") or "").strip()
    ai_year = _parse_positive_int(ai_result.get("year"))
    details: dict[str, Any] | None = None

    # 防 AI 幻觉护栏：AI 直接输出的 tmdb_id 必须命中输入候选白名单，否则一律丢弃并强制走片名 TMDB 二次核验
    cand_pool = input_candidates if input_candidates is not None else result.candidates
    allowed_cand_ids: set[int] = set()
    for c in cand_pool or ():
        if not isinstance(c, dict):
            continue
        cid_ok = _parse_positive_int(c.get("id") if c.get("id") is not None else c.get("tmdb_id"))
        if cid_ok is not None:
            allowed_cand_ids.add(cid_ok)

    tmdb_id: int | None = None
    if raw_ai_tid is not None:
        if raw_ai_tid in allowed_cand_ids:
            tmdb_id = raw_ai_tid
        else:
            logger.info(
                "AI 直出 tmdb_id=%s 不在输入候选白名单内（size=%d），已丢弃并回落片名 TMDB 二次核验",
                raw_ai_tid,
                len(allowed_cand_ids),
            )

    # Item 5.2 + Item 7.3 + v2.58.2 防 AI 幻觉护栏：AI 反推出片名或双语检索词但未给合法候选 tmdb_id 时，
    # 由程序拿 title + search_queries 去 TMDB 二次交叉核验（含异语别名核验），严禁 AI 凭空编造 tmdb_id
    ai_queries: list[str] = []
    for q_cand in [ai_title, *(ai_result.get("search_queries") or [])]:
        q_clean = str(q_cand or "").strip()
        if q_clean and q_clean not in ai_queries:
            ai_queries.append(q_clean)

    if not tmdb_id and ai_queries and db is not None:
        try:
            search_mt = media_type if media_type in ("movie", "tv") else "multi"
            all_ai_cands: list[dict[str, Any]] = []
            seen_ai_keys: set[tuple[str, str]] = set()
            for q_text in ai_queries[:3]:
                for q_year in ([str(ai_year), None] if ai_year else [None]):
                    ok_s, cands, _, _, _ = tmdb_search(db, q=q_text, search_type=search_mt, year=q_year)
                    if ok_s and cands:
                        for c in cands:
                            if not isinstance(c, dict):
                                continue
                            ck = (str(c.get("media_type") or search_mt), str(c.get("id") or ""))
                            if ck not in seen_ai_keys:
                                seen_ai_keys.add(ck)
                                all_ai_cands.append(c)
                        break
            if all_ai_cands:
                alt_ai_title = ai_queries[1] if len(ai_queries) >= 2 else ""
                scored_ai = [
                    (_score_candidate(c, title=ai_queries[0], alt_title=alt_ai_title, year=ai_year, media_type=media_type), c)
                    for c in all_ai_cands
                ]
                scored_ai.sort(key=lambda pair: pair[0], reverse=True)
                prefetched_ai_det: dict[tuple[str, int], dict[str, Any]] = {}
                # 异语候选（如 AI 给出中文正名「电锯人」而 TMDB 主标题为日文「チェンソーマン」且排在第 2/3 位）
                # 对前 3 名低分候选补充轻量别名表核验后重排，避免总集篇/同名异片挤占首位导致漏检
                if scored_ai[0][0] < 0.72:
                    updated_ai = list(scored_ai)
                    any_ai_enriched = False
                    for idx_s in range(min(3, len(updated_ai))):
                        cand_sc, cand_c = updated_ai[idx_s]
                        cid_int = _parse_positive_int(cand_c.get("id"))
                        cand_mt = str(cand_c.get("media_type") or media_type or "")
                        if cid_int is None or cand_mt not in ("movie", "tv"):
                            continue
                        det_alias = _fetch_details_with_aliases(db, media_type=cand_mt, tmdb_id=cid_int)
                        if not isinstance(det_alias, dict):
                            continue
                        prefetched_ai_det[(cand_mt, cid_int)] = det_alias
                        enriched = dict(cand_c)
                        if det_alias.get("alternative_titles") is not None:
                            enriched["alternative_titles"] = det_alias.get("alternative_titles")
                        if det_alias.get("translations") is not None:
                            enriched["translations"] = det_alias.get("translations")
                        new_sc = _score_candidate(
                            enriched,
                            title=ai_queries[0],
                            alt_title=alt_ai_title,
                            year=ai_year,
                            media_type=media_type,
                        )
                        if new_sc > cand_sc:
                            updated_ai[idx_s] = (new_sc, enriched)
                            any_ai_enriched = True
                    if any_ai_enriched:
                        updated_ai.sort(key=lambda pair: pair[0], reverse=True)
                        scored_ai = updated_ai
                result.candidates = [_to_candidate_brief(c) for _sc, c in scored_ai[:8]]
                top_score, best_c = scored_ai[0]
                best_y = _candidate_year(best_c)
                year_exact = bool(ai_year and best_y and int(ai_year) == int(best_y))
                # 仅在达阈值采纳候选后才写 tmdb_id 与 details，严禁被拒低分候选污染 result.title / result.details
                if top_score >= 0.72 or (top_score >= 0.65 and year_exact):
                    accepted_tid = _parse_positive_int(best_c.get("id"))
                    if accepted_tid is not None:
                        tmdb_id = accepted_tid
                        media_type = str(best_c.get("media_type") or media_type or "tv")
                        if media_type in ("movie", "tv"):
                            details = prefetched_ai_det.get((media_type, accepted_tid))
        except Exception as exc:
            logger.debug("AI 反推片名 TMDB 二次核验跳过 title=%r err=%s", ai_title, exc)

    if tmdb_id is not None and media_type in ("movie", "tv") and details is None and db is not None:
        details = _fetch_details(db, media_type=media_type, tmdb_id=int(tmdb_id))

    result.media_type = media_type
    result.tmdb_id = str(tmdb_id) if tmdb_id is not None else result.tmdb_id
    result.title = (details.get("title") or details.get("name") if details else None) or ai_title or result.title
    result.year = ai_year or result.year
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
    try:
        conf_val = float(ai_result.get("confidence") or result.confidence)
    except (TypeError, ValueError):
        conf_val = float(result.confidence or 0.0)
    if not (conf_val == conf_val and abs(conf_val) != float("inf")):
        conf_val = 0.0
    result.confidence = conf_val
    # 严守防幻觉护栏：若 AI 输出经 TMDB 核验仍无匹配 tmdb_id 且未达高置信，必须停在待确认
    result.needs_confirm = (result.confidence < config.min_confidence) or (not result.tmdb_id and bool(homophone_hint))
    if details:
        result.details = _details_to_classify(details)
    raw_ai_reason = ai_result.get("reason")
    ai_reason_txt = raw_ai_reason.strip() if isinstance(raw_ai_reason, str) else (str(raw_ai_reason).strip() if raw_ai_reason else "")
    result.reason = (result.reason + "；" if result.reason else "") + f"AI 命中 {result.title or ai_title} 置信度{result.confidence:.2f} {ai_reason_txt}".strip()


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

    homophone_hint, ai_parent, ai_candidates = prepare_ai_stage_inputs(result, parent_dir=parent_dir)
    ai_result = ai_provider.identify_with_ai(
        file_name=file_name,
        parent_dir=ai_parent,
        candidates=ai_candidates,
        config=config,
        sibling_names=sibling_names,
    )
    apply_ai_result_with_tmdb(
        db,
        result,
        ai_result=ai_result,
        config=config,
        homophone_hint=homophone_hint,
        input_candidates=ai_candidates,
    )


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
    local_nfo_dir: str = "",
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
        is_special=parse.is_special,
        special_tag=parse.special_tag,
        episode_fraction=parse.episode_fraction,
        edit_version=parse.edit_version,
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

    # 防线 1 / 2 强锁定 TMDB（显式 `{tmdb-ID}` > 同目录已有 `.nfo` `<tmdbid>` > 识别词 `tmdb_bind`），直接跳过模糊搜索与 AI
    nfo_tmdb_id: int | None = None
    if not explicit_tmdb_id and local_nfo_dir:
        stem_for_nfo = os.path.splitext(os.path.basename(str(file_name or "")))[0]
        nfo_tmdb_id = read_tmdbid_from_local_nfo(local_nfo_dir, stem=stem_for_nfo)
    locked_tmdb_id = explicit_tmdb_id or nfo_tmdb_id or words_outcome.bound_tmdb_id
    locked_mt = explicit_mtype or words_outcome.bound_media_type or (media_type_hint if media_type_hint in ("movie", "tv") else None)
    locked_applied = False
    if locked_tmdb_id:
        lock_label = (
            f"显式标记强锁 {explicit_tag}"
            if explicit_tmdb_id
            else (f"同目录 .nfo 复用 TMDB:{nfo_tmdb_id}" if nfo_tmdb_id else f"全局识别词强锁 TMDB:{locked_tmdb_id}")
        )
        locked_applied = _apply_locked_tmdb_id(
            db if use_tmdb else None,
            result,
            tmdb_id=int(locked_tmdb_id),
            media_type_hint=locked_mt,
            forced_season=words_outcome.bound_season,
            reason_label=lock_label,
        )
        if locked_applied:
            result.needs_confirm = bool(must_confirm and not result.episode)
    if not locked_applied:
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
            from app.extensions.runtime.guessit_fallback import match_tmdb_episode_from_seasons_full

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

    # v2.41.4 Item 2: 特别篇（Season 00）反查 TMDB Season 0 官方剧集表（日期精确 -> 标题高相似度 -> 避冲突顺延）
    if (
        db is not None
        and result.media_type == "tv"
        and (result.is_special or result.season == 0)
        and result.tmdb_id
        and str(result.tmdb_id).isdigit()
        and not _RE_SEASON_EPISODE.search(str(file_name or ""))
    ):
        try:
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
                explicit_sp = parse.episode if (parse.has_explicit_episode and parse.episode is not None and parse.episode > 1) else None
                sp_match = match_tmdb_special_episode(
                    seasons_full,
                    file_name=str(file_name or ""),
                    show_title=str(result.title or ""),
                    air_date=air_dt,
                    short_mmdd=short_mmdd,
                    explicit_sp_ep=explicit_sp,
                )
                if sp_match is not None:
                    result.season = 0
                    result.episode = int(sp_match["episode"])
                    result.has_explicit_episode = True
                    src_tag = str(sp_match.get("match_source") or "tmdb_s00")
                    ep_title_hint = f"《{sp_match['name']}》" if sp_match.get("name") else ""
                    result.reason = "；".join(
                        filter(
                            None,
                            (
                                result.reason,
                                f"TMDB 特别篇反查命中 S00E{result.episode:02d}{ep_title_hint}（{src_tag}）",
                            ),
                        )
                    )
        except Exception as exc:
            logger.debug("特别篇 TMDB Season 0 反查跳过（降级沿用规则集号）：%s", exc)

    # Item 3.1 + Item 8.2: 通用跨季绝对集号自动折算（如海贼王 E1102、国漫年番 E55/E128 超出当季集数时自动折算为 SxxEyy）
    if (
        db is not None
        and result.media_type == "tv"
        and not result.is_variety
        and not result.is_special
        and result.tmdb_id
        and str(result.tmdb_id).isdigit()
        and isinstance(result.episode, int)
        and result.episode > 1
        and len(str(result.episode)) != 8
        and not _RE_SEASON_EPISODE.search(str(file_name or ""))
    ):
        try:
            configured, detail, _uw, _ew, _row = get_tmdb_detail_cached(
                db,
                media_type="tv",
                tmdb_id=int(result.tmdb_id),
            )
            seasons_full = detail.get("seasons_full") if (configured and isinstance(detail, dict)) else None
            converted = convert_absolute_episode_via_seasons(
                seasons_full,
                int(result.episode),
                current_season=result.season,
            )
            if converted is not None:
                orig_ep = int(result.episode)
                result.season, result.episode = converted
                result.reason = "；".join(
                    filter(
                        None,
                        (
                            result.reason,
                            f"绝对集号 E{orig_ep} 自动折算为 S{result.season:02d}E{result.episode:02d}",
                        ),
                    )
                )
        except Exception as exc:
            logger.debug("绝对集号跨季折算跳过：%s", exc)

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

    # v2.39.13: 剧集未提取到有效集号时禁止误标「可直接入库」，强制进待确认（防产出 S01E00 / S01E. 残缺文件名）
    if (
        result.media_type == "tv"
        and result.episode is None
        and not result.is_extra
    ):
        result.needs_confirm = True
        if "缺" not in (result.reason or ""):
            result.reason = "；".join(filter(None, (result.reason, "剧集缺少有效集号，需人工确认")))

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
    part = ""
    # 先在替换 version_tag 前抓一次紧贴「先导片上/加更上」的分段，避免替换掉「片/更」后丢失上下文
    pre_part_match = _RE_PART_TAG.search(work)
    if pre_part_match:
        part = next((g for g in pre_part_match.groups() if g), "")
        work = f"{work[:pre_part_match.start()]} {work[pre_part_match.end():]}"

    for tag in _VERSION_TAGS:
        if tag in work:
            version_tag = tag
            work = work.replace(tag, " ")
            break

    if not part:
        part_match = _RE_PART_TAG.search(work)
        if part_match:
            part = next((g for g in part_match.groups() if g), "")
            work = f"{work[:part_match.start()]} {work[part_match.end():]}"

    period_no: int | None = None
    date_period: int | None = None
    m_pd = _RE_VARIETY_PERIOD_DATE.search(work)
    if m_pd:
        val = int(m_pd.group(1))
        period_no = val
        date_period = val
    else:
        m_mmdd = _RE_VARIETY_PERIOD_MMDD.search(work)
        if m_mmdd:
            mm_v, dd_v = int(m_mmdd.group(1)), int(m_mmdd.group(2))
            if _is_valid_mmdd(mm_v, dd_v):
                date_period = mm_v * 100 + dd_v
        if date_period is None:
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


def suffix_tags(result: Any) -> list[str]:
    """综艺多版本 / 上下分段 / 剧集特别篇与同集剪辑版本落在文件名后缀上，防止同集撞名覆盖。"""
    tags: list[str] = []
    if getattr(result, "is_special", False) and getattr(result, "special_tag", ""):
        tags.append(str(getattr(result, "special_tag")))
    edit_ver = str(getattr(result, "edit_version", "") or "")
    if edit_ver and edit_ver not in tags:
        tags.append(edit_ver)
    ver_tag = str(getattr(result, "version_tag", "") or "")
    if ver_tag and ver_tag not in tags:
        tags.append(ver_tag)
    part_val = str(getattr(result, "part", "") or "")
    if part_val and part_val not in tags:
        tags.append(part_val)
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
        preview_ep = result.episode
        preview_slot = False
        if (
            result.media_type == "tv"
            and preview_ep is None
            and getattr(result, "date_period", None) is not None
        ):
            v_mode = episode_seq.VARIETY_EPISODE_MODE_PER_PERIOD
            if db is not None:
                try:
                    from app.services import system_settings as _sys_settings

                    v_mode = _sys_settings.get_variety_episode_mode(db)
                except Exception as exc:
                    logger.debug("identify_preview load variety_episode_mode failed: %s", exc)
            if v_mode == episode_seq.VARIETY_EPISODE_MODE_SLOT:
                slot_ep = episode_seq.compute_variety_slot_episode(
                    getattr(result, "period_no", None),
                    getattr(result, "date_period", None),
                    getattr(result, "part", "") or "",
                    getattr(result, "version_tag", "") or "",
                )
                if slot_ep:
                    preview_ep = slot_ep
                    preview_slot = True
            if preview_ep is None:
                preview_ep = int(getattr(result, "date_period"))
        plan = naming.build_name_plan(
            media_type=result.media_type,
            title=title,
            year=result.year,
            season=result.season,
            episode=preview_ep,
            ext=ext,
            tmdb_id=result.tmdb_id,
            templates=templates,
            suffix_tags=suffix_tags(result),
            period_no=getattr(result, "period_no", None),
            part=getattr(result, "part", "") or "",
            variant=getattr(result, "version_tag", "") or "",
            slot_episode=preview_slot,
            origin_name=str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1],
            magic_regex_map=magic_regex_map,
        )
        payload["folder_name"] = plan.folder_name
        payload["file_name"] = plan.file_name
        if preview_ep is not None and payload.get("episode") is None:
            payload["episode"] = preview_ep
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
