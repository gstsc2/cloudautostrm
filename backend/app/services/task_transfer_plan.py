"""F-087: 订阅/追剧任务只读「转存预演」（plan-transfer）。

在不创建远端目录、不触发 save_file 真实转存的前提下：
1. 读取分享链接文件列表（兼容分享根单层目录递归展开，与 R2-19 保持一致）；
2. 结合 F-078 目标媒体库按集/期判重（含 R2-106 `（上）（下）` 分片识别）+ 目标目录现存文件名判重 + 任务正则过滤；
3. 输出将转存文件数、预计总体积、已入库跳过数与逐项明细，帮助用户在开启订阅任务前规避百 GB 重复转存。
"""

from __future__ import annotations

from datetime import datetime
import json
import logging
import math
import os
import posixpath
import re
from typing import Any

logger = logging.getLogger(__name__)

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.net_safety import safe_compile_regex
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.magic_rename import MagicRename
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.services import operation_logs
from app.services.library_episode_dedup import (
    collect_library_existing_episodes,
    collect_library_existing_episodes_detailed,
    is_transfer_junk,
    should_skip_by_episode_dedup,
)
from app.services.task_share_links import sanitize_shareurl

_VIDEO_EXTS = {
    ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv",
    ".rmvb", ".rm", ".webm", ".mpg", ".mpeg", ".iso", ".m4v", ".strm",
}


def _format_bytes_human(num_bytes: int | float) -> str:
    val = float(max(0, num_bytes))
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    idx = 0
    while val >= 1024.0 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    return f"{val:.2f} {units[idx]}"


def _resolve_account_remaining_space(
    db: Session,
    adapter: Any,
    account_name: str,
) -> int | None:
    """v2.20 Q3: 解析账号剩余空间（优先适配器实时容量，缺省回落至 DriveAccount.profile_json）。"""
    total_space: int | None = None
    used_space: int | None = None

    if hasattr(adapter, "get_account_config") and callable(adapter.get_account_config):
        try:
            cfg = adapter.get_account_config() or {}
            if isinstance(cfg, dict):
                t = cfg.get("total_space")
                u = cfg.get("used_space")
                if t is not None and u is not None:
                    total_space = int(t)
                    used_space = int(u)
        except Exception as exc:
            logger.debug("plan-transfer 查询适配器实时容量失败 account=%s err=%s", account_name, exc)

    if total_space is None or used_space is None:
        try:
            acc = (
                db.execute(select(DriveAccount).where(DriveAccount.name == str(account_name or "").strip()))
                .scalars()
                .first()
            )
            if acc is not None and getattr(acc, "profile_json", None):
                prof = json.loads(acc.profile_json)
                if isinstance(prof, dict):
                    t = prof.get("total_space")
                    u = prof.get("used_space")
                    if t is not None and u is not None:
                        total_space = int(t)
                        used_space = int(u)
        except Exception as exc:
            logger.debug("plan-transfer 读取账号缓存容量失败 account=%s err=%s", account_name, exc)

    if total_space is not None and used_space is not None and total_space > 0:
        return max(0, int(total_space) - int(used_space))
    return None


def _is_dir(item: dict[str, Any]) -> bool:
    if item.get("dir") is not None:
        return bool(item.get("dir"))
    if item.get("is_dir") is not None:
        return bool(item.get("is_dir"))
    if item.get("isdir") is not None:
        return str(item.get("isdir")) in ("1", "true", "True")
    if item.get("file_type") is not None:
        return str(item.get("file_type")) in ("0", "dir", "folder")
    return False


def _get_name(item: dict[str, Any]) -> str:
    return str(
        item.get("file_name")
        or item.get("server_filename")
        or item.get("fileName")
        or item.get("name")
        or ""
    ).strip()


def _get_fid(item: dict[str, Any]) -> str:
    return str(item.get("fid") or item.get("fs_id") or item.get("file_id") or item.get("id") or "").strip()


def _get_size(item: dict[str, Any]) -> int:
    try:
        return max(0, int(item.get("size") or 0))
    except (TypeError, ValueError) as _exc:
        logger.debug("handled exception at services/task_transfer_plan.py:128: %s", _exc)
        return 0


