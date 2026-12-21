from __future__ import annotations

import logging
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from app.services.media_parser.normalizers import trad_to_simp

logger = logging.getLogger(__name__)

# GB2312 一级汉字（3755 常用字）按拼音首字母严格递增的区位码边界（纯标准库实现零依赖拼音首字母）
_GB2312_INITIAL_BOUNDS: tuple[tuple[int, str], ...] = (
    (0xB0A1, "a"),
    (0xB0C5, "b"),
    (0xB2C1, "c"),
    (0xB4EE, "d"),
    (0xB6EA, "e"),
    (0xB7A2, "f"),
    (0xB8C1, "g"),
    (0xB9FE, "h"),
    (0xBBF7, "j"),
    (0xBFA6, "k"),
    (0xC0AC, "l"),
    (0xC2E8, "m"),
    (0xC4C3, "n"),
    (0xC5B6, "o"),
    (0xC5BE, "p"),
    (0xC6DA, "q"),
    (0xC8BB, "r"),
    (0xC8F6, "s"),
    (0xCBFA, "t"),
    (0xCDDA, "w"),
    (0xCEF4, "x"),
    (0xD1B9, "y"),
    (0xD4D1, "z"),
)

# 首字母按常用读音优先，其余读音仅供逐字比对。
_MEDIA_INITIALS = {
    "藏": "zc", "长": "cz", "乐": "ly", "重": "cz", "行": "xh", "传": "cz",
    "朝": "cz", "单": "ds", "曾": "zc", "解": "jx", "柏": "bp",
    "瞒": "m", "帽": "m", "戴": "d", "隐": "y", "余": "y", "庆": "q",
    "甄": "z", "嬛": "hx", "琅": "l", "琊": "y", "鬓": "b", "烬": "j",
}
_RE_LEADING_TAGS = re.compile(
    r"^(?:(?:【[^】]+】|\[[^\]]+\]|\([^)]+\)|(?:[48]k|(?:720|1080|2160)p)(?=[\s._-]))[\s._-]*)+"
)
_RE_TITLE_SUFFIX = re.compile(
    r"(?:s\d{1,2}(?:e\d{1,4})?|第[一二三四五六七八九十百两\d]+季|[48]k|(?:720|1080|2160)p|(?:19|20)\d{2})(?=$|[\W_])"
)
_DESCRIPTOR_PREFIXES = ("蓝光", "国语", "粤语", "粵语", "华语", "欧美", "日韩", "原盘", "高清", "4k")
_DESCRIPTOR_SUFFIXES = ("版", "区", "音轨", "字幕", "原盘", "蓝光", "合集")
_RE_MASKED_TITLE = re.compile(
    r"[\u4e00-\u9fff][a-z][\u4e00-\u9fff]|(?:^|[\W_])[a-z][.·・。-]?[\u4e00-\u9fff][.·・。-][\u4e00-\u9fff]"
    r"|[\u4e00-\u9fff](?:[.·・。][\u4e00-\u9fff]){2,}|^[a-z][\u4e00-\u9fff]{2,}[、.·][a-z]", re.I,
)
_RE_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
_RE_CJK_RUN = re.compile(r"[\u4e00-\u9fff]{2,}")
_RE_ASCII_RUN = re.compile(r"[a-z]{2,}")
_RE_GENERIC_CJK_NOISE = re.compile(
    r"第\s*[0-9一二两三四五六七八九十百]{1,4}\s*[季集期话部篇]"
    r"|全\s*[0-9一二两三四五六七八九十百]{1,4}\s*[集期话]"
    r"|更新至|已完结|完结|全集|合集|更新中|持续更新|每日更新|连载中|未删减|完整版|高清版|纯享版|加更版|抢先看|超前点映|典藏版|珍藏版|修复版"
    r"|电视剧|国产剧|连续剧|华语剧|港台剧|日韩剧|欧美剧|短剧|网剧|动漫|动画|番剧|国漫|日漫|综艺|纪录片|电影|华语电影|外语电影"
    r"|高清|超清|蓝光原盘|蓝光|原盘|杜比视界|杜比全景声|杜比音效|全景声|环绕声|杜比|国语中字|中文字幕|双语字幕|简繁字幕|国语|粤语|中字|双语|字幕|无水印|高码率?|高帧率?|臻彩|原声|国配|多音轨"
    r"|资源|网盘|分享|视频|影视|最新|热门|热播|推荐|新建文件夹|默认目录|转存目录|待转存|转存|保存|媒体库|防和谐|防封|附赠|独家|首发|先导片?|特辑|花絮|预告|正片|彩蛋|幕后"
    r"|示刀|衤刀|木子|弓长|口天|耳东|立早"
)
_CJK_STOP_CHARS = frozenset("的之第季集期话部篇传记年日月版全合新大中小上下男女老少人与在有为")
_RE_VARIETY_MULTICUT_HINT = re.compile(
    r"第\s*\d+\s*期|沉浸版?|加更版?|纯享版?|抢先看?|超前企划|先导片?|[\(（\[【]\s*[上中下]\s*[\)）\]】]"
)


