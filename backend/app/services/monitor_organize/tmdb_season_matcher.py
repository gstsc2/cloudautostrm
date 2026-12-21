"""TMDB 全季与特别篇绝对集号精准匹配引擎（并入手工整理与库内重整）。

核心设计目标：
1. 不再盲信文件名里的「第N季」直接映射为 TMDB Season N（如《现在就出发》第4季先导片/加更/超前彩蛋实际属于 TMDB Season 0 特别篇）；
2. 对已带旧错号（如 S00E01..E24）的文件照常反查 TMDB 绝对集号（如 S00E131..E201），仅将原 SxxExx 视作弱信号；
3. 拉取 TMDB `seasons_full`（含 Season 0 与全部正片季），结合播出日期、规范标题相似度、特别篇/正片关键词、上下部与期号综合打分（0.0–1.0），
   低置信度（<0.80）或 Top1/Top2 分差 <0.05 明确标记 `needs_confirm`，绝不盲猜覆盖。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from difflib import SequenceMatcher
import logging
import os
import re
from typing import Any

from sqlalchemy.orm import Session

from app.services.monitor_organize import naming
from app.services.tmdb_cache import get_tmdb_detail_cached

logger = logging.getLogger(__name__)

DEFAULT_DATE_TOLERANCE_DAYS = 1
DEFAULT_CONFIDENCE_THRESHOLD = 0.80
AMBIGUITY_MARGIN = 0.05

_SPECIAL_KEYWORDS: tuple[str, ...] = (
    "超前彩蛋",
    "还有加更",
    "加更版",
    "先导片",
    "花絮特辑",
    "直播回放",
    "会员版",
    "纯享版",
    "超前企划",
    "超前营业",
    "抢先看",
    "特别篇",
    "未播",
    "先导",
    "加更",
    "彩蛋",
    "超前",
    "花絮",
    "特辑",
    "纯享",
    "直播",
    "直拍",
    "幕后",
    "采访",
    "番外",
    "衍生",
)

_CN_NUM_CHARS = r"[0-9一二两三四五六七八九十百零〇]{1,6}"
_REGULAR_HINTS_RE = re.compile(rf"(?:第\s*{_CN_NUM_CHARS}\s*[期集话話回](?:\s*[上中下])?|正片|完整版)")

_RE_SE = re.compile(r"(?<![A-Za-z0-9])S(?P<season>\d{1,2})E(?P<episode>\d{1,4})(?![A-Za-z0-9])", re.I)
_RE_DATE_SEP = re.compile(r"(?<!\d)(?P<y>19\d{2}|20\d{2})[-._年/](?P<m>\d{1,2})[-._月/](?P<d>\d{1,2})日?(?!\d)")
_RE_DATE_COMPACT = re.compile(r"(?<!\d)(?P<y>19\d{2}|20\d{2})(?P<m>0[1-9]|1[0-2])(?P<d>0[1-9]|[12]\d|3[01])(?!\d)")
_RE_CN_SEASON = re.compile(r"第\s*[0-9一二两三四五六七八九十百零〇]+\s*季")
_RE_PERIOD_NO = re.compile(rf"第\s*(?P<num>{_CN_NUM_CHARS})\s*[期集话話回]")
_RE_PART_EXPLICIT = re.compile(
    rf"(?:先导片?|第\s*{_CN_NUM_CHARS}\s*[期集话話回]|加更|彩蛋|特辑|正片|[\s._\-（(\[【])\s*([上中下])(?:集|篇|部|半)?(?:$|[\s._\-:：,，、—–|（(\[【）)\]】]|(?=\d{{3,4}}p))",
)
_RE_PART_TAIL = re.compile(rf"(?:先导片|第\s*{_CN_NUM_CHARS}\s*[期集话話回]|加更|彩蛋)([上中下])(?:$|[\s._\-:：,，、—–|（(\[【])")
_RE_QUALITY_TOKEN = re.compile(
    r"(?<![A-Za-z0-9])("
    r"2160p|4k|uhd|1080p|720p|480p|"
    r"120fps|60fps|50fps|30fps|24fps|"
    r"hdr10\+?|hdr|sdr|dv|dovi|dolby\.?vision|hlg|vivid|"
    r"web-?dl|webrip|bluray|remux|hq|hdtv|"
    r"h\.?265|h\.?264|x265|x264|hevc|avc|av1|10bit|8bit|"
    r"atmos|ddp(?:\d\.\d)?|aac|flac|dts(?:-?hd)?|truehd"
    r")(?![A-Za-z0-9])",
    re.I,
)
_RE_YEAR_PAREN = re.compile(r"[（(\[]\s*(?:19\d{2}|20\d{2})\s*[）)\]]")
_RE_NON_WORD = re.compile(r"[\s._\-—–·•/\\:：,，;；!！?？()（）\[\]【】《》<>\"'`~]+")


@dataclass
class ParsedMediaSignal:
    file_name: str
    ext: str
    air_date: date | None = None
    existing_season: int | None = None
    existing_episode: int | None = None
    period_no: int | None = None
    part: str = ""
    is_special_hint: bool = False
    is_regular_hint: bool = False
    quality: str = ""
    clean_title: str = ""
    raw_stem: str = ""


@dataclass
class TmdbEpisodeEntry:
    season_number: int
    episode_number: int
    name: str
    norm_name: str
    air_date: date | None
    air_date_str: str
    period_no: int | None
    part: str


@dataclass
class TmdbSeasonMatchResult:
    matched: bool
    season: int | None = None
    episode: int | None = None
    tmdb_title: str = ""
    tmdb_air_date: str = ""
    confidence: float = 0.0
    needs_confirm: bool = True
    status: str = "unmatched"  # matched | needs_confirm | unmatched
    reasons: list[str] = field(default_factory=list)
    parsed_date: str = ""
    existing_sxxexx: str = ""
    quality: str = ""


def _safe_date(y: int, m: int, d: int) -> date | None:
    if not (1900 <= int(y) <= 2100 and 1 <= int(m) <= 12 and 1 <= int(d) <= 31):
        return None
    try:
        return date(int(y), int(m), int(d))
    except ValueError as exc:
        logger.debug("tmdb_season_matcher invalid date y=%s m=%s d=%s: %s", y, m, d, exc)
        return None


def _parse_iso_date(raw: Any) -> date | None:
    text = str(raw or "").strip()
    if not text:
        return None
    m = _RE_DATE_SEP.search(text)
    if m:
        return _safe_date(int(m.group("y")), int(m.group("m")), int(m.group("d")))
    m2 = _RE_DATE_COMPACT.search(text)
    if m2:
        return _safe_date(int(m2.group("y")), int(m2.group("m")), int(m2.group("d")))
    return None


def _extract_part(text: str) -> str:
    """稳健提取 上/中/下 分部标签（避开「上下」「天下」「以下」等误判）。"""
    s = str(text or "")
    if not s:
        return ""
    # 明确分部模式：先导片上 / 第1期下 / 第1期上：标题 / 第1期上（纯享版） / .上. / (上) / - 上 / 结尾「上」
    m_explicit = _RE_PART_EXPLICIT.search(s)
    if m_explicit:
        return m_explicit.group(1)
    # 紧凑中文结尾或紧接全/半角冒号/左括号（如「第4季 先导片上」「第1期上：看见蔚蓝生机」「第1期上（纯享版）」）
    m_tail = _RE_PART_TAIL.search(s)
    if m_tail:
        return m_tail.group(1)
    return ""


def _normalize_title_text(raw: str, *, show_title: str = "") -> str:
    """规范化标题文本：剔除剧名、第N季、SxxExx、日期、画质与标点，保留核心语义词。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    if show_title:
        st = str(show_title).strip()
        if st:
            s = re.sub(re.escape(st), " ", s, flags=re.I)
    s = _RE_SE.sub(" ", s)
    s = _RE_DATE_SEP.sub(" ", s)
    s = _RE_DATE_COMPACT.sub(" ", s)
    s = _RE_YEAR_PAREN.sub(" ", s)
    s = _RE_CN_SEASON.sub(" ", s)
    s = _RE_QUALITY_TOKEN.sub(" ", s)
    # 去掉标点空格合并，便于中英文精准子串与序列比对
    s = _RE_NON_WORD.sub("", s).lower()
    return s


