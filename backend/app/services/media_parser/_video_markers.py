"""常规影视通道的正则常量与日期/季集标记提取辅助（100% 无状态，预编译正则）。"""

from __future__ import annotations

from datetime import date as _date
import logging
import re

from app.services.media_parser.normalizers import parse_cn_number

logger = logging.getLogger(__name__)

RES_NUMBERS = frozenset({480, 576, 720, 1080, 2160, 4320})
RE_NUMERIC_TITLE = re.compile(r"^\d{1,2}-\d{1,2}-\d{1,2}(?=$|[\s._])")

# 小数版本号反向排除（流浪地球2.5.1 / EVA 3.0+1.01 / NieR Ver1.1a；每段限 1–2 位数字，绝不误吞 1917.2019.2160p）
RE_VERSION_DECIMAL = re.compile(
    r"(?<!\d)\d{1,2}\.\d{1,2}(?:\.\d{1,2}(?![A-Za-z0-9])|\+\d{1,2}(?:\.\d{1,2})?(?![A-Za-z0-9]))"
    r"|(?<![A-Za-z0-9])Ver\.?\s*\d{1,2}\.\d{1,2}[a-z]?(?![A-Za-z0-9])",
    re.I,
)
# 前置片名紧接单数字季号 `.集号`（庆余年2.01.4K.mp4 → S02E01，反向排除 2.5.1 小数版本但放行 .4K / .2160p）
RE_TITLE_SEASON_DOT_EP = re.compile(
    r"^([\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z\s]*?[\u4e00-\u9fffA-Za-z])([1-9])\.(\d{2,3})(?!\.\d+(?:$|[\s._\-\[【(（]))(?=$|[\s._\-\[【(（])"
)

RE_MULTI_SE = re.compile(
    r"(?<![A-Za-z0-9])[Ss](\d{1,2})[\s._\-]*[Ee](\d{1,4})(?:[\s._\-]*[Ee]|[\s]*[-~～–][\s]*[Ee]?)(\d{1,4})(?![\d])"
)
RE_MULTI_EP_ONLY = re.compile(
    r"(?<![A-Za-z0-9])(?:[Ee][Pp]?|EP)(\d{1,4})(?:[\s._\-]*[Ee][Pp]?|[\s]*[-~～–][\s]*[Ee]?[Pp]?)(\d{1,4})(?![\d])"
)
RE_MULTI_EP_CN = re.compile(r"(?:第\s*|(?<!\d))(\d{1,4})\s*[-~～–至到]\s*(\d{1,4})\s*[集话話]")
RE_SE = re.compile(r"(?<![A-Za-z0-9])[Ss](\d{1,2})[\s._\-]*[Ee][Pp]?(\d{1,6})(?![\d])")
RE_SE_ALT = re.compile(r"(?<![\d])(\d{1,2})x(\d{1,6})(?![\d])")
RE_COMPACT_S_DASH_E = re.compile(r"(?<![A-Za-z0-9])[Ss](\d{1,2})[\-_](\d{1,4})(?!\d)")
RE_COMPACT_CN_S_E = re.compile(r"第\s*([0-9一二两三四五六七八九十百]{1,4})\s*季[\s._\-]*0*(\d{1,4})(?=$|[\s._\-])")
RE_COMPACT_NUM_DASH_E = re.compile(r"^\s*(\d{1,2})[\-_](\d{1,3})(?=$|[\s._\-])")
RE_SEASON_ONLY = re.compile(r"(?<![A-Za-z0-9])[Ss](\d{1,2})(?![Ee\d])")
_RE_CJK = re.compile(r"[\u4e00-\u9fff]")
RE_EP_ONLY = re.compile(r"(?<![A-Za-z0-9])(?:[Ee][Pp][\s._\-]?|[Ee])(\d{1,4})(?![\d])")
RE_SEASON_CN = re.compile(r"第\s*([0-9]{1,2}|[一二两三四五六七八九十百]{1,4})\s*季")
RE_EP_CN = re.compile(r"第\s*([0-9]{1,4}|[一二两三四五六七八九十百千零〇]{1,7})\s*[集话話]")
RE_ANIME_DASH_EP = re.compile(r"(?<!\d)\s+[-–—]\s+(\d{1,4})(?![A-Za-z0-9])")
_RE_LONG_CN_EP = re.compile(r"(?<=[\u4e00-\u9fff])\s+([1-9]\d{3})\s*$")

