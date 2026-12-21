import re
from dataclasses import dataclass, field

from app.services.drama_quality_policy import _match_cam_ts_marker
from app.services.media_parser import parse_media_path
from .feeds import NormalizedTorrentCandidate
from .schemas import QualityAndSafetyPolicy

_RAW = re.compile(r"\b(?:bdmv|iso|blu[ .-]?ray[ .-]*diy)\b", re.I)
_DOC = re.compile(r"纪录片|紀錄片|documentar|国家地理|discovery", re.I)
_ANIME = re.compile(r"动漫|动画|番剧|anime|fansub|字幕组|新番", re.I)
_TAGS = re.compile(r"[\[【](?:2x\s*)?(?:free|50%|h&?r|零下载量优惠|中字|简繁)[\]】]", re.I)


def normalized(text):
    return re.sub(r"[\W_]", "", text.casefold())


def classify(c, episodic):
    if _RAW.search(c.title):
        return "uhd_bluray"
    for tag in sorted(c.categories, key=lambda t: t not in ("5070", "5080")):
        if tag == "5070" or _ANIME.search(tag):
            return "anime"
        if tag == "5080" or _DOC.search(tag):
            return "documentary"
        if re.search(r"^20\d\d$|电影|movie", tag, re.I):
            return "movie"
        if re.search(r"^50\d\d$|剧集|电视剧|\btv\b|series", tag, re.I):
            return "tv"
    if c.category_hint != "auto":
        return c.category_hint
    if _DOC.search(c.title):
        return "documentary"
    if _ANIME.search(c.title):
        return "anime"
    return "tv" if episodic else "movie"


def tier_of(title):
    uhd = re.search(r"2160p?|4k|uhd", title, re.I)
    if not uhd and not re.search(r"1080[pi]?", title, re.I):
        return "720p" if re.search("720p", title, re.I) else ""
    prefix = "4k_" if uhd else "1080p_"
    if re.search(r"remux", title, re.I):
        return prefix + "remux"
    if _RAW.search(title) or re.search(r"blu[ .-]?ray|bdrip|bd(?:25|50|66|100)", title, re.I):
        return prefix + "bluray"
    if uhd and re.search(r"\bdv\b|dovi|dolby.?vision|hdr", title, re.I):
        return "4k_web_dv_hdr"
    return prefix + "web"


_SEASON_RANGE_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])S0*(\d{1,2})\s*[-~～至到]\s*S?0*(\d{1,2})(?![A-Za-z0-9])"
    r"|第\s*0*(\d{1,2})\s*[-~～至到]\s*第?\s*0*(\d{1,2})\s*季)",
    re.I,
)
_SEASON_PACK_HINT_RE = re.compile(r"\b(?:complete|full[\s._-]*season|全季|全集|合集)\b", re.I)


_EP_TOKEN = re.compile(
    r"(?:(?:S(\d{1,3})[ ._-]*|(?<![A-Za-z]))EP?[ ._]?(\d{1,4})(?!\d|[pi]\b)|第\s*(\d{1,4})\s*集)"
    r"(?:\s*[-~～至到–—]\s*(?:S(\d{1,3}))?(?:EP?|第)?(\d{1,4})(?!\d)集?)?", re.I,
)


def explicit_coverage(title, season):
    slots = set()
    for match in _EP_TOKEN.finditer(title):
        sn, start, chinese, end_sn, end = match.groups()
        season = int(sn) if sn is not None else season
        first = int(start or chinese)
        last = int(end) if end else first
        if (not season or not first or (end_sn and int(end_sn) != season)
                or not 0 <= last - first <= 200):
            return set()
        slots.update(f"S{season:02d}E{ep:02d}" for ep in range(first, last + 1))
    return slots


def gap_authorized(row, season, slots):
    from app.services import drama_variety as variety

    title = row.candidate.title
    if (variety.role(title) == "derivative" or variety.part_of(title) or variety.uncertain_part(title)
            or variety.period_of(title) or variety.season_pack(title) or _SEASON_PACK_HINT_RE.search(title)
            or re.search(r"(?:E\d+|第\d+集)\s*[+、,&/]\s*\d", title, re.I)):
        return False
    explicit = explicit_coverage(title, season)
    return (bool(explicit) and row.season == season and set(row.seasons_covered) == {season}
            and explicit == set(row.covered_episodes) and explicit <= slots)