def _extract_quality_suffix(stem: str) -> str:
    """按出现顺序提取去重后的画质/帧率/HDR 标签，如 2160p.60fps。"""
    seen: set[str] = set()
    ordered: list[str] = []
    for m in _RE_QUALITY_TOKEN.finditer(stem):
        raw_tok = m.group(1).strip()
        norm_tok = raw_tok.lower()
        # 标准化常见大小写
        if norm_tok in ("4k", "uhd"):
            disp = "2160p" if "2160p" in seen else raw_tok.upper()
        elif norm_tok in ("hdr", "hdr10", "hdr10+", "sdr", "dv", "hlg", "hevc", "avc", "av1"):
            disp = raw_tok.upper()
        elif norm_tok.endswith("p") or norm_tok.endswith("fps"):
            disp = norm_tok
        else:
            disp = raw_tok
        key = disp.lower()
        if key not in seen:
            seen.add(key)
            ordered.append(disp)
    return ".".join(ordered)


def parse_filename_for_tmdb_match(
    file_name: str,
    *,
    show_title: str = "",
    parent_dir: str = "",
) -> ParsedMediaSignal:
    """解析单个视频文件名中的日期、旧 SxxExx、期号、上下部、特别篇线索、画质与净标题。"""
    base = os.path.basename(str(file_name or "").strip())
    stem, ext = os.path.splitext(base)
    if not ext:
        ext = ".mp4"

    # 日期：优先文件名，兜底父目录（绝不把 (2026) 当完整日期）
    air_dt = _parse_iso_date(stem)
    if air_dt is None and parent_dir:
        air_dt = _parse_iso_date(os.path.basename(str(parent_dir).rstrip("/\\")))

    existing_season: int | None = None
    existing_episode: int | None = None
    m_se = _RE_SE.search(stem)
    if m_se:
        existing_season = int(m_se.group("season"))
        existing_episode = int(m_se.group("episode"))

    period_no: int | None = None
    m_p = _RE_PERIOD_NO.search(stem)
    if m_p:
        from app.services.media_parser.normalizers import parse_cn_number

        period_no = parse_cn_number(m_p.group("num"))

    part = _extract_part(stem)
    is_special = any(kw in stem for kw in _SPECIAL_KEYWORDS)
    is_regular = (not is_special) and bool(_REGULAR_HINTS_RE.search(stem))
    quality = _extract_quality_suffix(stem)
    clean_title = _normalize_title_text(stem, show_title=show_title)

    return ParsedMediaSignal(
        file_name=base,
        ext=ext,
        air_date=air_dt,
        existing_season=existing_season,
        existing_episode=existing_episode,
        period_no=period_no,
        part=part,
        is_special_hint=is_special,
        is_regular_hint=is_regular,
        quality=quality,
        clean_title=clean_title,
        raw_stem=stem,
    )