@dataclass(slots=True, frozen=True)
class ContentCheckResult:
    blocked: bool
    reason: str
    relevance_score: int
    episode_consistency_score: int

    @property
    def title_only(self) -> bool:
        return self.blocked and self.reason.startswith("skip_content_mismatch:title_contradiction(")


def normalize_simp_and_ascii(text: str | None) -> tuple[str, str]:
    """返回 `(简繁归一化文本, 去声调纯小写 ASCII 文本)`，兼容 `【Y】ún` → `yun`、`Y-雲-衤刀-另` → `y-云-衤刀-另`。"""
    raw = str(text or "").strip()
    if not raw:
        return "", ""
    # NFKD 分解带声调拉丁字母（如 ú -> u + combining acute），再丢弃组合变音符号
    nfkd = unicodedata.normalize("NFKD", raw)
    no_diacritics = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    simp = trad_to_simp(no_diacritics)
    ascii_only = re.sub(r"[^a-z]+", " ", simp.lower()).strip()
    return simp, ascii_only


def cjk_pinyin_initial(ch: str) -> str:
    """用 GB2312 一级字库区位码推算单个汉字拼音首字母（零外部依赖）。"""
    if not ch or len(ch) != 1 or not ("\u4e00" <= ch <= "\u9fff"):
        return ""
    simp = trad_to_simp(ch)
    if simp in _MEDIA_INITIALS:
        return _MEDIA_INITIALS[simp][0]
    try:
        gb = simp.encode("gb2312")
    except UnicodeEncodeError as exc:
        logger.debug("cjk_pinyin_initial non-gb2312 char=%r: %s", ch, exc)
        return ""
    if len(gb) != 2:
        return ""
    code = (gb[0] << 8) | gb[1]
    if code < 0xB0A1 or code > 0xD7F9:
        return ""
    initial = ""
    for bound, letter in _GB2312_INITIAL_BOUNDS:
        if code >= bound:
            initial = letter
        else:
            break
    return initial


def extract_cjk_initials(text: str | None) -> str:
    simp, _ = normalize_simp_and_ascii(text)
    return "".join(cjk_pinyin_initial(ch) for ch in simp if "\u4e00" <= ch <= "\u9fff")


def _parse_iso_date(raw: Any) -> date | None:
    s = str(raw or "").strip()
    if len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError as exc:
        logger.debug("drama_content_guard parse date=%r skipped: %s", s[:10], exc)
        return None


