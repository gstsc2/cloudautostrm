"""Batch C1：网盘分享链接预览服务（从 api/routes/tasks.py 413 行 post_share_preview 拆解下沉）。"""

from __future__ import annotations

from app.services.monitor_organize import episode_groups

from collections import OrderedDict
import copy
from dataclasses import dataclass
import json
import logging
import os
import re
import threading
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import safe_compile_regex
from app.core.path_utils import escape_like
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.guessit_fallback import guessit_media_target
from app.extensions.runtime.magic_rename import MagicRename
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.schemas.task_browse import SharePreviewIn, SharePreviewItemOut, SharePreviewOut
from app.services.magic_regex import get_enabled_magic_regex_map
from app.services.media_parser import (
    ARCHIVE_EXTS as _ARCHIVE_EXTS,
    DirEpisodeSummary,
    VIDEO_EXTS_WITH_CAS as _VIDEO_EXTS,
    extract_existing_dest_episodes,
    summarize_directory_episodes,
)
from app.services.monitor_organize.identify_normalizers import should_unwrap_single_wrapper_dir
from app.services.task_drama_ops import get_active_account, pick_default_account_name
from app.services.tmdb_cache import get_tmdb_detail_cached
from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config

logger = logging.getLogger(__name__)

# Phase 5-2: 分享预览详情 60s 短缓存（按账号隔离、仅缓存成功响应、失效自动回退）
_SHARE_PREVIEW_DETAIL_TTL_SEC = 60.0
_SHARE_PREVIEW_DETAIL_MAX_ENTRIES = 256
_SHARE_PREVIEW_DETAIL_LOCK = threading.Lock()
_SHARE_PREVIEW_DETAIL_CACHE: OrderedDict[tuple[str, str, str, str, str], tuple[float, dict[str, Any]]] = OrderedDict()


def clear_share_preview_detail_cache() -> None:
    """清空分享预览详情 60s 内存短缓存（供缓存管理或单测复位）。"""
    with _SHARE_PREVIEW_DETAIL_LOCK:
        _SHARE_PREVIEW_DETAIL_CACHE.clear()


def _get_cached_share_detail(cache_key: tuple[str, str, str, str, str]) -> dict[str, Any] | None:
    now = time.monotonic()
    with _SHARE_PREVIEW_DETAIL_LOCK:
        hit = _SHARE_PREVIEW_DETAIL_CACHE.get(cache_key)
        if hit is None:
            return None
        exp, payload = hit
        if exp <= now:
            _SHARE_PREVIEW_DETAIL_CACHE.pop(cache_key, None)
            return None
        _SHARE_PREVIEW_DETAIL_CACHE.move_to_end(cache_key)
        return copy.deepcopy(payload)


def _set_cached_share_detail(cache_key: tuple[str, str, str, str, str], detail: dict[str, Any]) -> None:
    if not isinstance(detail, dict):
        return
    if detail.get("code") not in (None, 0):
        return
    data = detail.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("list"), list):
        return
    now = time.monotonic()
    with _SHARE_PREVIEW_DETAIL_LOCK:
        _SHARE_PREVIEW_DETAIL_CACHE[cache_key] = (now + _SHARE_PREVIEW_DETAIL_TTL_SEC, copy.deepcopy(detail))
        _SHARE_PREVIEW_DETAIL_CACHE.move_to_end(cache_key)
        while len(_SHARE_PREVIEW_DETAIL_CACHE) > _SHARE_PREVIEW_DETAIL_MAX_ENTRIES:
            _SHARE_PREVIEW_DETAIL_CACHE.popitem(last=False)


def _is_valid_share_detail(detail: Any) -> bool:
    if not isinstance(detail, dict):
        return False
    if detail.get("code") not in (None, 0):
        return False
    data = detail.get("data")
    return isinstance(data, dict) and isinstance(data.get("list"), list)


def _synthesize_fast_preview_stoken(drive_type: str, pwd_id: str, passcode: str) -> str | None:
    """仅限分享预览路径：115/139 的 stoken 可由本地参数直接构造，跳过冗余的首次 get_stoken 远端请求。"""
    dt = str(drive_type or "").strip().lower()
    if dt == "115":
        return f"{pwd_id}:{passcode}"
    if dt == "cloud139":
        return json.dumps({"linkID": pwd_id, "passwd": passcode}, ensure_ascii=False)
    return None


def _is_archive_name(name: str) -> bool:
    _base, ext = os.path.splitext(str(name or "").strip())
    return bool(ext) and ext.lower() in _ARCHIVE_EXTS


def bool_is_dir(payload: dict) -> bool:
    if payload.get("is_dir") is not None:
        return bool(payload.get("is_dir"))
    if payload.get("isdir") is not None:
        return str(payload.get("isdir")) in ("1", "true", "True")
    if payload.get("dir") is not None:
        return bool(payload.get("dir"))
    if payload.get("kind") in ("folder", "dir", "directory"):
        return True
    if payload.get("kind") in ("file",):
        return False
    if payload.get("type") in ("folder", "dir"):
        return True
    if payload.get("type") in ("file",):
        return False
    if payload.get("file_type") is not None:
        value = str(payload.get("file_type"))
        if value in ("0", "dir", "folder"):
            return True
        if value in ("1", "file"):
            return False
    return False