class TmdbEpisodeIndex:
    """单部剧集全季（含 Season 0 特别篇）内存检索索引。"""

    def __init__(self, seasons_full: list[dict[str, Any]], *, show_title: str = "") -> None:
        self.show_title = str(show_title or "").strip()
        self.all_episodes: list[TmdbEpisodeEntry] = []
        self.by_date: dict[date, list[TmdbEpisodeEntry]] = {}
        self.by_season: dict[int, list[TmdbEpisodeEntry]] = {}
        self.season_ranges: dict[int, tuple[date, date]] = {}

        for s_obj in seasons_full or []:
            if not isinstance(s_obj, dict):
                continue
            raw_sn = s_obj.get("season_number")
            if raw_sn is None or isinstance(raw_sn, bool):
                continue
            raw_sn_str = str(raw_sn).strip()
            if not raw_sn_str.isdigit():
                continue
            sn = int(raw_sn_str)
            eps_raw = s_obj.get("episodes") if isinstance(s_obj.get("episodes"), list) else []
            s_dates: list[date] = []
            for ep_raw in eps_raw:
                if not isinstance(ep_raw, dict):
                    continue
                raw_eno = ep_raw.get("episode_number")
                if raw_eno is None or isinstance(raw_eno, bool):
                    continue
                raw_eno_str = str(raw_eno).strip()
                if not raw_eno_str.isdigit():
                    continue
                eno = int(raw_eno_str)
                if eno <= 0:
                    continue
                ep_name = str(ep_raw.get("name") or "").strip()
                air_str = str(ep_raw.get("air_date") or "").strip()
                air_dt = _parse_iso_date(air_str)
                m_p = _RE_PERIOD_NO.search(ep_name)
                if m_p:
                    from app.services.media_parser.normalizers import parse_cn_number

                    ep_period = parse_cn_number(m_p.group("num"))
                else:
                    ep_period = None
                entry = TmdbEpisodeEntry(
                    season_number=sn,
                    episode_number=eno,
                    name=ep_name,
                    norm_name=_normalize_title_text(ep_name, show_title=self.show_title),
                    air_date=air_dt,
                    air_date_str=air_dt.isoformat() if air_dt else air_str,
                    period_no=ep_period,
                    part=_extract_part(ep_name),
                )
                self.all_episodes.append(entry)
                self.by_season.setdefault(sn, []).append(entry)
                if air_dt is not None:
                    self.by_date.setdefault(air_dt, []).append(entry)
                    s_dates.append(air_dt)
            if s_dates:
                self.season_ranges[sn] = (min(s_dates), max(s_dates))
            else:
                s_air = _parse_iso_date(s_obj.get("air_date"))
                if s_air is not None:
                    self.season_ranges[sn] = (s_air, s_air)

    def max_episode_in_season(self, season_number: int) -> int:
        eps = self.by_season.get(int(season_number)) or []
        return max((e.episode_number for e in eps), default=0)


