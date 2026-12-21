"""v3.2.0 监控整理识别升维：目录共识投票（思路 2）与集数结构消歧（思路 3）。

纯内存无外部网络 I/O：
1. `apply_directory_consensus_voting`：同一受管子目录（排除扁平根 `/` 与顶层下载根）内批量识别结果，
   当 `>= 3` 个视频中 `>= 80%` 高置信度锁定同一 TV/动漫 `(media_type, tmdb_id)` 时，对剩余未确认、
   非 `locked=True`、无冲突外剧名且具合法集号的条目自动继承该目录共识作品身份（记录 `consensus_inherited=True`）。
2. `compute_episode_structure_tiebreak_delta` / `apply_episode_structure_tiebreak`：
   当同名多 TMDB 候选分差接近时，依据目录真实视频集数与候选 `media_type` / `number_of_episodes` / 季集数区间
   计算温和决胜微调（`[-0.08, +0.08]`），避免 30 集国产剧被 8 集翻拍版或同名电影抢位。
"""

from __future__ import annotations

from app.services import pro_engine_bridge as _pro

from collections import Counter
import copy
import logging
import math
import posixpath
import re
from typing import Any

from app.services.media_parser import (
    is_no_vote_collection_dir,
    is_residue_title,
    is_stop_root_dir,
    is_transparent_wrapper_dir,
    normalize_title_key,
    parse_media_path,
)
from app.services.media_parser.types import is_video_filename

logger = logging.getLogger(__name__)
_TIEBREAK_CAP = 0.08
_TIEBREAK_CLOSE_GAP = 0.16