def estimate_expected_aired_episodes(
    tmdb_detail: dict[str, Any] | None,
    *,
    title_episode: int | None = None,
    media_type: str = "tv",
    today: date | None = None,
) -> int | None:
    """估算当前已播出集数（避免把刚开播新剧的 TMDB 总规划集数误当成当前已播集数）。"""
    if str(media_type or "").strip().lower() == "movie":
        return 1
    ref_today = today or datetime.now(timezone.utc).date()
    detail = tmdb_detail if isinstance(tmdb_detail, dict) else {}

    last_ep = detail.get("last_episode_to_air")
    if isinstance(last_ep, dict):
        try:
            ep_num = int(last_ep.get("episode_number") or 0)
        except (TypeError, ValueError):
            ep_num = 0
        if ep_num > 0:
            air_d = _parse_iso_date(last_ep.get("air_date"))
            if air_d is None or air_d <= ref_today:
                return ep_num

    next_ep = detail.get("next_episode_to_air")
    if isinstance(next_ep, dict):
        try:
            next_num = int(next_ep.get("episode_number") or 0)
        except (TypeError, ValueError):
            next_num = 0
        if next_num > 1:
            return next_num - 1

    first_air = _parse_iso_date(detail.get("first_air_date"))
    status = str(detail.get("status") or "").strip().lower()
    if first_air is not None:
        days_since = (ref_today - first_air).days
        if days_since <= 30:
            if title_episode is not None and title_episode > 0:
                return int(title_episode)
            return max(1, min(10, days_since + 2)) if days_since >= 0 else 1

    if status in {"ended", "canceled"}:
        try:
            total_eps = int(detail.get("number_of_episodes") or 0)
        except (TypeError, ValueError):
            total_eps = 0
        if total_eps > 0:
            return total_eps

    if title_episode is not None and title_episode > 0:
        return int(title_episode)
    return None


def resolve_dynamic_initial_min_files(
    base_min_files: int,
    *,
    expected_episodes: int | None = None,
    title_episode: int | None = None,
    media_type: str = "tv",
) -> int:
    """D2: 零链接首次搜源动态文件数下限——新剧刚开播（≤10 集）与电影不因固定 min_files=10 被误拦，老剧多集维持原门槛。"""
    base = max(1, int(base_min_files or 10))
    if str(media_type or "").strip().lower() == "movie":
        return 1
    ref_ep: int | None = None
    if expected_episodes is not None and int(expected_episodes) > 0:
        ref_ep = int(expected_episodes)
    elif title_episode is not None and int(title_episode) > 0:
        ref_ep = int(title_episode)
    if ref_ep is None or ref_ep > base:
        return base
    if ref_ep <= 2:
        return 1
    return max(1, min(base, ref_ep - 1))


def matches_work_name(texts, aliases, *, exact=False):
    """季号来自目录时，须另有完整作品名或别名，不能靠零散重叠字。"""
    names = [re.sub(r"[\W_]+", "", normalize_simp_and_ascii(alias)[0].casefold()) for alias in aliases or () if alias]
    for text in filter(None, texts):
        raw = normalize_simp_and_ascii(text)[0].casefold()
        if not exact:
            raw = _RE_LEADING_TAGS.sub("", raw) or raw
        # 保留原文下标，区分标题内部的分隔符与标题结束后的分隔符。
        positions = [i for i, ch in enumerate(raw) if ch.isalnum()]
        candidate = "".join(raw[i] for i in positions)
        masked = _looks_like_obfuscated_name(raw)

        def at_boundary(end):
            if end == len(candidate):
                return True
            if exact or end > len(candidate):
                return False
            pos = positions[end - 1] + 1
            return not raw[pos].isalnum() or _RE_TITLE_SUFFIX.match(raw, pos) is not None

        for name in names:
            if len(name) < 2:
                continue
            if name == candidate:
                return True
            if not exact:
                start = candidate.find(name)
                while start >= 0:
                    if at_boundary(start + len(name)):
                        return True
                    start = candidate.find(name, start + 1)
            # Y-云-C-令：至少两个原字，其余位置须逐字命中拼音首字母。
            if not masked or not _RE_CJK_RUN.fullmatch(name):
                continue
            initials = [_MEDIA_INITIALS.get(ch) or cjk_pinyin_initial(ch) for ch in name]
            for offset in (0, 1) if candidate and candidate[0] in initials[0] else (0,):
                end = offset + len(name)
                if not at_boundary(end):
                    continue
                part = candidate[offset:end]
                if (len(set(_RE_CJK_CHAR.findall(part))) >= 2
                        and all(c == n or c in choices for c, n, choices in zip(part, name, initials))):
                    return True
    return False


def masked_episode_matches(name, aliases):
    """结构化单集允许逐字还原，但不能把前传或衍生剧当成正片。"""
    if not _looks_like_obfuscated_name(name):
        return False
    head = re.split(r"(?i)S\d{1,2}E\d", name, maxsplit=1)[0].rstrip(" ._-")
    head = re.sub(r"[\[(（【]?(?:19|20)\d{2}[\])）】]?$", "", head)
    return matches_work_name([head], aliases, exact=True)