def _extract_seasons_and_coverage(title: str, parsed) -> tuple[int | None, tuple[int, ...], tuple[str, ...], bool]:
    from app.services.resource_share_identity import extract_explicit_seasons_from_texts

    seasons: set[int] = set(extract_explicit_seasons_from_texts([title]))
    for m in _SEASON_RANGE_RE.finditer(title):
        a = int(m.group(1) or m.group(3))
        b = int(m.group(2) or m.group(4))
        if 1 <= a <= b <= 50 and (b - a) <= 20:
            seasons.update(range(a, b + 1))
    if parsed.season is not None:
        seasons.add(int(parsed.season))
    for m in re.finditer(r"(?<![A-Za-z0-9])S0*(\d{1,2})(?:E\d{1,4}|(?![A-Za-z0-9]))", title, re.I):
        seasons.add(int(m.group(1)))

    ordered_seasons = tuple(sorted(seasons))
    primary_season = parsed.season if parsed.season is not None else (ordered_seasons[0] if len(ordered_seasons) == 1 else None)
    covered: list[str] = []
    if primary_season is not None and parsed.ep_start is not None:
        end_ep = parsed.ep_end if (parsed.ep_end is not None and parsed.ep_end >= parsed.ep_start) else parsed.ep_start
        if end_ep - parsed.ep_start <= 200:
            covered = [f"S{primary_season:02d}E{ep:02d}" for ep in range(parsed.ep_start, end_ep + 1)]
    covered = sorted(set(covered) | explicit_coverage(title, primary_season))
    is_bare_pack = bool(
        len(ordered_seasons) == 1
        and not covered
        and (bool(_SEASON_PACK_HINT_RE.search(title)) or bool(re.search(r"(?<![A-Za-z0-9])S0*\d{1,2}(?!\s*E\d)", title, re.I)))
    )
    return primary_season, ordered_seasons, tuple(covered), is_bare_pack


@dataclass
class Ranked:
    candidate: NormalizedTorrentCandidate
    policy: QualityAndSafetyPolicy = field(repr=False)
    category: str = ""
    work: str = ""
    episode: str = ""
    season: int | None = None
    seasons_covered: tuple[int, ...] = ()
    covered_episodes: tuple[str, ...] = ()
    new_episodes: tuple[str, ...] = ()
    is_season_pack: bool = False
    tmdb_id: int | None = None
    dedup_key: str = ""
    tier: str = ""
    tier_rank: int = 99
    score: int = 0
    reject_reason: str = ""
    subscription_id: str = ""

    def public(self):
        return dict(self.candidate.public(), category=self.category, episode=self.episode,
                    season=self.season, covered_episodes=list(self.covered_episodes),
                    new_episodes=list(self.new_episodes), tier=self.tier,
                    tier_rank=self.tier_rank, dedup_key=self.dedup_key, score=self.score,
                    reject_reason=self.reject_reason, accepted=not self.reject_reason,
                    promo_unknown_warn=self.candidate.promo == "unknown")


def describe(c, policy):
    title = _TAGS.sub(" ", c.title).strip()
    parsed = parse_media_path(title, treat_as_path=False)
    row = Ranked(c, policy)
    row.work = normalized(parsed.clean_title or title)
    row.tmdb_id = c.tmdb_id or parsed.embedded_tmdb_id
    primary_sn, seasons_cov, covered_eps, is_bare_pack = _extract_seasons_and_coverage(title, parsed)
    row.season = primary_sn
    row.seasons_covered = seasons_cov
    row.covered_episodes = covered_eps
    row.is_season_pack = is_bare_pack or len(covered_eps) > 1
    if len(covered_eps) == 1:
        row.episode = covered_eps[0]
    elif covered_eps:
        row.episode = f"{covered_eps[0]}-{covered_eps[-1]}"
    row.category = classify(c, bool(row.episode or row.seasons_covered))
    row.dedup_key = (f"tv:{row.work}:{row.episode.lower()}" if row.episode
                     else f"movie:{row.work}:{parsed.year or ''}")
    row.tier = tier_of(title)
    if row.tier in policy.tier_order:
        row.tier_rank = policy.tier_order.index(row.tier)
    row.score = 1000 - 100 * row.tier_rank
    if policy.prefer_chinese_sub and re.search("中字|中英|简体|繁体|简繁|chs|cht", c.title, re.I):
        row.score += 60
    if policy.prefer_official_group and any(g and g.lower() in title.lower() for g in policy.official_groups):
        row.score += 45
    if re.search(r"hdr10", title, re.I) and re.search(r"\bdv\b|dovi", title, re.I):
        row.score += 25
    row.score += {"free": 15, "2xfree": 20}.get(c.promo, 0)
    return row


