"""v2.56.0 (B-1): 网盘媒体库精准去重引擎（精确哈希+同体积 / 可选同作品同体积 + 回收站软删 + 0秒联动删 .strm/空目录 + Emby 局部刷新）。

安全红线：
1. 扫描阶段 100% 只读本地 `DriveAccountLsdirCache`（主键游标分页 + 列投影，零云盘 API、零全表拉入内存）；
2. 自动排除 `/_回收`、`/冗余`、暂存目录及蓝光/DVD 原盘内部结构（`BDMV/`、`VIDEO_TS/`、`CERTIFICATE/`）；
3. 每组强制保留至少 1 个版本（执行前硬校验 `len(to_delete) < len(group)`，严禁删光任何作品的全部副本）；
4. 云端删除强制走 `drive_trash.trash_drive_files(permanent=False)`（原生回收站或 `/_回收/` 30 天隔离区），绝不不可逆物理强删；
5. 删除成功后 0 秒调用 `apply_instant_cloud_delete_strm_sync()` 清理对应 `.strm`、伴随元数据、单版本空作品文件夹，O(Δ) 裁剪 `StrmScrapeItem` 并局部刷新 Emby/Jellyfin。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import logging
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import threading
import time
from typing import Any
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.db.session import SessionLocal
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import drive_trash, library_episode_dedup, operation_logs
from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
from app.services.background_jobs import JobContext, background_job_manager
from app.services.cache_freshness_coordinator import notify_mutation
from app.services.dl302_strm import (
    _join_relative_output,
    _media_path_to_strm_relative_path,
    _normalize_strm_output_relative_path,
    _safe_strm_path_parts,
    _sanitize_path_segment,
    _to_relative_media_path,
    extract_account_media_base_paths,
    is_staging_path,
    load_effective_strm_config,
)
from app.services.dl302_strm_parts.delete_sync import apply_instant_cloud_delete_strm_sync
from app.services.drive_account_lsdir_cache import _escape_like, _normalize_parent_path
from app.services.media_parser.types import VIDEO_EXTS as _CANONICAL_VIDEO_EXTS
from app.services.organize_records import invalidate_lsdir_cache_for_paths

logger = logging.getLogger(__name__)

_VIDEO_EXTS: frozenset[str] = _CANONICAL_VIDEO_EXTS | frozenset({".strm"})
# 只扫描真实云盘媒体文件（不含 .strm）
_CLOUD_MEDIA_EXTS: frozenset[str] = _VIDEO_EXTS - {".strm"}
_DISC_INTERNAL_SEGMENTS: frozenset[str] = frozenset({"bdmv", "video_ts", "certificate"})
_EXCLUDED_TOP_SEGMENTS: frozenset[str] = frozenset({"_回收", "冗余", ".trash"})
_DUMMY_HASHES: frozenset[str] = frozenset(
    {
        "",
        "0",
        "00000000000000000000000000000000",
        "0000000000000000000000000000000000000000",
        "d41d8cd98f00b204e9800998ecf8427e",
        "da39a3ee5e6b4b0d3255bfef95601890afd80709",
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    }
)
_CUT_VERSION_RE = re.compile(
    r"(导演剪辑版|未删减版?|无删减版?|加长版|完整版|重制版|"
    r"director['’]?s?[\s._-]*cut|extended(?:[\s._-]*cut|[\s._-]*edition)?|unrated|theatrical|imax)",
    re.IGNORECASE,
)
_ENG_PART_RE = re.compile(r"(?<![a-z0-9])((?:part|pt|cd|disc|disk)[\s._-]*\d{1,2})(?![a-z0-9])", re.IGNORECASE)
_CANONICAL_YEAR_RE = re.compile(r"(?:[（(](?:19|20)\d{2}[）)]|[.\s](?:19|20)\d{2}(?:[.\s]|$))")
_UNSORTED_PATH_HINTS = ("/转存", "/离线", "/未分类", "/待整理", "/inbox", "/downloads", "/temp", "/tmp", "/来自：分享")
_COPY_SUFFIX_RE = re.compile(r"(?:\s*\(\d+\)|\s*副本|\s*copy\s*\d*)$", re.IGNORECASE)

_BATCH_CURSOR_SIZE = 5000
_TRASH_CHUNK_SIZE = 20
_MAX_RETAINED_JOBS = 12
_JOBS_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_CANCEL_EVENTS: dict[str, threading.Event] = {}


def _now_utc_z() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _norm_cloud_path(raw: str | None) -> str:
    return _normalize_parent_path(raw)


def _is_valid_content_hash(raw: str | None) -> bool:
    h = str(raw or "").strip().lower()
    if len(h) < 16 or h in _DUMMY_HASHES:
        return False
    # 排除纯重复字符占位（如全 0 或全 f）
    if len(set(h)) <= 2:
        return False
    return True


def _is_excluded_media_path(full_path: str, *, custom_redundant_root: str | None = None) -> bool:
    norm = _norm_cloud_path(full_path)
    if is_staging_path(norm):
        return True
    if custom_redundant_root:
        from app.services.monitor_organize.redundant import is_path_in_custom_redundant_root

        if is_path_in_custom_redundant_root(norm, custom_redundant_root):
            return True
    parts = [p.lower() for p in norm.strip("/").split("/") if p]
    if not parts:
        return True
    if parts[0] in _EXCLUDED_TOP_SEGMENTS:
        return True
    # 严禁触碰蓝光/DVD 原盘内部文件（00001.m2ts 等）
    if any(seg in _DISC_INTERNAL_SEGMENTS for seg in parts[:-1]):
        return True
    return False


def _score_keep_priority(
    item: dict[str, Any],
    *,
    keep_strategy: str,
    has_local_nfo: bool = False,
) -> tuple[Any, ...]:
    """返回越大越应保留的排序键（保证完全确定性）。"""
    path = str(item.get("full_path") or "")
    low_path = path.lower()
    name = str(item.get("name") or "")
    stem = posixpath.splitext(name)[0]
    row_id = int(item.get("id") or 0)
    updated_ts = float(item.get("updated_ts") or 0.0)

    is_unsorted = any(h in low_path for h in _UNSORTED_PATH_HINTS)
    has_copy_suffix = bool(_COPY_SUFFIX_RE.search(stem))
    parent_dir = str(item.get("parent_dir") or posixpath.dirname(path))
    has_parent_year = bool(_CANONICAL_YEAR_RE.search(posixpath.basename(parent_dir)))
    has_year = bool(_CANONICAL_YEAR_RE.search(path))
    depth = len([p for p in path.strip("/").split("/") if p])

    if keep_strategy == "oldest":
        return (
            0 if is_unsorted else 1,
            0 if has_copy_suffix else 1,
            1 if has_local_nfo else 0,
            -updated_ts if updated_ts > 0 else 0.0,
            -row_id,
        )
    if keep_strategy == "newest":
        return (
            0 if is_unsorted else 1,
            0 if has_copy_suffix else 1,
            1 if has_local_nfo else 0,
            updated_ts,
            row_id,
        )
    # canonical_path（默认推荐）：正式库目录 > 无副本后缀 > 已有本地 NFO > 规范作品目录含年份 > 路径含年份 > 更浅更短路径 > 更早入库
    return (
        0 if is_unsorted else 1,
        0 if has_copy_suffix else 1,
        1 if has_local_nfo else 0,
        1 if has_parent_year else 0,
        1 if has_year else 0,
        -depth,
        -len(path),
        -row_id,
    )


def _check_local_nfo_exists_for_cloud_file(
    *,
    strm_root: Path | None,
    account: DriveAccount,
    scan_bases: list[str],
    strm_mode: str,
    strm_layout: str,
    full_path: str,
) -> bool:
    """轻量探测本地 STRM 对应目录是否已存在 .nfo（优先保留已刮削好的版本）。"""
    if strm_root is None or not strm_root.is_dir():
        return False
    try:
        from app.services.dl302_settings import extract_dl302_strm_output_subdir

        out_subdir = extract_dl302_strm_output_subdir(account)
        account_dir = _sanitize_path_segment(str(account.name or "").strip() or f"account-{account.id}")
        mode_norm = str(strm_mode or "auto").strip().lower()
        layout_norm = str(strm_layout or "account").strip().lower()
        for base in scan_bases or ["/"]:
            norm_b = _norm_cloud_path(base)
            if norm_b != "/" and not (full_path == norm_b or full_path.startswith(norm_b + "/")):
                continue
            rel_media = _to_relative_media_path(full_path, norm_b)
            out_rel = _normalize_strm_output_relative_path(rel_media)
            if not out_rel:
                continue
            strm_rel = _media_path_to_strm_relative_path(out_rel)
            scoped_rel = _join_relative_output(out_subdir, strm_rel) if out_subdir else strm_rel
            combined = _join_relative_output(account_dir, scoped_rel) if (mode_norm == "independent" and layout_norm != "flat") else scoped_rel
            clean_parts = [p for p in PurePosixPath(combined.replace("\\", "/")).parts if p not in ("", "/", ".", "..")]
            if not clean_parts:
                continue
            rel = str(PurePosixPath(*_safe_strm_path_parts(clean_parts)))
            target = strm_root / Path(*PurePosixPath(rel).parts)
            pdir = target.parent
            if not pdir.is_dir():
                continue
            if target.with_suffix(".nfo").is_file():
                return True
            if (pdir / "tvshow.nfo").is_file() or (pdir / "movie.nfo").is_file():
                return True
    except Exception as exc:
        logger.debug("check local nfo for dedup skipped path=%s err=%s", full_path, exc)
    return False


def _build_same_work_key(full_path: str, filename: str) -> str | None:
    """为无 hash 网盘构建严格同作品+同季集+同分集/剪辑版本键，绝不跨影片、跨 S00/S01 或跨上下/加更版误判。"""
    sig = library_episode_dedup.extract_episode_signature(filename, full_path=full_path)
    season = sig.get("season")
    episode = sig.get("episode")
    period = sig.get("period")
    version = str(sig.get("version") or "").strip().lower()
    part = str(sig.get("part") or "").strip().lower()
    if not version or not part:
        ext_ver, ext_part = library_episode_dedup._extract_version_and_part(filename)
        if not version and ext_ver:
            version = str(ext_ver).strip().lower()
        if not part and ext_part:
            part = str(ext_part).strip().lower()
    stem = posixpath.splitext(str(filename or "").strip())[0]
    if not version:
        vm = _CUT_VERSION_RE.search(stem)
        if vm:
            version = re.sub(r"[\s._\-''’]+", "", vm.group(1).lower())
    if not part:
        pm = _ENG_PART_RE.search(stem)
        if pm:
            part = re.sub(r"[\s._\-]+", "", pm.group(1).lower())
    vp_suffix = f"|v:{version}|p:{part}" if (version or part) else ""

    if episode is not None or period is not None:
        # 剧集/综艺：必须同时命中父目录作品名 + 季(保留 S00/Specials 绝不映射为 S01) + 集/期 + 版本/分段
        parent_dir = posixpath.basename(posixpath.dirname(full_path.rstrip("/")))
        grand_dir = posixpath.basename(posixpath.dirname(posixpath.dirname(full_path.rstrip("/"))))
        m_season_dir = re.match(
            r"^(?:season\s*(\d+)|s(\d{1,2})|第\s*(\d+)\s*季|(specials?))$",
            parent_dir,
            re.I,
        )
        work_raw = grand_dir if m_season_dir else parent_dir
        work_norm = library_episode_dedup._norm_title(work_raw) or library_episode_dedup._norm_title(filename)
        if not work_norm:
            return None
        if period is not None:
            return f"var|{work_norm}|{period}{vp_suffix}"
        dir_season: int | None = None
        if m_season_dir:
            if m_season_dir.group(4):
                dir_season = 0
            else:
                s_digits = m_season_dir.group(1) or m_season_dir.group(2) or m_season_dir.group(3)
                if s_digits is not None and s_digits.isdigit():
                    dir_season = int(s_digits)
        has_explicit_file_season = bool(library_episode_dedup._SE_RE.search(stem))
        if not has_explicit_file_season and dir_season is not None:
            season_num = dir_season
        else:
            season_num = 1 if season is None else int(season)
        return f"tv|{work_norm}|s{season_num:02d}e{int(episode):04d}{vp_suffix}"

    titles = sig.get("movie_titles") or ()
    year = sig.get("movie_year") or ""
    primary_title = str(titles[0] if titles else "").strip()
    if not primary_title:
        primary_title = library_episode_dedup._norm_title(stem)
    if len(primary_title) < 2:
        return None
    return f"movie|{primary_title}|{year}{vp_suffix}"


def scan_duplicate_cloud_media(
    db: Session,
    *,
    account_id: int | None = None,
    root_path: str | None = None,
    mode: str = "exact_hash",
    min_size_mb: int = 50,
    keep_strategy: str = "canonical_path",
    limit_groups: int = 200,
) -> dict[str, Any]:
    """只读零网盘 API 扫描网盘媒体库重复文件组（主键游标分批读取，安全适配百万级大库）。"""
    eff_mode = str(mode or "exact_hash").strip().lower()
    if eff_mode not in {"exact_hash", "same_work_same_size", "both"}:
        raise bad_request("VALIDATION_ERROR", f"不支持的去重匹配模式：{mode}")
    eff_keep = str(keep_strategy or "canonical_path").strip().lower()
    if eff_keep not in {"canonical_path", "oldest", "newest"}:
        eff_keep = "canonical_path"
    eff_min_bytes = max(1, int(min_size_mb or 50)) * 1024 * 1024
    eff_limit = max(1, min(1000, int(limit_groups or 200)))
    eff_root = _norm_cloud_path(root_path) if str(root_path or "").strip() else "/"

    stmt_acc = select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.priority.asc(), DriveAccount.id.asc())
    if account_id is not None and int(account_id) > 0:
        stmt_acc = stmt_acc.where(DriveAccount.id == int(account_id))
    accounts = list(db.scalars(stmt_acc).all())
    if account_id is not None and int(account_id) > 0 and not accounts:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "指定的网盘账号不存在或未启用")

    strm_cfg = load_effective_strm_config(db)
    strm_root_raw = str(strm_cfg.get("strm_root_dir") or "").strip()
    strm_root = Path(strm_root_raw).resolve() if strm_root_raw and Path(strm_root_raw).is_dir() else None
    strm_mode = str(strm_cfg.get("strm_mode") or "auto")
    strm_layout = str(strm_cfg.get("strm_layout") or "account")

    from app.services.monitor_organize.redundant import get_effective_custom_redundant_roots_map

    custom_redundant_by_acc = get_effective_custom_redundant_roots_map(db)

    scanned_files = 0
    hashed_files = 0
    unhashed_files = 0
    groups_raw: list[dict[str, Any]] = []
    account_summaries: list[dict[str, Any]] = []

    for acc in accounts:
        acc_id = int(acc.id)
        acc_custom_redundant = custom_redundant_by_acc.get(acc_id)
        acc_name = str(acc.name or f"account-{acc_id}")
        drive_type = str(acc.drive_type or "")
        can_safe_trash, delete_semantics, _supports_move = drive_trash.get_drive_safe_trash_capability(drive_type)
        scan_bases = extract_account_media_base_paths(acc) or ["/"]

        acc_scanned = 0
        acc_hashed = 0
        acc_unhashed = 0

        hash_buckets: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
        work_buckets: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)

        like_prefix = f"{_escape_like(eff_root)}/%" if eff_root != "/" else None
        last_id = 0
        while True:
            q = (
                select(
                    DriveAccountLsdirCache.id,
                    DriveAccountLsdirCache.fid,
                    DriveAccountLsdirCache.full_path,
                    DriveAccountLsdirCache.name,
                    DriveAccountLsdirCache.size,
                    DriveAccountLsdirCache.content_hash,
                    DriveAccountLsdirCache.updated_at_remote,
                    DriveAccountLsdirCache.created_at,
                )
                .where(
                    DriveAccountLsdirCache.account_id == acc_id,
                    DriveAccountLsdirCache.is_dir.is_(False),
                    DriveAccountLsdirCache.id > last_id,
                )
                .order_by(DriveAccountLsdirCache.id.asc())
                .limit(_BATCH_CURSOR_SIZE)
            )
            if like_prefix is not None:
                q = q.where(DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\"))
            batch = db.execute(q).all()
            if not batch:
                break
            last_id = int(batch[-1][0])
            for row_id, fid, full_path, name, size, content_hash, updated_remote, created_at in batch:
                fp = _norm_cloud_path(str(full_path or ""))
                fname = str(name or posixpath.basename(fp)).strip()
                ext = posixpath.splitext(fname)[1].lower()
                if ext not in _CLOUD_MEDIA_EXTS:
                    continue
                sz = int(size or 0)
                if sz < eff_min_bytes:
                    continue
                if _is_excluded_media_path(fp, custom_redundant_root=acc_custom_redundant):
                    continue

                acc_scanned += 1
                scanned_files += 1
                has_h = _is_valid_content_hash(content_hash)
                if has_h:
                    acc_hashed += 1
                    hashed_files += 1
                else:
                    acc_unhashed += 1
                    unhashed_files += 1

                ts_dt = updated_remote or created_at
                updated_ts = 0.0
                if isinstance(ts_dt, datetime):
                    dt_utc = ts_dt.replace(tzinfo=timezone.utc) if ts_dt.tzinfo is None else ts_dt.astimezone(timezone.utc)
                    updated_ts = dt_utc.timestamp()

                rec = {
                    "id": int(row_id),
                    "account_id": acc_id,
                    "account_name": acc_name,
                    "drive_type": drive_type,
                    "fid": str(fid or ""),
                    "full_path": fp,
                    "parent_dir": _norm_cloud_path(posixpath.dirname(fp) or "/"),
                    "name": fname,
                    "size": sz,
                    "content_hash": str(content_hash or "").strip().lower() if has_h else "",
                    "updated_ts": updated_ts,
                }
                if has_h and eff_mode in {"exact_hash", "both"}:
                    hash_buckets[(rec["content_hash"], sz)].append(rec)
                if (eff_mode == "same_work_same_size") or (eff_mode == "both" and not has_h):
                    wk = _build_same_work_key(fp, fname)
                    if wk:
                        work_buckets[(wk, sz)].append(rec)

        seen_file_ids: set[int] = set()

        def _collect_group(match_kind: str, group_key: str, members: list[dict[str, Any]]) -> None:
            uniq_members = [m for m in members if m["id"] not in seen_file_ids]
            if len(uniq_members) < 2:
                return
            # M-23: same_work_same_size 若组内存在 >=2 个互异有效 content_hash，明确非同一文件，严禁误归为重复组
            if match_kind == "same_work_same_size":
                distinct_hashes = {
                    str(m.get("content_hash") or "").strip().lower()
                    for m in uniq_members
                    if _is_valid_content_hash(m.get("content_hash"))
                }
                if len(distinct_hashes) >= 2:
                    return
            for m in uniq_members:
                seen_file_ids.add(m["id"])
                m["has_local_nfo"] = _check_local_nfo_exists_for_cloud_file(
                    strm_root=strm_root,
                    account=acc,
                    scan_bases=scan_bases,
                    strm_mode=strm_mode,
                    strm_layout=strm_layout,
                    full_path=m["full_path"],
                )
            ranked = sorted(
                uniq_members,
                key=lambda item: _score_keep_priority(
                    item,
                    keep_strategy=eff_keep,
                    has_local_nfo=bool(item.get("has_local_nfo")),
                ),
                reverse=True,
            )
            winner = ranked[0]
            file_size = int(winner["size"])
            reclaimable = file_size * (len(ranked) - 1)
            group_id = f"{acc_id}:{match_kind}:{group_key}"
            items_out: list[dict[str, Any]] = []
            for idx, m in enumerate(ranked):
                items_out.append(
                    {
                        "id": m["id"],
                        "fid": m["fid"],
                        "full_path": m["full_path"],
                        "parent_dir": m["parent_dir"],
                        "name": m["name"],
                        "size": m["size"],
                        "content_hash": m["content_hash"],
                        "has_local_nfo": bool(m.get("has_local_nfo")),
                        "recommended_keep": idx == 0,
                    }
                )
            groups_raw.append(
                {
                    "group_id": group_id,
                    "account_id": acc_id,
                    "account_name": acc_name,
                    "drive_type": drive_type,
                    "can_safe_trash": can_safe_trash,
                    "delete_semantics": delete_semantics,
                    "match_kind": match_kind,
                    "match_label": "精确哈希 + 同体积（100% 相同）" if match_kind == "exact_hash" else "同作品同集 + 精确同体积",
                    "title": posixpath.splitext(winner["name"])[0],
                    "size_bytes": file_size,
                    "content_hash": winner["content_hash"],
                    "copy_count": len(ranked),
                    "redundant_count": len(ranked) - 1,
                    "reclaimable_bytes": reclaimable,
                    "recommended_keep_id": winner["id"],
                    "items": items_out,
                }
            )

        for (h_val, sz), members in hash_buckets.items():
            if len(members) >= 2:
                _collect_group("exact_hash", f"{h_val[:16]}_{sz}", members)
        for (wk, sz), members in work_buckets.items():
            if len(members) >= 2:
                _collect_group("same_work_same_size", f"{wk}_{sz}", members)

        account_summaries.append(
            {
                "account_id": acc_id,
                "account_name": acc_name,
                "drive_type": drive_type,
                "can_safe_trash": can_safe_trash,
                "delete_semantics": delete_semantics,
                "scanned_files": acc_scanned,
                "hashed_files": acc_hashed,
                "unhashed_files": acc_unhashed,
            }
        )

    groups_raw.sort(key=lambda g: (-int(g["reclaimable_bytes"]), -int(g["copy_count"]), str(g["title"])))
    total_groups = len(groups_raw)
    total_redundant_files = sum(int(g["redundant_count"]) for g in groups_raw)
    total_reclaimable_bytes = sum(int(g["reclaimable_bytes"]) for g in groups_raw)
    truncated = total_groups > eff_limit
    groups_out = groups_raw[:eff_limit]

    hint = ""
    if eff_mode == "exact_hash" and unhashed_files > 0 and total_groups == 0:
        hint = f"当前范围内有 {unhashed_files} 个视频缓存不含文件哈希（如夸克/UC/天翼等网盘），可切换「精确哈希 + 同作品同体积」进一步筛查。"

    return {
        "ok": True,
        "mode": eff_mode,
        "keep_strategy": eff_keep,
        "root_path": eff_root,
        "min_size_mb": max(1, int(min_size_mb or 50)),
        "scanned_files": scanned_files,
        "hashed_files": hashed_files,
        "unhashed_files": unhashed_files,
        "total_groups": total_groups,
        "returned_groups": len(groups_out),
        "truncated": truncated,
        "total_redundant_files": total_redundant_files,
        "total_reclaimable_bytes": total_reclaimable_bytes,
        "account_summaries": account_summaries,
        "groups": groups_out,
        "hint": hint,
        "message": (
            f"扫描 {scanned_files} 个媒体文件（含哈希 {hashed_files}）：发现 {total_groups} 组重复、"
            f"可清理 {total_redundant_files} 个冗余副本，预计释放 {round(total_reclaimable_bytes / (1024 ** 3), 2)} GB"
        ),
    }


def _update_job(job_id: str, **fields: Any) -> dict[str, Any]:
    with _JOBS_LOCK:
        cur = _JOBS.get(job_id) or {"job_id": job_id}
        cur.update(fields)
        cur["updated_at"] = _now_utc_z()
        _JOBS[job_id] = cur
        return dict(cur)


def _prune_old_jobs() -> None:
    with _JOBS_LOCK:
        if len(_JOBS) <= _MAX_RETAINED_JOBS:
            return
        finished_ids = [jid for jid, st in _JOBS.items() if st.get("finished")]
        for jid in finished_ids[: max(0, len(_JOBS) - _MAX_RETAINED_JOBS)]:
            _JOBS.pop(jid, None)
            _CANCEL_EVENTS.pop(jid, None)


def get_dedup_job(job_id: str) -> dict[str, Any] | None:
    with _JOBS_LOCK:
        if job_id == "latest":
            if not _JOBS:
                return None
            latest = max(_JOBS.values(), key=lambda x: str(x.get("created_at") or ""))
            return dict(latest)
        item = _JOBS.get(job_id)
        return dict(item) if item else None


def pause_dedup_job(job_id: str) -> dict[str, Any]:
    with _JOBS_LOCK:
        ev = _CANCEL_EVENTS.get(job_id)
        job = _JOBS.get(job_id)
        if not job:
            raise not_found("LIBRARY_DEDUP_JOB_NOT_FOUND", f"去重任务 {job_id} 不存在或已过期")
        if ev is not None:
            ev.set()
        job["pause_requested"] = True
        snap = dict(job)
    background_job_manager.cancel("library_dedup", job_id, message="用户请求暂停网盘重复去重")
    return snap


def _match_succeeded_trash_items(
    chunk: list[dict[str, Any]],
    trash_res: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """M-20: 仅按 drive_trash 返回的 targets 提取真实删除成功子集，禁止清缓存/删 STRM 误伤未删成功项。"""
    res = trash_res or {}
    trashed_now = int(res.get("trashed_count") or 0)
    if trashed_now <= 0:
        return []
    raw_targets = res.get("targets")
    if isinstance(raw_targets, list) and raw_targets:
        ok_fids = {
            str(t.get("fid") or "").strip()
            for t in raw_targets
            if isinstance(t, dict) and str(t.get("fid") or "").strip()
        }
        ok_paths = {
            _norm_cloud_path(str(t.get("path") or ""))
            for t in raw_targets
            if isinstance(t, dict) and str(t.get("path") or "").strip()
        }
        matched = [
            it
            for it in chunk
            if (str(it.get("fid") or "").strip() and str(it.get("fid") or "").strip() in ok_fids)
            or (str(it.get("path") or "").strip() and _norm_cloud_path(str(it.get("path") or "")) in ok_paths)
        ]
        if matched:
            return matched
        return [
            {
                "fid": str(t.get("fid") or ""),
                "path": _norm_cloud_path(str(t.get("path") or "")),
                "name": str(t.get("name") or ""),
                "is_dir": bool(t.get("is_dir")),
                "size": int(t.get("size") or 0),
            }
            for t in raw_targets
            if isinstance(t, dict) and str(t.get("path") or "").strip()
        ]
    if trashed_now >= len(chunk):
        return list(chunk)
    return []


def _validate_dedup_delete_plan(
    db: Session,
    *,
    groups: list[dict[str, Any]],
) -> tuple[dict[int, list[dict[str, Any]]], int]:
    """B-06 / B-08: 强校验跨组不互删、保留项合法、待删项与保留项满足真实重复关系、且目标网盘具备可恢复删除语义。"""
    if not groups:
        raise bad_request("VALIDATION_ERROR", "请至少选择 1 个待清理的重复文件")

    # 1) B-06: 先跨全部组汇总保留集合与待删集合，彻底杜绝跨组交叉互删删光全部副本
    parsed_groups: list[tuple[int, int, list[int]]] = []
    all_keep_ids: set[int] = set()
    all_delete_ids: set[int] = set()
    account_ids_seen: set[int] = set()
    for g in groups:
        acc_id = int(g.get("account_id") or 0)
        keep_id = int(g.get("keep_id") or 0)
        delete_ids = [int(x) for x in (g.get("delete_ids") or []) if int(x) > 0]
        if acc_id <= 0 or keep_id <= 0 or not delete_ids:
            continue
        if keep_id in delete_ids:
            raise bad_request("LIBRARY_DEDUP_SAFETY_BLOCKED", f"安全拦截：保留项（id={keep_id}）不能同时位于删除列表中")
        all_keep_ids.add(keep_id)
        all_delete_ids.update(delete_ids)
        account_ids_seen.add(acc_id)
        parsed_groups.append((acc_id, keep_id, delete_ids))

    if not parsed_groups:
        raise bad_request("VALIDATION_ERROR", "未匹配到可执行的有效重复文件，请重新扫描后再试")

    cross_overlap = all_keep_ids & all_delete_ids
    if cross_overlap:
        sample = ", ".join(str(x) for x in sorted(cross_overlap)[:5])
        raise bad_request(
            "LIBRARY_DEDUP_SAFETY_BLOCKED",
            f"安全拦截：存在跨组互删冲突（id={sample} 同时位于保留列表与删除列表中），已拒绝执行",
        )

    # 2) B-08: 校验全部目标账号存在、启用，且驱动支持原生回收站或软删隔离区（拦截 xunlei / guangya 永久强删）
    for acc_id in sorted(account_ids_seen):
        acc = db.get(DriveAccount, acc_id)
        if acc is None or not bool(acc.enabled):
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", f"账号 id={acc_id} 不存在或未启用")
        can_safe, semantics, _supports_move = drive_trash.get_drive_safe_trash_capability(acc.drive_type)
        if not can_safe:
            raise bad_request(
                "LIBRARY_DEDUP_SAFETY_BLOCKED",
                f"安全拦截：账号「{acc.name}」（{acc.drive_type}，删除语义={semantics}）不支持原生回收站或软删隔离区，"
                "为防不可逆永久物理删除已拒绝执行去重",
            )

    per_account: dict[int, list[dict[str, Any]]] = defaultdict(list)
    seen_row_ids: set[int] = set()
    planned_bytes = 0

    from app.services.monitor_organize.redundant import get_effective_custom_redundant_roots_map

    custom_redundant_by_acc = get_effective_custom_redundant_roots_map(db)

    for acc_id, keep_id, delete_ids in parsed_groups:
        acc_custom_redundant = custom_redundant_by_acc.get(acc_id)
        all_ids = [keep_id, *delete_ids]
        rows = {
            int(r.id): r
            for r in db.scalars(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == acc_id,
                    DriveAccountLsdirCache.id.in_(all_ids),
                    DriveAccountLsdirCache.is_dir.is_(False),
                )
            ).all()
        }
        keep_row = rows.get(keep_id)
        if keep_row is None:
            raise bad_request(
                "LIBRARY_DEDUP_SAFETY_BLOCKED",
                f"安全拦截：组内保留副本（id={keep_id}）已不在本地缓存中，为防误删全部副本已拒绝执行，请重新扫描",
            )
        keep_path = _norm_cloud_path(str(keep_row.full_path or ""))
        keep_name = str(keep_row.name or posixpath.basename(keep_path)).strip()
        keep_ext = posixpath.splitext(keep_name)[1].lower()
        keep_size = int(keep_row.size or 0)
        if _is_excluded_media_path(keep_path, custom_redundant_root=acc_custom_redundant):
            raise bad_request(
                "LIBRARY_DEDUP_SAFETY_BLOCKED",
                f"安全拦截：保留项位于受保护/回收目录（{keep_path}），拒绝以其为依据删除正式库文件",
            )
        if keep_ext not in _CLOUD_MEDIA_EXTS or keep_size <= 0:
            raise bad_request(
                "LIBRARY_DEDUP_SAFETY_BLOCKED",
                f"安全拦截：保留项（{keep_path}）不是有效云盘视频文件或体积无效",
            )
        keep_hash = str(keep_row.content_hash or "").strip().lower()
        keep_has_hash = _is_valid_content_hash(keep_hash)
        keep_work_key = _build_same_work_key(keep_path, keep_name)

        valid_deletes = [rows[did] for did in delete_ids if did in rows and did != keep_id and did not in seen_row_ids]
        if not valid_deletes:
            continue
        for dr in valid_deletes:
            if not keep_row.fid or not dr.fid or str(dr.fid).strip() == str(keep_row.fid).strip():
                raise bad_request("LIBRARY_DEDUP_SAFETY_BLOCKED", "保留副本与待删文件标识相同或缺失")
            dr_path = _norm_cloud_path(str(dr.full_path or ""))
            dr_name = str(dr.name or posixpath.basename(dr_path)).strip()
            dr_ext = posixpath.splitext(dr_name)[1].lower()
            sz = int(dr.size or 0)
            if _is_excluded_media_path(dr_path, custom_redundant_root=acc_custom_redundant):
                raise bad_request("LIBRARY_DEDUP_SAFETY_BLOCKED", f"安全拦截：禁止删除受保护路径 {dr.full_path}")
            if dr_ext not in _CLOUD_MEDIA_EXTS or sz <= 0 or sz != keep_size:
                raise bad_request(
                    "LIBRARY_DEDUP_SAFETY_BLOCKED",
                    f"安全拦截：待删文件 {dr_path}（{sz} B）与保留副本 {keep_path}（{keep_size} B）体积不一致或非视频文件",
                )
            dr_hash = str(dr.content_hash or "").strip().lower()
            dr_has_hash = _is_valid_content_hash(dr_hash)
            if keep_has_hash and dr_has_hash:
                if dr_hash != keep_hash:
                    raise bad_request(
                        "LIBRARY_DEDUP_SAFETY_BLOCKED",
                        f"安全拦截：待删文件 {dr_path} 与保留副本 {keep_path} 内容哈希不一致，拒绝删除",
                    )
            else:
                dr_work_key = _build_same_work_key(dr_path, dr_name)
                if not keep_work_key or dr_work_key != keep_work_key:
                    raise bad_request(
                        "LIBRARY_DEDUP_SAFETY_BLOCKED",
                        f"安全拦截：待删文件 {dr_path} 与保留副本 {keep_path} 不属于同作品同集且无一致哈希，拒绝删除",
                    )

            seen_row_ids.add(int(dr.id))
            planned_bytes += sz
            per_account[acc_id].append(
                {
                    "id": int(dr.id), "keep_path": keep_path, "keep_fid": str(keep_row.fid),
                    "fid": str(dr.fid or ""),
                    "path": dr_path,
                    "name": dr_name,
                    "size": sz,
                    "is_dir": False,
                }
            )

    for group in per_account.values():
        if {item["keep_fid"] for item in group} & {item["fid"] for item in group}:
            raise bad_request("LIBRARY_DEDUP_SAFETY_BLOCKED", "保留副本同时出现在其他组的待删列表中")
    if not per_account:
        raise bad_request("VALIDATION_ERROR", "未匹配到可执行的有效重复文件，请重新扫描后再试")
    return per_account, planned_bytes


def _execute_dedup_job(
    job_id: str,
    *,
    per_account: dict[int, list[dict[str, Any]]],
    sync_strm: bool,
    deleted_by: str,
    cancel_ev: threading.Event,
    ctx: JobContext,
) -> dict[str, Any]:
    total_planned = sum(len(v) for v in per_account.values())
    deleted_cloud = 0
    failed_count = 0
    reclaimed_bytes = 0
    removed_strm = 0
    removed_sidecars = 0
    removed_dirs_count = 0
    media_refreshed = False
    needs_full_rebuild = False
    errors: list[str] = []
    processed = 0
    paused = False
    testing_fast = os.getenv("XXM_TESTING") == "1"
    _update_job(job_id, status="running", stage="deleting", message=f"开始清理 {total_planned} 个重复云盘文件（移入回收站）...")
    for acc_id, items in per_account.items():
        if cancel_ev.is_set() or ctx.cancelled:
            paused = True
            break
        # m-13: 先以短会话校验账号与节奏参数，逐块执行且在 pace sleep 前释放 DB 会话
        with SessionLocal() as meta_db:
            acc_meta = meta_db.get(DriveAccount, int(acc_id))
            if acc_meta is None or not bool(acc_meta.enabled):
                failed_count += len(items)
                processed += len(items)
                errors.append(f"账号 id={acc_id} 不存在或已停用，跳过 {len(items)} 项")
                continue
            acc_name = str(acc_meta.name or f"account-{acc_id}")
            drive_type = str(acc_meta.drive_type or "").lower()
            lock_key = normalize_account_key(acc_name)
            pace_sec = 0.0 if testing_fast else (0.8 if drive_type == "115" else 0.4)
        for offset in range(0, len(items), _TRASH_CHUNK_SIZE):
            if cancel_ev.is_set() or ctx.cancelled:
                paused = True
                break
            chunk = items[offset : offset + _TRASH_CHUNK_SIZE]
            chunk_paths = [it["path"] for it in chunk]
            chunk_fids = [it["fid"] for it in chunk if it["fid"]]
            try:
                with acquire_account_write(
                    lock_key,
                    paths=chunk_paths + [it["keep_path"] for it in chunk],
                    owner="library_dedup:execute",
                    wait_seconds=10.0,
                ):
                    with SessionLocal() as db:
                        acc = db.get(DriveAccount, int(acc_id))
                        if acc is None or not bool(acc.enabled):
                            failed_count += len(chunk)
                            errors.append(f"账号 id={acc_id} 已停用")
                        else:
                            from app.services.trash_verification import verify_targets
                            _, adapter = drive_trash._load_account_and_adapter(db, acc_id)
                            keep = {it["keep_path"]: it["keep_fid"] for it in chunk}
                            verify_targets(adapter, [dict(path=p, fid=fid) for p, fid in keep.items()])
                            trash_res = drive_trash.trash_drive_files(
                                db,
                                account_id=acc_id,
                                adapter_override=adapter, fids=chunk_fids or None,
                                paths=chunk_paths,
                                dry_run=False,
                                confirm=True,
                                permanent=False,
                                deleted_by=deleted_by,
                                reason="媒体库重复去重",
                                sync_strm_delete=False,
                                require_safe_trash=True,
                            )
                            succeeded_chunk = _match_succeeded_trash_items(chunk, trash_res)
                            trashed_now = len(succeeded_chunk) if succeeded_chunk else int((trash_res or {}).get("trashed_count") or 0)
                            if succeeded_chunk:
                                succeeded_paths = [str(it["path"]) for it in succeeded_chunk if str(it.get("path") or "").strip()]
                                deleted_cloud += len(succeeded_chunk)
                                reclaimed_bytes += sum(int(it.get("size") or 0) for it in succeeded_chunk)
                                if succeeded_paths:
                                    invalidate_lsdir_cache_for_paths(db, account_id=acc_id, paths=succeeded_paths)
                                if sync_strm and succeeded_paths:
                                    inc = apply_instant_cloud_delete_strm_sync(
                                        db,
                                        account=acc,
                                        deleted_items=succeeded_chunk,
                                        trigger="library_dedup.execute",
                                    )
                                    removed_strm += int(inc.get("removed") or 0)
                                    removed_sidecars += int(inc.get("removed_sidecars") or 0)
                                    removed_dirs_count += len(inc.get("removed_dirs") or [])
                                    media_refreshed = media_refreshed or bool(inc.get("media_refresh_triggered"))
                                    if inc.get("needs_full_rebuild"):
                                        needs_full_rebuild = True
                                if succeeded_paths:
                                    parent_dirs = [p.rsplit("/", 1)[0] or "/" for p in succeeded_paths]
                                    notify_mutation(
                                        acc,
                                        parent_dirs,
                                        write_through_done=True,
                                        invalidate_adapter_cache=True,
                                        source="library_dedup:execute", wake_monitor=False,
                                    )
                                db.commit()
                            if trashed_now < len(chunk):
                                miss = len(chunk) - trashed_now
                                failed_count += miss
                                raw_errs = (trash_res or {}).get("errors") or []
                                err_msg = "; ".join(str(e) for e in raw_errs[:2]) if raw_errs else "部分文件移入回收站未命中"
                                if len(errors) < 20:
                                    errors.append(f"{acc_name}: {err_msg}")
            except Exception as exc:
                failed_count += len(chunk)
                if len(errors) < 20:
                    errors.append(f"{acc_name}: 批量清理失败（{str(exc)[:140]}）")
            processed += len(chunk)
            pct = min(99, int(round((processed / max(1, total_planned)) * 100)))
            _update_job(
                job_id,
                done=processed,
                total=total_planned,
                percent=pct,
                deleted_cloud=deleted_cloud,
                failed=failed_count,
                reclaimed_bytes=reclaimed_bytes,
                removed_strm=removed_strm,
                removed_sidecars=removed_sidecars,
                removed_dirs=removed_dirs_count,
                media_refreshed=media_refreshed,
                errors=errors,
                message=f"正在清理 {acc_name}（{processed}/{total_planned}，已删 {deleted_cloud} / 联动清 STRM {removed_strm}）",
            )
            if pace_sec > 0 and offset + _TRASH_CHUNK_SIZE < len(items):
                time.sleep(pace_sec)
    rebuild_scheduled = False
    if sync_strm and needs_full_rebuild and deleted_cloud > 0:
        try:
            from app.services.dl302_strm_parts.jobs import submit_strm_rebuild_job
            with SessionLocal() as rb_db:
                rebuild_scheduled = bool(submit_strm_rebuild_job(rb_db, trigger="library_dedup.needs_full_rebuild"))
        except Exception as rb_exc:
            logger.warning("library_dedup schedule 0-API STRM rebuild failed err=%s", rb_exc)
    final_status = "paused" if paused else ("completed" if failed_count == 0 else "partial")
    summary = (
        f"{'已安全暂停' if paused else '媒体库重复去重完成'}：云端移入回收站 {deleted_cloud}/{total_planned} 个"
        f"（释放 {round(reclaimed_bytes / (1024 ** 3), 2)} GB，同步清理 .strm {removed_strm} / 伴随 {removed_sidecars} / 空目录 {removed_dirs_count}"
        + ("，已触发 0-API 存量 STRM 重写" if rebuild_scheduled else "")
        + ("，已局部刷新媒体库" if media_refreshed else "")
        + (f"，失败 {failed_count}" if failed_count else "")
        + "）"
    )
    final_state = _update_job(
        job_id,
        status=final_status,
        stage=final_status,
        finished=True,
        paused=paused,
        done=processed,
        total=total_planned,
        percent=100 if not paused else int(round((processed / max(1, total_planned)) * 100)),
        deleted_cloud=deleted_cloud,
        failed=failed_count,
        reclaimed_bytes=reclaimed_bytes,
        removed_strm=removed_strm,
        removed_sidecars=removed_sidecars,
        removed_dirs=removed_dirs_count,
        media_refreshed=media_refreshed,
        needs_full_rebuild=needs_full_rebuild,
        rebuild_scheduled=rebuild_scheduled,
        errors=errors,
        message=summary,
    )
    try:
        with SessionLocal() as log_db:
            operation_logs.write_operation_log(
                log_db,
                module="library_dedup",
                action="execute",
                status="stopped" if paused else ("partial" if failed_count else "success"),
                trigger="manual",
                target_type="cloud",
                target_id=job_id,
                target_name=f"{deleted_cloud}/{total_planned} 项",
                summary=summary,
                detail={
                    "job_id": job_id,
                    "deleted_cloud": deleted_cloud,
                    "failed": failed_count,
                    "reclaimed_bytes": reclaimed_bytes,
                    "removed_strm": removed_strm,
                    "removed_sidecars": removed_sidecars,
                    "removed_dirs": removed_dirs_count,
                    "media_refreshed": media_refreshed,
                    "errors": errors[:10],
                },
            )
            log_db.commit()
    except Exception as log_exc:
        logger.debug("write library_dedup operation log skipped: %s", log_exc)
    return final_state


def submit_dedup_job(
    db: Session,
    *,
    groups: list[dict[str, Any]],
    sync_strm: bool = True,
    deleted_by: str = "",
) -> dict[str, Any]:
    """提交后台异步网盘重复去重任务（通过 BackgroundJobManager 统一排队，零裸线程）。"""
    per_account, planned_bytes = _validate_dedup_delete_plan(db, groups=groups)
    total_planned = sum(len(v) for v in per_account.values())

    with _JOBS_LOCK:
        for existing in _JOBS.values():
            if not existing.get("finished"):
                raise bad_request("LIBRARY_DEDUP_JOB_BUSY", "已有网盘重复去重任务正在运行，请等待完成或先暂停")
        job_id = f"dedup-{uuid.uuid4().hex[:10]}"
        cancel_ev = threading.Event()
        _CANCEL_EVENTS[job_id] = cancel_ev
        init_state = {
            "job_id": job_id,
            "status": "queued",
            "stage": "queued",
            "finished": False,
            "paused": False,
            "pause_requested": False,
            "done": 0,
            "total": total_planned,
            "percent": 0,
            "planned_reclaim_bytes": planned_bytes,
            "deleted_cloud": 0,
            "failed": 0,
            "reclaimed_bytes": 0,
            "removed_strm": 0,
            "removed_sidecars": 0,
            "removed_dirs": 0,
            "media_refreshed": False,
            "errors": [],
            "message": f"已排队清理 {total_planned} 个重复云盘文件（移入回收站并同步清理 .strm）",
            "created_at": _now_utc_z(),
            "updated_at": _now_utc_z(),
        }
        _JOBS[job_id] = dict(init_state)

    _prune_old_jobs()

    def _runner(ctx: JobContext) -> dict[str, Any]:
        try:
            return _execute_dedup_job(
                job_id,
                per_account=per_account,
                sync_strm=bool(sync_strm),
                deleted_by=deleted_by,
                cancel_ev=cancel_ev,
                ctx=ctx,
            )
        except Exception as exc:
            logger.exception("library_dedup background job crashed job_id=%s", job_id)
            err_msg = str(exc)[:160] or type(exc).__name__
            return _update_job(
                job_id,
                status="failed",
                stage="failed",
                finished=True,
                paused=False,
                message=f"网盘重复去重异常中断：{err_msg}",
                errors=[err_msg],
            )

    def _on_queued_cancel() -> None:
        _update_job(
            job_id,
            status="paused",
            stage="paused",
            finished=True,
            paused=True,
            message="网盘重复去重在排队阶段已取消",
        )

    try:
        background_job_manager.submit(
            "library_dedup",
            _runner,
            name=f"网盘重复去重（{total_planned} 项）",
            max_concurrency=1,
            job_id=job_id,
            cancel_event=cancel_ev,
            on_cancel=_on_queued_cancel,
            stoppable=True,
        )
    except Exception:
        with _JOBS_LOCK:
            _JOBS.pop(job_id, None)
            _CANCEL_EVENTS.pop(job_id, None)
        raise
    return {"ok": True, "job_id": job_id, "job": init_state, "message": init_state["message"]}