def _score_candidate(
    sig: ParsedMediaSignal,
    ep: TmdbEpisodeEntry,
    season_ranges: dict[int, tuple[date, date]],
) -> tuple[float, list[str]]:
    """按设计提案 §4.4 多信号打分模型计算单条候选置信度与可读原因列表。"""
    score = 0.0
    reasons: list[str] = []

    # 1. 日期信号
    if sig.air_date is not None and ep.air_date is not None:
        diff = abs((ep.air_date - sig.air_date).days)
        if diff == 0:
            score += 0.45
            reasons.append("日期精确命中")
        elif diff <= 1:
            score += 0.30
            reasons.append("日期±1天命中")
        elif diff <= 3:
            score += 0.15
            reasons.append(f"日期±{diff}天命中")
        else:
            # 日期落在该季播出区间外（含 14 天缓冲）→ 惩罚防跨季误判
            rng = season_ranges.get(ep.season_number)
            if rng is not None:
                lo, hi = rng
                if (lo - sig.air_date).days > 14 or (sig.air_date - hi).days > 14:
                    score -= 0.20

    # 2. 标题信号
    if sig.clean_title and ep.norm_name:
        if sig.clean_title == ep.norm_name:
            score += 0.35
            reasons.append("标题完全一致")
        elif (
            len(sig.clean_title) >= 2
            and len(ep.norm_name) >= 2
            and (sig.clean_title in ep.norm_name or ep.norm_name in sig.clean_title)
        ):
            score += 0.25
            reasons.append("标题包含命中")
        else:
            ratio = SequenceMatcher(None, sig.clean_title, ep.norm_name).ratio()
            if ratio >= 0.35:
                score += round(0.20 * ratio, 4)
                reasons.append(f"标题相似({int(round(ratio * 100))}%)")

    # 3. 现有 SxxExx 弱信号（防止旧错号带偏）
    if sig.existing_season is not None and sig.existing_episode is not None:
        if sig.existing_season == ep.season_number and sig.existing_episode == ep.episode_number:
            score += 0.20
            reasons.append("原季集号一致")
        elif sig.existing_season == ep.season_number and sig.existing_season == 0:
            # 历史 S00E01..E24 改号为 S00E131..E201 场景：同为特别篇但集号不同，不施加过重惩罚
            pass
        else:
            score -= 0.15

    # 4. 特别篇 / 正片关键词信号
    if sig.is_special_hint and ep.season_number == 0:
        score += 0.10
        reasons.append("特别篇关键词命中S00")
    elif sig.is_special_hint and ep.season_number > 0:
        score -= 0.10
    elif sig.is_regular_hint and ep.season_number > 0:
        score += 0.05
        reasons.append("正片关键词命中正片季")
    elif sig.is_regular_hint and ep.season_number == 0 and any(kw in ep.name for kw in _SPECIAL_KEYWORDS):
        score -= 0.08

    # 5. 期号辅助信号（第N期；无日期文件名凭精确期号作为主信号防漏召回）
    if sig.period_no is not None:
        if ep.period_no is not None and ep.period_no == sig.period_no:
            score += 0.50 if sig.air_date is None else 0.10
            reasons.append(f"期号一致(第{sig.period_no}期)")
        elif ep.period_no is not None and ep.period_no != sig.period_no:
            score -= 0.15
        elif ep.season_number > 0 and ep.episode_number == sig.period_no:
            score += 0.08
            reasons.append(f"集号一致(E{sig.period_no:02d})")

    # 6. 同日多部（上 / 中 / 下）区分信号
    if sig.part and ep.part:
        if sig.part == ep.part:
            score += 0.12
            reasons.append(f"分部一致({sig.part})")
        else:
            score -= 0.22

    # 7. 正片 4 信号强组合加成（日期精确命中 + 期号一致 + 分部一致 + 正片提示；S00 特别篇不加成）
    if (
        sig.air_date is not None
        and ep.air_date is not None
        and sig.air_date == ep.air_date
        and sig.period_no is not None
        and ep.period_no is not None
        and sig.period_no == ep.period_no
        and bool(sig.part)
        and bool(ep.part)
        and sig.part == ep.part
        and sig.is_regular_hint
        and ep.season_number > 0
    ):
        score += 0.10
        reasons.append("日期+期号+分部强信号加成")

    clamped = max(0.0, min(1.0, round(score, 4)))
    return clamped, reasons


