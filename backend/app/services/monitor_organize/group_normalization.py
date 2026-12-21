"""同目录继承与同作品聚类的人工锁、冲突和跨剧保护。"""
from typing import Any

from app.services.monitor_organize import identify


def _protected_member(entry, ov):
    state = entry.get("state") or {}
    reason = str(state.get("reason") or "").casefold()
    return (getattr(ov, "locked", False) or getattr(ov, "skip", False) or getattr(ov, "title", None)
            or state.get("locked") or state.get("is_pack") or "冲突" in reason or "conflict" in reason)


def _anchor_rank(e: dict[str, Any]) -> tuple[Any, ...]:
    st = e.get("state") or {}
    title = str(st.get("title") or "").strip()
    valid_title = bool(title) and not identify._is_residue_title(title)
    has_tmdb = 1 if st.get("tmdb_id") else 0
    stage = str(st.get("stage") or "")
    stage_score = {"lineage": 5, "fingerprint": 4, "tmdb": 3, "ai": 2, "rule": 1}.get(stage, 0)
    conf = float(st.get("confidence") or 0.0)
    has_cjk = 1 if any("\u4e00" <= ch <= "\u9fff" for ch in title) else 0
    has_year = 1 if st.get("year") else 0
    locked = bool(st.get("locked") or getattr(e.get("override"), "locked", False))
    return (valid_title, locked, has_tmdb, stage_score, round(conf, 3), has_cjk, has_year, len(title))