def _sub_title_keys(sub) -> set[str]:
    keys = {normalized(getattr(sub, "title", "") or "")}
    for alias in (getattr(sub, "aliases", None) or ()):
        norm_a = normalized(str(alias or ""))
        if norm_a:
            keys.add(norm_a)
    keys.discard("")
    return keys


def subscription_match_reason(row: Ranked, sub, *, existing_episodes=()) -> tuple[bool, str]:
    """返回 `(matched_or_rejected_explicitly, reject_reason)`。

    - 完全无关作品返回 `(False, "")`（静默忽略）；
    - 同作品/同别名/同 TMDB ID 但错季、跨季合集、无集覆盖整季包、或目标集已全部入库时，
      返回 `(True, 明确拒绝原因)`，绝不因同 TMDB ID 绕过季集门控！
    """
    sub_keys = _sub_title_keys(sub)
    title_hit = bool(row.work and row.work in sub_keys)
    tmdb_hit = bool(getattr(sub, "tmdb_id", None) and row.tmdb_id and int(row.tmdb_id) == int(sub.tmdb_id))
    if not title_hit and not tmdb_hit:
        return False, ""
    if getattr(sub, "tmdb_id", None) and row.tmdb_id and int(row.tmdb_id) != int(sub.tmdb_id):
        return False, ""

    # 0. 电影订阅：无季集编号属正常形态，只要非跨季/多集剧集包即正常放行
    sub_cat = str(getattr(sub, "category", "") or "").strip().lower()
    sub_season = getattr(sub, "season", None)
    if sub_cat == "movie" and sub_season is None:
        if len(row.seasons_covered) > 1 or row.covered_episodes:
            return True, "电影订阅不匹配剧集季集包"
        return True, ""

    # 1. 跨季合集（如 S01-S02 / 第一季+第二季）强制拒绝，不自动放行
    if len(row.seasons_covered) > 1:
        return True, f"跨季合集（包含季 {list(row.seasons_covered)}）不自动放行"

    # 2. 季号核验：即使 TMDB ID 相同，错季必拒
    if sub_season is not None:
        if row.season is None:
            return True, f"无法确认候选季号（目标第{int(sub_season)}季）"
        if int(row.season) != int(sub_season):
            return True, f"同作品但季号不符（目标 S{int(sub_season):02d}，候选 S{int(row.season):02d}）"

    # 3. 集数覆盖核验：无明确覆盖集的整季包暂不自动放宽
    if not row.covered_episodes:
        if row.is_season_pack:
            return True, "整季包未列明具体集数覆盖，暂不自动放宽"
        return True, "未识别到具体季集编号，无法安全入库"

    existing_set = {str(ep or "").strip().upper() for ep in (existing_episodes or ()) if str(ep or "").strip()}
    new_eps = tuple(ep for ep in row.covered_episodes if ep.upper() not in existing_set)
    row.new_episodes = new_eps
    if not new_eps:
        return True, "目标集数已全部入库，无需重复下载"
    return True, ""


def matches(row, sub):
    matched, reject = subscription_match_reason(row, sub)
    return matched and not reject