def match_file_to_tmdb_episode(
    index: TmdbEpisodeIndex,
    file_name: str,
    *,
    parent_dir: str = "",
    date_tolerance_days: int = DEFAULT_DATE_TOLERANCE_DAYS,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> TmdbSeasonMatchResult:
    """将单个视频文件匹配到 TMDB 全季单集（含 Season 0 特别篇绝对集号）。"""
    sig = parse_filename_for_tmdb_match(file_name, show_title=index.show_title, parent_dir=parent_dir)
    parsed_date_str = sig.air_date.isoformat() if sig.air_date else ""
    existing_se = (
        f"S{sig.existing_season:02d}E{sig.existing_episode:02d}"
        if (sig.existing_season is not None and sig.existing_episode is not None)
        else ""
    )

    if not index.all_episodes:
        return TmdbSeasonMatchResult(
            matched=False,
            needs_confirm=True,
            status="unmatched",
            reasons=["TMDB 缺少全季分集数据"],
            parsed_date=parsed_date_str,
            existing_sxxexx=existing_se,
            quality=sig.quality,
        )

    # 1) 候选集召回
    candidates: list[TmdbEpisodeEntry] = []
    seen_keys: set[tuple[int, int]] = set()

    def _add_cand(ep: TmdbEpisodeEntry) -> None:
        key = (ep.season_number, ep.episode_number)
        if key not in seen_keys:
            seen_keys.add(key)
            candidates.append(ep)

    if sig.air_date is not None:
        max_win = max(int(date_tolerance_days or 0), 3)
        if index.by_date:
            for delta in range(-max_win, max_win + 1):
                target_dt = sig.air_date + timedelta(days=delta)
                for ep in index.by_date.get(target_dt, ()):
                    _add_cand(ep)
        else:
            for ep in index.all_episodes:
                if ep.air_date is not None and abs((ep.air_date - sig.air_date).days) <= max_win:
                    _add_cand(ep)

    if not candidates and sig.period_no is not None:
        for ep in index.all_episodes:
            if ep.period_no is not None and ep.period_no == sig.period_no:
                _add_cand(ep)

    if not candidates and sig.clean_title:
        # 无日期候选时，按标题相似度在全部 Episode 中召回 Top 20
        title_scored: list[tuple[float, TmdbEpisodeEntry]] = []
        for ep in index.all_episodes:
            if not ep.norm_name:
                continue
            r = SequenceMatcher(None, sig.clean_title, ep.norm_name).ratio()
            if r >= 0.25 or sig.clean_title in ep.norm_name or ep.norm_name in sig.clean_title:
                title_scored.append((r, ep))
        title_scored.sort(key=lambda pair: pair[0], reverse=True)
        for _r, ep in title_scored[:20]:
            _add_cand(ep)

    # 2) 对候选逐条打分
    scored: list[tuple[float, list[str], TmdbEpisodeEntry]] = []
    for ep in candidates:
        sc, rs = _score_candidate(sig, ep, index.season_ranges)
        if sc > 0:
            scored.append((sc, rs, ep))

    scored.sort(key=lambda item: (item[0], -item[2].season_number if sig.is_regular_hint else item[2].season_number), reverse=True)

    if scored:
        top_score, top_reasons, top_ep = scored[0]
        # 避免 IEEE-754 浮点减法误差（如 0.85 - 0.80 == 0.04999999999999993 < 0.05）把合法正片误判为相近候选
        ambiguous = len(scored) >= 2 and round(top_score - scored[1][0], 4) < AMBIGUITY_MARGIN
        reasons = list(top_reasons)
        if ambiguous:
            reasons.append("存在相近候选，需人工确认")
        if top_score >= confidence_threshold and not ambiguous:
            return TmdbSeasonMatchResult(
                matched=True,
                season=top_ep.season_number,
                episode=top_ep.episode_number,
                tmdb_title=top_ep.name,
                tmdb_air_date=top_ep.air_date_str,
                confidence=top_score,
                needs_confirm=False,
                status="matched",
                reasons=reasons,
                parsed_date=parsed_date_str,
                existing_sxxexx=existing_se,
                quality=sig.quality,
            )
        if top_score >= 0.60 or ambiguous:
            return TmdbSeasonMatchResult(
                matched=True,
                season=top_ep.season_number,
                episode=top_ep.episode_number,
                tmdb_title=top_ep.name,
                tmdb_air_date=top_ep.air_date_str,
                confidence=top_score,
                needs_confirm=True,
                status="needs_confirm",
                reasons=reasons or ["置信度偏低，需人工确认"],
                parsed_date=parsed_date_str,
                existing_sxxexx=existing_se,
                quality=sig.quality,
            )

    # 3) 日期 → Season 兜底规则（§4.5）：无精确单集命中时，至少推断所属季并标记 needs_confirm
    if sig.air_date is not None:
        best_sn: int | None = None
        best_dist = 15
        for sn, (lo, hi) in index.season_ranges.items():
            if sig.is_special_hint and sn != 0:
                continue
            if not sig.is_special_hint and sn == 0:
                continue
            if lo <= sig.air_date <= hi:
                best_sn = sn
                best_dist = 0
                break
            dist = min(abs((sig.air_date - lo).days), abs((sig.air_date - hi).days))
            if dist < best_dist:
                best_dist = dist
                best_sn = sn
        if best_sn is not None:
            return TmdbSeasonMatchResult(
                matched=False,
                season=best_sn,
                episode=sig.existing_episode,
                confidence=0.45 if best_dist == 0 else 0.35,
                needs_confirm=True,
                status="needs_confirm",
                reasons=[f"仅按播出区间兜底推断 Season {best_sn:02d}，未命中具体集号"],
                parsed_date=parsed_date_str,
                existing_sxxexx=existing_se,
                quality=sig.quality,
            )

    return TmdbSeasonMatchResult(
        matched=False,
        season=sig.existing_season,
        episode=sig.existing_episode,
        confidence=0.0,
        needs_confirm=True,
        status="unmatched",
        reasons=["未在 TMDB 全季中找到匹配集，建议补充日期或手动指定季集"],
        parsed_date=parsed_date_str,
        existing_sxxexx=existing_se,
        quality=sig.quality,
    )


def format_tmdb_season_filename(
    *,
    show_title: str,
    season: int,
    episode: int,
    air_date: str = "",
    tmdb_title: str = "",
    quality: str = "",
    ext: str = ".mp4",
    min_ep_width: int = 2,
) -> str:
    """按设计提案 §5.2 生成清晰稳定的目标文件名：
    `{show}.S{season:02d}E{episode:02d|03d}[.{date}][.{tmdb_title}][.{quality}]{ext}`
    """
    safe_show = naming.sanitize_name(show_title, fallback="video") or "video"
    ep_width = max(int(min_ep_width or 2), 3 if int(episode) >= 100 else 2)
    se_tag = f"S{int(season):02d}E{int(episode):0{ep_width}d}"

    parts: list[str] = [safe_show, se_tag]
    date_clean = str(air_date or "").strip()
    if date_clean and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_clean):
        parts.append(date_clean)
    title_clean = naming.sanitize_name(str(tmdb_title or "").strip(), fallback="")
    # 避免把和剧名完全重复的单集名再拼一遍
    if title_clean and title_clean.lower() != safe_show.lower():
        parts.append(title_clean)
    qual_clean = naming.sanitize_name(str(quality or "").strip(), fallback="")
    if qual_clean:
        parts.append(qual_clean)

    raw_stem = ".".join(p.strip(". ") for p in parts if p and p.strip(". "))
    raw_stem = re.sub(r"\.{2,}", ".", raw_stem).strip(". ")
    ext_clean = ext if str(ext).startswith(".") else f".{ext or 'mp4'}"
    return naming.truncate_filename_utf8(f"{raw_stem}{ext_clean}")