RE_VARIETY_PERIOD_DATE = re.compile(r"第?\s*(\d{8})\s*期")
RE_VARIETY_PERIOD_MMDD = re.compile(r"(?<!\d)(?:第\s*)?(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])\s*期(?!\d)")
RE_VARIETY_EXTRA = re.compile(
    r"陪看记|名侦探俱乐部|超前营业|看片会|(?:陪看|后采)(?=第|版|篇|$|[^\u4e00-\u9fff])"
)
RE_VARIETY_PERIOD = re.compile(r"第\s*([0-9]{1,4}|[一二两三四五六七八九十百千零〇]{1,6})\s*(?:期|[案回](?=$|[上中下]|[^\u4e00-\u9fff]))")
RE_FULL_DATE = re.compile(r"(?<!\d)(20\d{2})[-._年](\d{1,2})[-._月](\d{1,2})日?(?!\d)")
RE_COMPACT_DATE8 = re.compile(r"(?<!\d)(?:第\s*)?(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)(?:\s*期)?")
RE_CN_MONTH_DAY = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日")
RE_COMPACT_MMDD4 = re.compile(r"(?<!\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)")
RE_UPDATE_DATE_ISO = re.compile(r"(?<!\d)\d{4}[-.]\d{1,2}[-.]\d{1,2}(?!\d)")
RE_MMDD = re.compile(r"(?<![A-Za-z0-9第\.])([0-9]{1,2})[.\-]([0-9]{1,2})(?![0-9A-Za-z集话話期])")
RE_DATE_PREFIX = re.compile(r"^\s*(?:[0-9]{4}[.\-_])?[0-9]{1,2}[.\-][0-9]{1,2}")
RE_SPACE_DATE_MMDD = re.compile(r"(?<=[\s_])(0?[1-9]|1[0-2])\.(0?[1-9]|[12]\d|3[01])(?=$|[\s._\-\[【(（])")


def is_valid_mmdd(month: int, day: int) -> bool:
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return False
    try:
        _date(2024, month, day)
        return True
    except ValueError as exc:
        logger.debug("ignore invalid mmdd (%s-%s): %s", month, day, exc)
        return False


_RE_MOVIE_RELEASE_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
# 音轨声道布局保护（DDP 5.1 / TrueHD 7.1 / AAC 2.1 / 5.1ch 等），杜绝误判为综艺月日 501/701/201
_RE_AUDIO_CHANNEL_AFTER_CODEC = re.compile(
    r"(?<![A-Za-z0-9])(?:DDP|DD\+|DD|E-?AC-?3|AC-?3|AAC|DTS(?:[-.\s]*HD)?(?:[-.\s]*(?:MA|HR|X))?|TrueHD|Atmos|L?PCM|FLAC|Opus|MP3|Audio|AV3A|DRA)[\s._\-]*([1-9]\.[01](?:\.[246])?)(?=$|[\s._\-\[【(（]|ch\b)",
    re.I,
)
_RE_AUDIO_CHANNEL_SUFFIX = re.compile(
    r"(?<![A-Za-z0-9])([1-9]\.[01](?:\.[246])?)\s*(?:ch|声道)(?![A-Za-z0-9])",
    re.I,
)
_RE_TECH_ZONE_ANCHOR = re.compile(
    r"(?<![A-Za-z0-9])(?:2160p|1080[pi]|720p|4K|8K|WEB[-.\s]?DL|WEBRip|BluRay|BDRip|REMUX|H\.?26[45]|HEVC|AVC|x26[45]|HDR(?:10\+?)?|DV|Dolby|10bit)(?![A-Za-z0-9])",
    re.I,
)
_RE_TRAILING_CHANNEL = re.compile(
    r"(?<=[\s._\-])([245679]\.[01](?:\.[246])?)(?=$|[\s._\-\[【(（])",
)