def _collect_share_files_readonly(
    adapter: Any,
    pwd_id: str,
    stoken: str,
    pdir_fid: str,
    *,
    max_depth: int = 4,
    depth: int = 0,
    prefix: str = "",
    risk_counter: list[int] | None = None,
) -> list[dict[str, Any]]:
    detail = adapter.get_detail(pwd_id, stoken, pdir_fid) or {}
    detail_data = detail.get("data") if isinstance(detail, dict) else None
    if isinstance(detail_data, dict) and risk_counter is not None:
        rc = int(detail_data.get("risk_file_count") or 0)
        if rc > 0:
            risk_counter[0] += rc
    raw_items = ((detail.get("data") or {}).get("list")) or []
    files: list[dict[str, Any]] = []
    dirs: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        if _is_dir(raw):
            dirs.append(raw)
        else:
            name = _get_name(raw)
            if name:
                files.append(
                    {
                        "fid": _get_fid(raw),
                        "name": name,
                        "rel_path": posixpath.join(prefix, name) if prefix else name,
                        "size": _get_size(raw),
                    }
                )
    if depth < max_depth and dirs and (not files or depth > 0 or depth == 0):
        for d in dirs[:50]:
            dfid = _get_fid(d)
            dname = _get_name(d)
            if not dfid:
                continue
            sub_prefix = posixpath.join(prefix, dname) if prefix else dname
            files.extend(
                _collect_share_files_readonly(
                    adapter,
                    pwd_id,
                    stoken,
                    dfid,
                    max_depth=max_depth,
                    depth=depth + 1,
                    prefix=sub_prefix,
                    risk_counter=risk_counter,
                )
            )
    return files