def _reject(row):
    p, c = row.policy, row.candidate
    if p.exclude_cam_and_trailer and (_match_cam_ts_marker(c.title)
            or re.search(r"\b(trailer|teaser|sample)\b|预告片|试看", c.title, re.I)):
        return "枪版、预告或样片"
    if p.include_regex and not re.search(p.include_regex, c.title, re.I):
        return "未命中包含规则"
    if p.exclude_regex and re.search(p.exclude_regex, c.title, re.I):
        return "命中排除规则"
    if p.skip_hr and c.is_hr:
        return "命中 H&R 考核种，已按保号规则跳过"
    if c.promo == "unknown":
        if p.missing_promo_policy == "skip":
            return "缺少优惠信息"
    elif p.promo_mode != "any" and c.promo not in ("free", "2xfree"):
        if not (p.promo_mode == "half_or_free" and c.promo == "half"):
            return "下载优惠不符合要求"
    if c.seeders is not None and c.seeders < p.min_seeders:
        return "做种人数不足"
    if not p.min_size_mb * 2**20 <= c.size_bytes <= p.max_size_gb * 2**30:
        return "种子体积超出限制"
    if (_RAW.search(c.title) or row.category == "uhd_bluray") and not p.allow_raw_disc:
        return "未开启原盘下载"
    if row.tier_rank > p.tier_order.index(p.min_tier):
        return "低于最低画质"
    if (p.exclude_dv_profile5_only and re.search(r"(?:dv|dovi|dolby.?vision)[ ._-]*(?:profile|p)?[ ._-]*0?5", c.title, re.I)
            and not re.search("hdr", c.title, re.I)):
        return "单层杜比视界"
    return ""


def already_pushed(row, history, hashes, infohash=""):
    c, p = row.candidate, row.policy
    if (infohash or c.infohash or "").lower() in hashes:
        return True
    for item in history:
        if item.get("status") in ("failed", "removed"):
            continue
        if item.get("guid_hash") == c.guid_hash:
            return True
        if (row.subscription_id and item.get("subscription_id") == row.subscription_id
                and row.covered_episodes and set(row.covered_episodes).issubset(item.get("episodes", ()))):
            return True
        if (row.subscription_id or p.dedup_same_work_episode) and row.dedup_key == item.get("dedup_key"):
            old = item.get("tier")
            if (row.subscription_id or not p.allow_quality_upgrade or old not in p.tier_order
                    or row.tier_rank >= p.tier_order.index(old)):
                return True
    return False


def existing(state, torrents, policy):
    history = [item for item in state["pushed_history"] if item.get("status") not in ("failed", "removed")]
    hashes = {h["infohash"].lower() for h in history if h.get("infohash")}
    hashes.update(key.lower() for key, watch in state.get("torrent_watch", {}).items()
                  if watch.get("status") == "inflight")
    for task in torrents:
        hashes.add(task["hash"].lower())
        if task.get("state") in ("error", "missingFiles") or task.get("error"):
            continue
        row = describe(NormalizedTorrentCandidate(task["name"][:512]), policy)
        history.append({"dedup_key": row.dedup_key, "tier": row.tier})
    return history, hashes


def evaluate_and_rank_candidates(
    candidates, policy, history=(), hashes=(), *, subscription=None, episodes=(), include_subscription_rejections: bool = False,
):
    if subscription:
        policy = policy.model_copy(update=dict(skip_hr=subscription.skip_hr, promo_mode=subscription.promo_mode,
                                               min_tier=subscription.min_tier or policy.min_tier))
    rows = []
    for candidate in candidates:
        row = describe(candidate, policy)
        if subscription:
            relevant, sub_reject = subscription_match_reason(row, subscription, existing_episodes=episodes)
            if not relevant:
                continue
            row.subscription_id = subscription.id
            row.category = subscription.category
            if sub_reject:
                if include_subscription_rejections or (row.tmdb_id and getattr(subscription, "tmdb_id", None) == row.tmdb_id) or row.work in _sub_title_keys(subscription):
                    row.reject_reason = sub_reject
                    rows.append(row)
                continue
        row.reject_reason = _reject(row)
        if not row.reject_reason:
            if row.covered_episodes and episodes and all(ep in episodes for ep in row.covered_episodes):
                row.reject_reason = "目标集数已全部入库，无需重复下载"
            elif row.episode in episodes or already_pushed(row, history, hashes):
                row.reject_reason = "已推送或下载器中已存在"
        rows.append(row)
    return sorted(rows, key=lambda r: (bool(r.reject_reason), r.tier_rank, -r.score, -(r.candidate.seeders or 0)))