def extract_dates_and_strip(
    work: str,
    *,
    has_version_or_part: bool,
    is_variety_path: bool = False,
) -> tuple[str, int | None, tuple[int, int, int] | None, bool]:
    """提取完整日期/短月日并从工作串清理，同时保护小数版本号（2.5.1 / 3.0+1.01）。"""
    date_period: int | None = None
    full_date_span: tuple[int, int, int] | None = None
    has_space_mmdd = False

    m_full = RE_FULL_DATE.search(work)
    if m_full:
        fy, fm, fd = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
        if is_valid_mmdd(fm, fd):
            date_period = fy * 10000 + fm * 100 + fd
            full_date_span = (m_full.start(), m_full.end(), date_period)
    if date_period is None:
        m_c8 = RE_COMPACT_DATE8.search(work)
        if m_c8:
            fy, fm, fd = int(m_c8.group(1)), int(m_c8.group(2)), int(m_c8.group(3))
            if is_valid_mmdd(fm, fd):
                date_period = fy * 10000 + fm * 100 + fd
                full_date_span = (m_c8.start(), m_c8.end(), date_period)
    if date_period is None:
        m_cn = RE_CN_MONTH_DAY.search(work)
        if m_cn:
            mm, dd = int(m_cn.group(1)), int(m_cn.group(2))
            if is_valid_mmdd(mm, dd):
                date_period = mm * 100 + dd

    ver_spans = [m.span() for m in RE_VERSION_DECIMAL.finditer(work)]
    if numeric_title := RE_NUMERIC_TITLE.match(work):
        ver_spans.append(numeric_title.span())  # 9-1-1 的前两段不是月日
    for m_ac in _RE_AUDIO_CHANNEL_AFTER_CODEC.finditer(work):
        ver_spans.append(m_ac.span(1))
    for m_as in _RE_AUDIO_CHANNEL_SUFFIX.finditer(work):
        ver_spans.append(m_as.span(1))
    if not has_version_or_part and not is_variety_path and not RE_VARIETY_PERIOD.search(work) and "综艺" not in work:
        m_tech = _RE_TECH_ZONE_ANCHOR.search(work)
        if m_tech is not None:
            for m_ch in _RE_TRAILING_CHANNEL.finditer(work):
                if m_ch.start(1) >= m_tech.end():
                    ver_spans.append(m_ch.span(1))

    # M-1: 无期号/版本词、非综艺路径且后方紧随明确电影发行年（如 `EVA 1.11 (2007) 1080p.BluRay`）或
    # 文件名开头无前导片名 token 的小数片名（如 `2.22.2017.1080p.BluRay.x264`）时，纳入保护区防误判为综艺月日
    if not has_version_or_part and not is_variety_path and not RE_VARIETY_PERIOD.search(work):
        m_lead_dec = re.match(
            r"^\s*(\d\.\d{2})(?=[\s._\-]+(?:(?:19|20)\d{2}(?!\d)|(?:2160p|1080[pi]|720p|4K|8K|BluRay|Blu-?Ray|BDRip|REMUX|WEB[-.\s]?DL|WEBRip|UHD|IMAX|x26[45]|HEVC)))",
            work,
            re.I,
        )
        if m_lead_dec is not None:
            ver_spans.append(m_lead_dec.span(1))
        m_movie_yr = _RE_MOVIE_RELEASE_YEAR.search(work)
        if m_movie_yr is not None:
            for m_sp in RE_SPACE_DATE_MMDD.finditer(work):
                if m_sp.end() <= m_movie_yr.start():
                    ver_spans.append(m_sp.span())

    def _in_ver(pos: int, end: int) -> bool:
        return any(s <= pos and end <= e for s, e in ver_spans)

    if date_period is None:
        for m_sp in RE_SPACE_DATE_MMDD.finditer(work):
            if _in_ver(m_sp.start(), m_sp.end()):
                continue
            mm, dd = int(m_sp.group(1)), int(m_sp.group(2))
            if is_valid_mmdd(mm, dd):
                date_period = mm * 100 + dd
                has_space_mmdd = True
                work = f"{work[:m_sp.start()]} {work[m_sp.end():]}"
                break

    if date_period is None:
        for m_md in RE_MMDD.finditer(work):
            if _in_ver(m_md.start(), m_md.end()):
                continue
            mm, dd = int(m_md.group(1)), int(m_md.group(2))
            if is_valid_mmdd(mm, dd):
                date_period = mm * 100 + dd
                break

    if date_period is None and has_version_or_part and not RE_VARIETY_PERIOD_MMDD.search(work):
        m_cm4 = RE_COMPACT_MMDD4.search(work)
        if m_cm4:
            mm, dd = int(m_cm4.group(1)), int(m_cm4.group(2))
            val4 = mm * 100 + dd
            if is_valid_mmdd(mm, dd) and not (1900 <= val4 <= 2099) and val4 not in RES_NUMBERS:
                date_period = val4
                work = f"{work[:m_cm4.start()]} {work[m_cm4.end():]}"

    work = RE_CN_MONTH_DAY.sub(" ", work)
    work = RE_UPDATE_DATE_ISO.sub(" ", work)
    work = RE_FULL_DATE.sub(" ", work)
    work = RE_COMPACT_DATE8.sub(" ", work)
    if not ver_spans:
        work = RE_MMDD.sub(" ", work)
    else:
        pieces: list[str] = []
        cur = 0
        for m_md in RE_MMDD.finditer(work):
            if _in_ver(m_md.start(), m_md.end()):
                continue
            pieces.append(work[cur : m_md.start()])
            pieces.append(" ")
            cur = m_md.end()
        pieces.append(work[cur:])
        work = "".join(pieces)

    return work, date_period, full_date_span, has_space_mmdd