def plan_drama_task_transfer(
    db: Session,
    task: Task,
    *,
    adapter_override: Any = None,
    dest_file_names_override: list[str] | None = None,
    now_utc: datetime | None = None,
    force_bypass_quality_wait: bool = False,
) -> dict[str, Any]:
    """F-087: 只读计算追剧/订阅任务本次运行将转存的文件与体积（不落盘、不建目录、不调用 save_file）。"""
    shareurl = sanitize_shareurl(getattr(task, "shareurl", ""))
    if not shareurl:
        raise bad_request("TASK_SHAREURL_EMPTY", "该任务当前没有分享链接，无法执行转存预演")

    drive_type = AdapterRegistry.detect_drive_type(shareurl)
    if not drive_type or drive_type == "magnet":
        raise bad_request("TASK_SHAREURL_UNSUPPORTED", f"暂不支持对该链接类型执行转存预演（{drive_type or 'unknown'}）")

    extra: dict[str, Any] = {}
    if getattr(task, "extra_json", None):
        try:
            parsed_extra = json.loads(task.extra_json)
            if isinstance(parsed_extra, dict):
                extra = parsed_extra
        except Exception:
            extra = {}

    addition: dict[str, Any] = {}
    if getattr(task, "addition_json", None):
        try:
            parsed_add = json.loads(task.addition_json)
            if isinstance(parsed_add, dict):
                addition = parsed_add
        except Exception as exc:
            logger.debug("task_transfer_plan parse addition_json skipped: %s", exc)
            addition = {}
    auto_unarchive_cfg = addition.get("auto_unarchive") if isinstance(addition.get("auto_unarchive"), dict) else {}

    dedup_enabled = bool(extra.get("dedup_library_episodes", True))
    allow_archives = bool(extra.get("auto_unzip") or extra.get("include_archives") or auto_unarchive_cfg.get("enable"))
    only_after_episode = extra.get("only_after_episode")
    try:
        only_after_int = int(only_after_episode) if only_after_episode not in (None, "", 0, "0") else None
    except (TypeError, ValueError):
        only_after_int = None

    account_name = str(getattr(task, "account_name", "") or "").strip() or None
    task_spec = {"shareurl": shareurl, "account_name": account_name or ""}
    mgr: DatabaseAccountManager | None = None
    if adapter_override is not None:
        adapter = adapter_override
        resolved_account_name = account_name or "override"
    else:
        # R2-109 + 红线 2：事务内仅查库装配账号列表（no_login=True，不发网络 I/O）
        mgr = DatabaseAccountManager(db, no_login=True)
        preview_adapter = mgr.get_adapter_for_task(task_spec, allow_inactive=True)
        resolved_account_name = str(getattr(preview_adapter, "account_name", None) or account_name or drive_type)

    # v2.59.0 Stage 1+2-R: 事务内纯 DB 解析 TMDB 标题/genres、首选账号列表与全局+分档+单任务画质策略
    from app.models.tmdb_media_cache import TMDBMediaCache
    from app.services.drama_quality_policy import (
        derive_episode_key,
        evaluate_episode_quality_decision,
        normalize_quality_state,
        quality_candidate_sort_key,
        resolve_effective_quality_policy,
    )
    from app.services.system_settings import get_drama_quality_policy

    task_tmdb_id = getattr(task, "tmdb_id", None)
    task_media_type = getattr(task, "tmdb_media_type", None)
    mt_norm = str(task_media_type or "").strip().lower()
    tmdb_genres: Any = None
    tmdb_series_title: str | None = None
    tmdb_tv_seasons_full: list[dict[str, Any]] | None = None
    if task_tmdb_id and mt_norm in ("tv", "movie"):
        raw_tmdb_payload = (
            db.execute(
                select(TMDBMediaCache.payload_json)
                .where(
                    TMDBMediaCache.media_type == mt_norm,
                    TMDBMediaCache.tmdb_id == int(task_tmdb_id),
                )
                .order_by(TMDBMediaCache.updated_at.desc())
                .limit(1)
            )
            .scalars()
            .first()
        )
        if raw_tmdb_payload:
            try:
                parsed_tp = json.loads(raw_tmdb_payload)
                if isinstance(parsed_tp, dict):
                    tmdb_genres = parsed_tp.get("genres")
                    raw_title = parsed_tp.get("name") if mt_norm == "tv" else parsed_tp.get("title")
                    if not raw_title:
                        raw_title = parsed_tp.get("name") or parsed_tp.get("title")
                    tmdb_series_title = str(raw_title or "").strip() or None
                    if mt_norm == "tv" and isinstance(parsed_tp.get("seasons_full"), list):
                        tmdb_tv_seasons_full = parsed_tp.get("seasons_full")
            except (TypeError, ValueError) as exc:
                logger.debug("task_transfer_plan parse tmdb payload skipped: %s", exc)

    pref_accs = [
        str(x or "").strip()
        for x in (extra.get("preferred_accounts") if isinstance(extra.get("preferred_accounts"), list) else [])
        if str(x or "").strip()
    ]

    # 先收集目标媒体库已入库集数与电影签名（纯 DB 查缓存 + 本地 .nfo，与 TaskExecutor 100% 同源）
    existing_keys = (
        collect_library_existing_episodes(
            db,
            account_name=resolved_account_name,
            account_names=pref_accs or None,
            taskname=str(getattr(task, "taskname", "") or ""),
            tmdb_series_title=tmdb_series_title,
            tmdb_id=task_tmdb_id,
            media_type=task_media_type,
        )
        if dedup_enabled
        else set()
    )

    effective_quality_policy = resolve_effective_quality_policy(
        get_drama_quality_policy(db),
        task_or_data=task,
        tmdb_genres=tmdb_genres,
    )
    preview_quality_state = normalize_quality_state(extra.get("quality_state"))
    manual_full_upgrade = bool(extra.get("manual_full_upgrade"))
    upgrade_policy_active = bool(
        effective_quality_policy.enabled
        and effective_quality_policy.mode in ("upgrade", "wait_then_upgrade")
    )
    existing_detailed = (
        collect_library_existing_episodes_detailed(
            db,
            account_name=resolved_account_name,
            account_names=pref_accs or None,
            taskname=str(getattr(task, "taskname", "") or ""),
            tmdb_series_title=tmdb_series_title,
            tmdb_id=task_tmdb_id,
            media_type=task_media_type,
        )
        if dedup_enabled and upgrade_policy_active
        else {}
    )

    # 释放事务后再发起网盘初始化与只读列表查询（遵循红线：事务内禁止网络 I/O）
    try:
        db.commit()
    except Exception:
        db.rollback()

    if mgr is not None:
        mgr.init_for_tasks([task_spec])
        adapter = mgr.get_adapter_for_task(task_spec)
        if adapter is None:
            adapter = mgr.get_adapter_for_task(task_spec, allow_inactive=True)
            if adapter is not None and not getattr(adapter, "is_active", False):
                adapter.init()
        if adapter is None or not getattr(adapter, "is_active", True):
            init_err = getattr(adapter, "last_init_error", None) or mgr.get_last_init_error(task_spec)
            detail_msg = f"未找到可用的网盘账号（{init_err}）" if init_err else "未找到可用的网盘账号，请检查账号状态"
            raise bad_request("DRIVE_ACCOUNT_UNAVAILABLE", detail_msg)
        resolved_account_name = str(getattr(adapter, "account_name", None) or account_name or drive_type)

    pwd_id, passcode, pdir_fid, _ = adapter.extract_url(shareurl)
    if not pwd_id:
        raise bad_request("TASK_SHAREURL_INVALID", "无法解析该分享链接的 pwd_id")
    token_resp = adapter.get_stoken(pwd_id, passcode or "") or {}
    stoken = ((token_resp.get("data") or {}).get("stoken")) or ""
    if not stoken:
        raise bad_request("TASK_SHARE_TOKEN_FAILED", str(token_resp.get("message") or "获取分享凭证失败，链接可能已失效"))

    risk_counter = [0]
    share_files = _collect_share_files_readonly(
        adapter,
        pwd_id,
        str(stoken),
        str(pdir_fid or ""),
        risk_counter=risk_counter,
    )

    # 目标保存目录现存文件名（只读查询，目录不存在视为空）
    dest_names: list[str] = []
    if dest_file_names_override is not None:
        dest_names = list(dest_file_names_override)
    else:
        savepath = str(getattr(task, "savepath", "") or "").strip()
        if savepath and hasattr(adapter, "get_fids"):
            try:
                found = adapter.get_fids([savepath]) or []
                dest_fid = ""
                if found and isinstance(found[0], dict):
                    dest_fid = str(found[0].get("fid") or found[0].get("file_id") or "").strip()
                if dest_fid and hasattr(adapter, "ls_dir"):
                    ls = adapter.ls_dir(dest_fid) or {}
                    ls_data = ls.get("data") if isinstance(ls, dict) else None
                    if isinstance(ls_data, dict):
                        rc = int(ls_data.get("risk_file_count") or 0)
                        if rc > 0:
                            risk_counter[0] += rc
                    for raw in ((ls.get("data") or {}).get("list")) or []:
                        if isinstance(raw, dict) and not _is_dir(raw):
                            n = _get_name(raw)
                            if n:
                                dest_names.append(n)
            except Exception as exc:
                logger.debug("plan-transfer 查询目标目录现存文件跳过 savepath=%s err=%s", savepath, exc)

    from app.services.magic_regex import get_enabled_magic_regex_map

    pattern = str(getattr(task, "pattern", "") or "")
    replace = str(getattr(task, "replace", "") or "")
    ignore_ext = bool(getattr(task, "ignore_extension", False))
    mr = MagicRename(magic_regex=get_enabled_magic_regex_map(db))
    mr.set_taskname(str(getattr(task, "taskname", "") or ""))
    pattern_conv, replace_conv = mr.magic_regex_conv(pattern, replace)
    try:
        compiled_pat = safe_compile_regex(pattern_conv, max_length=2048) if pattern_conv else None
    except (ValueError, re.error) as exc:
        logger.warning("任务预演跳过不安全或非法正则 pattern=%r err=%s", pattern_conv[:120], exc)
        compiled_pat = None
    filter_only = bool(pattern_conv.strip()) and not bool(replace_conv.strip())

    to_transfer: list[dict[str, Any]] = []
    waiting_items: list[dict[str, Any]] = []
    skipped_items: list[dict[str, Any]] = []
    quality_video_candidates: list[dict[str, Any]] = []
    skipped_library = 0
    skipped_dest = 0
    skipped_filter = 0
    skipped_junk = 0
    skipped_quality = 0
    upgrade_count = 0
    total_share_bytes = 0
    transfer_bytes = 0
    taskname_str = str(getattr(task, "taskname", "") or "")
    eff_media_type = task_media_type or ("movie" if effective_quality_policy.profile == "movie" else "tv")
    from app.services import system_settings as _tp_sys_settings
    from app.services.monitor_organize.episode_seq import match_exclude_keyword, normalize_exclude_keywords

    task_exclude_kws = normalize_exclude_keywords(extra.get("exclude_keywords"))
    task_skip_unmatched = extra.get("tmdb_season_skip_unmatched") is True
    tp_tmdb_season_index: Any = None
    if task_skip_unmatched and mt_norm != "movie" and tmdb_tv_seasons_full:
        eff_v_mode = str(extra.get("variety_episode_mode") or "").strip().lower() or _tp_sys_settings.get_variety_episode_mode(db)
        if eff_v_mode == "tmdb_season":
            from app.services.monitor_organize.tmdb_season_matcher import TmdbEpisodeIndex

            _idx_tmp = TmdbEpisodeIndex(tmdb_tv_seasons_full, show_title=str(tmdb_series_title or ""))
            if _idx_tmp.all_episodes:
                tp_tmdb_season_index = _idx_tmp

    for f in share_files:
        name = f["name"]
        size = int(f["size"] or 0)
        total_share_bytes += size
        if compiled_pat and not compiled_pat.search(name):
            skipped_filter += 1
            skipped_items.append({"name": name, "size": size, "reason": "未命中筛选正则", "category": "filter", "action": "skip_filter"})
            continue
        if is_transfer_junk(name, allow_archives=allow_archives):
            skipped_junk += 1
            skipped_items.append({"name": name, "size": size, "reason": "过滤非媒体/归档垃圾文件", "category": "junk", "action": "skip_junk"})
            continue
        if task_exclude_kws:
            hit_ex_kw = match_exclude_keyword(name, task_exclude_kws)
            if hit_ex_kw:
                skipped_filter += 1
                skipped_items.append(
                    {
                        "name": name,
                        "size": size,
                        "reason": f"命中任务排除关键词「{hit_ex_kw}」跳过",
                        "category": "filter",
                        "action": "skip_filter",
                    }
                )
                continue
        target_name = name if filter_only else (mr.sub(pattern_conv, replace_conv, name) if pattern_conv else name)
        ext = os.path.splitext(name)[1].lower()
        is_video = ext in _VIDEO_EXTS
        if is_video and tp_tmdb_season_index is not None:
            from app.services.monitor_organize.tmdb_season_matcher import match_file_to_tmdb_episode

            mres = match_file_to_tmdb_episode(tp_tmdb_season_index, name, parent_dir=taskname_str)
            if (not mres.matched) and (mres.season is None or mres.episode is None):
                skipped_filter += 1
                skipped_items.append(
                    {
                        "name": name,
                        "size": size,
                        "reason": "TMDB 全季未匹配到任何候选剧集（跳过）",
                        "category": "filter",
                        "action": "skip_filter",
                    }
                )
                continue

        # v2.59.0 Stage 2: 洗版模式且库内存在详细元数据时，先守 only_after_episode，再交由画质洗版引擎决策
        if is_video and upgrade_policy_active and existing_detailed:
            if only_after_int is not None:
                skip_after, after_reason = should_skip_by_episode_dedup(
                    name,
                    existing_keys=set(),
                    only_after_episode=only_after_int,
                    file_size=size,
                    task_tmdb_id=task_tmdb_id,
                    media_type=task_media_type,
                    taskname=taskname_str,
                )
                if skip_after:
                    skipped_library += 1
                    skipped_items.append(
                        {
                            "name": name,
                            "size": size,
                            "reason": after_reason or "集号小于设定起点",
                            "category": "library_dedup",
                            "action": "skip_existing",
                        }
                    )
                    continue
            ep_key = derive_episode_key(name, media_type=eff_media_type, taskname=taskname_str)
            ep_existing_metas = existing_detailed.get(ep_key) or []
            if ep_existing_metas:
                if mr.is_exists(name, dest_names, ignore_ext):
                    skipped_dest += 1
                    skipped_items.append({"name": name, "size": size, "reason": "目标目录已存在同名文件", "category": "dest_exists", "action": "skip_existing"})
                    continue
                q_dec = evaluate_episode_quality_decision(
                    name,
                    file_size=size,
                    policy=effective_quality_policy,
                    quality_state=preview_quality_state,
                    now_utc=now_utc,
                    existing_in_library=True,
                    existing_metas=ep_existing_metas,
                    manual_full_upgrade=manual_full_upgrade,
                    force_bypass_quality_wait=force_bypass_quality_wait,
                    ep_key=ep_key,
                    media_type=task_media_type,
                    taskname=taskname_str,
                    mutate_state=False,
                )
                if q_dec.action in ("skip_cam_blocked", "skip_oversize", "skip_dv_excluded"):
                    skipped_quality += 1
                    skipped_items.append(
                        {
                            "name": name,
                            "size": size,
                            "reason": q_dec.reason,
                            "category": "quality_filter",
                            "action": q_dec.action,
                            "ep_key": q_dec.ep_key,
                            "quality": q_dec.quality.label,
                            "quality_label": q_dec.quality.label,
                        }
                    )
                    continue
                if q_dec.action in ("skip_existing", "skip_existing_quality_ok"):
                    skipped_library += 1
                    skipped_items.append(
                        {
                            "name": name,
                            "size": size,
                            "reason": q_dec.reason,
                            "category": "library_dedup",
                            "action": q_dec.action,
                            "ep_key": q_dec.ep_key,
                            "quality": q_dec.quality.label,
                            "quality_label": q_dec.quality.label,
                        }
                    )
                    continue
                quality_video_candidates.append(
                    {
                        "file": f,
                        "target_name": target_name,
                        "decision": q_dec,
                    }
                )
                continue

        if dedup_enabled or only_after_int is not None:
            skip_ep, reason = should_skip_by_episode_dedup(
                name,
                existing_keys=existing_keys if dedup_enabled else set(),
                only_after_episode=only_after_int,
                file_size=size,
                task_tmdb_id=task_tmdb_id,
                media_type=task_media_type,
                taskname=taskname_str,
            )
            if skip_ep:
                skipped_library += 1
                skipped_items.append(
                    {
                        "name": name,
                        "size": size,
                        "reason": reason or "目标媒体库已存在",
                        "category": "library_dedup",
                        "action": "skip_existing",
                    }
                )
                continue
        if mr.is_exists(target_name, dest_names, ignore_ext):
            skipped_dest += 1
            skipped_items.append({"name": name, "size": size, "reason": "目标目录已存在同名文件", "category": "dest_exists", "action": "skip_existing"})
            continue
        if is_video and effective_quality_policy.enabled:
            q_dec = evaluate_episode_quality_decision(
                name,
                file_size=size,
                policy=effective_quality_policy,
                quality_state=preview_quality_state,
                now_utc=now_utc,
                existing_in_library=False,
                force_bypass_quality_wait=force_bypass_quality_wait,
                media_type=task_media_type,
                taskname=taskname_str,
                mutate_state=False,
            )
            if q_dec.action in ("skip_cam_blocked", "skip_oversize", "skip_dv_excluded"):
                skipped_quality += 1
                skipped_items.append(
                    {
                        "name": name,
                        "size": size,
                        "reason": q_dec.reason,
                        "category": "quality_filter",
                        "action": q_dec.action,
                        "ep_key": q_dec.ep_key,
                        "quality": q_dec.quality.label,
                        "quality_label": q_dec.quality.label,
                    }
                )
                continue
            quality_video_candidates.append(
                {
                    "file": f,
                    "target_name": target_name,
                    "decision": q_dec,
                }
            )
            continue
        transfer_bytes += size
        to_transfer.append(
            {
                "fid": f["fid"],
                "name": name,
                "target_name": target_name,
                "rel_path": f["rel_path"],
                "size": size,
                "is_video": is_video,
                "action": "save",
                "ep_key": None,
                "quality": None,
                "quality_label": None,
            }
        )

    if quality_video_candidates:
        grouped_by_ep: dict[str, list[dict[str, Any]]] = {}
        ep_order: list[str] = []
        for entry in quality_video_candidates:
            ek = str(entry["decision"].ep_key)
            if ek not in grouped_by_ep:
                grouped_by_ep[ek] = []
                ep_order.append(ek)
            grouped_by_ep[ek].append(entry)

        for ek in ep_order:
            group = grouped_by_ep[ek]
            winner = max(
                group,
                key=lambda item: quality_candidate_sort_key(
                    item["decision"].quality,
                    hdr_preference=effective_quality_policy.hdr_preference,
                ),
            )
            winner_dec = winner["decision"]
            for cand in group:
                if cand is winner:
                    continue
                cf = cand["file"]
                cdec = cand["decision"]
                skipped_quality += 1
                skipped_items.append(
                    {
                        "name": cf["name"],
                        "size": int(cf["size"] or 0),
                        "reason": f"同集已择优保留更高画质版本（{winner_dec.quality.label}）",
                        "category": "quality_dedup",
                        "action": "skip_lower_quality_dup",
                        "ep_key": ek,
                        "quality": cdec.quality.label,
                        "quality_label": cdec.quality.label,
                    }
                )

            wf = winner["file"]
            w_size = int(wf["size"] or 0)
            w_target = winner["target_name"]
            if winner_dec.action == "wait_higher_quality":
                wait_entry = {
                    "fid": wf["fid"],
                    "name": wf["name"],
                    "target_name": w_target,
                    "rel_path": wf["rel_path"],
                    "size": w_size,
                    "action": "wait_higher_quality",
                    "category": "quality_wait",
                    "ep_key": winner_dec.ep_key,
                    "quality": winner_dec.quality.label,
                    "quality_label": winner_dec.quality.label,
                    "wait_deadline": winner_dec.wait_deadline,
                    "reason": winner_dec.reason,
                }
                waiting_items.append(wait_entry)
                skipped_items.append(wait_entry)
            else:
                transfer_bytes += w_size
                item_payload: dict[str, Any] = {
                    "fid": wf["fid"],
                    "name": wf["name"],
                    "target_name": w_target,
                    "rel_path": wf["rel_path"],
                    "size": w_size,
                    "is_video": True,
                    "action": winner_dec.action,
                    "ep_key": winner_dec.ep_key,
                    "quality": winner_dec.quality.label,
                    "quality_label": winner_dec.quality.label,
                }
                if winner_dec.action == "upgrade_replace":
                    upgrade_count += 1
                    rt = winner_dec.replace_target
                    item_payload["replace_old_name"] = rt.file_name if rt is not None else None
                    item_payload["replace_old_quality"] = rt.quality_label if rt is not None else None
                to_transfer.append(item_payload)

    transfer_ep_keys = {str(it.get("ep_key")) for it in to_transfer if it.get("ep_key")}
    if transfer_ep_keys and waiting_items:
        waiting_items = [w for w in waiting_items if str(w.get("ep_key")) not in transfer_ep_keys]
        skipped_items = [
            s for s in skipped_items
            if not (s.get("action") == "wait_higher_quality" and str(s.get("ep_key")) in transfer_ep_keys)
        ]

    earliest_wait_deadline = min(
        (str(w["wait_deadline"]) for w in waiting_items if w.get("wait_deadline")),
        default=None,
    )

    risk_file_count = int(risk_counter[0])
    # v2.20 Q3: 预演阶段剩余空间前置校验（计划总量 * 1.05 > 账号剩余空间 → ok=false, reason="insufficient_space"）
    remaining_bytes = _resolve_account_remaining_space(db, adapter, resolved_account_name) if transfer_bytes > 0 else None
    required_bytes = int(math.ceil(transfer_bytes * 1.05)) if transfer_bytes > 0 else 0
    insufficient_space = bool(
        transfer_bytes > 0
        and remaining_bytes is not None
        and (transfer_bytes * 1.05) > remaining_bytes
    )

    reason: str | None = None
    if insufficient_space:
        reason = "insufficient_space"
        message = (
            f"空间不足：剩余 {_format_bytes_human(remaining_bytes or 0)}、"
            f"本次需要 {_format_bytes_human(required_bytes)}（含 5% 余量）"
        )
    else:
        wait_note = f" / 等待高画质 {len(waiting_items)}" if waiting_items else ""
        qual_note = f" / 画质过滤 {skipped_quality}" if skipped_quality else ""
        upgrade_note = f"（含洗版升级 {upgrade_count}）" if upgrade_count else ""
        message = (
            f"预演完成：源分享 {len(share_files)} 个文件 → 将转存 {len(to_transfer)} 个{upgrade_note}"
            f"（约 {round(transfer_bytes / (1024 ** 3), 2)} GiB），跳过 {len(skipped_items)} 个"
            f"（库内已入库 {skipped_library} / 过滤非媒体归档 {skipped_junk} / 目标已存在 {skipped_dest} / 规则过滤 {skipped_filter}{wait_note}{qual_note}）"
        )

    # v2.20 Q5: 风控文件计数 > 0 时追加 reason 并记录 monitor_organize partial 操作日志
    if risk_file_count > 0:
        risk_note = f"风控文件 {risk_file_count} 个已跳过"
        reason = f"{reason}；{risk_note}" if reason else risk_note
        message = f"{message}；{risk_note}"
        try:
            operation_logs.write_operation_log(
                db,
                module="monitor_organize",
                action="risk_file_skip",
                status="partial",
                trigger="manual",
                target_type="task",
                target_id=str(int(task.id)),
                target_name=str(task.taskname or ""),
                summary=risk_note,
                detail={
                    "task_id": int(task.id),
                    "account_name": resolved_account_name,
                    "risk_file_count": risk_file_count,
                },
            )
            db.commit()
        except Exception as log_exc:
            logger.debug("plan-transfer 写入风控文件跳过日志失败 task_id=%s err=%s", task.id, log_exc)

    result: dict[str, Any] = {
        "ok": not insufficient_space,
        "dry_run": True,
        "task_id": int(task.id),
        "taskname": str(task.taskname or ""),
        "shareurl": shareurl,
        "savepath": str(task.savepath or ""),
        "account_name": resolved_account_name,
        "dedup_enabled": dedup_enabled,
        "only_after_episode": only_after_int,
        "library_matched_files": len(existing_keys),
        "total_share_files": len(share_files),
        "total_share_bytes": total_share_bytes,
        "transfer_count": len(to_transfer),
        "transfer_bytes": transfer_bytes,
        "remaining_bytes": remaining_bytes,
        "required_bytes": required_bytes,
        "risk_file_count": risk_file_count,
        "skipped_count": len(skipped_items),
        "skipped_library_count": skipped_library,
        "skipped_dest_count": skipped_dest,
        "skipped_filter_count": skipped_filter,
        "skipped_junk_count": skipped_junk,
        "skipped_quality_count": skipped_quality,
        "waiting_count": len(waiting_items),
        "upgrade_count": upgrade_count,
        "wait_deadline": earliest_wait_deadline,
        "quality_policy": {
            "enabled": effective_quality_policy.enabled,
            "profile": effective_quality_policy.profile,
            "source": effective_quality_policy.source,
            "mode": effective_quality_policy.mode,
            "target_quality": effective_quality_policy.target_quality,
        },
        "items_to_transfer": to_transfer[:200],
        "waiting_items": waiting_items[:200],
        "skipped_items": skipped_items[:200],
        "message": message,
    }
    if reason:
        result["reason"] = reason
    return result
