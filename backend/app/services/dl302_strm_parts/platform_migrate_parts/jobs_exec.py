"""跨平台 STRM 一键改写（保留本地 NFO/海报/字幕）与只读本地元数据导入引擎。

双模式零迁移设计：
1. 模式 1（rewrite_strm）：原地将其他 302/STRM 平台（CloudMediaSync / P115StrmHelper /
   OpenList / CloudDrive2 / Symedia 等）生成的存量 `.strm` 首行改写为本系统标准 302 播放地址：
   - 4 级零网盘 API 匹配（ID/PickCode 直连 → 自动路径前缀对齐 → URL 路径提取 → 唯一父目录+文件名兜底）；
   - 绝对零删除（不删任何 .nfo / 图片 / 字幕 / 未匹配或歧义 .strm）；
   - 改写前自动 ZIP 备份待改 `.strm`，支持一键原子回滚（防 ZIP Slip）。
2. 模式 2（import_metadata）：从旧平台目录（支持只读挂载如 `/media/115`）一键导入现成本地元数据
   （.nfo / 海报剧照 / 外挂字幕 / -mediainfo.json）到目标 STRM 目录：
   - 源目录严格只读零改动，绝不复制旧 `.strm` 或视频文件；
   - 自动探测源→目标目录层级偏移，默认仅迁移目标已有对应 `.strm` 的作品目录；
   - 同卷优先硬链接（0 额外空间），跨卷差量原子复制，默认跳过已存在文件，支持实时进度与安全暂停。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any, Callable, Iterable, Iterator
import unicodedata
from urllib.parse import parse_qs, unquote, urlsplit

from fastapi import Request
from app.core.path_utils import ensure_world_readable_dir
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import get_allowed_local_roots, is_path_within, validate_strm_root_path
from app.core.settings import settings
from app.db.session import SessionLocal
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.background_jobs import JobContext, background_job_manager

logger = logging.getLogger(__name__)

from app.services.dl302_strm_parts.platform_migrate_parts.jobs_submit import (_update_job, _write_migrate_oplog)
from app.services.dl302_strm_parts.platform_migrate_parts.matching import (_ALIGN_META_SAMPLE_LIMIT, _BACKUP_META_MEMBER, _BACKUP_NAME_RE, _SAMPLE_ALIGN_LIMIT, _atomic_copy_file, _atomic_write_bytes, _atomic_write_text, _build_cache_match_index, _check_dir_writable, _facade, _join_root_rel, _render_target_url, _resolve_rel_to_strm_root, _validate_allowed_dir)
from app.services.dl302_strm_parts.platform_migrate_parts.metadata_plan import (_OrphanPlan, _check_orphan_prune_guard, _collect_missing_nfo_strm_dirs, _find_orphan_strm_targets, _plan_import_metadata_items, _prepare_strm_backup, _prune_orphan_strms_with_backup, _queue_missing_nfo_tmdb_backfill)
from app.services.dl302_strm_parts.platform_migrate_parts.scanning import (_detect_best_metadata_dir_alignment, _detect_best_strm_alignment, _iter_disk_strm_files, _iter_importable_metadata_files_fast, _match_single_strm, _scan_target_strm_tree, _stratified_sample_dirs, posixpath_dirname)

def _prune_allowed(params: dict[str, Any], cache_idx: Any) -> bool:
    with SessionLocal() as db:
        allowed, _ = _check_orphan_prune_guard(db, account_ids=params.get("account_ids") or None, cache_idx=cache_idx)
    return allowed


def _prune_verified(target, orphans, plan: _OrphanPlan, params, *, eff_mode, eff_strm_root,
                    backup_filename, trigger, cancel_ev, ctx):
    # The local drive cache may have been refreshed while the job copied metadata.
    with SessionLocal() as db:
        cfg = _facade().load_effective_strm_config(db)
        idx = _build_cache_match_index(db, cfg, account_ids=params.get("account_ids") or None, mode=eff_mode)
    if cancel_ev.is_set() or ctx.cancelled or not _prune_allowed(params, idx):
        return {"backup_filename": backup_filename}
    strip, prepend, align_field = plan.alignment

    def still_unmatched(rel, line):
        return _match_single_strm(rel, line, idx, strip_prefix=strip, prepend_prefix=prepend,
                                  align_field=align_field) == ("unmatched", None)

    return _prune_orphan_strms_with_backup(
        target, orphans, plan=plan, still_unmatched=still_unmatched, eff_mode=eff_mode,
        eff_strm_root=eff_strm_root, trigger=trigger, existing_backup_filename=backup_filename,
        create_backup=bool(params.get("backup", True)),
    )


def _execute_rewrite_strm_job(
    job_id: str,
    params: dict[str, Any],
    cancel_ev: threading.Event,
    ctx: JobContext,
) -> dict[str, Any]:
    strm = _facade()
    target_path = Path(params["target_dir"]).resolve()

    _update_job(job_id, status="running", stage="indexing", message="正在加载网盘本地目录缓存索引（0 网盘 API）...")
    with SessionLocal() as rdb:
        cfg = strm.load_effective_strm_config(rdb)
        eff_mode = strm._normalize_strm_mode(cfg.get("strm_mode"))
        dl2_drives = cfg.get("dl2_strm_drives")
        url_token = str(cfg.get("dl2_url_token") or "").strip() or None
        embed_anchor = bool(cfg.get("strm_embed_fid_anchor", True)) and eff_mode == "independent"
        eff_strm_root = Path(str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm").resolve()
        cache_idx = _build_cache_match_index(
            rdb,
            cfg,
            account_ids=params.get("account_ids") or None,
            mode=eff_mode,
        )

    prefix_url = str(params["prefix_url"] or "").strip()
    _update_job(job_id, stage="scanning", message="正在扫描存量 .strm 文件并计算路径对齐...")
    disk_files: list[tuple[Path, str, str, str, bytes]] = []
    for fp, rel in _iter_disk_strm_files(target_path):
        if cancel_ev.is_set() or ctx.cancelled:
            break
        try:
            raw = fp.read_bytes()
            raw_text = raw.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
        except OSError as exc:
            logger.debug("read strm skipped path=%s err=%s", fp, exc)
            continue
        lines = raw_text.splitlines(keepends=True)
        if not lines:
            first_line, tail_text, ending = "", "", "\n"
        else:
            first_raw = lines[0]
            ending = "\r\n" if first_raw.endswith("\r\n") else ("\n" if first_raw.endswith("\n") else "")
            first_line = first_raw.rstrip("\r\n").strip()
            tail_text = "".join(lines[1:])
        digest = hashlib.sha256(raw).digest() if params.get("prune_orphan_strm") else b""
        disk_files.append((fp, rel, first_line, ending + tail_text, digest))

    sample_rels = [rel for _, rel, _, _, _ in disk_files[:_SAMPLE_ALIGN_LIMIT]]
    best_strip, best_prepend, align_field = _detect_best_strm_alignment(
        sample_rels,
        cache_idx,
        explicit_strip=params.get("strip_prefix"),
        explicit_prepend=params.get("prepend_prefix"),
    )

    planned: list[tuple[Path, str, str]] = []
    orphan_list: list[tuple[Path, str]] = []
    orphan_plan = _OrphanPlan((best_strip, best_prepend, align_field))
    already_migrated = 0
    ambiguous = 0
    unmatched = 0
    for fp, rel, first_line, rest_text, digest in disk_files:
        strategy, ref = _match_single_strm(
            rel,
            first_line,
            cache_idx,
            strip_prefix=best_strip,
            prepend_prefix=best_prepend,
            align_field=align_field,
        )
        if ref is None:
            if strategy == "ambiguous":
                ambiguous += 1
            else:
                unmatched += 1
                if strategy == "unmatched" and params.get("prune_orphan_strm"):
                    orphan_plan.record(fp, rel, digest)
                    orphan_list.append((fp, rel))
            continue
        new_url = _render_target_url(
            ref,
            prefix_url=prefix_url,
            eff_mode=eff_mode,
            dl2_drives=dl2_drives,
            url_token=url_token,
            embed_fid_anchor=embed_anchor,
        )
        if first_line == new_url:
            already_migrated += 1
            continue
        planned.append((fp, rel, f"{new_url}{rest_text}"))

    total_to_write = len(planned)
    backup_filename: str | None = None
    if orphan_list and not _prune_allowed(params, cache_idx):
        orphan_list.clear()
    del cache_idx, disk_files
    if (planned or orphan_list) and not (cancel_ev.is_set() or ctx.cancelled):
        _update_job(job_id, stage="backing_up", total=total_to_write, already_migrated=already_migrated,
                    ambiguous=ambiguous, unmatched=unmatched, message="正在校验改写与孤儿清理的完整备份计划...")
        backup_filename = _prepare_strm_backup(
            target_path, [(fp, rel) for fp, rel, _ in planned] + orphan_list,
            includes_orphans=bool(orphan_list), create_backup=bool(params.get("backup", True)),
        )

    rewritten = 0
    failed = 0
    paused = False
    rewritten_map: dict[str, str] = {}
    _update_job(
        job_id,
        stage="rewriting",
        total=total_to_write,
        backup_filename=backup_filename,
        already_migrated=already_migrated,
        ambiguous=ambiguous,
        unmatched=unmatched,
        message=f"正在原子改写 .strm（0/{total_to_write}），所有本地 NFO/海报/字幕保持不动...",
    )

    for idx_i, (fp, rel, new_content) in enumerate(planned, start=1):
        if cancel_ev.is_set() or ctx.cancelled:
            paused = True
            break
        try:
            _atomic_write_text(fp, new_content)
            rewritten += 1
            rewritten_map[rel] = new_content
        except OSError as exc:
            logger.warning("原子改写 .strm 失败 path=%s err=%s", fp, exc)
            failed += 1
        if idx_i % 50 == 0 or idx_i == total_to_write:
            pct = int(round((idx_i / max(1, total_to_write)) * 100))
            _update_job(
                job_id,
                done=idx_i,
                percent=pct,
                rewritten=rewritten,
                failed=failed,
                message=f"正在改写 .strm（{idx_i}/{total_to_write}，已成功 {rewritten}）...",
            )
            ctx.update(stage="rewriting", message=f"{idx_i}/{total_to_write}", done=idx_i, total=total_to_write)

    # 若改写的是当前 strm_root_dir 或其子目录（如 /strm/115），持 _INCREMENTAL_MANIFEST_LOCK 合并更新根 Manifest/Hashes 并刷新审计缓存
    rewrite_rel_prefix = _resolve_rel_to_strm_root(target_path, eff_strm_root)
    if rewritten > 0 and rewrite_rel_prefix is not None:
        try:
            from app.services.dl302_strm_parts.incremental_ops import _INCREMENTAL_MANIFEST_LOCK
            from app.services.dl302_strm_parts.manifest_store import apply_platform_migrate_manifest_delta

            added_h = {
                _join_root_rel(rewrite_rel_prefix, rel_k): strm._hash_strm_url(str(cv or "").splitlines()[0].strip() if cv else "")
                for rel_k, cv in rewritten_map.items()
            }
            with _INCREMENTAL_MANIFEST_LOCK:
                apply_platform_migrate_manifest_delta(root_dir=eff_strm_root, mode=eff_mode, added_hashes=added_h)
        except Exception as exc:
            logger.warning("合并更新 STRM Manifest 失败（不影响已改写文件）: %s", exc)
        strm.invalidate_strm_prefix_audit_cache()

    # v2.55.0: 可选清理目标目录中网盘已不存在的孤儿 .strm 与单版本空作品目录（严格完整性护卫 + ZIP 备份）
    pruned_orphans = 0
    pruned_sidecars = 0
    pruned_dirs_cnt = 0
    if orphan_list and not paused and not (cancel_ev.is_set() or ctx.cancelled):
        _update_job(job_id, stage="pruning", message="正在清理已核对的孤儿 .strm 与空作品文件夹...")
        prune_res = _prune_verified(
            target_path, orphan_list, orphan_plan, params,
            eff_strm_root=eff_strm_root,
            eff_mode=eff_mode,
            backup_filename=backup_filename, cancel_ev=cancel_ev, ctx=ctx,
            trigger="platform_migrate.rewrite_strm",
        )
        pruned_orphans = int(prune_res.get("pruned_orphans") or 0)
        pruned_sidecars = int(prune_res.get("pruned_sidecars") or 0)
        pruned_dirs_cnt = len(prune_res.get("removed_dirs") or [])
        backup_filename = prune_res.get("backup_filename") or backup_filename

    # v2.55.0: 迁移完成后自动检查缺失 NFO 并排队 TMDB 后台补全
    missing_nfo_dirs = 0
    tmdb_backfill_queued = False
    tmdb_backfill_job_id: str | None = None
    tmdb_backfill_message = ""
    if not paused and bool(params.get("auto_queue_missing_nfo", True)):
        missing_nfo_dirs, _ = _collect_missing_nfo_strm_dirs(target_path)
        if missing_nfo_dirs > 0:
            bf = _queue_missing_nfo_tmdb_backfill(target_path=target_path, eff_strm_root=eff_strm_root)
            tmdb_backfill_queued = bool(bf.get("queued"))
            tmdb_backfill_job_id = bf.get("job_id")
            tmdb_backfill_message = str(bf.get("message") or "")

    final_status = "paused" if paused else "completed"
    extra_parts: list[str] = []
    if pruned_orphans > 0:
        extra_parts.append(f"清理孤儿 .strm {pruned_orphans}（联动清理 {pruned_sidecars} 伴随/{pruned_dirs_cnt} 目录）")
    if tmdb_backfill_queued:
        extra_parts.append(f"已自动排队 TMDB 补全 {missing_nfo_dirs} 个缺 NFO 作品")
    elif missing_nfo_dirs > 0 and tmdb_backfill_message:
        extra_parts.append(f"尚缺 {missing_nfo_dirs} 个 NFO 目录（{tmdb_backfill_message}）")
    summary = (
        f"{'已安全暂停' if paused else '原地改写完成'}：改写 {rewritten} 个 .strm，已就绪 {already_migrated} 个"
        f"（歧义跳过 {ambiguous}，未匹配 {unmatched}，失败 {failed}）"
        + (f"；{'；'.join(extra_parts)}" if extra_parts else "；原目录 NFO/海报/字幕 100% 保留")
    )
    _update_job(
        job_id,
        status=final_status,
        stage=final_status,
        finished=True,
        paused=paused,
        done=rewritten + failed,
        percent=100 if not paused else int(round(((rewritten + failed) / max(1, total_to_write)) * 100)),
        rewritten=rewritten,
        already_migrated=already_migrated,
        ambiguous=ambiguous,
        unmatched=unmatched,
        failed=failed,
        pruned_orphans=pruned_orphans,
        pruned_sidecars=pruned_sidecars,
        pruned_dirs=pruned_dirs_cnt,
        missing_nfo_dirs=missing_nfo_dirs,
        tmdb_backfill_queued=tmdb_backfill_queued,
        tmdb_backfill_job_id=tmdb_backfill_job_id,
        tmdb_backfill_message=tmdb_backfill_message,
        backup_filename=backup_filename,
        message=summary,
    )
    _write_migrate_oplog(
        mode="rewrite_strm",
        status="stopped" if paused else "success",
        target=target_path.as_posix(),
        summary=summary,
        detail={
            "job_id": job_id,
            "rewritten": rewritten,
            "already_migrated": already_migrated,
            "ambiguous": ambiguous,
            "unmatched": unmatched,
            "failed": failed,
            "pruned_orphans": pruned_orphans,
            "pruned_sidecars": pruned_sidecars,
            "missing_nfo_dirs": missing_nfo_dirs,
            "tmdb_backfill_queued": tmdb_backfill_queued,
            "backup_filename": backup_filename,
        },
    )
    return {
        "ok": True,
        "rewritten": rewritten,
        "pruned_orphans": pruned_orphans,
        "missing_nfo_dirs": missing_nfo_dirs,
        "tmdb_backfill_queued": tmdb_backfill_queued,
        "backup_filename": backup_filename,
        "paused": paused,
    }

def _execute_import_metadata_job(
    job_id: str,
    params: dict[str, Any],
    cancel_ev: threading.Event,
    ctx: JobContext,
) -> dict[str, Any]:
    src_path = Path(params["source_dir"]).resolve()
    dst_path = Path(params["target_dir"]).resolve()
    only_matched = bool(params.get("only_matched_strm_dirs", True))
    overwrite = bool(params.get("overwrite_existing", False))
    transfer_mode = str(params.get("transfer_mode") or "auto")

    _update_job(job_id, status="running", stage="scanning", message="正在单趟高速扫描目标 STRM 与旧平台源目录并计算对齐...")
    same_fs = False
    try:
        same_fs = os.stat(src_path).st_dev == os.stat(dst_path).st_dev
    except OSError as exc:
        logger.debug("stat st_dev compare skipped err=%s", exc)

    target_snap = _scan_target_strm_tree(dst_path)
    align_target_dirs = set(target_snap.direct_strm_dirs.keys()) | target_snap.show_parent_dirs
    all_meta = list(_iter_importable_metadata_files_fast(src_path))
    sample_src_dirs = _stratified_sample_dirs(
        (posixpath_dirname(rel) for _, rel, _ in all_meta),
        limit=_ALIGN_META_SAMPLE_LIMIT,
    )
    best_strip, best_prepend = _detect_best_metadata_dir_alignment(
        sample_src_dirs,
        align_target_dirs,
        dst_path,
        source_name=src_path.name,
        explicit_strip=params.get("strip_prefix"),
        explicit_prepend=params.get("prepend_prefix"),
        target_orig_dirs=target_snap.direct_strm_dirs.values(),
    )

    effective_action = "hardlink" if (transfer_mode == "auto" and same_fs) else "copy"
    planned = _plan_import_metadata_items(
        all_meta=all_meta,
        target_snap=target_snap,
        best_strip=best_strip,
        best_prepend=best_prepend,
        only_matched_strm_dirs=only_matched,
        overwrite_existing=overwrite,
        effective_action=effective_action,
        collect_plan_paths=True,
        dst_root=dst_path,
    )
    plan_counts = planned["counts"]
    skipped_existing = int(plan_counts["skipped_existing"])
    skipped_unmatched_dir = int(plan_counts["skipped_unmatched_dir"])
    show_parent_matched = int(plan_counts["show_parent_matched_count"])
    companion_subdir_matched = int(plan_counts["companion_subdir_matched_count"])
    unmatched_top_prefixes = list(planned["unmatched_top_prefixes"])
    skipped = skipped_existing + skipped_unmatched_dir

    plan: list[tuple[Path, Path, int]] = [
        (src_fp, dst_path / Path(canonical_rel), fsize)
        for src_fp, canonical_rel, fsize in planned["plan_items"]
    ]

    # Validate the orphan archive before copying even the first sidecar.
    strm = _facade()
    orphan_list = []
    orphan_plan = _OrphanPlan()
    backup_filename = None
    with SessionLocal() as cdb:
        cfg_now = strm.load_effective_strm_config(cdb)
        eff_strm_root = Path(str(cfg_now.get("strm_root_dir") or "/strm").strip() or "/strm").resolve()
        eff_mode = strm._normalize_strm_mode(cfg_now.get("strm_mode"))
        if params.get("prune_orphan_strm") and not (cancel_ev.is_set() or ctx.cancelled):
            cache_idx_imp = _build_cache_match_index(
                cdb, cfg_now, account_ids=params.get("account_ids") or None, mode=eff_mode,
            )
        else:
            cache_idx_imp = None
    if cache_idx_imp is not None and _prune_allowed(params, cache_idx_imp):
        orphan_list, _, _ = _find_orphan_strm_targets(dst_path, cache_idx=cache_idx_imp, plan=orphan_plan)
        if orphan_list:
            backup_filename = _prepare_strm_backup(
                dst_path, orphan_list, includes_orphans=True, create_backup=bool(params.get("backup", True)),
            )
    del cache_idx_imp

    total = len(plan)
    copied = 0
    hardlinked = 0
    failed = 0
    bytes_done = 0
    paused = False
    _update_job(
        job_id,
        stage="importing",
        total=total,
        skipped=skipped,
        skipped_existing=skipped_existing,
        skipped_unmatched_dir=skipped_unmatched_dir,
        show_parent_matched_count=show_parent_matched,
        companion_subdir_matched_count=companion_subdir_matched,
        unmatched_top_prefixes=unmatched_top_prefixes,
        message=(
            f"正在导入本地元数据（0/{total}，已存在跳过 {skipped_existing} / 无对应目录跳过 {skipped_unmatched_dir}，源目录严格只读）..."
        ),
    )

    for idx_i, (src_fp, dst_fp, fsize) in enumerate(plan, start=1):
        if cancel_ev.is_set() or ctx.cancelled:
            paused = True
            break
        try:
            ensure_world_readable_dir(dst_fp.parent)
            linked = False
            if transfer_mode == "auto" and same_fs:
                if overwrite and dst_fp.exists():
                    dst_fp.unlink()
                try:
                    os.link(src_fp, dst_fp)
                    linked = True
                    hardlinked += 1
                except OSError as link_exc:
                    logger.debug("hardlink fallback to copy dst=%s err=%s", dst_fp, link_exc)
            if not linked:
                _atomic_copy_file(src_fp, dst_fp)
                copied += 1
            bytes_done += fsize
        except OSError as exc:
            logger.warning("导入本地元数据失败 src=%s dst=%s err=%s", src_fp, dst_fp, exc)
            failed += 1

        if idx_i % 50 == 0 or idx_i == total:
            pct = int(round((idx_i / max(1, total)) * 100))
            _update_job(
                job_id,
                done=idx_i,
                percent=pct,
                copied=copied,
                hardlinked=hardlinked,
                skipped=skipped,
                skipped_existing=skipped_existing,
                skipped_unmatched_dir=skipped_unmatched_dir,
                failed=failed,
                bytes_transferred=bytes_done,
                message=f"正在导入本地元数据（{idx_i}/{total}：复制 {copied} / 硬链 {hardlinked}）...",
            )
            ctx.update(stage="importing", message=f"{idx_i}/{total}", done=idx_i, total=total)

    pruned_orphans = pruned_sidecars = pruned_dirs_cnt = 0
    if orphan_list and not paused and not (cancel_ev.is_set() or ctx.cancelled):
        _update_job(job_id, stage="pruning", message="正在清理已核对的孤儿 .strm 与空文件夹...")
        prune_res = _prune_verified(
            dst_path, orphan_list, orphan_plan, params,
            eff_strm_root=eff_strm_root,
            eff_mode=eff_mode,
            backup_filename=backup_filename, cancel_ev=cancel_ev, ctx=ctx,
            trigger="platform_migrate.import_metadata",
        )
        pruned_orphans = int(prune_res.get("pruned_orphans") or 0)
        pruned_sidecars = int(prune_res.get("pruned_sidecars") or 0)
        pruned_dirs_cnt = len(prune_res.get("removed_dirs") or [])
        backup_filename = prune_res.get("backup_filename")

    # v2.55.0: 导入完成后自动检测缺失 NFO 并排队 TMDB 后台补全（missing_only=True，跳过已有；支持 /strm 子目录）
    missing_nfo_dirs = 0
    tmdb_backfill_queued = False
    tmdb_backfill_job_id: str | None = None
    tmdb_backfill_message = ""
    if not paused and bool(params.get("auto_queue_missing_nfo", True)):
        missing_nfo_dirs, _ = _collect_missing_nfo_strm_dirs(dst_path)
        if missing_nfo_dirs > 0:
            bf = _queue_missing_nfo_tmdb_backfill(target_path=dst_path, eff_strm_root=eff_strm_root)
            tmdb_backfill_queued = bool(bf.get("queued"))
            tmdb_backfill_job_id = bf.get("job_id")
            tmdb_backfill_message = str(bf.get("message") or "")

    final_status = "paused" if paused else "completed"
    extra_parts: list[str] = []
    if pruned_orphans > 0:
        extra_parts.append(f"清理目标孤儿 .strm {pruned_orphans}（联动清理 {pruned_sidecars} 伴随/{pruned_dirs_cnt} 目录）")
    if tmdb_backfill_queued:
        extra_parts.append(f"已自动排队 TMDB 补全 {missing_nfo_dirs} 个缺 NFO 作品")
    elif missing_nfo_dirs > 0 and tmdb_backfill_message:
        extra_parts.append(f"尚缺 {missing_nfo_dirs} 个 NFO 目录（{tmdb_backfill_message}）")
    skip_detail = f"已存在跳过 {skipped_existing} / 无对应目录跳过 {skipped_unmatched_dir}"
    summary = (
        f"{'已安全暂停' if paused else '本地元数据导入完成'}：导入 {copied + hardlinked} 个"
        f"（硬链 {hardlinked} / 复制 {copied}，{skip_detail}，失败 {failed}；源目录零修改）"
        + (f"；{'；'.join(extra_parts)}" if extra_parts else "")
    )
    _update_job(
        job_id,
        status=final_status,
        stage=final_status,
        finished=True,
        paused=paused,
        done=copied + hardlinked + failed,
        percent=100 if not paused else int(round(((copied + hardlinked + failed) / max(1, total)) * 100)),
        copied=copied,
        hardlinked=hardlinked,
        skipped=skipped,
        skipped_existing=skipped_existing,
        skipped_unmatched_dir=skipped_unmatched_dir,
        show_parent_matched_count=show_parent_matched,
        companion_subdir_matched_count=companion_subdir_matched,
        unmatched_top_prefixes=unmatched_top_prefixes,
        failed=failed,
        bytes_transferred=bytes_done,
        pruned_orphans=pruned_orphans,
        pruned_sidecars=pruned_sidecars,
        pruned_dirs=pruned_dirs_cnt,
        missing_nfo_dirs=missing_nfo_dirs,
        tmdb_backfill_queued=tmdb_backfill_queued,
        tmdb_backfill_job_id=tmdb_backfill_job_id,
        tmdb_backfill_message=tmdb_backfill_message,
        backup_filename=backup_filename,
        message=summary,
    )
    _write_migrate_oplog(
        mode="import_metadata",
        status="stopped" if paused else "success",
        target=dst_path.as_posix(),
        summary=summary,
        detail={
            "job_id": job_id,
            "source_dir": src_path.as_posix(),
            "target_dir": dst_path.as_posix(),
            "copied": copied,
            "hardlinked": hardlinked,
            "skipped": skipped,
            "skipped_existing": skipped_existing,
            "skipped_unmatched_dir": skipped_unmatched_dir,
            "show_parent_matched_count": show_parent_matched,
            "companion_subdir_matched_count": companion_subdir_matched,
            "unmatched_top_prefixes": unmatched_top_prefixes,
            "failed": failed,
            "bytes_transferred": bytes_done,
            "pruned_orphans": pruned_orphans,
            "pruned_sidecars": pruned_sidecars,
            "missing_nfo_dirs": missing_nfo_dirs,
            "tmdb_backfill_queued": tmdb_backfill_queued,
            "backup_filename": backup_filename,
        },
    )
    return {
        "ok": True,
        "copied": copied,
        "hardlinked": hardlinked,
        "skipped": skipped,
        "skipped_existing": skipped_existing,
        "skipped_unmatched_dir": skipped_unmatched_dir,
        "show_parent_matched_count": show_parent_matched,
        "companion_subdir_matched_count": companion_subdir_matched,
        "unmatched_top_prefixes": unmatched_top_prefixes,
        "pruned_orphans": pruned_orphans,
        "missing_nfo_dirs": missing_nfo_dirs,
        "tmdb_backfill_queued": tmdb_backfill_queued,
        "backup_filename": backup_filename,
        "paused": paused,
    }

def rollback_platform_strm_migration(
    db: Session,
    *,
    backup_filename: str,
    target_dir: str | None = None,
) -> dict[str, Any]:
    """从模式 1 自动生成的 ZIP 备份原子回滚旧 `.strm` 文件（严格防御 ZIP Slip）。"""
    clean_name = str(backup_filename or "").strip()
    if not _BACKUP_NAME_RE.match(clean_name):
        raise bad_request("STRM_MIGRATE_BACKUP_NOT_FOUND", "备份文件名格式无效")

    backup_dir = Path(settings.resolved_app_data_dir).resolve() / "backups"
    zip_path = (backup_dir / clean_name).resolve()
    if not is_path_within(zip_path, backup_dir, strict_child=True) or not zip_path.is_file():
        raise not_found("STRM_MIGRATE_BACKUP_NOT_FOUND", f"未找到备份文件：{clean_name}")

    from .metadata_plan import open_strm_backup, read_strm_member, read_strm_meta

    # Snapshot all bounded payloads from the same handle before the first overwrite.
    payloads: dict[str, bytes] = {}
    skipped = 0
    try:
        with open_strm_backup(zip_path) as zf:
            meta_target = str(read_strm_meta(zf).get("target_dir") or "").strip()
            for info in zf.infolist():
                member = info.filename
                if member == _BACKUP_META_MEMBER or info.is_dir():
                    continue
                if not member.lower().endswith(".strm"):
                    skipped += 1
                    continue
                payloads[member] = read_strm_member(zf, member)
    except Exception as exc:
        raise bad_request("STRM_MIGRATE_ROLLBACK_FAILED", f"读取备份包失败：{exc}") from exc

    strm = _facade()
    cfg = strm.load_effective_strm_config(db)
    eff_target_raw = str(target_dir or meta_target or cfg.get("strm_root_dir") or "/strm").strip()
    target_path = _validate_allowed_dir(eff_target_raw, field_name="回滚目标目录", must_exist=True)
    if not _check_dir_writable(target_path):
        raise bad_request("STRM_MIGRATE_DIR_READONLY", f"回滚目标目录不可写：{target_path.as_posix()}")

    destinations = {name: (target_path / name).resolve() for name in payloads}
    if (len(set(destinations.values())) != len(destinations)
            or any(not is_path_within(dest, target_path, strict_child=True) for dest in destinations.values())):
        raise bad_request("STRM_MIGRATE_ROLLBACK_FAILED", "备份目标路径越界或重复")
    try:
        for member, dest in destinations.items():
            _atomic_write_bytes(dest, payloads[member])
    except Exception as exc:
        raise bad_request("STRM_MIGRATE_ROLLBACK_FAILED", f"回滚失败：{exc}") from exc
    restored = len(payloads)

    # M-21: 回滚后同步刷新 Manifest 与 Hashes（持锁原子更新，支持 /strm 根及其子目录）
    eff_strm_root = Path(str(cfg.get("strm_root_dir") or "/strm").strip() or "/strm").resolve()
    eff_mode = strm._normalize_strm_mode(cfg.get("strm_mode"))
    rollback_rel_prefix = _resolve_rel_to_strm_root(target_path, eff_strm_root)
    if restored > 0 and rollback_rel_prefix is not None:
        try:
            from app.services.dl302_strm_parts.incremental_ops import _INCREMENTAL_MANIFEST_LOCK
            from app.services.dl302_strm_parts.manifest_store import apply_platform_migrate_manifest_delta

            added_h = {
                _join_root_rel(rollback_rel_prefix, rel_k): strm._hash_strm_url(cv.decode("utf-8", errors="replace").splitlines()[0].strip() if cv else "")
                for rel_k, cv in payloads.items()
            }
            with _INCREMENTAL_MANIFEST_LOCK:
                apply_platform_migrate_manifest_delta(root_dir=eff_strm_root, mode=eff_mode, added_hashes=added_h)
        except Exception as mf_exc:
            logger.warning("回滚后更新 STRM Manifest/Hashes 失败（不影响已还原文件）: %s", mf_exc)

    strm.invalidate_strm_prefix_audit_cache()
    summary = f"已从备份 {clean_name} 还原 {restored} 个旧 .strm 文件（跳过 {skipped}）"
    _write_migrate_oplog(
        mode="rollback",
        status="success",
        target=target_path.as_posix(),
        summary=summary,
        detail={"backup_filename": clean_name, "target_dir": target_path.as_posix(), "restored": restored, "skipped": skipped},
    )
    return {
        "ok": True,
        "backup_filename": clean_name,
        "target_dir": target_path.as_posix(),
        "restored": restored,
        "skipped": skipped,
        "message": summary,
    }