def collect_episode_markers(
    work: str,
    *,
    date_period: int | None,
    has_parent_context: bool,
    is_extra: bool,
    is_special: bool,
    version_tag: str,
) -> tuple[list[tuple[int, int, str, tuple[int, ...]]], int | None, bool, int | None, int | None, bool]:
    """收集季/集/期号标记并返回 `(markers, ep_end, is_variety, period_no, variety_date_ov, explicit_long_ep)`。"""
    markers: list[tuple[int, int, str, tuple[int, ...]]] = []
    ep_end: int | None = None
    is_variety = False
    period_no: int | None = None
    variety_date_ov: int | None = None
    explicit_long_ep = False

    for m in RE_MULTI_SE.finditer(work):
        s_v, a, b = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if b > a and (b - a) <= 200:
            ep_end, explicit_long_ep = b, True
            markers.append((m.start(), m.end(), "se", (s_v, a)))
    if ep_end is None:
        for pat in (RE_MULTI_EP_ONLY, RE_MULTI_EP_CN):
            for m in pat.finditer(work):
                a, b = int(m.group(1)), int(m.group(2))
                if b > a and (b - a) <= 200:
                    ep_end, explicit_long_ep = b, True
                    markers.append((m.start(), m.end(), "episode", (a,)))
            if ep_end is not None:
                break

    for pat in (RE_SE, RE_SE_ALT, RE_COMPACT_S_DASH_E):
        for m in pat.finditer(work):
            explicit_long_ep = True
            markers.append((m.start(), m.end(), "se", (int(m.group(1)), int(m.group(2)))))
    for m in RE_COMPACT_CN_S_E.finditer(work):
        sv = parse_cn_number(m.group(1))
        if sv is not None:
            explicit_long_ep = True
            markers.append((m.start(), m.end(), "se", (sv, int(m.group(2)))))
    if date_period is None and not any(x[2] == "se" for x in markers):
        m_num = RE_COMPACT_NUM_DASH_E.match(work)
        if m_num:
            sv, ev = int(m_num.group(1)), int(m_num.group(2))
            if 1 <= sv <= 20 and 1 <= ev <= 200:
                markers.append((m_num.start(), m_num.end(), "se", (sv, ev)))

    for m in RE_SEASON_CN.finditer(work):
        sv = parse_cn_number(m.group(1))
        if sv is not None and 0 <= sv <= 99:
            markers.append((m.start(), m.end(), "season", (sv,)))
    for m in RE_EP_CN.finditer(work):
        ev = parse_cn_number(m.group(1))
        if ev is not None and ev > 0:
            explicit_long_ep = True
            markers.append((m.start(), m.end(), "episode", (ev,)))

    m_vp_date = RE_VARIETY_PERIOD_DATE.search(work)
    m_vp_mmdd = None if m_vp_date else RE_VARIETY_PERIOD_MMDD.search(work)
    if m_vp_mmdd and not is_valid_mmdd(int(m_vp_mmdd.group(1)), int(m_vp_mmdd.group(2))):
        m_vp_mmdd = None
    if m_vp_date:
        is_variety = True
        period_no = int(m_vp_date.group(1))
        variety_date_ov = period_no
        markers.append((m_vp_date.start(), m_vp_date.end(), "variety", (period_no,)))
    elif m_vp_mmdd:
        is_variety = True
        variety_date_ov = int(m_vp_mmdd.group(1)) * 100 + int(m_vp_mmdd.group(2))
        markers.append((m_vp_mmdd.start(), m_vp_mmdd.end(), "variety", ()))
    elif (m_vp := RE_VARIETY_PERIOD.search(work)) is not None:
        pv = parse_cn_number(m_vp.group(1))
        if pv is not None:
            is_variety = True
            period_no = pv
            markers.append((m_vp.start(), m_vp.end(), "variety", (pv,)))
    elif version_tag == "先导片":
        if not any(x[2] == "se" and x[3][1] == 0 for x in markers):
            is_variety, period_no = True, 0

    if not any(x[2] == "se" for x in markers):
        for m in RE_SEASON_ONLY.finditer(work):
            if _RE_CJK.match(work, m.end()) and not work[:m.start()].strip():
                continue  # S1特警队
            markers.append((m.start(), m.end(), "season", (int(m.group(1)),)))
    for m in RE_EP_ONLY.finditer(work):
        explicit_long_ep = True
        markers.append((m.start(), m.end(), "episode", (int(m.group(1)),)))

    if not any(x[2] in ("se", "episode", "variety") for x in markers):
        for m in RE_ANIME_DASH_EP.finditer(work):
            ev = int(m.group(1))
            if (1900 <= ev <= 2099) or ev in RES_NUMBERS:
                continue
            explicit_long_ep = True
            markers.append((m.start(), m.end(), "episode", (ev,)))
            break

    if not any(x[2] in ("se", "episode", "variety") for x in markers) and not is_extra and not is_special:
        long_ep = _RE_LONG_CN_EP.search(work) if date_period is None else None
        if long_ep:
            ev = int(long_ep[1])
            if not 1900 <= ev <= 2099 and ev not in RES_NUMBERS:
                explicit_long_ep = True
                markers.append((long_ep.start(), long_ep.end(), "episode", (ev,)))
        elif m_pure := re.match(r"^\s*0*(\d{1,4})\s*$", work):
            ev = int(m_pure.group(1))
            if 1 <= ev <= 9999 and ev not in RES_NUMBERS and not (1900 <= ev <= 2099):
                markers.append((m_pure.start(), m_pure.end(), "episode", (ev,)))
        else:
            m_lead = re.match(r"^\s*0*(\d{1,3})\s*(—+|–+|-+|－+|―+|─+|━+|_+|·+|、+|：+|:+|\s+|\.|一)\s*(.+)$", work)
            if m_lead:
                ev, sep_tok, tail = int(m_lead.group(1)), m_lead.group(2), m_lead.group(3).strip()
                is_unit = bool(re.match(r"^(?:p|k|fps|bit|hz|mb|gb|tb|月|日|年)(?:\b|[\s._\-]|$)", tail, re.I))
                is_yr = bool(re.match(r"^(?:19|20)\d{2}(?:\b|[\s._\-]|$)", tail))
                is_yi_q = sep_tok == "一" and bool(
                    re.match(
                        r"^(?:个|次|天|年|月|日|季|集|期|部|万|千|百|亿|十|二|三|四|五|六|七|八|九|零|分|秒|点|折|倍|元|块|毛|斤|米|岁|代|步|层|楼|排|路|街|区|线)",
                        tail,
                    )
                )
                yi_ok = sep_tok != "一" or (not is_yi_q and (has_parent_context or len(tail) >= 2))
                # 守卫：无父目录上下文且形如 `007.No.Time.to.Die.2021` / `500.Days.of.Summer.2009` / `12.Angry.Men.1957` 的英文数字开头电影名
                is_en_movie_title = (
                    not has_parent_context
                    and bool(re.match(r"^[A-Za-z][A-Za-z'\-]+(?=[\s._\-])", tail))
                    and bool(re.search(r"[\s._\-](?:19|20)\d{2}(?=$|[\s._\-])", tail))
                )
                if yi_ok and not is_en_movie_title and 1 <= ev <= 999 and ev not in RES_NUMBERS and not is_unit and not is_yr:
                    if not re.match(r"^\d", tail) or (
                        sep_tok != "一" and re.match(r"^(?:2160p|1080p|720p|4k|uhd|hdr|dv|sdr|hevc|x265|x264)", tail, re.I)
                    ):
                        markers.append((m_lead.start(), m_lead.end(), "episode", (ev,)))

    return markers, ep_end, is_variety, period_no, variety_date_ov, explicit_long_ep