def _has_positive_title_signal(
    identity_texts: list[str],
    sample_names: list[str],
    tmdb_names: list[str],
) -> int:
    """计算网盘真实标题/目录/样本名与 TMDB 剧名的正相关度分值（0~3），同时兼容防和谐简繁/拼音/首字母/去声调。"""
    tmdb_cjk_chars: set[str] = set()
    tmdb_initials: list[str] = []
    tmdb_ascii_tokens: set[str] = set()
    for raw in tmdb_names or []:
        simp, ascii_txt = normalize_simp_and_ascii(raw)
        for ch in _RE_CJK_CHAR.findall(simp):
            if ch not in _CJK_STOP_CHARS:
                tmdb_cjk_chars.add(ch)
        ini = extract_cjk_initials(simp)
        if len(ini) >= 2:
            tmdb_initials.append(ini)
        for tok in _RE_ASCII_RUN.findall(ascii_txt):
            if len(tok) >= 3:
                tmdb_ascii_tokens.add(tok)

    if not tmdb_cjk_chars and not tmdb_ascii_tokens:
        return 0

    best = 0
    for weight_group, texts in ((1, identity_texts), (0, sample_names[:6])):
        for raw_t in texts:
            simp, ascii_txt = normalize_simp_and_ascii(raw_t)
            if not simp:
                continue
            cjk_in_text = {ch for ch in _RE_CJK_CHAR.findall(simp) if ch not in _CJK_STOP_CHARS}
            overlap = cjk_in_text & tmdb_cjk_chars
            if matches_work_name([raw_t], tmdb_names):
                best = max(best, 3)
                continue
            # 单字加网盘编号或拆字只用于排序，不作为门③作品证明。
            title_runs = _extract_explicit_cjk_title_runs(raw_t)
            if overlap and not title_runs and _looks_like_obfuscated_name(raw_t):
                best = max(best, 2)
                continue
            if title_runs:
                continue
            # 检查纯拉丁/拼音/去声调（如 `YUNCHU` / `【Y】ún` / `ycl`）
            compact_ascii = re.sub(r"[^a-z]+", "", ascii_txt)
            if compact_ascii:
                for tok in tmdb_ascii_tokens:
                    if tok in compact_ascii:
                        best = max(best, 2 + weight_group)
                        break
                if best >= 2:
                    continue
                for ini in tmdb_initials:
                    # 完整首字母串命中（如 `ycl`）或去声调首字拼音特征（如 `yun` 起始字母匹配 + 同目录混淆）
                    if len(ini) >= 3 and ini in compact_ascii:
                        best = max(best, 2)
                        break
                    if len(ini) >= 2 and compact_ascii.startswith(ini[0]) and any(
                        ini[1] in compact_ascii[1:] for _ in (0,)
                    ) and len(compact_ascii) <= 12:
                        # 如 `yunchu` 含 `y`...`c`
                        best = max(best, 1)
                        break
    return best


def _extract_explicit_cjk_title_runs(text: str | None) -> list[str]:
    """提取剥离通用媒体/网盘噪词与常见拆字后仍残留的连续 ≥2 字中文实词。"""
    simp, _ = normalize_simp_and_ascii(text)
    if not simp:
        return []
    cleaned = _RE_GENERIC_CJK_NOISE.sub(" ", simp)
    runs: list[str] = []
    for run in _RE_CJK_RUN.findall(cleaned):
        meaningful = [ch for ch in run if ch not in _CJK_STOP_CHARS]
        if len(meaningful) >= 2:
            runs.append(run)
    return runs