def pick_name(payload: dict) -> str:
    return str(
        payload.get("file_name")
        or payload.get("server_filename")
        or payload.get("fileName")
        or payload.get("name")
        or payload.get("title")
        or payload.get("fid")
        or payload.get("fs_id")
        or ""
    )


def pick_fid(payload: dict) -> str:
    return str(payload.get("fid") or payload.get("fs_id") or payload.get("file_id") or payload.get("id") or payload.get("fileId") or "")


def pick_fid_token(payload: dict) -> str | None:
    value = payload.get("fid_token") or payload.get("share_fid_token") or payload.get("token")
    return None if value is None else str(value)


def pick_updated_at(payload: dict) -> Any:
    return payload.get("updated_at") or payload.get("update_time") or payload.get("mtime") or payload.get("modified_at")


def pick_size(payload: dict) -> int | None:
    if payload.get("size") is None:
        return None
    try:
        return int(payload.get("size"))
    except (TypeError, ValueError) as exc:
        logger.debug("pick_size parse failed: %s", exc)
        return None


def pick_children_count(payload: dict) -> int | None:
    if payload.get("include_items") is not None:
        try:
            return int(payload.get("include_items"))
        except (TypeError, ValueError) as exc:
            logger.debug("pick_children_count include_items parse failed: %s", exc)
    for key in ("children_count", "child_count", "child_cnt", "count", "cnt", "total"):
        if payload.get(key) is not None:
            try:
                return int(payload.get(key))
            except (TypeError, ValueError) as exc:
                logger.debug("pick_children_count key=%s parse failed: %s", key, exc)
    file_count = None
    dir_count = None
    for key in ("file_count", "file_cnt", "files", "fileCount", "fileCnt", "sub_file_cnt", "subFileCount"):
        if payload.get(key) is not None:
            try:
                file_count = int(payload.get(key))
                break
            except (TypeError, ValueError) as exc:
                logger.debug("pick_children_count file_count key=%s parse failed: %s", key, exc)
    for key in ("dir_count", "dir_cnt", "dirs", "dirCount", "dirCnt", "sub_dir_cnt", "subDirCount"):
        if payload.get(key) is not None:
            try:
                dir_count = int(payload.get(key))
                break
            except (TypeError, ValueError) as exc:
                logger.debug("pick_children_count dir_count key=%s parse failed: %s", key, exc)
    if file_count is None and dir_count is None:
        return None
    return int((file_count or 0) + (dir_count or 0))


def merge_shareurl_passcode(shareurl: str, passcode: str | None) -> str:
    """R2-126: 若调用方单独传 passcode/pwd 且 URL 未带提取码参数，则自动拼接 ?pwd= / &pwd=（去重，保留 # 锚点）。"""
    raw_url = str(shareurl or "").strip()
    code = str(passcode or "").strip()
    if not raw_url or not code:
        return raw_url
    if re.search(r"(?:[?&#](?:pwd|passcode|accessCode|access_code)=)", raw_url, flags=re.IGNORECASE):
        return raw_url
    base, hash_sep, frag = raw_url.partition("#")
    sep = "&" if "?" in base else "?"
    merged = f"{base}{sep}pwd={code}"
    return f"{merged}{hash_sep}{frag}" if hash_sep else merged


def _is_video_name(name: str) -> bool:
    try:
        _base, ext = os.path.splitext(str(name or ""))
    except Exception as exc:
        logger.debug("splitext failed for %r: %s", name, exc)
        return False
    return bool(ext) and ext.lower() in _VIDEO_EXTS


def _to_ts(value: Any) -> float | None:
    try:
        return float(value)
    except Exception as exc:
        logger.debug("float timestamp parse failed for %r: %s", value, exc)
        return None


@dataclass
class _TmdbPreviewMeta:
    disable_guessit_fallback: bool
    tv_tpl: str
    movie_tpl: str
    tmdb_media_type: str
    tmdb_series_title: Any = None
    tmdb_tv_seasons: list[Any] | None = None
    tmdb_tv_seasons_full: list[Any] | None = None
    tmdb_year: int | None = None
    variety_episode_mode: str = "per_period"
    variety_extra_policy: str = "same_season"
    variety_extra_keywords: tuple[str, ...] = ()
    global_identify_rules: tuple[dict[str, Any], ...] = ()
    exclude_keywords: tuple[str, ...] = ()
    tmdb_season_skip_unmatched: bool = False
    tmdb_season_index: Any = None
    order: episode_groups.EpisodeOrder = episode_groups.EpisodeOrder()
    tmdb_id: int | None = None