def load_tmdb_episode_meta_map(
    db: Session,
    *,
    tmdb_id: int | None,
) -> dict[tuple[int, int], tuple[str, str]]:
    """按 `(season_number, episode_number)` 返回 TMDB 缓存中的 `(air_date, episode_name)`，供人工改季集反查。"""
    tid = int(tmdb_id) if tmdb_id not in (None, "") and str(tmdb_id).isdigit() else None
    if tid is None:
        return {}
    try:
        configured, detail, _uw, _ew, _row = get_tmdb_detail_cached(
            db,
            media_type="tv",
            tmdb_id=tid,
        )
    except Exception as exc:
        logger.debug("load_tmdb_episode_meta_map fetch failed tmdb_id=%s: %s", tid, exc)
        return {}
    if not configured or not isinstance(detail, dict):
        return {}
    seasons_full = detail.get("seasons_full")
    if not isinstance(seasons_full, list) or not seasons_full:
        return {}
    idx = TmdbEpisodeIndex(seasons_full)
    return {
        (ep.season_number, ep.episode_number): (ep.air_date_str, ep.name)
        for ep in idx.all_episodes
    }


def plan_tmdb_season_group(
    db: Session,
    members: list[dict[str, Any]],
    *,
    tmdb_id: int | None,
    show_title: str,
    extra_policy: str = "same_season",
    date_tolerance_days: int = DEFAULT_DATE_TOLERANCE_DAYS,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    skip_unmatched: bool = False,
) -> dict[str, dict[str, Any]]:
    """为一组同作品视频文件执行 TMDB 全季（含 Season 0 特别篇）精准匹配并生成逐文件计划。

    返回 `{fid: {season, episode, file_name, tmdb_title, tmdb_air_date, confidence, needs_confirm, status, reasons, excluded, reason}}`。
    """
    if not members:
        return {}

    tid = int(tmdb_id) if tmdb_id not in (None, "") and str(tmdb_id).isdigit() else None
    seasons_full: list[dict[str, Any]] = []
    resolved_title = str(show_title or "").strip()
    if tid is not None:
        try:
            configured, detail, _uw, _ew, _row = get_tmdb_detail_cached(
                db,
                media_type="tv",
                tmdb_id=tid,
            )
            if configured and isinstance(detail, dict):
                raw_sf = detail.get("seasons_full")
                if isinstance(raw_sf, list):
                    seasons_full = raw_sf
                if not resolved_title:
                    resolved_title = str(detail.get("name") or detail.get("original_name") or "").strip()
        except Exception as exc:
            logger.warning("plan_tmdb_season_group fetch tmdb detail failed tmdb_id=%s err=%s", tid, exc)

    index = TmdbEpisodeIndex(seasons_full, show_title=resolved_title)
    has_episodes = bool(index.all_episodes)
    s00_pad = 3 if index.max_episode_in_season(0) >= 100 else 2
    eff_extra = str(extra_policy or "").strip().lower()

    out: dict[str, dict[str, Any]] = {}
    for m in members:
        f = m["file"]
        fid = str(f["fid"])
        name = str(f["name"])
        ext = os.path.splitext(name)[1] or ".mp4"
        parent_dir = str(m.get("parent_dir") or "")

        res = match_file_to_tmdb_episode(
            index,
            name,
            parent_dir=parent_dir,
            date_tolerance_days=date_tolerance_days,
            confidence_threshold=confidence_threshold,
        )

        # 未匹配或低置信度待确认：保留原文件名，明确标出原因、置信度与可供人工一键采纳的候选文件名，绝不盲改
        if not res.matched or res.season is None or res.episode is None or res.needs_confirm:
            # v2.60.4: 仅当上游 TMDB 季集表非空且真正的 0 候选未匹配时，按 skip_unmatched 跳过；
            # 有候选（ambiguous / needs_confirm）的正片文件严禁跳过，保留待确认保护
            if skip_unmatched and has_episodes and (res.season is None or res.episode is None):
                out[fid] = {
                    "season": m.get("season") if isinstance(m.get("season"), int) else 1,
                    "episode": None,
                    "candidate_season": None,
                    "candidate_episode": None,
                    "candidate_file_name": "",
                    "parsed_date": res.parsed_date,
                    "quality": res.quality,
                    "s00_pad": s00_pad,
                    "file_name": name,
                    "tmdb_title": "",
                    "tmdb_air_date": "",
                    "confidence": res.confidence,
                    "needs_confirm": False,
                    "status": "excluded",
                    "reasons": res.reasons,
                    "excluded": True,
                    "reason": "TMDB 全季未匹配到任何候选剧集（跳过）",
                }
                continue
            cand_hint = ""
            cand_file_name = ""
            if res.season is not None and res.episode is not None:
                cand_w = s00_pad if res.season == 0 else 2
                cand_hint = f"（候选 S{res.season:02d}E{res.episode:0{cand_w}d} {res.tmdb_title}，置信度 {int(round(res.confidence * 100))}%）"
                cand_file_name = format_tmdb_season_filename(
                    show_title=resolved_title or "video",
                    season=res.season,
                    episode=res.episode,
                    air_date=res.tmdb_air_date or res.parsed_date,
                    tmdb_title=res.tmdb_title,
                    quality=res.quality,
                    ext=ext,
                    min_ep_width=cand_w,
                )
            reason_text = "；".join(res.reasons) + cand_hint
            out[fid] = {
                "season": res.season if res.season is not None else (m.get("season") if isinstance(m.get("season"), int) else 1),
                "episode": res.episode,
                "candidate_season": res.season,
                "candidate_episode": res.episode,
                "candidate_file_name": cand_file_name,
                "parsed_date": res.parsed_date,
                "quality": res.quality,
                "s00_pad": s00_pad,
                "file_name": name,
                "tmdb_title": res.tmdb_title,
                "tmdb_air_date": res.tmdb_air_date,
                "confidence": res.confidence,
                "needs_confirm": True,
                "status": res.status,
                "reasons": res.reasons,
                "excluded": False,
                "reason": reason_text,
            }
            continue

        # 用户显式选 exclude 且命中 Season 0 特别篇 → 跳过不移动
        if res.season == 0 and eff_extra == "exclude":
            out[fid] = {
                "season": 0,
                "episode": res.episode,
                "file_name": name,
                "tmdb_title": res.tmdb_title,
                "tmdb_air_date": res.tmdb_air_date,
                "confidence": res.confidence,
                "needs_confirm": False,
                "status": "excluded",
                "reasons": res.reasons,
                "excluded": True,
                "reason": f"TMDB 命中 Season 0 特别篇（S00E{res.episode:0{s00_pad}d}），按排除策略跳过",
            }
            continue

        min_w = s00_pad if res.season == 0 else 2
        target_name = format_tmdb_season_filename(
            show_title=resolved_title or "video",
            season=res.season,
            episode=res.episode,
            air_date=res.tmdb_air_date or res.parsed_date,
            tmdb_title=res.tmdb_title,
            quality=res.quality,
            ext=ext,
            min_ep_width=min_w,
        )
        reason_text = (
            f"TMDB 精准命中 S{res.season:02d}E{res.episode:0{min_w}d}"
            + (f"《{res.tmdb_title}》" if res.tmdb_title else "")
            + f"（{int(round(res.confidence * 100))}%："
            + "、".join(res.reasons)
            + "）"
        )
        out[fid] = {
            "season": res.season,
            "episode": res.episode,
            "file_name": target_name,
            "tmdb_title": res.tmdb_title,
            "tmdb_air_date": res.tmdb_air_date,
            "confidence": res.confidence,
            "needs_confirm": False,
            "status": "matched",
            "reasons": res.reasons,
            "excluded": False,
            "reason": reason_text,
        }

    return out
