"""F-062 库内重整服务（核心预览与执行编排；作业/辅助/回滚已拆分子模块并在此统一 re-export）。

安全红线：
1. 仅在指定 root 子树内操作，越界直接拒绝；
2. 绝不覆盖、绝不删除云盘媒体文件（目标冲突一律标记 conflict 跳过）；
3. needs_confirm / conflict 默认跳过，必须用户显式勾选才执行；
4. 单次上限默认 200 文件，超限需显式 force=True；
5. 同 root 运行互斥锁；
6. 每条文件操作完成后独立提交，收尾可选全量重建 STRM（prune_orphans=True）与刷新媒体库。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
import posixpath
import random
import re
import threading
import time
from typing import Any, Callable

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.operation_log import OperationLog
from app.services import operation_logs
from app.services.monitor_organize import applier, classify, identify, naming, scanner

from app.services.library_repair.jobs_store import (
    _ACTIVE_ROOTS,
    _CONSECUTIVE_FAILURE_CIRCUIT_LIMIT,
    _DEFAULT_WRITE_PACING,
    _DRIVE_WRITE_PACING,
    _LAST_JOBS_PERSIST_MONO,
    _MAX_RETAINED_JOBS,
    _PERSIST_THROTTLE_SEC,
    _REPAIR_CANCEL_EVENTS,
    _REPAIR_EXECUTOR,
    _REPAIR_JOBS,
    _REPAIR_JOBS_CONFIG_KEY,
    _REPAIR_JOBS_LOADED_FROM_DB,
    _REPAIR_LOCK,
    _LibraryRepairCancelled,
    _call_drive_write_with_backoff,
    _compact_job_for_persist,
    _is_rate_limit_error,
    _persist_repair_jobs_snapshot,
    _prune_old_jobs_locked,
    _serialize_repair_job,
    _sleep_cancelable,
    _update_repair_job,
    cancel_library_repair_job,
    get_library_repair_job,
    recover_library_repair_jobs_on_startup,
    shutdown_library_repair_executor,
    submit_library_repair_apply_job,
    submit_library_repair_preview_job,
)
from app.services.library_repair.helpers import (
    _dedup_category_against_root,
    _is_variety_item,
    _is_within_root,
    _norm_root,
    _normalize_optional_target_dir,
    _normalize_variety_repair_mode,
    _pick_account_and_adapter,
    _plan_variety_group_renames,
    _refresh_cache_and_rebuild_strm,
    _refresh_emby_targets,
    _resolve_custom_target_dir,
    _resolve_preview_scope,
    _run_scoped_strm_scrape,
    _scan_remote_video_files,
    get_repair_state,
)
from app.services.library_repair.rollback import (
    get_repair_run_detail,
    list_repair_runs,
    rollback_library_repair,
)
from app.services.monitor_organize.execution_boundary import provider_file_identity

logger = logging.getLogger(__name__)

def preview_library_repair(
    db: Session,
    *,
    root: str = "/媒体库",
    scope: str | None = None,
    media_type: str = "auto",
    account_id: int | None = None,
    account_name: str | None = None,
    max_items: int = 200,
    use_tmdb: bool = True,
    ai_enabled: bool = True,
    include_variety: bool = False,
    variety_mode: str | None = None,
    variety_extra_policy: str | None = None,
    ignore_path_prior: bool = False,
    do_rename: bool = True,
    do_move: bool = True,
    target_dir: str | None = None,
    do_scrape: bool = False,
    scrape_overwrite: bool = True,
    adapter_override: Any = None,
    job_id: str | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """F-062 + v2.38.4 预览：支持指定文件夹自由组合「重新命名 / 移动位置（标准或指定目录）/ 重新刮削」三个独立可选开关。"""
    if not do_rename and not do_move and not do_scrape:
        from app.core.errors import bad_request

        raise bad_request("LIBRARY_REPAIR_NO_ACTION", "请至少勾选「重新命名」「移动位置」或「重新刮削」中的一项")

    root_norm = _norm_root(root)
    target_dir_norm = _normalize_optional_target_dir(target_dir) if do_move else None
    scan_root, scope_clean = _resolve_preview_scope(root_norm, scope)
    if not _is_within_root(scan_root, root_norm):
        from app.core.errors import bad_request

        raise bad_request("LIBRARY_REPAIR_OUTSIDE_ROOT", f"范围 {scan_root} 越界，必须位于 {root_norm} 内")

    capped_max = max(1, min(int(max_items or 200), 1000))
    # R2-102: preview 与 apply 共享 _ACTIVE_ROOTS 互斥锁，并发第二次请求返回 409 LIBRARY_REPAIR_BUSY
    with _REPAIR_LOCK:
        active_info = _ACTIVE_ROOTS.get(root_norm)
        if active_info is not None:
            from app.core.errors import conflict

            raise conflict(
                "LIBRARY_REPAIR_BUSY",
                f"目录 {root_norm} 已有库内重整任务正在执行（{active_info.get('action') or 'running'}），请稍后重试",
                detail=json.dumps(active_info, ensure_ascii=False),
            )
        _ACTIVE_ROOTS[root_norm] = {
            "root": root_norm,
            "scope": scope_clean,
            "action": "preview",
            "job_id": job_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }

    try:
        return _preview_library_repair_impl(
            db,
            root_norm=root_norm,
            scan_root=scan_root,
            scope_clean=scope_clean,
            media_type=media_type,
            account_id=account_id,
            account_name=account_name,
            capped_max=capped_max,
            use_tmdb=use_tmdb,
            ai_enabled=ai_enabled,
            include_variety=include_variety,
            variety_mode=variety_mode,
            variety_extra_policy=variety_extra_policy,
            ignore_path_prior=ignore_path_prior,
            do_rename=bool(do_rename),
            do_move=bool(do_move),
            target_dir_norm=target_dir_norm,
            do_scrape=bool(do_scrape),
            scrape_overwrite=bool(scrape_overwrite),
            adapter_override=adapter_override,
            job_id=job_id,
            cancel_event=cancel_event,
        )
    finally:
        with _REPAIR_LOCK:
            _ACTIVE_ROOTS.pop(root_norm, None)


def _preview_library_repair_impl(
    db: Session,
    *,
    root_norm: str,
    scan_root: str,
    scope_clean: str,
    media_type: str,
    account_id: int | None,
    account_name: str | None,
    capped_max: int,
    use_tmdb: bool,
    ai_enabled: bool,
    include_variety: bool,
    variety_mode: str | None = None,
    variety_extra_policy: str | None = None,
    ignore_path_prior: bool = False,
    do_rename: bool = True,
    do_move: bool = True,
    target_dir_norm: str | None = None,
    do_scrape: bool = False,
    scrape_overwrite: bool = True,
    adapter_override: Any,
    job_id: str | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    if adapter_override is not None:
        account_id_val = int(account_id or 0)
        account_name_val = str(account_name or "override")
        adapter = adapter_override
    else:
        account, adapter = _pick_account_and_adapter(db, account_id=account_id, account_name=account_name)
        account_id_val = int(account.id)
        account_name_val = str(account.name)

    from app.services import task_heartbeat

    with task_heartbeat.start_task(
        f"library_repair:preview:{scan_root}",
        kind="library_repair",
        module="library_repair",
        action="preview",
        name=f"库内重整预览（{scan_root}）",
        stage="scan",
        progress="正在扫描目录...",
        timeout_seconds=600.0,
    ) as hb:
        def _on_scan_progress(dirs_cnt: int, files_cnt: int, cur_dir: str) -> None:
            msg = f"正在扫描目录（已扫 {dirs_cnt} 个目录，发现 {files_cnt} 个视频文件）"
            hb.beat("scan", progress=msg, done=files_cnt, total=0)
            _update_repair_job(job_id, stage="scan", done=files_cnt, total=0, current_file=cur_dir, message=msg)

        import inspect as _inspect

        scan_sig = _inspect.signature(_scan_remote_video_files)
        if "progress_cb" in scan_sig.parameters:
            files = _scan_remote_video_files(
                adapter,
                scan_root,
                max_items=capped_max,
                progress_cb=_on_scan_progress,
                cancel_event=cancel_event,
            )
        else:
            files = _scan_remote_video_files(adapter, scan_root, max_items=capped_max)
        classify.upgrade_legacy_defaults(db)
        # R2-65: 立即提交初始规则检查，避免在逐文件 TMDB/AI 网络识别期间长期持有 SQLite 写锁
        try:
            db.commit()
        except Exception:
            db.rollback()
        rules_by_type = classify.load_rules(db)
        templates = naming.resolve_templates(db)

        # 纯「仅重新刮削」或「仅移动到指定目录（不改名）」快速路径：无需强制逐文件 TMDB/AI 识别
        fast_scrape_only = (not do_rename) and (not do_move) and do_scrape
        fast_direct_move_only = do_move and (not do_rename) and bool(target_dir_norm)
        if fast_scrape_only or fast_direct_move_only:
            summary = {
                "same": 0,
                "rename_only": 0,
                "move": 0,
                "merge": 0,
                "scrape_only": 0,
                "conflict": 0,
                "needs_confirm": 0,
            }
            flat_items: list[dict[str, Any]] = []
            existing_paths: dict[str, tuple[str, int]] = {f["full_path"]: (f["fid"], int(f["size"] or 0)) for f in files}
            for f in files:
                src_path = f["full_path"]
                src_dir = posixpath.dirname(src_path)
                if fast_scrape_only:
                    dst_path = src_path
                    action = "scrape_only"
                    reason = "仅重新刮削（保留原文件名与目录位置，覆盖更新 NFO/海报）" if scrape_overwrite else "仅补齐缺失刮削（保留原文件名与目录位置）"
                else:
                    dst_path = applier.norm_join(str(target_dir_norm), f["name"])
                    if dst_path == src_path:
                        action = "scrape_only" if do_scrape else "same"
                        reason = "已在目标目录内，仅执行重新刮削" if do_scrape else "已在目标目录内，无需移动"
                    elif dst_path in existing_paths and existing_paths[dst_path][0] != f["fid"]:
                        action = "conflict"
                        reason = "目标目录已存在同名文件"
                    else:
                        action = "move"
                        reason = f"仅移动至指定目录 {target_dir_norm}（保留原文件名）" + (" + 重新刮削" if do_scrape else "")
                summary[action] += 1
                flat_items.append(
                    {
                        "src_fid": f["fid"],
                        "src_path": src_path,
                        "dst_path": dst_path,
                        "old_name": f["name"],
                        "new_name": posixpath.basename(dst_path),
                        "action": action,
                        "media_type": media_type or "auto",
                        "title": os.path.splitext(f["name"])[0],
                        "year": None,
                        "tmdb_id": None,
                        "stage": "direct",
                        "confidence": 1.0,
                        "reason": reason,
                        "size": f["size"],
                        "selected": action in ("move", "scrape_only"),
                    }
                )

            # 同批目标名重名冲突保护
            dst_occ: dict[str, list[dict[str, Any]]] = {}
            for entry in flat_items:
                if entry["action"] == "move":
                    nd = _norm_root(entry["dst_path"])
                    dst_occ.setdefault(nd, []).append(entry)
            for nd, occ in dst_occ.items():
                if len(occ) >= 2:
                    for entry in occ:
                        summary["move"] -= 1
                        summary["conflict"] += 1
                        entry["action"] = "conflict"
                        entry["selected"] = False
                        entry["reason"] = f"目标名冲突：{len(occ)} 个源文件指向同一目标"

            returned_items = flat_items[: max(200, capped_max)]
            plan_log = operation_logs.write_operation_log(
                db,
                module="library_repair",
                action="preview",
                status="success",
                trigger="manual",
                target_type="library",
                target_id=str(account_id_val),
                target_name=scan_root,
                summary=f"指定文件夹重整预览：{scan_root} 共 {len(flat_items)} 文件（移动 {summary['move']} / 仅刮削 {summary['scrape_only']} / 冲突 {summary['conflict']}）",
                detail={
                    "root": root_norm,
                    "scope": scope_clean,
                    "scan_root": scan_root,
                    "account_id": account_id_val,
                    "account_name": account_name_val,
                    "include_variety": bool(include_variety),
                    "skipped_variety": 0,
                    "do_rename": bool(do_rename),
                    "do_move": bool(do_move),
                    "target_dir": target_dir_norm,
                    "do_scrape": bool(do_scrape),
                    "scrape_overwrite": bool(scrape_overwrite),
                    "summary": summary,
                    "item_total": len(flat_items),
                    "items": returned_items,
                },
            )
            db.flush()
            plan_id_val = int(plan_log) if isinstance(plan_log, int) else (int(plan_log.id) if getattr(plan_log, "id", None) is not None else 0)
            return {
                "ok": True,
                "plan_id": plan_id_val,
                "root": root_norm,
                "scope": scope_clean,
                "account_id": account_id_val,
                "account_name": account_name_val,
                "include_variety": bool(include_variety),
                "skipped_variety": 0,
                "do_rename": bool(do_rename),
                "do_move": bool(do_move),
                "target_dir": target_dir_norm,
                "do_scrape": bool(do_scrape),
                "scrape_overwrite": bool(scrape_overwrite),
                "total_scanned": len(files),
                "item_total": len(flat_items),
                "batches": [],
                "items": returned_items,
                "summary": summary,
            }

        # 1. 逐文件识别
        analyzed: list[dict[str, Any]] = []
        total_files = len(files)
        _update_repair_job(
            job_id,
            stage="identify",
            done=0,
            total=total_files,
            message=f"扫描完成，共 {total_files} 个视频文件，开始识别...",
        )
        for idx_f, f in enumerate(files, start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise _LibraryRepairCancelled("预览识别已取消")
            msg_id = f"正在识别 {idx_f}/{total_files}：{f['name']}"
            hb.beat("identify", progress=msg_id, done=idx_f, total=total_files)
            _update_repair_job(
                job_id,
                stage="identify",
                done=idx_f,
                total=total_files,
                current_file=str(f["name"]),
                message=msg_id,
            )
            full_rel_from_root = f["full_path"][len(root_norm) :].lstrip("/") if f["full_path"].startswith(root_norm) else f["rel_path"]
            parent_rel_from_root = posixpath.dirname(full_rel_from_root) if "/" in full_rel_from_root else ""
            parent_work = identify.work_title_from_parent(parent_rel_from_root)
            res = identify.identify_file(
                db,
                file_name=f["name"],
                parent_dir=parent_rel_from_root,
                directory_title=parent_work,
                path_hint=f["full_path"],
                media_type_hint=media_type if media_type in ("movie", "tv") else "auto",
                use_tmdb=use_tmdb,
                ai_enabled=ai_enabled,
            )
            # R2-65 / T2: 每条识别若写入了 TMDB 缓存通过 write_gate 立即提交释放写锁，不跨网络请求持锁
            if db.new or db.dirty or db.deleted:
                from app.services.write_gate import run_in_write_gate

                try:
                    run_in_write_gate(
                        db,
                        db.commit,
                        task=f"library_repair:preview:{scan_root}",
                        module="library_repair",
                        action="preview_cache_commit",
                        budget_s=5.0,
                        register_heartbeat=False,
                    )
                except Exception as exc:
                    logger.debug("library_repair preview cache commit failed: %s", exc)
                    db.rollback()
            mt = res.media_type or identify.media_type_from_path(f["full_path"]) or ("tv" if res.season is not None or res.episode is not None else "movie")
            rules = rules_by_type.get(mt, [])
            rule = None
            if not ignore_path_prior:
                segments = classify.path_segments(root_norm, parent_rel_from_root)
                rule = classify.match_rule_by_path(rules, segments)
            if rule is None:
                rule, _ = classify.match_rule(rules, res.details)
            category_dir = (rule.target or "").strip("/") if rule else ("电视剧/未分类" if mt == "tv" else "电影/未分类")
            is_variety = _is_variety_item(is_variety_flag=bool(res.is_variety), category_dir=category_dir, full_path=f["full_path"])
            analyzed.append(
                {
                    "file": f,
                    "parent_rel_from_root": parent_rel_from_root,
                    "parent_work": parent_work,
                    "media_type": mt,
                    "title": str(res.title or "").strip(),
                    "year": res.year,
                    "season": res.season if res.season is not None else (1 if mt == "tv" and res.episode is not None else None),
                    "episode": res.episode,
                    "tmdb_id": res.tmdb_id,
                    "stage": res.stage,
                    "confidence": float(res.confidence or 0.0),
                    "needs_confirm": bool(res.needs_confirm),
                    "category_dir": category_dir,
                    "reason": res.reason or "",
                    "is_variety": is_variety,
                    "suffix_tags": identify.suffix_tags(res),
                }
            )

    # 2. 组级归一（R2-27 / R2-28 两遍聚类：先聚正常作品组，再把残渣目录如 `5 1` 归并到同级唯一非残渣剧集组，消除扫描顺序依赖）
    group_buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    residue_rows: list[dict[str, Any]] = []
    for row in analyzed:
        if identify._is_residue_title(row["title"]):
            residue_rows.append(row)
            continue
        mt = row["media_type"]
        norm_t = identify._normalize_for_compare(row["title"])
        row_tmdb = str(row.get("tmdb_id") or "").strip()
        # 归并同 tmdb_id 或含括号双语标题（如 `夜曲 (Nocturne)` 与 `Nocturne`）
        placed = False
        for (gmt, gkey), members in group_buckets.items():
            if gmt != mt:
                continue
            same_tmdb = bool(row_tmdb and any(str(m.get("tmdb_id") or "").strip() == row_tmdb for m in members))
            if same_tmdb or (norm_t and gkey and (norm_t == gkey or (len(min(norm_t, gkey, key=len)) >= 4 and (norm_t in gkey or gkey in norm_t)))):
                members.append(row)
                placed = True
                break
        if not placed:
            key = norm_t or f"raw:{row['file']['fid']}"
            group_buckets.setdefault((mt, key), []).append(row)

    for row in residue_rows:
        mt = row["media_type"]
        placed = False
        if row["episode"] is not None:
            same_mt_groups = [
                m
                for (gmt, _), m in group_buckets.items()
                if gmt == mt and m and not identify._is_residue_title(m[0]["title"])
            ]
            same_cat_groups = [m for m in same_mt_groups if any(x.get("category_dir") == row.get("category_dir") for x in m)]
            candidates = same_cat_groups if same_cat_groups else same_mt_groups
            if len(candidates) == 1:
                target_group = candidates[0]
                row_se = (row.get("season"), row.get("episode"))
                existing_se = {(x.get("season"), x.get("episode")) for x in target_group if x.get("episode") is not None}
                if row_se not in existing_se:
                    target_group.append(row)
                    row["reason"] = (row["reason"] + "；" if row["reason"] else "") + "已按同级唯一剧集组归并"
                    placed = True
        if not placed:
            norm_t = identify._normalize_for_compare(row["title"])
            key = norm_t or f"raw:{row['file']['fid']}"
            group_buckets.setdefault((mt, key), []).append(row)

    summary = {"same": 0, "rename_only": 0, "move": 0, "merge": 0, "scrape_only": 0, "conflict": 0, "needs_confirm": 0}
    skipped_variety = 0
    batches: list[dict[str, Any]] = []
    flat_items: list[dict[str, Any]] = []
    item_batch_map: dict[int, dict[str, int]] = {}
    existing_paths: dict[str, tuple[str, int]] = {f["full_path"]: (f["fid"], int(f["size"] or 0)) for f in files}

    # 读取全局综艺集号与加更策略（支持本次预览显式覆写）
    from app.services import system_settings as sys_settings

    raw_vmode = _normalize_variety_repair_mode(variety_mode)
    if raw_vmode == "auto":
        global_vmode = sys_settings.get_variety_episode_mode(db)
        eff_variety_mode = "slot" if global_vmode == "slot" else "date_seq"
    else:
        eff_variety_mode = raw_vmode

    default_extra_policy, eff_variety_extra_kws = sys_settings.get_variety_extra_config(db)
    if variety_extra_policy is not None and str(variety_extra_policy).strip():
        eff_variety_extra_policy = str(variety_extra_policy).strip().lower()
    else:
        eff_variety_extra_policy = default_extra_policy

    for (mt, gkey), members in group_buckets.items():
        def _rank(r: dict[str, Any]) -> tuple:
            valid = 1 if (r["title"] and not identify._is_residue_title(r["title"])) else 0
            has_tmdb = 1 if r["tmdb_id"] else 0
            st_rank = 3 if r["stage"] == "tmdb" else (2 if r["stage"] == "ai" else 1)
            cjk = 1 if any("\u4e00" <= c <= "\u9fff" for c in r["title"]) else 0
            return (valid, has_tmdb, st_rank, round(r["confidence"], 3), cjk, 1 if r["year"] else 0, len(r["title"]))

        anchor = max(members, key=_rank)
        a_title = anchor["title"]
        a_year = anchor["year"]
        a_tmdb_id = anchor["tmdb_id"]
        a_cat = anchor["category_dir"]
        deduped_cat = _dedup_category_against_root(root_norm, a_cat)
        source_dirs: set[str] = set()
        batch_files: list[dict[str, Any]] = []
        batch_stats = {"same": 0, "rename_only": 0, "move": 0, "merge": 0, "scrape_only": 0, "conflict": 0, "needs_confirm": 0}
        target_dir_sample = ""

        # 判断是否多源目录合并
        distinct_work_dirs = {posixpath.dirname(m["file"]["full_path"]) for m in members}
        is_multi_dir = len(distinct_work_dirs) > 1

        # 综艺/TMDB 全季精准归档：预计算全组无冲突改名与季度归档表
        variety_rename_map: dict[str, dict[str, Any]] = {}
        group_has_variety = any(bool(m.get("is_variety")) for m in members)
        if (
            eff_variety_mode == "tmdb_season"
            and mt == "tv"
            and do_rename
            and a_tmdb_id
            and (include_variety or not group_has_variety)
        ):
            from app.services.monitor_organize import tmdb_season_matcher

            tmdb_members = [
                {
                    "file": m["file"],
                    "season": m.get("season"),
                    "parent_dir": posixpath.dirname(m["file"]["full_path"]),
                }
                for m in members
            ]
            variety_rename_map = tmdb_season_matcher.plan_tmdb_season_group(
                db,
                tmdb_members,
                tmdb_id=int(a_tmdb_id),
                show_title=a_title,
                extra_policy=eff_variety_extra_policy,
            )
        elif (
            group_has_variety
            and include_variety
            and do_rename
            and eff_variety_mode != "keep_name"
            and a_title
            and not identify._is_residue_title(a_title)
        ):
            variety_rename_map = _plan_variety_group_renames(
                members,
                title=a_title,
                variety_mode=eff_variety_mode,
                extra_policy=eff_variety_extra_policy,
                extra_keywords=eff_variety_extra_kws,
            )

        for m in members:
            f = m["file"]
            src_path = f["full_path"]
            src_dir = posixpath.dirname(src_path)
            source_dirs.add(src_dir)
            ext = os.path.splitext(f["name"])[1] or ".mkv"
            effective_title = a_title or m["title"]
            effective_year = a_year or m["year"]
            item_reason = m["reason"]
            is_variety_row = bool(m.get("is_variety"))
            vplan = variety_rename_map.get(str(f["fid"]))

            # R2-64: 默认排除综艺分类，仅在显式 include_variety=True 时纳入重整计划
            if is_variety_row and not include_variety:
                skipped_variety += 1
                action = "same"
                dst_path = src_path
                item_reason = (item_reason + "；" if item_reason else "") + "综艺分类默认跳过（如需整理请显式开启 include_variety=true）"
            elif vplan and vplan.get("excluded"):
                action = "same"
                dst_path = src_path
                item_reason = (item_reason + "；" if item_reason else "") + str(vplan.get("reason") or "按加更/衍生策略排除跳过")
            elif vplan and vplan.get("needs_confirm"):
                action = "needs_confirm"
                dst_path = src_path
                item_reason = str(vplan.get("reason") or "TMDB 全季匹配置信度不足，需人工确认")
            else:
                eff_season_for_plan = vplan["season"] if vplan is not None else m["season"]
                eff_ep_for_plan = vplan["episode"] if (vplan is not None and vplan.get("episode") is not None) else m["episode"]
                plan = None
                if effective_title and not identify._is_residue_title(effective_title):
                    plan = naming.build_name_plan(
                        media_type=mt,
                        title=effective_title,
                        year=effective_year,
                        season=eff_season_for_plan,
                        episode=eff_ep_for_plan,
                        ext=ext,
                        category=deduped_cat,
                        tmdb_id=a_tmdb_id,
                        templates=templates,
                        suffix_tags=m.get("suffix_tags") or (),
                        origin_name=posixpath.basename(src_path),
                    )

                if plan is None or (m["needs_confirm"] and anchor["needs_confirm"] and not (vplan and vplan.get("status") == "matched")) or (m["stage"] == "rule" and anchor["stage"] == "rule" and anchor["confidence"] < 0.75 and not (vplan and vplan.get("status") == "matched")) or identify._is_residue_title(effective_title):
                    action = "needs_confirm"
                    dst_path = src_path
                else:
                    if not do_move:
                        # 仅原地改名（不移动目录位置）
                        dst_dir = src_dir
                    elif target_dir_norm:
                        # 移动到用户指定的自定义目标目录（开启规范重命名且为剧集/综艺时自动补全 Season XX）
                        candidate_dst = _resolve_custom_target_dir(
                            target_dir_norm,
                            media_type=mt,
                            season_folder=plan.season_folder,
                            do_rename=do_rename,
                        )
                        if _is_within_root(candidate_dst, target_dir_norm) or _is_within_root(candidate_dst, root_norm):
                            dst_dir = candidate_dst
                        else:
                            dst_dir = target_dir_norm
                    else:
                        rel_dir = "/".join(
                            naming.derive_dir_parts(
                                layout="auto",
                                category=deduped_cat,
                                folder_name=plan.folder_name,
                                season_folder=plan.season_folder,
                                source_parent_rel=m["parent_rel_from_root"],
                            )
                        )
                        dst_dir = applier.norm_join(root_norm, rel_dir)
                    target_dir_sample = dst_dir
                    if not do_rename:
                        planned_file_name = f["name"]
                    elif vplan is not None:
                        planned_file_name = str(vplan["file_name"])
                        if vplan.get("reason"):
                            item_reason = str(vplan["reason"]) if eff_variety_mode == "tmdb_season" else ((item_reason + "；" if item_reason else "") + str(vplan["reason"]))
                    elif is_variety_row and eff_variety_mode == "keep_name":
                        planned_file_name = f["name"]
                    else:
                        planned_file_name = plan.file_name
                    dst_path = applier.norm_join(dst_dir, planned_file_name)
                    dst_in_allowed = _is_within_root(dst_path, root_norm) or (
                        bool(target_dir_norm) and _is_within_root(dst_path, str(target_dir_norm))
                    )
                    if not dst_in_allowed:
                        action = "needs_confirm"
                    elif dst_path == src_path:
                        if do_scrape:
                            action = "scrape_only"
                            item_reason = (item_reason + "；" if item_reason else "") + "路径已规范，将仅执行重新刮削"
                        else:
                            action = "same"
                    elif dst_path in existing_paths and existing_paths[dst_path][0] != f["fid"]:
                        action = "conflict"
                    elif dst_dir == src_dir:
                        action = "rename_only"
                    elif is_multi_dir and not target_dir_norm:
                        action = "merge"
                    else:
                        action = "move"

            summary[action] += 1
            batch_stats[action] += 1
            item_entry = {
                "src_fid": f["fid"],
                "src_path": src_path,
                "dst_path": dst_path,
                "old_name": f["name"],
                "new_name": posixpath.basename(dst_path),
                "action": action,
                "media_type": mt,
                "title": effective_title,
                "year": effective_year,
                "tmdb_id": a_tmdb_id,
                "stage": m["stage"],
                "confidence": round(float(vplan["confidence"]) if (vplan and "confidence" in vplan) else m["confidence"], 3),
                "reason": item_reason,
                "size": f["size"],
                "selected": action in ("rename_only", "move", "merge", "scrape_only"),
            }
            batch_files.append(item_entry)
            flat_items.append(item_entry)
            item_batch_map[id(item_entry)] = batch_stats

        batches.append(
            {
                "group_key": f"{mt}:{gkey}",
                "media_type": mt,
                "title": a_title or "(未识别)",
                "year": a_year,
                "tmdb_id": a_tmdb_id,
                "sources": sorted(source_dirs),
                "target_dir": target_dir_sample,
                "is_merge": is_multi_dir and len(source_dirs) > 1,
                "files": batch_files,
                "stats": batch_stats,
            }
        )

    # R2-64 预览端重名冲突防护：同一 dst_path 被 >=2 个源文件占用时，全部可执行项降级为 conflict 并取消勾选
    dst_occupants: dict[str, list[dict[str, Any]]] = {}
    for entry in flat_items:
        if entry["action"] in ("same", "rename_only", "move", "merge"):
            norm_dst = _norm_root(entry.get("dst_path") or "")
            if norm_dst:
                dst_occupants.setdefault(norm_dst, []).append(entry)
    for norm_dst, occupants in dst_occupants.items():
        if len(occupants) < 2:
            continue
        conflict_note = f"目标名冲突：{len(occupants)} 个源文件指向同一目标"
        for entry in occupants:
            old_act = entry["action"]
            if old_act in ("rename_only", "move", "merge"):
                summary[old_act] -= 1
                summary["conflict"] += 1
                bstats = item_batch_map.get(id(entry))
                if bstats is not None:
                    bstats[old_act] -= 1
                    bstats["conflict"] += 1
                entry["action"] = "conflict"
                entry["selected"] = False
                entry["reason"] = (entry["reason"] + "；" if entry["reason"] else "") + conflict_note

    returned_items = flat_items[: max(200, capped_max)]
    # v2.41.4: 预览落库仅持久化「需要处理/待确认/冲突」的非 same 项，避免 190+ 条无变更 same 项撑爆 detail_json
    persisted_items = [it for it in returned_items if str(it.get("action") or "") != "same"]
    from app.services.rules_bundle_tuf import stamp_preview_rules_generation

    detail_obj = {
        "root": root_norm, "scope": scope_clean, "scan_root": scan_root, "account_id": account_id_val,
        "account_name": account_name_val, "include_variety": bool(include_variety), "skipped_variety": skipped_variety,
        "do_rename": bool(do_rename), "do_move": bool(do_move), "target_dir": target_dir_norm,
        "do_scrape": bool(do_scrape), "scrape_overwrite": bool(scrape_overwrite), "summary": summary,
        "item_total": len(flat_items), "items": persisted_items,
    }
    rules_gen = stamp_preview_rules_generation(detail_obj)
    plan_log = operation_logs.write_operation_log(
        db, module="library_repair", action="preview", status="success", trigger="manual",
        target_type="library", target_id=str(account_id_val), target_name=scan_root,
        summary=f"库内重整预览：{scan_root} 共 {len(flat_items)} 文件（移动 {summary['move'] + summary['merge']} / 改名 {summary['rename_only']} / 仅刮削 {summary['scrape_only']} / 冲突 {summary['conflict']} / 待确认 {summary['needs_confirm']}）",
        detail=detail_obj,
    )
    db.flush()
    plan_id_val = int(plan_log) if isinstance(plan_log, int) else (int(plan_log.id) if getattr(plan_log, "id", None) is not None else 0)
    return {
        "ok": True, "plan_id": plan_id_val, "rules_generation": rules_gen["rules_generation"],
        "rules_version": rules_gen["rules_version"], "rules_fingerprint": rules_gen["rules_fingerprint"],
        "root": root_norm,
        "scope": scope_clean,
        "account_id": account_id_val,
        "account_name": account_name_val,
        "include_variety": bool(include_variety),
        "skipped_variety": skipped_variety,
        "do_rename": bool(do_rename),
        "do_move": bool(do_move),
        "target_dir": target_dir_norm,
        "do_scrape": bool(do_scrape),
        "scrape_overwrite": bool(scrape_overwrite),
        "total_scanned": len(files),
        "item_total": len(flat_items),
        "batches": batches,
        "items": returned_items,
        "summary": summary,
    }


def _validate_apply_items_within_root(
    actionable: list[dict[str, Any]],
    root_norm: str,
    target_dir_norm: str | None = None,
) -> None:
    """D-48: 执行/提交前整体校验所有待操作项的 src_path 位于 root 内、dst_path 位于 root 或自定义 target_dir 内。"""
    from app.core.errors import bad_request

    for it in actionable:
        raw_src = str(it.get("src_path") or "").strip()
        raw_dst = str(it.get("dst_path") or "").strip()
        if raw_src:
            src_norm = _norm_root(raw_src)
            if not _is_within_root(src_norm, root_norm):
                raise bad_request(
                    "LIBRARY_REPAIR_PATH_OUT_OF_ROOT",
                    f"路径越界已拒绝：源路径 {src_norm} 不在根目录 {root_norm} 内",
                )
        if raw_dst:
            dst_norm = _norm_root(raw_dst)
            dst_ok = _is_within_root(dst_norm, root_norm) or (
                bool(target_dir_norm) and _is_within_root(dst_norm, str(target_dir_norm))
            )
            if not dst_ok:
                raise bad_request(
                    "LIBRARY_REPAIR_PATH_OUT_OF_ROOT",
                    f"路径越界已拒绝：目标路径 {dst_norm} 不在根目录 {root_norm} 或目标目录 {target_dir_norm or '-'} 内",
                )


class _ReceiptError(RuntimeError):
    """Stop further writes if durable logging fails."""


def _commit_receipt(db, batch, detail):
    try:
        operation_logs.store_repair_detail(batch, detail)
        db.add(batch)
        db.commit()
    except Exception as exc:
        raise _ReceiptError("无法保存网盘操作记录，已停止后续整理，请核对文件") from exc


def _apply_with_receipt(db, batch, detail, adapter, target_dir_fid, src_fid, src_path, dst_path, act, cancel_event,
                        *, companion_of=None):
    src_dir, old_name = posixpath.split(src_path)
    dst_dir, new_name = posixpath.split(dst_path)
    current = src_fid
    identity = provider_file_identity(adapter, src_path, src_fid)
    record = dict(src_fid=src_fid, src_path=src_path, old_name=old_name, new_name=new_name,
                  action=act, status="applied", object_identity=identity)
    if companion_of:
        record["companion_of"] = companion_of
    if new_name != old_name:
        parent = applier.resolve_fid_with_fallback(adapter, src_dir)
        if not parent or any(applier._entry_name(e) == new_name for e in applier._list_entries(adapter, parent, strict=True)):
            raise RuntimeError("原目录中重命名路径已占用或无法确认")
        reply = _call_drive_write_with_backoff(adapter.rename, current, new_name, cancel_event=cancel_event)
        if not isinstance(reply, dict) or not applier.accepted_code(reply.get("code")):
            raise RuntimeError("网盘未确认重命名")
        current = applier._derive_renamed_fid(current, new_name, reply.get("data"))
        record.update(dst_fid=current, dst_path=posixpath.join(src_dir, new_name), verification="renamed")
        detail["records"].append(record)
        _commit_receipt(db, batch, detail)
        if provider_file_identity(adapter, record["dst_path"], current, parent_fid=parent) != identity:
            raise RuntimeError("重命名后文件身份已变化")
    if dst_dir == src_dir:
        return
    reply = _call_drive_write_with_backoff(adapter.move_files, [current], target_dir_fid, cancel_event=cancel_event)
    if not isinstance(reply, dict) or not applier.accepted_code(reply.get("code")):
        raise RuntimeError("网盘未确认移动")
    if new_name == old_name:
        detail["records"].append(record)
    record.update(dst_path=dst_path, dst_fid=applier.derive_moved_fid(current, dst_path, reply), verification="pending")
    _commit_receipt(db, batch, detail)
    try:
        moved_fid, verified, error = applier.verify_moved_file(adapter, target_dir_fid, current, dst_path, reply)
        if not verified or moved_fid != record["dst_fid"]:
            raise RuntimeError(error or "移动后的文件编号不一致")
        if provider_file_identity(adapter, dst_path, moved_fid, parent_fid=target_dir_fid) != identity:
            raise RuntimeError("移动后文件身份已变化")
    except Exception:
        record["verification"] = "failed"
        _commit_receipt(db, batch, detail)
        raise
    record["verification"] = "verified"
    _commit_receipt(db, batch, detail)


def _apply_companions(
    db,
    batch,
    detail,
    adapter,
    src_path,
    dst_path,
    target_dir_fid,
    cancel_event,
    consumed_companions: set[str] | None = None,
):
    """Each companion needs its own durable receipt, including a rename followed by a failed move."""
    src_dir, video = posixpath.split(src_path)
    dst_dir, target = posixpath.split(dst_path)
    parent = applier.resolve_fid_with_fallback(adapter, src_dir)
    if not parent:
        raise RuntimeError("无法核实伴随文件目录")
    for entry in applier._list_entries(adapter, parent, strict=True):
        name = applier._entry_name(entry)
        if applier._entry_is_dir(entry) or "/" in name or "\\" in name:
            continue
        comp_src = posixpath.join(src_dir, name)
        if consumed_companions is not None and comp_src in consumed_companions:
            continue
        new_name = applier.match_sidecar_target_name(video, target, name, exts=(*applier.DEFAULT_SIDECAR_EXTS, ".nfo"))
        if not new_name or (src_dir == dst_dir and name == new_name):
            continue
        if any(applier._entry_name(e) == new_name for e in applier._list_entries(adapter, target_dir_fid, strict=True)):
            continue
        fid = entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id")
        if not fid:
            raise RuntimeError("无法确认伴随文件标识")
        comp_dst = posixpath.join(dst_dir, new_name)
        if consumed_companions is not None:
            consumed_companions.add(comp_src)
            consumed_companions.add(comp_dst)
        _apply_with_receipt(db, batch, detail, adapter, target_dir_fid, str(fid), comp_src,
                            comp_dst, "rename_only" if src_dir == dst_dir else "move",
                            cancel_event, companion_of=src_path)


def apply_library_repair(
    db: Session,
    *,
    plan_id: int | None = None,
    items: list[dict[str, Any]] | None = None,
    root: str = "/媒体库",
    target_dir: str | None = None,
    account_id: int | None = None,
    account_name: str | None = None,
    dry_run: bool = False,
    cleanup_empty_dirs: bool = False,
    refresh_strm: bool = True,
    refresh_emby: bool = False,
    do_scrape: bool | None = None,
    scrape_overwrite: bool | None = None,
    download_images: bool = True,
    force: bool = False,
    rules_generation: int | None = None,
    rules_fingerprint: str | None = None,
    manually_edited: bool = False,
    adapter_override: Any = None,
    job_id: str | None = None,
    cancel_event: threading.Event | None = None,
    max_consecutive_failures: int = _CONSECUTIVE_FAILURE_CIRCUIT_LIMIT,
) -> dict[str, Any]:
    """F-062 + v2.38.4 执行库内重整：支持独立或组合执行改名/移动/精准重刮削 + 重建 STRM + 外部媒体库刷新。"""
    from app.core.errors import bad_request
    from app.services.rules_bundle_tuf import verify_library_repair_plan_generation

    started = time.monotonic()
    root_norm = _norm_root(root)
    plan_items: list[dict[str, Any]] = []
    plan_target_dir: str | None = None
    plan_do_scrape, plan_scrape_overwrite, pdetail = False, True, None
    if plan_id:
        plan_row = db.get(OperationLog, int(plan_id))
        if plan_row is None or plan_row.module != "library_repair":
            raise bad_request("LIBRARY_REPAIR_PLAN_NOT_FOUND", "指定的预览计划不存在")
        pdetail = operation_logs.safe_load_detail_json(plan_row.detail_json)
        if pdetail.get("_corrupted") and items is None:
            raise bad_request("LIBRARY_REPAIR_PLAN_CORRUPTED", "历史预览计划明细因早期超长截断已损坏，请重新执行一次「预览重整」后再应用")
        root_norm = _norm_root(pdetail.get("root") or root_norm)
        plan_target_dir, plan_do_scrape, plan_scrape_overwrite = pdetail.get("target_dir"), bool(pdetail.get("do_scrape", False)), bool(pdetail.get("scrape_overwrite", True))
        account_id, account_name = account_id or pdetail.get("account_id"), account_name or pdetail.get("account_name")
        plan_items = list(pdetail.get("items") or [])
    if items is not None:
        plan_items = list(items)
    verify_library_repair_plan_generation(
        pdetail=pdetail, plan_items=plan_items, rules_generation=rules_generation,
        rules_fingerprint=rules_fingerprint, manually_edited=manually_edited,
        cleanup_empty_dirs=cleanup_empty_dirs, dry_run=dry_run,
    )

    target_dir_norm = _normalize_optional_target_dir(target_dir if target_dir is not None else plan_target_dir)
    eff_do_scrape = plan_do_scrape if do_scrape is None else bool(do_scrape)
    eff_scrape_overwrite = plan_scrape_overwrite if scrape_overwrite is None else bool(scrape_overwrite)

    actionable = [it for it in plan_items if str(it.get("action") or "") in ("rename_only", "move", "merge", "scrape_only")]
    if len(actionable) > 200 and not force:
        raise bad_request("LIBRARY_REPAIR_LIMIT_EXCEEDED", f"单次重整超过 200 个文件（当前 {len(actionable)}），请分批或显式传 force=true")
    _validate_apply_items_within_root(actionable, root_norm, target_dir_norm)

    with _REPAIR_LOCK:
        active_info = _ACTIVE_ROOTS.get(root_norm)
        if active_info is not None:
            from app.core.errors import conflict

            raise conflict(
                "LIBRARY_REPAIR_BUSY",
                f"目录 {root_norm} 已有重整任务正在执行（{active_info.get('action') or 'running'}）",
                detail=json.dumps(active_info, ensure_ascii=False),
            )
        _ACTIVE_ROOTS[root_norm] = {
            "root": root_norm,
            "action": "apply",
            "job_id": job_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "total": len(actionable),
        }

    from app.services import task_heartbeat
    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key

    resolved_acc_name_pre = str(account_name or "").strip()
    if not resolved_acc_name_pre and account_id:
        acc_row_pre = db.get(DriveAccount, int(account_id))
        if acc_row_pre is not None:
            resolved_acc_name_pre = str(acc_row_pre.name or "").strip()
    if not resolved_acc_name_pre and adapter_override is None:
        try:
            from app.services.drive_accounts import account_sort_key

            enabled_accs = sorted(
                db.execute(select(DriveAccount).where(DriveAccount.enabled.is_(True))).scalars().all(),
                key=account_sort_key,
            )
            if enabled_accs:
                resolved_acc_name_pre = str(enabled_accs[0].name or "").strip()
        except Exception as acc_exc:
            logger.debug("library_repair resolve default account_name skipped: %s", acc_exc)
    write_key_pre = normalize_account_key(resolved_acc_name_pre or None, is_local=False)
    write_paths_pre = [root_norm] + ([_norm_root(target_dir or plan_target_dir)] if (target_dir or plan_target_dir) else [])

    try:
        with acquire_account_write(
            write_key_pre,
            paths=write_paths_pre,
            owner=f"library_repair:{root_norm}",
            wait_seconds=180.0,
        ), task_heartbeat.start_task(
            f"library_repair:apply:{root_norm}",
            kind="library_repair",
            module="library_repair",
            action="apply",
            name=f"库内重整执行（{root_norm}）",
            stage="apply",
            progress=f"准备执行（共 {len(actionable)} 项）",
            timeout_seconds=600.0,
        ) as hb_apply:
            if adapter_override is not None:
                adapter = adapter_override
                acc_id = int(account_id or 0)
                acc_name = str(account_name or "override")
                drive_type = str(getattr(adapter, "DRIVE_TYPE", "") or "").strip().lower()
            else:
                account, adapter = _pick_account_and_adapter(db, account_id=account_id, account_name=account_name)
                acc_id = int(account.id)
                acc_name = str(account.name)
                drive_type = str(getattr(account, "drive_type", "") or "").strip().lower()

            batch = OperationLog(module="library_repair", action="apply", status="running", trigger="manual",
                                 target_type="library", target_id=str(acc_id), target_name=root_norm[:255])
            detail = dict(root=root_norm, account_id=acc_id, account_name=acc_name, drive_type=drive_type,
                          dry_run=bool(dry_run), records=[], plan_id=plan_id, target_dir=target_dir_norm,
                          do_scrape=eff_do_scrape, scrape_overwrite=eff_scrape_overwrite)
            repair = _RepairBatch(db, adapter, batch, detail, hb_apply, job_id, len(actionable))
            repair.apply_items(plan_items, cancel_event, max_consecutive_failures, pace=adapter_override is None)
            return repair.finish(started, cleanup_empty_dirs=cleanup_empty_dirs, refresh_strm=refresh_strm,
                                 refresh_emby=refresh_emby, download_images=download_images, adapter_override=adapter_override)
    finally:
        with _REPAIR_LOCK:
            _ACTIVE_ROOTS.pop(root_norm, None)


@dataclass
class _RepairBatch:
    """The apply log owns all mutations, while progress counts describe the selected videos."""
    db: Session
    adapter: Any
    batch: OperationLog
    detail: dict[str, Any]
    heartbeat: Any
    job_id: str | None
    total: int
    errors: list[str] = field(default_factory=list)
    moved_src_dirs: list[str] = field(default_factory=list)
    scrape_target_paths: list[str] = field(default_factory=list)
    done: int = 0
    counts: dict[str, Any] = field(default_factory=dict)

    def apply_items(self, plan_items, cancel_event, max_consecutive_failures, *, pace):
        db, adapter, batch, receipt_detail = self.db, self.adapter, self.batch, self.detail
        root_norm, target_dir_norm = receipt_detail["root"], receipt_detail["target_dir"]
        dry_run, executed_records = receipt_detail["dry_run"], receipt_detail["records"]
        pacing_min, pacing_max = _DRIVE_WRITE_PACING.get(receipt_detail["drive_type"], _DEFAULT_WRITE_PACING)
        circuit_limit = max(1, int(max_consecutive_failures or _CONSECUTIVE_FAILURE_CIRCUIT_LIMIT))
        moved = renamed = planned = unchanged = skipped = failed = conflicts = consecutive_failures = 0
        cancelled_early = circuit_broken = False
        dir_cache: dict[str, str] = {}
        dir_existing_names_cache: dict[str, set[str]] = {}
        errors = self.errors
        # 按 rename_only → move → merge → scrape_only 顺序串行执行
        order = {"rename_only": 1, "move": 2, "merge": 3, "scrape_only": 4}
        ordered = sorted(plan_items, key=lambda x: order.get(str(x.get("action") or ""), 9))

        # R2-64 执行端重名冲突二次校验：同一 dst_path 在批次中出现 >=2 次时全部拦截跳过，绝不允许覆盖丢数据
        batch_dst_counts: dict[str, int] = {}
        for it in ordered:
            act_chk = str(it.get("action") or "")
            if act_chk not in ("rename_only", "move", "merge"):
                continue
            sp_chk = _norm_root(it.get("src_path") or "")
            dp_chk = _norm_root(it.get("dst_path") or "")
            if sp_chk and dp_chk and sp_chk != dp_chk:
                batch_dst_counts[dp_chk] = batch_dst_counts.get(dp_chk, 0) + 1
        claimed_dst_paths: set[str] = set()
        consumed_companions: set[str] = set()

        total_actionable = max(1, self.total)
        done_actionable = 0
        _update_repair_job(self.job_id, stage="apply", done=0, total=self.total,
                           message=f"开始执行库内重整（共 {self.total} 个文件）...")
        for it in ordered:
            act = str(it.get("action") or "")
            src_fid = str(it.get("src_fid") or "").strip()
            src_path = _norm_root(it.get("src_path") or "")
            dst_path = _norm_root(it.get("dst_path") or "")
            if act == "same":
                unchanged += 1
                continue
            if act == "scrape_only":
                done_actionable += 1
                if dst_path:
                    self.scrape_target_paths.append(dst_path)
                if dry_run:
                    planned += 1
                else:
                    executed_records.append(dict(
                        src_fid=src_fid, dst_fid=src_fid, src_path=src_path, dst_path=dst_path or src_path,
                        old_name=posixpath.basename(src_path), new_name=posixpath.basename(dst_path or src_path),
                        action="scrape_only", status="scrape_queued",
                    ))
                continue
            if act not in ("rename_only", "move", "merge"):
                skipped += 1
                continue

            # 优雅取消检查：安全停在当前文件之前，已执行部分完整入账
            if cancel_event is not None and cancel_event.is_set():
                cancelled_early = True
                errors.append(f"用户已安全停止（已完成 {moved + renamed}/{self.total}，已执行项均已保留台账可回滚）")
                break

            done_actionable += 1
            cur_basename = posixpath.basename(src_path) if src_path else src_fid
            msg_step = f"正在整理 {done_actionable}/{total_actionable}：{cur_basename}"
            self.heartbeat.beat("apply", progress=msg_step, done=done_actionable, total=total_actionable)
            _update_repair_job(self.job_id, stage="apply", done=done_actionable, total=total_actionable,
                               current_file=cur_basename, moved=moved, renamed=renamed, failed=failed, message=msg_step)

            if not src_fid or not src_path or not dst_path or src_path == dst_path:
                skipped += 1
                continue
            dst_allowed = _is_within_root(dst_path, root_norm) or (
                bool(target_dir_norm) and _is_within_root(dst_path, str(target_dir_norm))
            )
            if not _is_within_root(src_path, root_norm) or not dst_allowed:
                if dry_run:
                    skipped += 1
                else:
                    failed += 1
                errors.append(f"路径越界已拒绝：{src_path} → {dst_path}")
                continue
            if batch_dst_counts.get(dst_path, 0) >= 2 or dst_path in claimed_dst_paths:
                if dry_run:
                    skipped += 1
                else:
                    failed += 1
                conflicts += 1
                errors.append(f"目标名冲突（安全跳过，共 {max(2, batch_dst_counts.get(dst_path, 0))} 个源文件指向同一目标）：{src_path} → {dst_path}")
                continue
            if dry_run:
                planned += 1
                executed_records.append(dict(src_fid=src_fid, src_path=src_path, dst_path=dst_path,
                                             action=act, status="planned"))
                continue

            src_dir = posixpath.dirname(src_path)
            dst_dir = posixpath.dirname(dst_path)
            old_name = posixpath.basename(src_path)
            new_name = posixpath.basename(dst_path)
            try:
                target_dir_fid = applier.ensure_dir_path(adapter, dst_dir, dir_cache, create=True)
                if not target_dir_fid:
                    raise RuntimeError(f"无法确保目标目录存在：{dst_dir}")
                if target_dir_fid not in dir_existing_names_cache:
                    dir_existing_names_cache[target_dir_fid] = set(
                        applier.list_dir_names(adapter, target_dir_fid, only_files=True) or ()
                    )
                existing_names = dir_existing_names_cache[target_dir_fid]
                if new_name in existing_names and not (dst_dir == src_dir and new_name == old_name):
                    skipped += 1
                    conflicts += 1
                    errors.append(f"目标已存在同名文件（安全不覆盖）：{dst_path}")
                    continue

                # D-43: 移动前先校验 supports_move，防止先改名成功但后续不支持移动导致原地残留
                if dst_dir != src_dir and getattr(adapter, "supports_move", True) is False:
                    raise RuntimeError("该网盘不支持移动，请改用转存直落")

                _apply_with_receipt(db, batch, receipt_detail, adapter, target_dir_fid,
                                    src_fid, src_path, dst_path, act, cancel_event)
                if dst_dir != src_dir:
                    moved += 1
                    self.moved_src_dirs.append(src_dir)
                else:
                    renamed += 1
                    existing_names.discard(old_name)

                existing_names.add(new_name)
                _apply_companions(
                    db,
                    batch,
                    receipt_detail,
                    adapter,
                    src_path,
                    dst_path,
                    target_dir_fid,
                    cancel_event,
                    consumed_companions=consumed_companions,
                )
                consecutive_failures = 0
                claimed_dst_paths.add(dst_path)
                if receipt_detail["do_scrape"]:
                    self.scrape_target_paths.append(dst_path)
                if pace and done_actionable < total_actionable:
                    if _sleep_cancelable(random.uniform(pacing_min, pacing_max), cancel_event):
                        cancelled_early = True
                        errors.append(f"用户已安全停止（已完成 {moved + renamed}/{self.total}，已执行项均已保留台账可回滚）")
                        break
            except _ReceiptError:
                raise
            except _LibraryRepairCancelled:
                cancelled_early = True
                errors.append(f"用户已安全停止（已完成 {moved + renamed}/{self.total}，已执行项均已保留台账可回滚）")
                break
            except Exception as exc:
                failed += 1
                consecutive_failures += 1
                errors.append(f"{src_path} → {dst_path}: {exc}")
                if consecutive_failures >= circuit_limit:
                    circuit_broken = True
                    errors.append(
                        f"已触发连续失败熔断（连续失败 {consecutive_failures} 次），提前终止剩余任务以防风控；已完成 {moved + renamed} 项已落台账可回滚"
                    )
                    logger.warning(
                        "library_repair apply circuit breaker triggered root=%s consecutive_failures=%d done=%d/%d",
                        root_norm,
                        consecutive_failures,
                        done_actionable,
                        total_actionable,
                    )
                    break

        self.done = done_actionable
        self.counts = dict(moved=moved, renamed=renamed, planned=planned, unchanged=unchanged, skipped=skipped,
                           failed=failed, conflicts=conflicts, cancelled=cancelled_early, circuit_broken=circuit_broken)

    def finish(self, started, *, cleanup_empty_dirs, refresh_strm, refresh_emby, download_images, adapter_override):
        db, adapter, hb_apply, job_id = self.db, self.adapter, self.heartbeat, self.job_id
        root_norm, target_dir_norm, acc_id = self.detail["root"], self.detail["target_dir"], self.detail["account_id"]
        dry_run, executed_records = self.detail["dry_run"], self.detail["records"]
        eff_do_scrape, eff_scrape_overwrite = self.detail["do_scrape"], self.detail["scrape_overwrite"]
        moved_src_dirs, scrape_target_paths, errors = self.moved_src_dirs, self.scrape_target_paths, self.errors
        moved, renamed, failed = self.counts["moved"], self.counts["renamed"], self.counts["failed"]
        done_actionable, total_actionable = self.done, max(1, self.total)
        cleaned_dirs: list[str] = []
        if cleanup_empty_dirs and moved_src_dirs and not dry_run:
            hb_apply.beat("cleanup_dirs", progress="正在清理空源目录...", done=done_actionable, total=total_actionable)
            _update_repair_job(
                job_id,
                stage="cleanup_dirs",
                done=done_actionable,
                total=total_actionable,
                moved=moved,
                renamed=renamed,
                failed=failed,
                message="正在清理移动后产生的空源目录...",
            )
            cleaned_dirs = applier.clean_empty_dirs(
                adapter,
                source_root=root_norm,
                dir_paths=moved_src_dirs,
                local=False,
                clean_sidecar_only=False,
            )

        strm_result: dict[str, Any] = {}
        need_strm_rebuild = (not dry_run) and (
            (refresh_strm and (moved + renamed) > 0)
            or (eff_do_scrape and bool(scrape_target_paths) and refresh_strm)
        )
        if need_strm_rebuild:
            hb_apply.beat("refresh_strm", progress="正在刷新网盘缓存并重建 STRM...", done=done_actionable, total=total_actionable)
            _update_repair_job(
                job_id,
                stage="refresh_strm",
                done=done_actionable,
                total=total_actionable,
                moved=moved,
                renamed=renamed,
                failed=failed,
                message="正在刷新网盘缓存并同步 STRM...",
            )
            try:
                extra_dirs = [target_dir_norm] if target_dir_norm else None
                strm_result = _refresh_cache_and_rebuild_strm(
                    db,
                    account_id=acc_id,
                    root_norm=root_norm,
                    extra_refresh_dirs=extra_dirs,
                    trigger="library_repair",
                    adapter_override=adapter_override,
                )
            except Exception as exc:
                strm_result = {"ok": False, "error": str(exc)}

        scrape_result: dict[str, Any] = {}
        scraped_count = 0
        if eff_do_scrape and scrape_target_paths and not dry_run and not self.counts["cancelled"]:
            hb_apply.beat("scrape", progress="正在精准重新刮削所选文件夹 NFO 与海报...", done=done_actionable, total=total_actionable)
            _update_repair_job(
                job_id,
                stage="scrape",
                done=done_actionable,
                total=total_actionable,
                moved=moved,
                renamed=renamed,
                failed=failed,
                message=f"正在重新刮削所选文件夹（{len(scrape_target_paths)} 个目标）...",
            )
            try:
                scrape_result = _run_scoped_strm_scrape(
                    db,
                    target_paths=scrape_target_paths,
                    overwrite=eff_scrape_overwrite,
                    download_images=download_images,
                )
                scraped_count = int(scrape_result.get("scraped") or 0)
                if not scrape_result.get("ok") and scrape_result.get("message"):
                    errors.append(f"重新刮削：{scrape_result.get('message')}")
            except Exception as exc:
                scrape_result = {"ok": False, "error": str(exc), "message": str(exc)}
                errors.append(f"重新刮削异常：{exc}")

        emby_refresh_result: dict[str, Any] = {}
        if refresh_emby and not dry_run and ((moved + renamed + scraped_count) > 0):
            hb_apply.beat("refresh_emby", progress="正在通知媒体服务器刷新...", done=done_actionable, total=total_actionable)
            # v2.42.0: 双路径通知媒体库刷新（旧路径清残留 + 新路径扫新片）
            refresh_paths: list[str] = []
            seen_refresh: set[str] = set()
            for p in scrape_target_paths:
                if p and p not in seen_refresh:
                    seen_refresh.add(p)
                    refresh_paths.append(p)
            for rec in executed_records:
                for key in ("src_path", "dst_path"):
                    val = str(rec.get(key) or "").strip()
                    if val and val not in seen_refresh:
                        seen_refresh.add(val)
                        refresh_paths.append(val)
            emby_refresh_result = _refresh_emby_targets(db, paths=refresh_paths, account_id=acc_id)

        strm_ok = True
        if need_strm_rebuild:
            if not isinstance(strm_result, dict) or not bool(strm_result.get("ok", True)):
                strm_ok = False
                strm_err = str((strm_result or {}).get("error") or (strm_result or {}).get("message") or "STRM 重建失败")
                errors.append(f"STRM 重建：{strm_err}")
            if isinstance(strm_result, dict) and strm_result.get("cache_refresh_error"):
                strm_ok = False
                errors.append(f"网盘目录缓存刷新失败：{strm_result.get('cache_refresh_error')}")

        emby_ok = True
        need_emby_refresh = bool(refresh_emby and not dry_run and ((moved + renamed + scraped_count) > 0))
        if need_emby_refresh:
            if not isinstance(emby_refresh_result, dict):
                emby_ok = False
                errors.append("媒体库刷新：返回结果异常")
            else:
                emby_failed = int(emby_refresh_result.get("failed") or 0)
                explicit_ok = emby_refresh_result.get("ok")
                if explicit_ok is False or emby_failed > 0 or bool(emby_refresh_result.get("error")):
                    emby_ok = False
                    emby_err = str(
                        emby_refresh_result.get("error")
                        or emby_refresh_result.get("message")
                        or (f"媒体库刷新部分失败（failed={emby_failed}）" if emby_failed > 0 else "媒体库刷新失败")
                    )
                    errors.append(f"媒体库刷新：{emby_err}")

        scrape_ok = (not eff_do_scrape) or (not scrape_target_paths) or bool(scrape_result.get("ok", True))
        return self._complete(started, strm_ok and emby_ok and scrape_ok, scraped_count, cleaned_dirs,
                              strm_result, scrape_result, emby_refresh_result)

    def _complete(self, started, post_ok, scraped_count, cleaned_dirs, strm_result, scrape_result, emby_refresh_result):
        batch, dry_run, eff_do_scrape = self.batch, self.detail["dry_run"], self.detail["do_scrape"]
        moved, renamed, failed = self.counts["moved"], self.counts["renamed"], self.counts["failed"]
        skipped, planned, unchanged = self.counts["skipped"], self.counts["planned"], self.counts["unchanged"]
        cancelled_early, circuit_broken = self.counts["cancelled"], self.counts["circuit_broken"]
        elapsed_ms = int((time.monotonic() - started) * 1000)
        suffix_tag = ""
        if cancelled_early:
            suffix_tag = "（已安全停止）"
        elif circuit_broken:
            suffix_tag = "（已触发连续失败熔断）"
        all_steps_ok = (failed == 0) and (not circuit_broken) and post_ok
        batch_status = (
            "aborted"
            if cancelled_early
            else (
                "success"
                if all_steps_ok
                else ("partial" if (moved + renamed + planned + scraped_count) > 0 else "failed")
            )
        )
        scrape_part = f" / 刮削 {scraped_count}" if eff_do_scrape else ""
        summary_text = (
            f"库内重整预演完成：计划执行 {planned} / 无需变更 {unchanged} / 跳过 {skipped} / 失败 {failed}"
            if dry_run
            else f"库内重整完成{suffix_tag}：移动 {moved} / 改名 {renamed}{scrape_part} / 无需变更 {unchanged} / 跳过 {skipped} / 失败 {failed}"
        )
        batch.status, batch.duration_ms, batch.summary = batch_status, elapsed_ms, summary_text
        batch.finished_at = datetime.now(timezone.utc)
        summary = dict(**self.counts, scraped=scraped_count, cleaned_empty_dirs=cleaned_dirs, strm=strm_result,
                       scrape=scrape_result, emby_refresh=emby_refresh_result, errors=self.errors[:30])
        _commit_receipt(self.db, batch, {
            **self.detail, **summary,
            "mutation_count": sum(r["status"] == "applied" for r in self.detail["records"]),
        })
        return dict(**summary, ok=all_steps_ok and not cancelled_early, status=batch_status,
                    dry_run=dry_run, batch_id=int(batch.id), elapsed_ms=elapsed_ms)