def _resolve_tmdb_preview_meta(db: Session, payload: SharePreviewIn) -> _TmdbPreviewMeta:
    from app.services import system_settings as _sys_settings
    from app.services.monitor_organize.episode_seq import normalize_exclude_keywords
    from app.services.monitor_organize.identify_words import get_global_identify_words

    tmdb_cfg = get_tmdb_runtime_config(get_or_create_tmdb_setting(db))
    disable_fb = bool(tmdb_cfg.get("disable_guessit_tmdb_fallback_rename") or False)
    tv_tpl = str(tmdb_cfg.get("guessit_tmdb_tv_rename_template") or "").strip()
    movie_tpl = str(tmdb_cfg.get("guessit_tmdb_movie_rename_template") or "").strip()
    # v2.60.1: 同步单任务自定义命名模板方案覆写，确保分享预览与实际执行 100% 一致
    custom_tpl_id = str(getattr(payload, "custom_naming_template_id", "") or "").strip()
    if custom_tpl_id:
        custom_tpl = _sys_settings.resolve_custom_naming_template(db, custom_tpl_id)
        if isinstance(custom_tpl, dict):
            if str(custom_tpl.get("tv_template") or "").strip():
                tv_tpl = str(custom_tpl["tv_template"]).strip()
            if str(custom_tpl.get("movie_template") or "").strip():
                movie_tpl = str(custom_tpl["movie_template"]).strip()
    v_mode = _sys_settings.get_variety_episode_mode(db)
    v_extra_pol, v_extra_kws = _sys_settings.get_variety_extra_config(db)
    # v2.41.4 Item 4: 消费追剧弹窗单任务覆写的综艺策略，确保预览与真实转存 100% 一致
    ov_mode = str(getattr(payload, "variety_episode_mode", "") or "").strip().lower()
    if ov_mode in ("per_period", "per_file", "slot", "tmdb_season"):
        v_mode = ov_mode
    ov_extra = str(getattr(payload, "variety_extra_policy", "") or "").strip().lower()
    if ov_extra in ("same_season", "season00", "exclude"):
        v_extra_pol = ov_extra
    g_rules = get_global_identify_words(db)
    tmdb_id = int(payload.tmdb_id) if payload.tmdb_id is not None else 0
    tmdb_media_type = str(payload.tmdb_media_type or "").strip().lower()
    meta = _TmdbPreviewMeta(
        disable_guessit_fallback=disable_fb,
        tv_tpl=tv_tpl,
        movie_tpl=movie_tpl,
        tmdb_media_type=tmdb_media_type,
        tmdb_id=tmdb_id or None,
        variety_episode_mode=v_mode,
        variety_extra_policy=v_extra_pol,
        variety_extra_keywords=tuple(v_extra_kws or ()),
        global_identify_rules=tuple(g_rules or ()),
        exclude_keywords=tuple(normalize_exclude_keywords(getattr(payload, "exclude_keywords", None))),
        tmdb_season_skip_unmatched=bool(getattr(payload, "tmdb_season_skip_unmatched", False)),
    )
    if not disable_fb and tmdb_id > 0 and tmdb_media_type in ("movie", "tv"):
        try:
            configured, detail, _, _weekdays, _row = get_tmdb_detail_cached(db, media_type=tmdb_media_type, tmdb_id=tmdb_id)
            if configured and isinstance(detail, dict):
                meta.tmdb_series_title = detail.get("name") if tmdb_media_type == "tv" else detail.get("title")
                if tmdb_media_type == "tv":
                    raw_seasons = detail.get("seasons")
                    meta.tmdb_tv_seasons = raw_seasons if isinstance(raw_seasons, list) else None
                    raw_seasons_full = detail.get("seasons_full")
                    meta.tmdb_tv_seasons_full = raw_seasons_full if isinstance(raw_seasons_full, list) else None
                    if meta.tmdb_tv_seasons_full and meta.variety_episode_mode == "tmdb_season":
                        from app.services.monitor_organize.tmdb_season_matcher import TmdbEpisodeIndex

                        idx_obj = TmdbEpisodeIndex(
                            meta.tmdb_tv_seasons_full,
                            show_title=str(meta.tmdb_series_title or "").strip(),
                        )
                        if idx_obj.all_episodes:
                            meta.tmdb_season_index = idx_obj
                elif tmdb_media_type == "movie":
                    rd = str(detail.get("release_date") or "").strip()
                    if len(rd) >= 4 and rd[:4].isdigit():
                        meta.tmdb_year = int(rd[:4])
        except Exception as exc:
            logger.debug("share preview load tmdb detail failed tmdb_id=%s: %s", tmdb_id, exc)
            meta.tmdb_series_title = None
    return meta