def normalize_prepared_groups(prepared: list[dict[str, Any]], *, log: list[str] | None = None) -> None:
    """R2-27 + R2-29 + v2.39.10: 同作品/同目录组级标题、年份与 TMDB ID 归一及同目录多数继承。

    防止 AI 兜底逐文件独立返回不同标题导致同一部剧的同一季被拆成多个目录；
    同时当同一非结构目录下 ≥2/3（且至少 2 个）文件高置信度命中同一个剧集/综艺 TMDB ID 时，
    同目录下因无片名而未命中或类型为 None 的衍生文件（如 `加更版.mp4`、`纯享_03.mkv`）自动继承该作品。
    """
    # v2.39.10 防线 3 + v2.39.11 合集免疫 & ≥2/3 高置信投票门槛
    from app.services.monitor_organize.identify_normalizers import is_no_vote_collection_dir

    from app.services.monitor_organize.dir_consensus import _has_conflicting_foreign_title, normalize_title_key
    dir_buckets: dict[str, list[dict[str, Any]]] = {}
    for entry in prepared:
        ov = entry.get("override")
        if getattr(ov, "skip", False) or getattr(ov, "title", None):
            continue
        record = entry.get("record")
        parent_rel = str(getattr(record, "parent_rel", "") or "").strip().replace("\\", "/")
        if not parent_rel:
            continue
        parent_leaf = parent_rel.rsplit("/", 1)[-1]
        if (
            not parent_leaf
            or identify.is_structural_or_library_dir(parent_leaf)
            or is_no_vote_collection_dir(parent_leaf)
        ):
            continue
        dir_buckets.setdefault(parent_rel.lower(), []).append(entry)

    mixed_dirs = set()
    for _dkey, d_members in dir_buckets.items():
        if len(d_members) < 2:
            continue
        votes: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for e in d_members:
            if _protected_member(e, e.get("override")):
                continue
            st = e.get("state") or {}
            tid = str(st.get("tmdb_id") or "").strip()
            mt = str(e.get("media_type") or st.get("media_type") or "").strip().lower()
            if tid and mt == "tv" and not st.get("needs_confirm"):
                votes.setdefault((mt, tid), []).append(e)
        if not votes:
            continue
        (win_mt, win_tid), win_entries = max(votes.items(), key=lambda kv: len(kv[1]))
        # 严格 ≥2/3 高置信投票门槛（且至少 2 个文件；拦截 50% 杂盘目录如 2/4，放行 2/3 或 3/4 同剧衍生文件）
        if len(win_entries) < 2 or (len(win_entries) * 3 < len(d_members) * 2):
            mixed_dirs.add(f"dir:{_dkey}")
            continue
        donor = win_entries[0]
        d_state = donor.get("state") or {}
        d_title = str(d_state.get("title") or "").strip()
        if not d_title or identify._is_residue_title(d_title):
            continue
        d_year = d_state.get("year")
        d_cat = donor.get("category")
        d_cat_dir = donor.get("category_dir")
        d_details = donor.get("details")
        d_title_keys = {k for k in (normalize_title_key(d_title), normalize_title_key(str(d_state.get("alt_title") or ""))) if k}
        inherited_cnt = 0
        for m in d_members:
            m_st = m.get("state") or {}
            if _protected_member(m, m.get("override")) or m_st.get("is_extra"):
                continue
            if str(m_st.get("tmdb_id") or "").strip():
                continue
            m_rec_name = str(getattr(m.get("record"), "name", "") or "").strip()
            if m_rec_name and _has_conflicting_foreign_title(m_rec_name, d_title_keys):
                continue
            m_st["title"] = d_title
            m_st["tmdb_id"] = win_tid
            m_st["media_type"] = win_mt
            m["media_type"] = win_mt
            if d_year and not m_st.get("year"):
                m_st["year"] = d_year
            if d_details and not m.get("details"):
                m["details"] = d_details
            if d_cat and d_cat != "未分类" and (not m.get("category") or m.get("category") == "未分类"):
                m["category"] = d_cat
                m["category_dir"] = d_cat_dir or d_cat
            if m_st.get("season") is None and d_state.get("season") is not None:
                m_st["season"] = d_state.get("season")
            if m_st.get("needs_confirm") and (m_st.get("episode") is not None or m_st.get("period_no") is not None):
                m_st["needs_confirm"] = False
            m_st["reason"] = "；".join(filter(None, (m_st.get("reason"), f"同目录上下文继承→{d_title}(TMDB:{win_tid})")))
            m["work_key"] = f"{win_mt}|{d_title}"
            inherited_cnt += 1
        if inherited_cnt and log is not None:
            log.append(f"同目录上下文继承：为 {inherited_cnt} 个同目录衍生文件继承「{d_title}」(TMDB:{win_tid})")

    clusters: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for entry in prepared:
        ov = entry.get("override")
        if getattr(ov, "skip", False) or getattr(ov, "title", None):
            continue
        state = entry.get("state") or {}
        reason = str(state.get("reason") or "").casefold()
        if "冲突" in reason or "conflict" in reason:
            continue
        media_type = str(entry.get("media_type") or state.get("media_type") or "").strip().lower()
        if media_type not in ("tv", "movie"):
            continue
        record = entry.get("record")
        parent_rel = str(getattr(record, "parent_rel", "") or "").strip().replace("\\", "/")
        parent_leaf = parent_rel.rsplit("/", 1)[-1] if parent_rel else ""
        if parent_leaf and is_no_vote_collection_dir(parent_leaf):
            continue
        parent_is_structural = (not parent_leaf) or identify.is_structural_or_library_dir(parent_leaf)
        parent_work = str(entry.get("parent_work_title") or "").strip()
        if parent_work:
            ckey = f"work:{identify._normalize_for_compare(parent_work)}"
        elif parent_rel and not parent_is_structural and media_type == "tv":
            ckey = f"dir:{parent_rel.lower()}"
        elif state.get("tmdb_id"):
            ckey = f"tmdb:{state.get('tmdb_id')}"
        else:
            norm_t = identify._normalize_for_compare(str(state.get("title") or ""))
            if not norm_t:
                continue
            ckey = f"title:{norm_t}"
        clusters.setdefault((media_type, ckey), []).append(entry)

    for (_mt, _ckey), members in clusters.items():
        if len(members) < 2:
            continue

        anchor = max(members, key=_anchor_rank)
        a_state = anchor.get("state") or {}
        a_title = str(a_state.get("title") or "").strip()
        if not a_title or identify._is_residue_title(a_title):
            continue
        a_year = a_state.get("year")
        a_tmdb_id = a_state.get("tmdb_id")
        a_cat = anchor.get("category")
        a_cat_dir = anchor.get("category_dir")
        unified_count = 0

        for member in members:
            if _protected_member(member, member.get("override")):
                continue
            m_state = member.get("state") or {}
            if m_state.get("tmdb_id") and str(m_state["tmdb_id"]) != str(a_tmdb_id):
                continue
            keys = {normalize_title_key(a_title), normalize_title_key(str(a_state.get("alt_title") or ""))} - {""}
            filename = str(getattr(member.get("record"), "name", "") or "")
            if filename and _has_conflicting_foreign_title(filename, keys):
                continue
            m_title = str(m_state.get("title") or "").strip()
            # 同目录聚类不能绕过投票门槛给无片名的衍生文件补身份。
            if _ckey in mixed_dirs and not m_state.get("tmdb_id") and not m_title:
                continue
            changed = False
            if m_title != a_title:
                m_state["title"] = a_title
                changed = True
            if a_year and not m_state.get("year"):
                m_state["year"] = a_year
                changed = True
            if a_tmdb_id and not m_state.get("tmdb_id"):
                m_state["tmdb_id"] = a_tmdb_id
                changed = True
            if a_cat and a_cat != "未分类" and (not member.get("category") or member.get("category") == "未分类"):
                member["category"] = a_cat
                member["category_dir"] = a_cat_dir or a_cat
                changed = True
            if changed and m_state.get("needs_confirm") and not a_state.get("needs_confirm"):
                if member.get("media_type") == "tv" and m_state.get("has_explicit_episode") and "冲突" not in str(m_state.get("reason") or ""):
                    m_state["needs_confirm"] = False
            if changed:
                unified_count += 1
                m_state["reason"] = (
                    (str(m_state.get("reason") or "") + "；" if m_state.get("reason") else "")
                    + f"组级归一→{a_title}"
                )
            member["work_key"] = f"{member.get('media_type') or 'unknown'}|{a_title}"

        if unified_count and log is not None:
            log.append(f"组级归一：将 {unified_count}/{len(members)} 个同组文件标题统一为「{a_title}」")