def _looks_like_obfuscated_name(text: str | None) -> bool:
    """识别常见防和谐拆字/声调/混排形式（如 `【Y】ún丨示刀丨今丶-1209`），避免把拆字误杀为无关异剧。"""
    raw = str(text or "").strip()
    if not raw:
        return False
    simp = normalize_simp_and_ascii(raw)[0].casefold()
    for value in {simp, _RE_LEADING_TAGS.sub("", simp)}:
        key = re.sub(r"[\W_]+", "", value)
        if key.startswith(_DESCRIPTOR_PREFIXES) or key.endswith(_DESCRIPTOR_SUFFIXES):
            return False
    # 含声调拉丁字母（如 ú/ǎ/ǐ）或用 `丨`/`丶`/`/`/`-` 高频隔开单字
    nfkd = unicodedata.normalize("NFKD", raw)
    if any(unicodedata.combining(ch) for ch in nfkd):
        return True
    if "丨" in raw or "丶" in raw or _RE_MASKED_TITLE.search(nfkd):
        return True
    return bool(re.search(r"(?i)(?:[a-z]-[\u4e00-\u9fff]-[a-z]-[\u4e00-\u9fff]|-衤刀-|-(?:qk|bd|uc)-\d+-[a-f0-9]+)", raw))


def extract_explicit_seasons_from_texts(texts: list[str] | tuple[str, ...]) -> set[int]:
    """统一复用 resource_share_identity 季号范围展开实现（支持 S01-S04、第1-3季、全三季等）。"""
    from app.services.resource_share_identity import extract_explicit_seasons_from_texts as _extract_seasons

    return _extract_seasons(texts)


def preview_episode_files(preview, mapper=None):
    """只从正片及其实际父目录解析季集，帖子进度不参与。"""
    from app.extensions.runtime.drama_orchestrator.season_subdir import explicit_season, season_dir_number
    from app.services import drama_variety as variety
    from app.services.share_identify import _get, _name, _path, preview_files
    from app.services.share_preview_tree import main_episode_pairs

    for row in preview_files(preview):
        name = _name(row)
        folders = _path(row, preview).split("/")[:-1]
        if not name or variety.excluded(name, folders) or variety.uncertain_part(name):
            continue
        period = variety.period_evidence(name, folders)
        if period:
            yield period.season, period.episode, row
            continue
        seasons = {explicit_season(name), _get(row, "season")}
        for folder in folders:
            if not variety.season_pack(folder):
                seasons.update((season_dir_number(folder), explicit_season(folder)))
        seasons.discard(None)
        if len(seasons) > 1:
            continue
        inherited = next(iter(seasons), None)
        pairs = main_episode_pairs([name], season=inherited)
        for sn, ep in pairs:
            if _get(row, "episode") not in (None, ep):
                continue
            if mapper:
                ep = mapper.episode(sn, ep)
            if ep:
                yield sn, ep, row


def preview_max_episode(preview, season, mapper=None):
    episodes = [ep for sn, ep, _ in preview_episode_files(preview, mapper) if season is None or sn == season]
    for sn, ep in getattr(preview, "episode_pairs", None) or ():
        if season is None or sn == season:
            number = mapper.episode(sn, ep) if mapper else ep
            if number:
                episodes.append(number)
    return max(episodes, default=None)


def _season_file_counts(preview, samples):
    # 旧预览只缓存少量样本，但可能保留了所有已扫描的季集对。
    rows = preview if preview is not None else {"sample_names": samples}
    counts = Counter(sn for sn, _, _ in preview_episode_files(rows) if sn is not None)
    slots = Counter(sn for sn, _ in getattr(preview, "episode_pairs", None) or () if sn is not None)
    return counts | slots


def work_year(detail):
    for key in ("first_air_date", "release_date", "year"):
        value = str((detail or {}).get(key) or "")[:4]
        if value.isdigit():
            return int(value)
    return None