def _load_dest_savepath_files_from_lsdir_cache(
    db: Session,
    *,
    account_id: int,
    normalized_path: str,
) -> tuple[list[dict], list[str]] | None:
    """优先从 `drive_account_lsdir_cache` 按账号隔离读取目标目录文件列表，命中时零云端请求。"""
    if account_id <= 0 or not normalized_path:
        return None
    norm = normalized_path.rstrip("/") or "/"
    try:
        dir_row = (
            db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path == norm,
                    DriveAccountLsdirCache.is_dir.is_(True),
                )
            )
            .scalars()
            .first()
        )
        child_rows: list[DriveAccountLsdirCache] = []
        if dir_row is not None and str(dir_row.fid or "").strip():
            child_rows = list(
                db.execute(
                    select(DriveAccountLsdirCache)
                    .where(
                        DriveAccountLsdirCache.account_id == int(account_id),
                        DriveAccountLsdirCache.parent_fid == str(dir_row.fid),
                    )
                    .limit(2000)
                )
                .scalars()
                .all()
            )
            if not child_rows and dir_row.children_count == 0:
                return [], []
        if not child_rows:
            prefix = "/" if norm == "/" else f"{norm}/"
            like_pat = f"{escape_like(prefix)}%"
            candidates = list(
                db.execute(
                    select(DriveAccountLsdirCache)
                    .where(
                        DriveAccountLsdirCache.account_id == int(account_id),
                        DriveAccountLsdirCache.full_path.like(like_pat, escape="\\"),
                    )
                    .limit(2000)
                )
                .scalars()
                .all()
            )
            child_rows = [
                r for r in candidates
                if str(r.full_path or "").startswith(prefix)
                and "/" not in str(r.full_path or "")[len(prefix) :].strip("/")
            ]
        if not child_rows:
            return None
        dir_file_list = [
            {
                "fid": str(r.fid or ""),
                "file_name": str(r.name or ""),
                "dir": bool(r.is_dir),
                "size": r.size,
            }
            for r in child_rows
            if str(r.name or "").strip()
        ]
        dir_filename_list = [
            str(r.name) for r in child_rows if (not bool(r.is_dir)) and str(r.name or "").strip()
        ]
        return dir_file_list, dir_filename_list
    except Exception as exc:
        logger.debug("share preview lsdir cache lookup fallback account_id=%s path=%s: %s", account_id, norm, exc)
        return None


def _load_dest_savepath_files(db: Session, *, account_name: str | None, savepath: str) -> tuple[list[dict], list[str]]:
    if not savepath:
        return [], []
    normalized = re.sub(r"/+", "/", savepath)
    account_row = get_active_account(db, account_name) if account_name else None
    if account_row is not None and getattr(account_row, "id", None):
        cached = _load_dest_savepath_files_from_lsdir_cache(
            db,
            account_id=int(account_row.id),
            normalized_path=normalized,
        )
        if cached is not None:
            return cached
    dest_adapter = None
    if account_row is not None:
        cfg = AdapterRegistry.parse_config_json(account_row.drive_type, account_row.config_json, account_row.cookie)
        cookie = AdapterRegistry.serialize_config(account_row.drive_type, cfg)
        dest_adapter = AdapterFactory.create_adapter(
            account_row.drive_type,
            cookie,
            0,
            config=cfg,
            account_name=account_row.name,
            generation=(account_row.id, account_row.credential_epoch),
            no_login=False,
        )
        if dest_adapter is not None:
            try:
                ok = dest_adapter.init()
            except Exception as exc:
                logger.debug("share preview dest_adapter.init failed account=%s: %s", account_row.name, exc)
                ok = None
            if not ok:
                dest_adapter = None
    dest_fid = None
    try:
        fid_list = (dest_adapter.get_fids([normalized]) if dest_adapter is not None else []) or []
        match = next(
            (it for it in fid_list if (it.get("file_path") or it.get("path") or it.get("filePath")) == normalized),
            fid_list[0] if fid_list else None,
        )
        if match and match.get("fid"):
            dest_fid = str(match.get("fid"))
    except Exception as exc:
        logger.debug("share preview get_fids failed path=%s: %s", normalized, exc)
        dest_fid = None
    if not dest_fid:
        return [], []
    listing = (dest_adapter.ls_dir(dest_fid, max_items=2000) if dest_adapter is not None else {}) or {}
    dir_file_list = (((listing or {}).get("data") or {}).get("list")) or []
    dir_filename_list = [pick_name(raw) for raw in dir_file_list if (not bool_is_dir(raw)) and pick_name(raw)]
    return dir_file_list, dir_filename_list


def _compute_startfid_bounds(raw_items, startfid, *, identity="preview", extra=None):
    from app.services.drama_start_anchor import anchor_candidates, resolve_start_anchor, source_fid

    if not startfid:
        return None, None
    decision = resolve_start_anchor(dict(startfid=startfid, shareurl=identity), identity, raw_items)
    from app.services.drama_start_anchor import listing_rows
    allowed = anchor_candidates(listing_rows(raw_items) or [], decision, extra or {})
    return None, {source_fid(row) for row in allowed}


def _is_before_startfid(fid, updated_at, *, startfid, start_ts, fid_keep):
    return bool(startfid) and fid not in (fid_keep or ())