def _get_field(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _set_field(item: Any, name: str, value: Any) -> None:
    if isinstance(item, dict):
        item[name] = value
        return
    if hasattr(item, name) or hasattr(item, "__dict__"):
        setattr(item, name, value)


def _safe_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    s = str(raw).strip()
    if s and (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
        return int(s)
    return None


def _norm_dir(path: str | None) -> str:
    s = str(path or "").strip().replace("\\", "/")
    if not s:
        return ""
    s = "/" + s.strip("/")
    return "" if s == "/" else s


def _item_parent_dir(item: Any) -> str:
    pdir = _norm_dir(_get_field(item, "parent_dir", ""))
    if pdir:
        return pdir
    opath = str(_get_field(item, "origin_path", "") or "").strip().replace("\\", "/")
    if "/" in opath:
        return _norm_dir(posixpath.dirname(opath))
    return ""


def _is_eligible_consensus_dir(dir_path: str, *, source_root: str = "") -> bool:
    """排除扁平根 `/`、顶层下载根 `source_root`、以及分类根/透明包装/合集禁投票目录。"""
    norm_d = _norm_dir(dir_path)
    if not norm_d:
        return False
    norm_root = _norm_dir(source_root)
    if norm_root and norm_d.lower() == norm_root.lower():
        return False
    segs = [s.strip() for s in norm_d.strip("/").split("/") if s.strip()]
    if not segs:
        return False
    leaf = segs[-1]
    if is_stop_root_dir(leaf) or is_transparent_wrapper_dir(leaf) or is_no_vote_collection_dir(leaf):
        return False
    return True


def _extract_valid_episode_no(item: Any, origin_name: str) -> int | None:
    ev = _safe_int(_get_field(item, "episode", None))
    if ev is not None and ev > 0:
        return ev
    ir = parse_media_path(origin_name, parent_dir="", treat_as_path=False)
    if ir.is_extra or ir.is_special:
        return None
    if ir.ep_start is not None and int(ir.ep_start) > 0:
        return int(ir.ep_start)
    return None


def _safe_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        logger.debug("dir_consensus ignore non-float confidence=%r: %s", raw, exc)
        return None
    if math.isnan(val) or math.isinf(val):
        return None
    return val


_CN_NUM_MAP: dict[str, int] = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _parse_cn_or_int_season(token: str) -> int | None:
    s = str(token or "").strip()
    if not s:
        return None
    if s.isdigit():
        val = int(s)
        return val if val >= 0 else None
    if s in _CN_NUM_MAP:
        return _CN_NUM_MAP[s]
    if s.startswith("十") and len(s) == 2 and s[1] in _CN_NUM_MAP:
        return 10 + _CN_NUM_MAP[s[1]]
    if len(s) == 2 and s[0] in _CN_NUM_MAP and s[1] == "十":
        return _CN_NUM_MAP[s[0]] * 10
    if len(s) == 3 and s[0] in _CN_NUM_MAP and s[1] == "十" and s[2] in _CN_NUM_MAP:
        return _CN_NUM_MAP[s[0]] * 10 + _CN_NUM_MAP[s[2]]
    return None


_RE_SEASON_TAIL_STRIP = re.compile(
    r"(?:第\s*([0-9一二两三四五六七八九十]{1,3})\s*季|Season\s*0*(\d{1,2})|(?<![A-Za-z0-9])S0*(\d{1,2}))\s*$",
    re.IGNORECASE,
)
_RE_SEASON_EXPLICIT = re.compile(
    r"(?:第\s*([0-9一二两三四五六七八九十]{1,3})\s*季|Season\s*0*(\d{1,2})|(?<![A-Za-z0-9])S0*(\d{1,2})(?=E\d|[^A-Za-z0-9]|$))",
    re.IGNORECASE,
)


def _extract_explicit_season_no(item: Any, origin_name: str) -> int | None:
    sv = _safe_int(_get_field(item, "season", None))
    if sv is not None and sv >= 0:
        return sv
    ir = parse_media_path(origin_name, parent_dir="", treat_as_path=False)
    if ir.season is not None:
        s_ir = _safe_int(ir.season)
        if s_ir is not None and s_ir >= 0:
            return s_ir
    for candidate_txt in (str(ir.clean_title or ""), str(origin_name or "")):
        m = _RE_SEASON_EXPLICIT.search(candidate_txt)
        if m:
            tok = next((g for g in m.groups() if g), "")
            parsed_sn = _parse_cn_or_int_season(tok)
            if parsed_sn is not None and parsed_sn >= 0:
                return parsed_sn
    return None


_CONFLICT_LOCK_MARKERS = (
    "冲突",
    "conflict",
    "占用",
    "已存在",
    "防覆盖",
    "target exists",
    "duplicate",
    "applied",
)


def _has_conflicting_foreign_title(origin_name: str, win_title_keys: set[str], *, win_season: int | None = None) -> bool:
    """仅看文件名自身清洗出的片名：若明确指向另一部非空非残渣剧名，或带有与共识季不同的显式季标，严禁被目录共识覆写。"""
    if not win_title_keys:
        return False
    ir = parse_media_path(origin_name, parent_dir="", treat_as_path=False)
    ct = str(ir.clean_title or "").strip()
    if not ct or is_residue_title(ct):
        return False
    ck = normalize_title_key(ct)
    if not ck or len(ck) < 2:
        return False
    if ck in win_title_keys:
        return False
    m_tail = _RE_SEASON_TAIL_STRIP.search(ct)
    if m_tail:
        tok = next((g for g in m_tail.groups() if g), "")
        tail_sn = _parse_cn_or_int_season(tok)
        # F-09: 带第二季/S02 等不同季标记时绝不剥离后放行（日漫/国漫续作常见独立 TMDB ID）
        if tail_sn is not None and (win_season is None or tail_sn != win_season):
            return True
        ct_no_season = _RE_SEASON_TAIL_STRIP.sub("", ct).strip()
        if ct_no_season and ct_no_season != ct:
            ck_base = normalize_title_key(ct_no_season)
            if ck_base and ck_base in win_title_keys:
                return False
    return True


def apply_directory_consensus_voting(
    items: list[Any],
    *,
    source_root: str = "",
    min_dir_videos: int = 3,
    quorum_ratio: float = 0.80,
) -> int:
    """思路 2：同受管子目录多数高置信 TV/动漫投票共识，补全剩余未确认合法集数条目，严守 locked/异剧边界。"""
    if not items:
        return 0
    by_dir: dict[str, list[Any]] = {}
    for it in items:
        oname = str(_get_field(it, "origin_name", "") or _get_field(it, "name", "") or "").strip()
        if not oname or not is_video_filename(oname):
            continue
        pdir = _item_parent_dir(it)
        if not _is_eligible_consensus_dir(pdir, source_root=source_root):
            continue
        by_dir.setdefault(pdir.lower(), []).append(it)

    inherited_total = 0
    for grp in by_dir.values():
        if len(grp) < max(3, int(min_dir_videos)):
            continue
        votes: Counter[tuple[str, int]] = Counter()
        exemplars: dict[tuple[str, int], list[Any]] = {}
        for it in grp:
            mt = str(_get_field(it, "media_type", "") or "").strip().lower()
            raw_tid = _get_field(it, "tmdb_id", None)
            status = str(_get_field(it, "status", "") or "").strip().lower()
            needs_confirm = bool(_get_field(it, "needs_confirm", False)) or status in ("needs_confirm", "skipped", "failed")
            conf = _get_field(it, "confidence", None)
            if mt not in ("tv", "anime") or not raw_tid or needs_confirm:
                continue
            tid = _safe_int(raw_tid)
            if tid is None or tid <= 0:
                continue
            # GLM 5.4 P1-2: 0 / 缺失 / 非法浮点置信度绝不计入高置信投票且不崩溃整批
            conf_val = _safe_float(conf)
            if conf_val is None or conf_val < 0.70:
                continue
            key = (mt, tid)
            votes[key] += 1
            exemplars.setdefault(key, []).append(it)

        if not votes:
            continue
        (win_mt, win_tid), win_cnt = votes.most_common(1)[0]
        if (win_cnt / float(len(grp))) < float(quorum_ratio):
            continue

        win_members = exemplars[(win_mt, win_tid)]
        win_title = next((str(_get_field(m, "title", "") or "").strip() for m in win_members if _get_field(m, "title", "")), "")
        win_year = next((_get_field(m, "year", None) for m in win_members if _get_field(m, "year", None)), None)
        win_seasons: set[int] = set()
        for m in win_members:
            sn_val = _safe_int(_get_field(m, "season", None))
            if sn_val is not None:
                win_seasons.add(sn_val)
        win_season = next(iter(win_seasons)) if len(win_seasons) == 1 else None
        win_title_keys = {
            normalize_title_key(str(_get_field(m, k, "") or ""))
            for m in win_members
            for k in ("title", "alt_title")
            if str(_get_field(m, k, "") or "").strip()
        }
        win_title_keys.discard("")

        # F-09 + GLM 5.4 P1-1: 统计同批已占用的 (tmdb_id, season, episode) 槽位，禁止共识撞号
        occupied_slots: set[tuple[int, int, int]] = set()
        for m in grp:
            m_tid = _safe_int(_get_field(m, "tmdb_id", None))
            m_status = str(_get_field(m, "status", "") or "").strip().lower()
            m_confirm = bool(_get_field(m, "needs_confirm", False)) or m_status == "needs_confirm"
            if m_tid == win_tid and not m_confirm:
                m_sn = _safe_int(_get_field(m, "season", None))
                m_ep = _safe_int(_get_field(m, "episode", None))
                if m_ep is not None and m_ep > 0:
                    occupied_slots.add((win_tid, m_sn if m_sn is not None else (win_season if win_season is not None else 1), m_ep))

        for it in grp:
            cur_status = str(_get_field(it, "status", "") or "").strip().lower()
            cur_action = str(_get_field(it, "action", "") or "").strip().lower()
            if (
                bool(_get_field(it, "locked", False))
                or bool(_get_field(it, "is_override", False))
                or cur_action == "skip"
                or cur_status == "skipped"
            ):
                continue
            cur_tid = _get_field(it, "tmdb_id", None)
            cur_tid_int = _safe_int(cur_tid)
            cur_confirm = bool(_get_field(it, "needs_confirm", False)) or cur_status == "needs_confirm"
            if cur_tid and not cur_confirm:
                continue
            # 已命中同作品 TMDB ID 却仍标 needs_confirm（如 applied_conflict / 集号冲突保护）时绝不抹平保护锁
            if cur_tid_int == win_tid and cur_confirm:
                continue
            cur_reason_l = str(_get_field(it, "reason", "") or "").lower()
            if bool(_get_field(it, "applied_conflict", False)) or any(tok in cur_reason_l for tok in _CONFLICT_LOCK_MARKERS):
                continue
            oname = str(_get_field(it, "origin_name", "") or _get_field(it, "name", "") or "").strip()
            ep_no = _extract_valid_episode_no(it, oname)
            if ep_no is None:
                continue
            # F-09: 待救援条目自带显式季号（如 第二季 / S02 / Season 2）且与共识季不一致时，严禁跨季覆写
            explicit_sn = _extract_explicit_season_no(it, oname)
            if explicit_sn is not None and (win_season is None or explicit_sn != win_season):
                continue
            if _has_conflicting_foreign_title(oname, win_title_keys, win_season=win_season):
                continue
            target_season = explicit_sn if explicit_sn is not None else (win_season if win_season is not None else 1)
            if (win_tid, target_season, ep_no) in occupied_slots:
                continue

            _set_field(it, "media_type", win_mt)
            _set_field(it, "tmdb_id", win_tid)
            if win_title:
                _set_field(it, "title", win_title)
            if win_year and not _get_field(it, "year", None):
                _set_field(it, "year", win_year)
            if _get_field(it, "season", None) is None:
                _set_field(it, "season", target_season)
            if _get_field(it, "episode", None) is None:
                _set_field(it, "episode", ep_no)
            _set_field(it, "needs_confirm", False)
            _set_field(it, "consensus_inherited", True)
            occupied_slots.add((win_tid, target_season, ep_no))
            cur_reason = str(_get_field(it, "reason", "") or "").strip()
            note = f"目录共识投票继承 TMDB:{win_tid}"
            if note not in cur_reason:
                _set_field(it, "reason", f"{cur_reason}；{note}" if cur_reason else note)
            inherited_total += 1

    return inherited_total


def apply_prepared_directory_consensus(
    prepared: list[dict[str, Any]],
    *,
    source_root: str = "",
    log: list[str] | None = None,
    min_dir_videos: int = 3,
    quorum_ratio: float = 0.80,
) -> int:
    """在规划层命名渲染之前对 `prepared` 条目执行目录共识投票，确保被救援项完整生成 `status=planned` 与目标路径。"""
    if not prepared:
        return 0
    norm_root = _norm_dir(source_root)
    proxies: list[dict[str, Any]] = []
    donors_by_dir_tid: dict[tuple[str, int], dict[str, Any]] = {}

    for entry in prepared:
        record = entry.get("record")
        rec_name = str(getattr(record, "name", "") or "").strip()
        parent_rel = str(getattr(record, "parent_rel", "") or "").strip().replace("\\", "/")
        if parent_rel:
            full_parent = _norm_dir(posixpath.join(norm_root or "/", parent_rel.strip("/")))
        else:
            full_parent = norm_root
        state = entry.get("state") or {}
        ov = entry.get("override")
        is_locked_or_skip = (
            ov is not None
            or bool(state.get("excluded_by_keyword"))
            or str(entry.get("work_key") or "").startswith("skip|")
        )
        cur_confirm = bool(state.get("needs_confirm", False))
        cur_tid = _safe_int(state.get("tmdb_id"))
        if not is_locked_or_skip and cur_tid and cur_tid > 0 and not cur_confirm:
            donors_by_dir_tid.setdefault((full_parent.lower(), cur_tid), entry)
        proxies.append(
            {
                "origin_name": rec_name,
                "parent_dir": full_parent,
                "media_type": str(entry.get("media_type") or state.get("media_type") or "").strip().lower(),
                "tmdb_id": state.get("tmdb_id"),
                "title": str(state.get("title") or ""),
                "alt_title": str(state.get("alt_title") or ""),
                "year": state.get("year"),
                "season": state.get("season"),
                "episode": state.get("episode"),
                "confidence": state.get("confidence"),
                "needs_confirm": cur_confirm,
                "locked": is_locked_or_skip,
                "is_override": ov is not None,
                "action": "skip" if is_locked_or_skip else "",
                "status": "skipped" if is_locked_or_skip else ("needs_confirm" if cur_confirm else "planned"),
                "reason": str(state.get("reason") or ""),
                "_entry": entry,
            }
        )

    inherited = apply_directory_consensus_voting(
        proxies,
        source_root=source_root,
        min_dir_videos=min_dir_videos,
        quorum_ratio=quorum_ratio,
    )
    if not inherited:
        return 0

    for proxy in proxies:
        if not proxy.get("consensus_inherited"):
            continue
        entry = proxy["_entry"]
        state = entry.get("state")
        if not isinstance(state, dict):
            state = {}
            entry["state"] = state
        win_mt = str(proxy.get("media_type") or "tv").strip().lower() or "tv"
        win_tid = _safe_int(proxy.get("tmdb_id"))
        win_title = str(proxy.get("title") or "").strip()
        entry["media_type"] = win_mt
        state["media_type"] = win_mt
        state["tmdb_id"] = win_tid
        if win_title:
            state["title"] = win_title
        if proxy.get("year") and not state.get("year"):
            state["year"] = proxy["year"]
        if proxy.get("season") is not None and state.get("season") is None:
            state["season"] = proxy["season"]
        if proxy.get("episode") is not None and state.get("episode") is None:
            state["episode"] = proxy["episode"]
        state["has_explicit_episode"] = True
        state["needs_confirm"] = False
        state["consensus_inherited"] = True
        state["reason"] = str(proxy.get("reason") or "")
        if not state.get("stage") or state.get("stage") == "rule":
            state["stage"] = "tmdb"
        donor = donors_by_dir_tid.get((str(proxy.get("parent_dir") or "").lower(), win_tid)) if (win_tid and win_tid > 0) else None
        if donor is not None:
            if donor.get("details") and not entry.get("details"):
                entry["details"] = copy.deepcopy(donor["details"])
            d_cat = donor.get("category")
            if d_cat and d_cat != "未分类" and (not entry.get("category") or entry.get("category") == "未分类"):
                entry["category"] = d_cat
                entry["category_dir"] = donor.get("category_dir") or d_cat
        if win_title or win_tid:
            entry["work_key"] = f"{win_mt}|{win_tid}|{win_title}" if win_tid else f"{win_mt}|{win_title}"

    if log is not None:
        log.append(f"目录共识投票：为 {inherited} 个未确认文件继承同目录高置信作品身份")
    return inherited


def _extract_candidate_episode_count(candidate: dict[str, Any]) -> int | None:
    iv = _safe_int(candidate.get("number_of_episodes"))
    if iv is not None and iv > 0:
        return iv
    seasons = candidate.get("seasons")
    if isinstance(seasons, list) and seasons:
        total = 0
        for s in seasons:
            if not isinstance(s, dict):
                continue
            sn = _safe_int(s.get("season_number"))
            ec = _safe_int(s.get("episode_count"))
            if sn and sn > 0 and ec and ec > 0:
                total += ec
        if total > 0:
            return total
    return None


def compute_episode_structure_tiebreak_delta(
    candidate: dict[str, Any],
    *,
    dir_episode_count: int | None,
) -> float:
    return _pro.call("identify",
        "compute_episode_structure_tiebreak_delta",
        0.0,
        candidate,
        dir_episode_count=dir_episode_count)


def apply_episode_structure_tiebreak(
    scored: list[tuple[float, dict[str, Any]]],
    *,
    dir_episode_count: int | None,
) -> list[tuple[float, dict[str, Any]]]:
    return _pro.call("identify", "apply_episode_structure_tiebreak", scored, scored, dir_episode_count=dir_episode_count)


__all__ = [
    "apply_directory_consensus_voting",
    "apply_episode_structure_tiebreak",
    "compute_episode_structure_tiebreak_delta",
]
