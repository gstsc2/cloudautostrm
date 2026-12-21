"""库内重整路径校验、云盘扫描、刮削/刷库后处理与综艺编集辅助。"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
import posixpath
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.services.library_repair.jobs_store import (
    _ACTIVE_ROOTS,
    _REPAIR_JOBS,
    _REPAIR_LOCK,
    _LibraryRepairCancelled,
    _serialize_repair_job,
)
from app.services.monitor_organize import applier, classify, identify, naming, scanner

logger = logging.getLogger(__name__)

def _norm_root(path: str | None) -> str:
    cleaned = str(path or "/媒体库").strip().replace("\\", "/")
    if not cleaned:
        return "/媒体库"
    return "/" + cleaned.strip("/") if cleaned != "/" else "/"


def _normalize_optional_target_dir(target_dir: str | None) -> str | None:
    """校验可选自定义移动目标目录：留空返 None，非空必须为绝对路径且禁止包含 `..` 路径穿越。"""
    raw = str(target_dir or "").strip().replace("\\", "/")
    if not raw:
        return None
    from app.core.errors import bad_request

    if not raw.startswith("/") or any(part == ".." for part in raw.split("/")):
        raise bad_request(
            "LIBRARY_REPAIR_INVALID_TARGET_DIR",
            f"目标目录路径不合法：{raw}（必须以 / 开头且不能包含 ..）",
        )
    norm = _norm_root(raw)
    if norm == "/":
        raise bad_request("LIBRARY_REPAIR_INVALID_TARGET_DIR", "目标目录不能直接设置为网盘根目录 /")
    return norm


def _is_within_root(path: str, root: str) -> bool:
    p = _norm_root(path)
    r = _norm_root(root)
    if r == "/":
        return p.startswith("/")
    return p == r or p.startswith(r + "/")


def _pick_account_and_adapter(db: Session, account_id: int | None = None, account_name: str | None = None) -> tuple[DriveAccount, Any]:
    from app.core.errors import bad_request, not_found
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.extensions.runtime.adapter_registry import AdapterRegistry

    account: DriveAccount | None = None
    if account_id:
        account = db.get(DriveAccount, int(account_id))
    elif account_name:
        account = db.scalars(select(DriveAccount).where(DriveAccount.name == str(account_name).strip())).first()
    else:
        account = db.scalars(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc())
        ).first()
    if account is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "未找到可用的网盘账号")

    cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
    cookie = AdapterRegistry.serialize_config(account.drive_type, cfg)
    adapter = AdapterFactory.create_adapter(account.drive_type, cookie, config=cfg, account_name=account.name,
                                            generation=(account.id, account.credential_epoch))
    if adapter is None:
        raise bad_request("ADAPTER_UNAVAILABLE", f"账号「{account.name}」驱动实例创建失败")
    if not getattr(adapter, "is_active", False):
        if not adapter.init():
            err = str(getattr(adapter, "last_init_error", "") or "驱动初始化失败")
            raise bad_request("ADAPTER_INIT_FAILED", f"账号「{account.name}」初始化失败：{err}")
    return account, adapter


def _scan_remote_video_files(
    adapter: Any,
    scan_root: str,
    *,
    max_items: int = 200,
    exts: tuple[str, ...] = scanner.DEFAULT_VIDEO_EXTS,
    progress_cb: Callable[[int, int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> list[dict[str, Any]]:
    """逐层 ls_dir 扫描库内视频文件（不依赖 path_to_fid 解析新路径）。"""
    root_norm = _norm_root(scan_root)
    root_fid = applier.resolve_fid_with_fallback(adapter, root_norm)
    if not root_fid:
        return []

    found: list[dict[str, Any]] = []
    queue: list[tuple[str, str]] = [(root_fid, root_norm)]
    visited_fids: set[str] = set()
    scanned_dirs = 0
    while queue and len(found) < max_items:
        if cancel_event is not None and cancel_event.is_set():
            raise _LibraryRepairCancelled("扫描阶段已取消")
        cur_fid, cur_path = queue.pop(0)
        if cur_fid in visited_fids:
            continue
        visited_fids.add(cur_fid)
        scanned_dirs += 1
        if callable(progress_cb):
            progress_cb(scanned_dirs, len(found), cur_path)
        for entry in applier._list_entries(adapter, cur_fid):
            name = applier._entry_name(entry)
            fid = str(entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id") or "").strip()
            if not name or not fid:
                continue
            full_path = applier.norm_join(cur_path, name)
            if applier._entry_is_dir(entry):
                queue.append((fid, full_path))
                continue
            # R2-40: scanner.is_video_name 需要显式传入 exts 扩展名集合
            if not scanner.is_video_name(name, exts):
                continue
            rel_path = full_path[len(root_norm) :].lstrip("/") if full_path.startswith(root_norm) else name
            parent_rel = posixpath.dirname(rel_path) if "/" in rel_path else ""
            found.append(
                {
                    "fid": fid,
                    "name": name,
                    "full_path": full_path,
                    "parent_path": cur_path,
                    "parent_fid": cur_fid,
                    "rel_path": rel_path,
                    "parent_rel": parent_rel,
                    "size": applier._entry_size(entry),
                }
            )
            if len(found) >= max_items:
                break
    return found


def _refresh_cache_and_rebuild_strm(
    db: Session,
    *,
    account_id: int | None,
    root_norm: str,
    extra_refresh_dirs: list[str] | None = None,
    trigger: str,
    adapter_override: Any = None,
) -> dict[str, Any]:
    """R2-60: 重整/回滚提交事务后，先刷新目标网盘 lsdir 缓存（含自定义目标目录子树）再调用 rebuild_dl302_strm。"""
    from app.services.dl302_strm import rebuild_dl302_strm

    db.commit()
    cache_refreshed = False
    cache_refresh_error: str | None = None
    refresh_targets: list[str] = [root_norm]
    for d in extra_refresh_dirs or []:
        nd = _norm_root(d)
        if nd and nd not in refresh_targets and not any(_is_within_root(nd, existing) for existing in refresh_targets):
            refresh_targets.append(nd)
    if adapter_override is None and account_id and int(account_id) > 0:
        try:
            from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths

            for dir_to_refresh in refresh_targets:
                refresh_drive_account_lsdir_paths(
                    int(account_id),
                    savepath=dir_to_refresh,
                    relative_dir_paths=None,
                    source=trigger,
                    recursive_savepath=True,
                    allow_static_path_rescan=True,
                    include_static_base=False,
                    wait_if_busy=True,
                    max_wait_seconds=60.0,
                    trigger_strm=False,
                )
            cache_refreshed = True
            db.expire_all()
        except Exception as exc:
            cache_refresh_error = str(exc)
            logger.warning("library_repair(%s) lsdir cache refresh failed: %s", trigger, exc)

    strm_res = rebuild_dl302_strm(db, trigger=trigger)
    if isinstance(strm_res, dict):
        added = int(strm_res.get("added_files") or 0)
        updated = int(strm_res.get("updated_files") or 0)
        removed = int(strm_res.get("removed_files") or 0)
        unchanged = int(strm_res.get("unchanged_files") or 0)
        strm_res.setdefault("total_files", int(strm_res.get("generated_files") or 0))
        strm_res.setdefault("added", added)
        strm_res.setdefault("updated", updated)
        strm_res.setdefault("removed", removed)
        strm_res.setdefault("unchanged", unchanged)
        strm_res.setdefault("generated", added + updated)
        strm_res["cache_refreshed"] = cache_refreshed
        if cache_refresh_error:
            strm_res["cache_refresh_error"] = cache_refresh_error
    return strm_res


def _run_scoped_strm_scrape(
    db: Session,
    *,
    target_paths: list[str],
    overwrite: bool = True,
    download_images: bool = True,
) -> dict[str, Any]:
    """精准刮削指定文件夹/视频对应的本地 .strm 条目（绝不盲扫全库，零伪绿）。"""
    from app.models.strm_scrape import StrmScrapeItem
    from app.services.strm_scrape import scraper as strm_scraper

    clean_paths = [_norm_root(p) for p in target_paths if str(p or "").strip()]
    if not clean_paths:
        return {"ok": True, "matched": 0, "scraped": 0, "skipped": 0, "failed": 0, "message": "无待刮削文件"}

    try:
        strm_scraper.refresh_index(db)
        db.commit()
    except Exception as exc:
        logger.warning("library_repair scoped strm refresh_index failed: %s", exc)
        return {
            "ok": False,
            "matched": 0,
            "scraped": 0,
            "skipped": 0,
            "failed": len(clean_paths),
            "error": f"刷新本地 STRM 索引失败：{exc}",
            "message": f"刷新本地 STRM 索引失败：{exc}",
        }

    # 为每个目标网盘视频路径生成精确 .strm 相对路径（仅允许精确匹配或「单层账号前缀 + 完整相对路径」，禁止 2-3 级短后缀跨剧误匹配）
    target_strm_rels: list[str] = []
    target_file_names: set[str] = set()
    for p in clean_paths:
        rel_no_lead = p.lstrip("/")
        stem_rel, _ = posixpath.splitext(rel_no_lead)
        if not stem_rel:
            continue
        strm_rel = f"{stem_rel}.strm"
        target_strm_rels.append(strm_rel.lower())
        fn = posixpath.basename(strm_rel).lower()
        if fn:
            target_file_names.add(fn)

    if not target_strm_rels:
        return {"ok": True, "matched": 0, "scraped": 0, "skipped": 0, "failed": 0, "message": "无待刮削文件"}

    # SQL 按文件名精确筛选候选，避免将 StrmScrapeItem 全表载入内存
    from sqlalchemy import func

    candidate_rows: list[StrmScrapeItem] = []
    fn_list = sorted(target_file_names)
    chunk_size = 200
    for i in range(0, len(fn_list), chunk_size):
        chunk = fn_list[i : i + chunk_size]
        rows_chunk = list(
            db.scalars(
                select(StrmScrapeItem).where(func.lower(StrmScrapeItem.file_name).in_(chunk))
            ).all()
        )
        candidate_rows.extend(rows_chunk)

    rows_by_file_name: dict[str, list[StrmScrapeItem]] = {}
    for row in candidate_rows:
        fn_low = str(row.file_name or "").strip().lower()
        rows_by_file_name.setdefault(fn_low, []).append(row)

    matched_ids: list[int] = []
    ambiguous_targets: list[str] = []
    for target_rel in target_strm_rels:
        fn_low = posixpath.basename(target_rel)
        cands = rows_by_file_name.get(fn_low) or []
        exact_hits: list[int] = []
        account_prefix_hits: list[int] = []
        suffix_with_slash = "/" + target_rel
        for row in cands:
            r_low = str(row.rel_path or "").strip().lstrip("/").lower()
            if r_low == target_rel:
                exact_hits.append(int(row.id))
            elif r_low.endswith(suffix_with_slash):
                prefix_part = r_low[: -len(suffix_with_slash)]
                # 仅接受单层账号目录前缀（如 "夸克/媒体库/..."），不跨多级乱匹配
                if prefix_part and "/" not in prefix_part:
                    account_prefix_hits.append(int(row.id))

        hits = exact_hits if exact_hits else account_prefix_hits
        uniq_hits = sorted(set(hits))
        if len(uniq_hits) == 1:
            matched_ids.append(uniq_hits[0])
        elif len(uniq_hits) > 1:
            ambiguous_targets.append(f"{target_rel}（命中 {len(uniq_hits)} 条）")

    if ambiguous_targets:
        msg = (
            f"定向重刮削检测到同名多路径冲突，已拒绝自动覆写以防误伤其他剧集/账号："
            f"{'；'.join(ambiguous_targets[:5])}"
        )
        return {
            "ok": False,
            "matched": 0,
            "scraped": 0,
            "skipped": 0,
            "failed": len(ambiguous_targets),
            "ambiguous": ambiguous_targets[:20],
            "message": msg,
        }

    matched_ids = sorted(set(matched_ids))
    if not matched_ids:
        msg = "未在本地 STRM 索引中匹配到该文件夹的 .strm 文件（请确认已开启 STRM 生成并先同步目录）"
        return {
            "ok": False,
            "matched": 0,
            "scraped": 0,
            "skipped": 0,
            "failed": 0,
            "message": msg,
        }

    res = strm_scraper.scrape_items(
        db,
        item_ids=matched_ids,
        mode="overwrite" if overwrite else "missing_only",
        download_images=bool(download_images),
    )
    db.commit()
    res["matched"] = len(matched_ids)
    return res


def _refresh_emby_targets(db: Session, *, paths: list[str], account_id: int | None = None) -> dict[str, Any]:
    """v2.66.0 / v3.2.0-r16: 严格按指定目录局部刷新外部媒体库；云盘启用 STRM 时优先映射真实本地 STRM 相对目录，严禁退化为全服 /Library/Refresh。"""
    try:
        from app.models.drive_account import DriveAccount
        from app.services.dl302_strm_parts.media_refresh import (
            refresh_media_for_strm_dirty_dirs,
            resolve_strm_refresh_dir_for_cloud_path,
        )
        from app.services.media_post.refresh import refresh_all_enabled
        from app.services.storage_mutation_bus import emit_simple_mutation

        uniq_dirs = sorted({_norm_root(posixpath.dirname(p)) for p in paths if str(p or "").strip()})
        if not uniq_dirs:
            return {"ok": True, "skipped": True, "reason": "no_changed_dirs"}
        emit_simple_mutation(source="library_repair", ops=["rename"], paths=uniq_dirs, rebuild_strm=False, refresh_media=False)
        if account_id and int(account_id) > 0:
            acc_row = db.get(DriveAccount, int(account_id))
            if acc_row is not None:
                strm_root = ""
                mapped_rels: list[str] = []
                for raw_p in paths:
                    mapped = resolve_strm_refresh_dir_for_cloud_path(db, account=acc_row, cloud_path=str(raw_p or ""))
                    if mapped is not None:
                        s_root, s_rel = mapped
                        strm_root = strm_root or s_root
                        if s_rel and s_rel not in mapped_rels:
                            mapped_rels.append(s_rel)
                if mapped_rels and strm_root:
                    res = refresh_media_for_strm_dirty_dirs(
                        db, root_dir=strm_root, changed_dirs=mapped_rels, trigger="library_repair"
                    )
                    db.commit()
                    return res
        res = refresh_all_enabled(db, paths=uniq_dirs, trigger="library_repair")
        db.commit()
        return res
    except Exception as exc:
        logger.warning("library_repair refresh_emby failed: %s", exc)
        return {"ok": False, "error": str(exc)}


def get_repair_state() -> dict[str, Any]:
    with _REPAIR_LOCK:
        running = list(_ACTIVE_ROOTS.values())
        jobs_sorted = sorted(
            _REPAIR_JOBS.values(),
            key=lambda j: float(j.get("updated_mono") or 0.0),
            reverse=True,
        )
        active_jobs = [_serialize_repair_job(j, include_result=False) for j in jobs_sorted if not j.get("finished")]
        recent_jobs = [_serialize_repair_job(j, include_result=False) for j in jobs_sorted[:5]]
    return {
        "running": bool(running) or bool(active_jobs),
        "active_batches": running,
        "active_jobs": active_jobs,
        "recent_jobs": recent_jobs,
    }


def _is_variety_item(*, is_variety_flag: bool, category_dir: str, full_path: str) -> bool:
    """R2-64: 识别综艺文件（规则阶 is_variety 标志、分类目录或路径段命中「综艺」）。"""
    if is_variety_flag:
        return True
    cat = str(category_dir or "")
    if "综艺" in cat:
        return True
    norm_p = "/" + str(full_path or "").replace("\\", "/").strip("/") + "/"
    return "/综艺/" in norm_p


def _resolve_preview_scope(root_norm: str, scope: str | None) -> tuple[str, str]:
    """R2-75: 统一归一化 scope（兼容 /媒体库/电视剧/综艺、媒体库/电视剧/综艺、电视剧/综艺 三种写法），保留越界检测。"""
    raw = str(scope or "").strip().replace("\\", "/")
    if not raw or raw == "/":
        return root_norm, ""
    root_stripped = root_norm.strip("/")
    if raw.startswith("/"):
        cand = _norm_root(raw)
        if _is_within_root(cand, root_norm):
            rel = cand[len(root_norm) :].lstrip("/") if root_norm != "/" else cand.lstrip("/")
            return cand, rel
        return cand, raw.strip("/")
    trimmed = raw.strip("/")
    if root_stripped and (trimmed == root_stripped or trimmed.startswith(root_stripped + "/")):
        rel = trimmed[len(root_stripped) :].lstrip("/")
    else:
        rel = trimmed
    scan_root = applier.norm_join(root_norm, rel) if rel else root_norm
    return scan_root, rel


_VARIETY_REPAIR_MODES = ("auto", "date_seq", "per_file", "slot", "tmdb_season", "keep_name")
_SEASON_DIR_LEAF_RE = re.compile(r"^(?:Season\s*\d{1,2}|S\d{1,2}|Specials)$", re.IGNORECASE)


def _normalize_variety_repair_mode(raw: str | None) -> str:
    val = str(raw or "auto").strip().lower()
    return val if val in _VARIETY_REPAIR_MODES else "auto"


def _dedup_category_against_root(root_norm: str, category: str) -> str:
    """当 root_norm 已经包含分类目录尾段（例如 root=/影视/综艺 且 category=电视剧/综艺）时，去重避免 `/影视/综艺/电视剧/综艺/` 套娃。"""
    cat_clean = str(category or "").strip().strip("/")
    if not cat_clean:
        return ""
    root_segs = [s.strip().lower() for s in str(root_norm or "").strip("/").split("/") if s.strip()]
    cat_segs = [s.strip().lower() for s in cat_clean.split("/") if s.strip()]
    if not root_segs or not cat_segs:
        return cat_clean
    # 1) root 尾部完整匹配 category（如 root=/媒体库/电视剧/综艺, category=电视剧/综艺）
    if len(root_segs) >= len(cat_segs) and root_segs[-len(cat_segs) :] == cat_segs:
        return ""
    # 2) root 尾段已等于 category 尾段（如 root=/影视/综艺, category=电视剧/综艺）
    if root_segs[-1] == cat_segs[-1]:
        return ""
    # 3) root 尾段等于 category 首段（如 root=/影视/电视剧, category=电视剧/综艺 -> 仅保留 综艺）
    if len(cat_segs) > 1 and root_segs[-1] == cat_segs[0]:
        return "/".join(cat_clean.split("/")[1:])
    return cat_clean


def _resolve_custom_target_dir(
    target_dir_norm: str,
    *,
    media_type: str,
    season_folder: str,
    do_rename: bool,
) -> str:
    """自定义 target_dir 归档：开启规范重命名且为剧集/综艺时自动补全 Season XX 子目录（若 target_dir 末尾尚非季目录）。"""
    if not do_rename or media_type != "tv" or not season_folder:
        return target_dir_norm
    leaf = str(target_dir_norm or "").rstrip("/").rsplit("/", 1)[-1]
    if _SEASON_DIR_LEAF_RE.match(leaf):
        if season_folder.lower() in ("season 00", "season 0", "s00", "specials") and leaf.lower() not in (
            "season 00",
            "season 0",
            "s00",
            "specials",
        ):
            parent = target_dir_norm.rstrip("/").rsplit("/", 1)[0] or "/"
            return applier.norm_join(parent, season_folder)
        return target_dir_norm
    return applier.norm_join(target_dir_norm, season_folder)


def _plan_variety_group_renames(
    members: list[dict[str, Any]],
    *,
    title: str,
    variety_mode: str,
    extra_policy: str,
    extra_keywords: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """为库内重整的单个综艺作品组生成稳定、不冲突、按发布时间或槽位排序的逐文件改名计划。

    返回 `{src_fid: {"season": int, "file_name": str, "excluded": bool, "reason": str}}`。
    """
    from app.services.monitor_organize import episode_seq, renumber as variety_renumber

    eff_extra_policy = episode_seq.normalize_variety_extra_policy(extra_policy)
    eff_extra_kws = episode_seq.normalize_variety_extra_keywords(extra_keywords)
    safe_title = naming.sanitize_name(title) or "video"

    # 推导本组主季号（排除 0 / None，避免先导片被 TMDB 错配到 S00E131）
    pos_seasons = [int(m["season"]) for m in members if isinstance(m.get("season"), int) and int(m["season"]) > 0]
    main_season = max(set(pos_seasons), key=pos_seasons.count) if pos_seasons else 1

    entries: list[dict[str, Any]] = []
    out: dict[str, dict[str, Any]] = {}
    for m in members:
        f = m["file"]
        fid = str(f["fid"])
        name = str(f["name"])
        ext = os.path.splitext(name)[1] or ".mkv"
        vtags = identify.parse_variety_tags(name)
        variant_val = vtags["version_tag"] or variety_renumber._variant_of(name)
        part_val = vtags["part"] or variety_renumber._part_of(name)
        is_extra_hit, matched_kw = episode_seq.is_variety_extra_file(
            name,
            version_tag=variant_val,
            extra_keywords=eff_extra_kws,
        )
        if is_extra_hit and eff_extra_policy == episode_seq.VARIETY_EXTRA_POLICY_EXCLUDE:
            out[fid] = {
                "season": main_season,
                "file_name": name,
                "excluded": True,
                "reason": f"按加更/衍生策略排除跳过（命中：{matched_kw}）",
            }
            continue
        raw_season = m.get("season")
        if is_extra_hit and eff_extra_policy == episode_seq.VARIETY_EXTRA_POLICY_SEASON00:
            eff_season = 0
        elif isinstance(raw_season, int) and raw_season > 0:
            eff_season = raw_season
        else:
            # 先导片/未标季文件在 same_season 模式下统一归入本组主季，避免落成异常 S00E131
            eff_season = main_season

        tail = variety_renumber._build_raw_variety_tail(
            name,
            date_period=vtags["date_period"],
            period_no=vtags["period_no"],
            part=part_val,
            variant=variant_val,
        )
        entries.append(
            {
                "fid": fid,
                "old": name,
                "ext": ext,
                "season": eff_season,
                "period": variety_renumber._period_of(name),
                "period_no": vtags["period_no"],
                "date_period": vtags["date_period"],
                "part": part_val,
                "variant": variant_val,
                "tail": tail,
                "is_extra": bool(is_extra_hit),
                "extra_keyword": matched_kw,
            }
        )

    by_season: dict[int, list[dict[str, Any]]] = {}
    for e in entries:
        by_season.setdefault(int(e["season"]), []).append(e)

    for season_val, group in by_season.items():
        by_period: dict[Any, list[dict[str, Any]]] = {}
        for item in group:
            pkey = item["period_no"] if item["period_no"] is not None else item["date_period"]
            by_period.setdefault(pkey, []).append(item)
        ordered = sorted(
            group,
            key=lambda x: variety_renumber._date_seq_sort_key(
                x,
                by_period.get(x["period_no"] if x["period_no"] is not None else x["date_period"], [x]),
            ),
        )
        if variety_mode == "slot":
            used_slots: set[int] = set()
            for idx, item in enumerate(ordered, start=1):
                slot = episode_seq.compute_variety_slot_episode(
                    period_no=item["period_no"],
                    date_period=item["date_period"],
                    part=item["part"],
                    version_tag=item["variant"],
                )
                if slot is None:
                    slot = idx
                while slot in used_slots:
                    slot += 1
                used_slots.add(slot)
                fname = naming.truncate_filename_utf8(f"{safe_title}.S{season_val:02d}E{slot:04d}{item['tail']}{item['ext']}")
                note = "综艺槽位重命名" + (f"（归入 Season 00：{item['extra_keyword']}）" if season_val == 0 and item["is_extra"] else "")
                out[item["fid"]] = {"season": season_val, "file_name": fname, "excluded": False, "reason": note}
        else:
            # date_seq / per_file：按发布时间与期号顺序独立编集 E01..E0N，不折叠上下/加更
            pad_w = 3 if len(ordered) >= 100 else 2
            for idx, item in enumerate(ordered, start=1):
                fname = naming.truncate_filename_utf8(
                    f"{safe_title}.S{season_val:02d}E{idx:0{pad_w}d}{item['tail']}{item['ext']}"
                )
                note = "按发布时间顺序独立编集" + (f"（归入 Season 00：{item['extra_keyword']}）" if season_val == 0 and item["is_extra"] else "")
                out[item["fid"]] = {"season": season_val, "file_name": fname, "excluded": False, "reason": note}
    return out