def _unmatched(tmdb_meta, fname, effective_dir_path):
    if (
        not tmdb_meta.tmdb_season_skip_unmatched
        or tmdb_meta.variety_episode_mode != "tmdb_season"
        or tmdb_meta.tmdb_media_type == "movie"
        or tmdb_meta.tmdb_season_index is None
        or not getattr(tmdb_meta.tmdb_season_index, "all_episodes", None)
    ):
        return False
    from app.services.monitor_organize.tmdb_season_matcher import match_file_to_tmdb_episode

    mres = match_file_to_tmdb_episode(
        tmdb_meta.tmdb_season_index,
        fname,
        parent_dir=str(tmdb_meta.tmdb_series_title or ""),
    )
    return (not mres.matched) and (mres.season is None or mres.episode is None)



def _evaluate_preview_item(
    raw: dict,
    *,
    mr: MagicRename,
    pattern: str,
    replace: str,
    compiled_search: re.Pattern[str] | None,
    compiled_subdir: re.Pattern[str] | None,
    filter_only_mode: bool,
    default_transfer_all_mode: bool,
    ignore_ext: bool,
    dir_filename_list: list[str],
    startfid: str,
    start_ts: float | None,
    fid_keep: set[str] | None,
    tmdb_meta: _TmdbPreviewMeta,
    allow_archives: bool = False,
    dir_auto_mode: str = "none",
    effective_dir_path: str = "",
    dir_summary: DirEpisodeSummary | None = None,
    existing_dest_episodes: frozenset[tuple[int, int]] | None = None,
) -> dict | None:
    fid = pick_fid(raw)
    file_name = pick_name(raw)
    if not fid or not file_name:
        return None
    is_dir = bool_is_dir(raw)
    updated_at = pick_updated_at(raw)
    item: dict[str, Any] = {
        "fid": fid,
        "fid_token": pick_fid_token(raw),
        "file_name": file_name,
        "dir": is_dir,
        "updated_at": updated_at,
        "size": pick_size(raw),
        "include_items": pick_children_count(raw) if is_dir else None,
        "file_name_re": None,
        "file_name_saved": None,
    }
    if _is_before_startfid(fid, updated_at, startfid=startfid, start_ts=start_ts, fid_keep=fid_keep):
        item["file_name_saved"] = "起始及之前"
        return item
    if is_dir:
        if compiled_subdir:
            if compiled_subdir.search(file_name):
                item["file_name_re"] = file_name
            else:
                item["file_name_saved"] = "目录未命中 update_subdir"
        elif dir_auto_mode == "unwrap":
            item["file_name_re"] = file_name
            item["file_name_saved"] = "将自动递归转存（脱壳）"
        elif dir_auto_mode == "recurse":
            item["file_name_re"] = file_name
            item["file_name_saved"] = "将自动递归转存"
        else:
            item["file_name_saved"] = "未启用目录转存"
        return item

    is_archive = _is_archive_name(file_name)
    if tmdb_meta.exclude_keywords:
        from app.services.monitor_organize.episode_seq import match_exclude_keyword

        hit_ex_kw = match_exclude_keyword(file_name, tmdb_meta.exclude_keywords)
        if hit_ex_kw:
            item["file_name_saved"] = f"命中任务排除关键词「{hit_ex_kw}」跳过"
            return item

    if tmdb_meta.order.error:
        item["file_name_saved"] = tmdb_meta.order.error
        return item
    if filter_only_mode or (default_transfer_all_mode and tmdb_meta.order.mode == "aired"):
        if is_archive and not allow_archives:
            item["file_name_saved"] = "压缩包（开启自动解压后可转存）"
            return item
        if filter_only_mode and compiled_search and not compiled_search.search(file_name):
            item["file_name_saved"] = "未命中过滤规则"
            return item
        if _is_video_name(file_name) and _unmatched(tmdb_meta, file_name, effective_dir_path):
            item["file_name_saved"] = "TMDB 全季未匹配到任何候选剧集（跳过）"
            return item
        saved = mr.is_exists(file_name, dir_filename_list, ignore_ext) if dir_filename_list else None
        if saved:
            item["file_name_saved"] = saved
        else:
            item["file_name_re"] = file_name
        return item

    if is_archive:
        if not allow_archives:
            item["file_name_saved"] = "压缩包（开启自动解压后可转存）"
            return item
    elif not _is_video_name(file_name):
        return item

    if compiled_search and not compiled_search.search(file_name):
        return item

    if _is_video_name(file_name) and _unmatched(tmdb_meta, file_name, effective_dir_path):
        item["file_name_saved"] = "TMDB 全季未匹配到任何候选剧集（跳过）"
        return item

    if (
        not tmdb_meta.disable_guessit_fallback
        and (not pattern.strip())
        and (not replace.strip())
        and bool(tmdb_meta.tmdb_series_title)
    ):
        from app.extensions.runtime.guessit_fallback import check_variety_extra_excluded

        ex_hit, ex_kw = check_variety_extra_excluded(
            file_name,
            variety_extra_policy=tmdb_meta.variety_extra_policy,
            variety_extra_keywords=tmdb_meta.variety_extra_keywords,
        )
        if ex_hit:
            item["file_name_saved"] = f"已按综艺加更排除策略跳过（{ex_kw}）"
            return item
        try:
            file_name_re = (
                guessit_media_target(
                    file_name,
                    media_type=tmdb_meta.tmdb_media_type,
                    tmdb_title=(str(tmdb_meta.tmdb_series_title) if tmdb_meta.tmdb_series_title else None),
                    tmdb_year=tmdb_meta.tmdb_year,
                    tmdb_id=tmdb_meta.tmdb_id,
                    tv_seasons=tmdb_meta.tmdb_tv_seasons,
                    tv_seasons_full=tmdb_meta.tmdb_tv_seasons_full,
                    tv_rename_template=tmdb_meta.tv_tpl or None,
                    movie_rename_template=tmdb_meta.movie_tpl or None,
                    variety_episode_mode=tmdb_meta.variety_episode_mode,
                    variety_extra_policy=tmdb_meta.variety_extra_policy,
                    variety_extra_keywords=tmdb_meta.variety_extra_keywords,
                    global_identify_rules=list(tmdb_meta.global_identify_rules) if tmdb_meta.global_identify_rules else None,
                    trace_tag="preview",
                    parent_dir=effective_dir_path,
                    dir_summary=dir_summary,
                    existing_dest_episodes=existing_dest_episodes,
                )
                or file_name
            )
        except Exception as exc:
            logger.debug("share preview guessit fallback failed file=%s: %s", file_name, exc)
            file_name_re = file_name
    else:
        try:
            file_name_re = mr.sub(pattern, replace, file_name)
        except re.error as exc:
            detail = str(exc)
            if "invalid group reference" in detail:
                raise bad_request("TASK_REGEX_INVALID", "replace 规则不合法: 引用了不存在的捕获分组", detail=detail) from exc
            raise bad_request("TASK_REGEX_INVALID", f"replace 规则不合法: {detail}") from exc

    try:
        if _is_video_name(file_name):
            file_name_re = episode_groups.ordered_filename(tmdb_meta.order, file_name, file_name_re, effective_dir_path)
    except episode_groups.EpisodeOrderUnavailable as exc:
        item["file_name_saved"] = str(exc)
        return item

    saved = mr.is_exists(file_name_re, dir_filename_list, ignore_ext) if dir_filename_list else None
    if saved:
        item["file_name_saved"] = saved
    else:
        item["file_name_re"] = file_name_re
    return item