def evaluate_share_content_mismatch(
    *,
    tmdb_names: list[str],
    share_title: str | None = None,
    root_dir_names: list[str] | tuple[str, ...] = (),
    sample_names: list[str] | tuple[str, ...] = (),
    claimed_episode: int | None = None,
    expected_aired_episodes: int | None = None,
    actual_video_count: int = 0,
    actual_max_episode: int | None = None,
    expected_season: int | None = None,
    preview: Any = None,
) -> ContentCheckResult:
    """D3 (INV-09) + v3.5.0 门③: 预览网盘包内容后的双层反串剧/反串季守卫 + 相关度/集数一致度评分。"""
    identity_texts = [
        str(x or "").strip()
        for x in ([share_title] + list(root_dir_names or [])[:3])
        if str(x or "").strip()
    ]
    samples = [str(x or "").strip() for x in (sample_names or [])[:8] if str(x or "").strip()]
    relevance = _has_positive_title_signal(identity_texts, samples, tmdb_names)
    counts = _season_file_counts(preview, sample_names) if expected_season is not None else {}

    # Layer 0: 显式同剧异季拦截（如目标第4季，包内仅显式出现第3季/S03）
    if expected_season is not None and int(expected_season) > 0:
        target_sn = int(expected_season)
        pkg_seasons = extract_explicit_seasons_from_texts([*identity_texts, *(sample_names or ())])
        if len(counts) > 1:
            pkg_seasons.update(counts)
        if pkg_seasons and target_sn not in pkg_seasons:
            return ContentCheckResult(
                blocked=True,
                reason=f"skip_content_mismatch:season_contradiction(expected=S{target_sn:02d}, actual={sorted(pkg_seasons)})",
                relevance_score=relevance,
                episode_consistency_score=0,
            )

    # 确定保守集数上限（兼顾帖子宣称与 TMDB 已播集数）
    ref_candidates = [int(x) for x in (claimed_episode, expected_aired_episodes) if x is not None and int(x) > 0]
    ceiling_ep = max(ref_candidates) if ref_candidates else None

    # 集数一致度评分：2=高度吻合, 1=中性/未知, 0=轻度异常
    consistency = 1
    if ceiling_ep is not None and ceiling_ep > 0:
        actual_ep = int(actual_max_episode) if (actual_max_episode is not None and int(actual_max_episode) > 0) else None
        actual_files = max(0, int(actual_video_count or 0))
        if len(counts) > 1 and expected_season in counts:
            actual_files = counts[expected_season]

        # Layer 1A: 包内最大集号与宣称/已播集数严重背离（如宣称更 05 集但包内已有第 24 集）
        if actual_ep is not None:
            ep_hard_limit = (
                max(ceiling_ep * 2 + 2, ceiling_ep + 8)
                if ceiling_ep <= 12
                else max(int(ceiling_ep * 1.8) + 5, ceiling_ep + 15)
            )
            if actual_ep >= ep_hard_limit:
                return ContentCheckResult(
                    blocked=True,
                    reason=f"skip_content_mismatch:episode_contradiction(claimed/aired={ceiling_ep}, actual_max_ep={actual_ep})",
                    relevance_score=relevance,
                    episode_consistency_score=0,
                )

        # Layer 1B: 仅当无法从文件名解析出有效最大集号（或已解析集号本身高于宣称+3）且非多切条综艺包时，才以视频文件总数兜底拦截
        has_variety_multicut = any(_RE_VARIETY_MULTICUT_HINT.search(s) for s in samples)
        if actual_files > 0 and (actual_ep is None or actual_ep > ceiling_ep + 3) and not has_variety_multicut:
            files_hard_limit = (
                max(ceiling_ep * 3, ceiling_ep + 12)
                if ceiling_ep <= 12
                else max(ceiling_ep * 3, ceiling_ep + 25)
            )
            if actual_files >= files_hard_limit:
                return ContentCheckResult(
                    blocked=True,
                    reason=f"skip_content_mismatch:file_count_contradiction(claimed/aired={ceiling_ep}, video_count={actual_files})",
                    relevance_score=relevance,
                    episode_consistency_score=0,
                )

        # 集数吻合度奖励（帮助真实 5 集包在排序上压倒噪声包）
        probe_val = actual_ep if actual_ep is not None else actual_files
        if probe_val > 0:
            if max(1, ceiling_ep - 2) <= probe_val <= ceiling_ep + 3:
                consistency = 2
            elif probe_val > ceiling_ep + 5:
                consistency = 0

    # Layer 2: 样本或另一目录的弱信号不能覆盖明确的异剧标题。
    for text in identity_texts if tmdb_names else ():
        runs = _extract_explicit_cjk_title_runs(text)
        if runs and not matches_work_name([text], tmdb_names) and not _looks_like_obfuscated_name(text):
            return ContentCheckResult(
                blocked=True,
                reason=f"skip_content_mismatch:title_contradiction(package={runs[0]!r})",
                relevance_score=0,
                episode_consistency_score=consistency,
            )

    return ContentCheckResult(
        blocked=False,
        reason="",
        relevance_score=relevance,
        episode_consistency_score=consistency,
    )