def _dedupe_preview_rename_conflicts(preview_list: list[dict], *, ignore_ext: bool) -> None:
    best: dict[str, tuple[tuple[float, float], int]] = {}
    for idx, f in enumerate(preview_list):
        if f.get("file_name_saved") or f.get("dir"):
            continue
        target = f.get("file_name_re")
        if not target:
            continue
        key = os.path.splitext(target)[0] if ignore_ext else target
        sz = pick_size(f)
        ts = _to_ts(f.get("updated_at"))
        score = (float(sz) if sz is not None else float("-inf"), ts if ts is not None else float("-inf"))
        prev = best.get(key)
        if prev is None or score > prev[0] or (score == prev[0] and idx > prev[1]):
            best[key] = (score, idx)
    if not best:
        return
    keep_idx = {v[1] for v in best.values()}
    for idx, f in enumerate(preview_list):
        if idx in keep_idx or f.get("file_name_saved") or f.get("dir"):
            continue
        if f.get("file_name_re"):
            f["file_name_saved"] = "重命名冲突（保留最大）"
            f["file_name_re"] = None


def _compose_preview_dir_path(data: dict[str, Any], payload: SharePreviewIn) -> str:
    """叠加分享标题与前端透传的 dir_path，生成完整路径上下文供 media_parser 5 级定季消费。"""
    share_title = str(
        (data.get("title") if isinstance(data, dict) else None)
        or (data.get("share_title") if isinstance(data, dict) else None)
        or ""
    ).replace("\\", "/").strip("/")
    rel_dir = str(getattr(payload, "dir_path", None) or "").replace("\\", "/").strip("/")
    if share_title and rel_dir:
        first_seg = rel_dir.split("/", 1)[0].strip()
        return rel_dir if first_seg.lower() == share_title.lower() else f"{share_title}/{rel_dir}"
    return rel_dir or share_title or str(payload.taskname or "").strip()


def _preview_orders(db, payload, meta, directory):
    """Keep indexes separate for per-file word bindings within one share."""
    from dataclasses import replace
    from app.services.monitor_organize.tmdb_season_matcher import TmdbEpisodeIndex

    if meta.tmdb_media_type != "tv" or not payload.tmdb_id:
        return lambda name: meta
    episode_groups.finish_read(db)
    orders = episode_groups.DramaOrders(payload, words=meta.global_identify_rules,
        seasons=meta.tmdb_tv_seasons_full or meta.tmdb_tv_seasons, source=episode_groups.group_source(db))
    variants = {}

    def for_name(name):
        if not _is_video_name(name):
            return meta
        order = orders.for_path(f"{directory}/{name}")
        key = (order.mode, order.group_id, order.error)
        if key not in variants:
            variant = replace(meta, order=order)
            if order.group_id and not order.error:
                variant.tmdb_tv_seasons = variant.tmdb_tv_seasons_full = order.seasons_full
                variant.tmdb_season_index = TmdbEpisodeIndex(order.seasons_full, show_title=meta.tmdb_series_title or "")
            variants[key] = variant
        return variants[key]

    return for_name


def _fetch_share_detail_for_preview(
    adapter: Any,
    *,
    drive_type: str,
    account_name: str | None,
    pwd_id: str,
    effective_passcode: str,
    pdir_fid: str,
) -> dict[str, Any]:
    """拉取分享预览详情：60s 按账号隔离短缓存 + 115/139 跳过冗余 get_stoken（失效自动回退）。"""
    pdir_str = "" if pdir_fid is None else str(pdir_fid)
    account_scope = str(account_name or getattr(adapter, "account_name", "") or "default").strip()
    cache_key = (account_scope, str(drive_type).strip().lower(), str(pwd_id), effective_passcode, pdir_str)
    cached = _get_cached_share_detail(cache_key)
    if cached is not None:
        return cached
    fast_stoken = _synthesize_fast_preview_stoken(str(drive_type), str(pwd_id), effective_passcode)
    detail: Any = None
    if fast_stoken is not None:
        detail = adapter.get_detail(pwd_id, fast_stoken, pdir_str)
    if not _is_valid_share_detail(detail):
        token_response = adapter.get_stoken(pwd_id, effective_passcode)
        stoken = ((token_response or {}).get("data") or {}).get("stoken")
        if not stoken:
            raise bad_request(
                "TASK_SHARE_TOKEN_FAILED",
                str((token_response or {}).get("message") or "获取分享 token 失败"),
            )
        detail = adapter.get_detail(pwd_id, stoken, pdir_str)
    if _is_valid_share_detail(detail):
        _set_cached_share_detail(cache_key, detail)
    return detail if isinstance(detail, dict) else {}


def preview_share_link(payload: SharePreviewIn, db: Session) -> SharePreviewOut:
    """解析分享链接并按正则/TMDB/目标目录判重生成预览结果（供路由与 Telegram 复用）。"""
    explicit_passcode = str(payload.passcode or payload.pwd or "").strip()
    effective_shareurl = merge_shareurl_passcode(payload.shareurl, explicit_passcode)
    drive_type = AdapterRegistry.detect_drive_type(effective_shareurl)
    if drive_type is None:
        raise bad_request("TASK_SHAREURL_INVALID", "无法识别的网盘分享链接")
    account_name = payload.account_name or pick_default_account_name(db, drive_type)
    if payload.account_name and get_active_account(db, payload.account_name) is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "指定账号不存在或不可用")

    manager = DatabaseAccountManager(db, no_login=True)
    adapter = manager.get_adapter_for_task({"shareurl": effective_shareurl, "account_name": account_name}, allow_inactive=True)
    if adapter is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "没有可用的网盘账号")

    pwd_id, passcode, extracted_pdir_fid, _ = adapter.extract_url(effective_shareurl)
    if not pwd_id:
        raise bad_request("TASK_SHAREURL_INVALID", "无法解析分享链接")
    effective_passcode = str(passcode or explicit_passcode or "").strip()
    pdir_fid = payload.pdir_fid if payload.pdir_fid is not None else ("" if extracted_pdir_fid is None else str(extracted_pdir_fid))
    detail = _fetch_share_detail_for_preview(
        adapter,
        drive_type=str(drive_type),
        account_name=account_name,
        pwd_id=str(pwd_id),
        effective_passcode=effective_passcode,
        pdir_fid="" if pdir_fid is None else str(pdir_fid),
    )
    data = (detail or {}).get("data") or {}
    if isinstance(data, dict):
        resolved = str(data.get("resolved_pdir_fid") or "").strip()
        if resolved:
            pdir_fid = resolved
    raw_items = (data.get("list") if isinstance(data, dict) else None) or []

    tmdb_meta = _resolve_tmdb_preview_meta(db, payload)
    savepath = str(payload.savepath or "").strip().rstrip("/")
    dir_file_list, dir_filename_list = _load_dest_savepath_files(db, account_name=account_name, savepath=savepath)

    mr = MagicRename(magic_regex=get_enabled_magic_regex_map(db))
    mr.set_taskname(str(payload.taskname or ""))
    pattern, replace = mr.magic_regex_conv(str(payload.pattern or ""), str(payload.replace or ""))
    update_subdir = str(payload.update_subdir or "").strip()
    startfid = str(payload.startfid or "").strip()
    ignore_ext = bool(payload.ignore_extension)
    filter_only_mode = bool(pattern.strip()) and not bool(replace.strip())
    default_transfer_all_mode = (not pattern.strip()) and (not replace.strip()) and (not bool(tmdb_meta.tmdb_series_title))

    try:
        compiled_search = safe_compile_regex(pattern, max_length=2048) if pattern else None
    except (re.error, ValueError) as exc:
        raise bad_request("TASK_REGEX_INVALID", f"pattern 正则不合法: {exc}") from exc
    try:
        compiled_subdir = safe_compile_regex(update_subdir, max_length=2048) if update_subdir else None
    except (re.error, ValueError) as exc:
        raise bad_request("TASK_REGEX_INVALID", f"update_subdir 正则不合法: {exc}") from exc

    allow_archives = bool(payload.allow_archives)
    root_dirs_raw = [r for r in raw_items if bool_is_dir(r)]
    root_files_raw = [r for r in raw_items if not bool_is_dir(r)]
    has_root_media = any(
        _is_video_name(pick_name(r)) or (allow_archives and _is_archive_name(pick_name(r)))
        for r in root_files_raw
    )
    selected_fids = getattr(payload, "selected_fids", None)
    auto_recurse_dirs = (
        (not update_subdir)
        and (not compiled_subdir)
        and (not selected_fids)
        and bool(root_dirs_raw)
        and (not has_root_media)
    )
    auto_unwrap_single = (
        auto_recurse_dirs
        and len(root_dirs_raw) == 1
        and should_unwrap_single_wrapper_dir(pick_name(root_dirs_raw[0]), savepath=savepath)
    )
    dir_auto_mode = "unwrap" if auto_unwrap_single else ("recurse" if auto_recurse_dirs else "none")

    # 红队 P1-4 硬防线：在对 raw_items[:payload.max_items] 切片之前，先对当前目录全量视频条目
    # 轻量扫描算出完整 dir_ep_set / dir_max_ep，彻底消除 >200 文件预览与转存翻季！
    effective_dir_path = _compose_preview_dir_path(data if isinstance(data, dict) else {}, payload)
    preview_meta = _preview_orders(db, payload, tmdb_meta, effective_dir_path)
    all_dir_video_names = [
        pick_name(r) for r in root_files_raw if _is_video_name(pick_name(r))
    ]
    dir_summary = (
        summarize_directory_episodes(all_dir_video_names, parent_dir=effective_dir_path)
        if all_dir_video_names
        else None
    )
    existing_dest_episodes = extract_existing_dest_episodes(dir_filename_list)

    start_ts, fid_keep = _compute_startfid_bounds(detail, startfid, identity=effective_shareurl)
    preview_list: list[dict] = []
    for raw in raw_items[: payload.max_items]:
        evaluated = _evaluate_preview_item(
            raw,
            mr=mr,
            pattern=pattern,
            replace=replace,
            compiled_search=compiled_search,
            compiled_subdir=compiled_subdir,
            filter_only_mode=filter_only_mode,
            default_transfer_all_mode=default_transfer_all_mode,
            ignore_ext=ignore_ext,
            dir_filename_list=dir_filename_list,
            startfid=startfid,
            start_ts=start_ts,
            fid_keep=fid_keep,
            tmdb_meta=preview_meta(pick_name(raw)),
            allow_archives=allow_archives,
            dir_auto_mode=dir_auto_mode,
            effective_dir_path=effective_dir_path,
            dir_summary=dir_summary,
            existing_dest_episodes=existing_dest_episodes,
        )
        if evaluated is not None:
            preview_list.append(evaluated)

    _dedupe_preview_rename_conflicts(preview_list, ignore_ext=ignore_ext)

    if re.search(r"\{I+\}", replace or ""):
        try:
            start_index = int(payload.sort_index or 1)
        except (TypeError, ValueError):
            start_index = 1
        dest_file_list_for_index = [{"file_name": pick_name(raw), "dir": bool_is_dir(raw)} for raw in dir_file_list]
        mr.set_dir_file_list(dest_file_list_for_index, replace, start_index=start_index)
        mr.sort_file_list(preview_list, start_index=start_index)

    items = [
        SharePreviewItemOut(
            fid=str(it["fid"]),
            fid_token=it.get("fid_token"),
            name=str(it["file_name"]),
            name_re=it.get("file_name_re"),
            is_dir=bool(it.get("dir")),
            updated_at=it.get("updated_at"),
            size=it.get("size"),
            children_count=it.get("include_items") if it.get("dir") else None,
            file_name=str(it["file_name"]),
            file_name_re=it.get("file_name_re"),
            file_name_saved=it.get("file_name_saved"),
            dir=bool(it.get("dir")),
            include_items=it.get("include_items") if it.get("dir") else None,
        )
        for it in preview_list
    ]
    return SharePreviewOut(
        drive_type=str(drive_type),
        suggested_account_name=account_name,
        pwd_id=str(pwd_id),
        pdir_fid="" if pdir_fid is None else str(pdir_fid),
        items=items,
    )
