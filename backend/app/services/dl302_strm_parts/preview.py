"""STRM 目录磁盘/计划双视图只读预览、后台单飞差异统计、账号媒体游标计数缓存与单文件预览。"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
from pathlib import Path, PurePosixPath
import re
import threading
import time
from typing import Any
from urllib.parse import unquote

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache

logger = logging.getLogger(__name__)


def _facade():
    from app.services import dl302_strm

    return dl302_strm

_PREVIEW_TEXT_EXTS = frozenset({".strm", ".nfo", ".txt", ".srt", ".ass", ".ssa", ".vtt"})
_PREVIEW_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".tbn"})
_PREVIEW_SUB_EXTS = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub", ".sup"})
_PREVIEW_MEDIAINFO_SUFFIXES = ("-mediainfo.json", ".mediainfo.json")
_PREVIEW_ROUTE_RE = re.compile(r"^https?://[^/\s]+(/(?:dl2|dl)/[^/\s?]+)", re.I)
_PREVIEW_MAX_DISK_STRM_SCAN = 20000
_PREVIEW_MAX_FILE_BYTES = 65536


def _is_allowed_preview_text_file(target: Path) -> bool:
    """P0-1: 仅允许预览 .strm / .nfo / .txt / 字幕及 *-mediainfo.json，严禁泛 .json 泄露 secrets.json。"""
    lower = target.name.lower()
    if lower.endswith(_PREVIEW_MEDIAINFO_SUFFIXES):
        return True
    return target.suffix.lower() in _PREVIEW_TEXT_EXTS


def _normalize_preview_rel_path(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text or text in {"/", "."}:
        return ""
    if "\x00" in text or "\\" in text:
        raise ValueError("路径包含非法字符")
    if re.match(r"^[a-zA-Z]:", text):
        raise ValueError("不允许绝对盘符路径")
    parts = [seg for seg in text.split("/") if seg not in {"", "."}]
    for seg in parts:
        if seg == ".." or seg.startswith(".dl302_strm_manifest_"):
            raise ValueError("路径越界或包含受限文件名")
    return "/".join(parts)


def _classify_preview_file_kind(name: str) -> str:
    lower = name.lower()
    ext = Path(lower).suffix
    if ext == ".strm":
        return "strm"
    if ext == ".nfo":
        return "nfo"
    if lower.endswith("-mediainfo.json") or lower.endswith(".mediainfo.json"):
        return "mediainfo"
    if ext in _PREVIEW_IMAGE_EXTS:
        return "image"
    if ext in _PREVIEW_SUB_EXTS:
        return "subtitle"
    if ext in {".json", ".txt"}:
        return "sidecar"
    return "other"


def _extract_route_tag(url: str) -> str:
    m = _PREVIEW_ROUTE_RE.match(str(url or "").strip())
    return m.group(1) if m else ""


def _iso_dt(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
        return val.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(val)


def _iso_mtime(ts: float | None) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (OSError, OverflowError, ValueError) as exc:
        logger.debug("格式化文件 mtime 失败 ts=%r err=%s", ts, exc)
        return None


def _build_breadcrumbs(rel_dir: str) -> list[dict[str, str]]:
    crumbs = [{"name": "根目录", "path": ""}]
    if not rel_dir:
        return crumbs
    acc: list[str] = []
    for seg in rel_dir.split("/"):
        acc.append(seg)
        crumbs.append({"name": seg, "path": "/".join(acc)})
    return crumbs


def _scan_disk_strm_index(root: Path) -> tuple[dict[str, dict[str, Any]], bool]:
    """扫描磁盘 STRM 根目录下的所有 .strm 文件（忽略 .trash 与隐藏文件），返回索引与是否截断。"""
    from app.core.net_safety import is_path_within

    disk_map: dict[str, dict[str, Any]] = {}
    truncated = False
    if not root.exists() or not root.is_dir():
        return disk_map, truncated
    resolved_root = root.resolve()
    stack: list[Path] = [resolved_root]
    while stack:
        cur = stack.pop()
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError as exc:
            logger.debug("扫描 STRM 目录跳过 dir=%s err=%s", cur, exc)
            continue
        for entry in entries:
            name = entry.name
            if not name or name.startswith(".") or name == ".trash":
                continue
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    child_resolved = Path(entry.path).resolve()
                    if is_path_within(child_resolved, resolved_root, strict_child=True):
                        stack.append(child_resolved)
                    continue
                if not name.lower().endswith(".strm"):
                    continue
                if len(disk_map) >= _PREVIEW_MAX_DISK_STRM_SCAN:
                    truncated = True
                    return disk_map, truncated
                child_resolved = Path(entry.path).resolve()
                if not is_path_within(child_resolved, resolved_root, strict_child=True):
                    continue
                rel = child_resolved.relative_to(resolved_root).as_posix()
                st = entry.stat(follow_symlinks=False)
                raw_text = child_resolved.read_text(encoding="utf-8", errors="replace")
                first_line = (raw_text.splitlines() or [""])[0].strip()
                disk_map[rel] = {
                    "url": first_line,
                    "size": int(st.st_size),
                    "mtime": float(st.st_mtime),
                }
            except OSError as exc:
                logger.debug("读取磁盘 .strm 元数据跳过 path=%s err=%s", entry.path, exc)
    return disk_map, truncated


_ACCOUNT_MEDIA_COUNT_TTL_SEC = 60.0
_ACCOUNT_MEDIA_COUNT_STALE_REFRESHING_TTL_SEC = 300.0
_ACCOUNT_MEDIA_COUNT_STABLE_TTL_SEC = 300.0
_account_media_count_lock = threading.Lock()
# v2.55.0 / M-17: 以稳定的 (account_id, sources_sig) 为键，显式标记 is_approx（近似计数绝不在扫盘结束后充当精确缓存）
# value: (monotonic_ts, media_count, snap_cache_total, snap_last_scanned_iso, is_approx)
_account_media_count_cache: dict[
    tuple[int, tuple[tuple[str, tuple[str, ...]], ...]],
    tuple[float, int, int, str, bool],
] = {}
_account_media_count_inflight: dict[
    tuple[int, tuple[tuple[str, tuple[str, ...]], ...]],
    threading.Event,
] = {}


def invalidate_account_media_count_cache(account_id: int | None = None) -> None:
    """M-17: 扫盘或缓存变更完成后主动按账号（或全局）失效媒体计数缓存。"""
    with _account_media_count_lock:
        if account_id is None:
            _account_media_count_cache.clear()
            return
        aid = int(account_id)
        for key in [k for k in _account_media_count_cache if k[0] == aid]:
            _account_media_count_cache.pop(key, None)


def _invalidate_account_media_count_cache() -> None:
    invalidate_account_media_count_cache(None)


def _fast_sql_file_count_for_sources(db: Session, *, account_id: int, sources: list[Any]) -> int:
    """扫盘进行中且尚无历史媒体计数快照时的轻量 SQL 索引计数兜底，避免持 DB 游标全表扫描数十分钟。"""
    from app.services.drive_account_lsdir_cache import _escape_like

    norm_bases = sorted(
        {_facade()._normalize_posix_dir(src.scan_base_path) for src in sources},
        key=lambda p: (len(p), p),
    )
    if not norm_bases:
        return 0
    if "/" in norm_bases:
        return int(
            db.execute(
                select(func.count(DriveAccountLsdirCache.id)).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.is_dir.is_(False),
                )
            ).scalar()
            or 0
        )
    # 去除父子重叠前缀避免重复累加
    dedup_bases: list[str] = []
    for base in norm_bases:
        if any(base == prev or base.startswith(prev + "/") for prev in dedup_bases):
            continue
        dedup_bases.append(base)
    total = 0
    for base in dedup_bases:
        esc = _escape_like(base)
        total += int(
            db.execute(
                select(func.count(DriveAccountLsdirCache.id)).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.is_dir.is_(False),
                    DriveAccountLsdirCache.full_path.like(f"{esc}/%", escape="\\"),
                )
            ).scalar()
            or 0
        )
    return total


def _count_account_cached_media_fast(
    db: Session,
    *,
    account_id: int,
    sources: list[Any],
    cache_total: int,
    last_scanned: Any,
    is_refreshing: bool = False,
) -> int:
    """PB 级大库账号可生成媒体计数（v2.55.0 防扫盘穿透 + Single-Flight 加固）：
    1. 以稳定键 (account_id, sources_sig) 缓存，扫盘进行中优先复用最近 300s 快照，首次无快照走轻量 SQL 索引计数，彻底消除扫盘期预览耗时十余分钟与 QueuePool 耗尽；
    2. 非扫盘稳态下：若 cache_total/last_scanned 未变则 300s 内直接复用，变化后 60s TTL 节流 + 单账号 Single-Flight 防并发重复游标扫库。
    """
    if not sources or cache_total <= 0:
        return 0
    sources_sig = tuple(
        (
            _facade()._normalize_posix_dir(src.scan_base_path),
            tuple(sorted(src.allowed_exts)) if src.allowed_exts else (),
        )
        for src in sources
    )
    cache_key = (int(account_id), sources_sig)
    last_scanned_iso = str(_iso_dt(last_scanned) or "")
    now_mono = time.monotonic()

    wait_ev: threading.Event | None = None
    own_ev: threading.Event | None = None
    need_approx_sql = False
    with _account_media_count_lock:
        hit = _account_media_count_cache.get(cache_key)
        if hit is not None:
            hit_ts, hit_count, hit_total, hit_scanned, hit_is_approx = hit
            age = now_mono - hit_ts
            if is_refreshing and age < _ACCOUNT_MEDIA_COUNT_STALE_REFRESHING_TTL_SEC:
                return hit_count
            if not is_refreshing and not hit_is_approx:
                if hit_total == int(cache_total) and hit_scanned == last_scanned_iso and age < _ACCOUNT_MEDIA_COUNT_STABLE_TTL_SEC:
                    return hit_count
                if age < _ACCOUNT_MEDIA_COUNT_TTL_SEC:
                    return hit_count
        if is_refreshing:
            # M-17: 先释放全局互斥锁再执行 SQL 近似计数，杜绝扫盘期慢 SQL 锁死全部账号预览请求
            need_approx_sql = True
        else:
            existing_ev = _account_media_count_inflight.get(cache_key)
            if existing_ev is not None:
                wait_ev = existing_ev
            else:
                own_ev = threading.Event()
                _account_media_count_inflight[cache_key] = own_ev

    if need_approx_sql:
        approx = _fast_sql_file_count_for_sources(db, account_id=int(account_id), sources=sources)
        with _account_media_count_lock:
            if len(_account_media_count_cache) >= 256:
                _account_media_count_cache.clear()
            _account_media_count_cache[cache_key] = (
                time.monotonic() - (_ACCOUNT_MEDIA_COUNT_TTL_SEC - 15.0),
                approx,
                int(cache_total),
                last_scanned_iso,
                True,
            )
        return approx

    if wait_ev is not None:
        wait_ev.wait(timeout=5.0)
        with _account_media_count_lock:
            hit = _account_media_count_cache.get(cache_key)
            if hit is not None and not hit[4]:
                return hit[1]
        return _fast_sql_file_count_for_sources(db, account_id=int(account_id), sources=sources)

    try:
        # P2-2 (M-21): 单/多 source 统一走 O(1) 内存计数——重叠前缀通过比对前序 source 范围去重，杜绝 PB 级 set OOM
        norm_sources = [
            (
                _facade()._normalize_posix_dir(src.scan_base_path),
                set(src.allowed_exts) if src.allowed_exts else None,
                src,
            )
            for src in sources
        ]
        count = 0
        for idx, (_base_path, _exts, src) in enumerate(norm_sources):
            prev_sources = norm_sources[:idx]
            for fp in _facade().iter_cached_media_items_batched(
                db,
                account_id,
                src.scan_base_path,
                allowed_exts=src.allowed_exts,
            ):
                if _facade().is_staging_path(fp):
                    continue
                if prev_sources:
                    norm_fp = _facade()._normalize_posix_dir(fp)
                    fp_ext = Path(norm_fp).suffix.lower()
                    already_counted = False
                    for p_base, p_exts, _ in prev_sources:
                        in_base = (p_base == "/") or (norm_fp == p_base) or norm_fp.startswith(p_base + "/")
                        if not in_base:
                            continue
                        if p_exts is None or fp_ext in p_exts:
                            already_counted = True
                            break
                    if already_counted:
                        continue
                count += 1

        with _account_media_count_lock:
            if len(_account_media_count_cache) >= 256:
                _account_media_count_cache.clear()
            _account_media_count_cache[cache_key] = (time.monotonic(), count, int(cache_total), last_scanned_iso, False)
        return count
    finally:
        if own_ev is not None:
            with _account_media_count_lock:
                if _account_media_count_inflight.get(cache_key) is own_ev:
                    _account_media_count_inflight.pop(cache_key, None)
            own_ev.set()


def _collect_accounts_cache_diagnostics(
    db: Session,
    *,
    config: dict[str, Any],
    accounts: list[DriveAccount],
    cookie_missing_accounts: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """汇总各网盘账号的目录缓存刷新状态与可生成 STRM 媒体计数。"""
    from app.services import drive_account_lsdir_refresh_status as refresh_status

    agg_rows = db.execute(
        select(
            DriveAccountLsdirCache.account_id,
            func.count(DriveAccountLsdirCache.id),
            func.max(DriveAccountLsdirCache.scanned_at),
        ).group_by(DriveAccountLsdirCache.account_id)
    ).all()
    agg_map: dict[int, tuple[int, Any]] = {
        int(row[0]): (int(row[1] or 0), row[2])
        for row in agg_rows
        if row[0] is not None
    }

    missing_ids = {int(item["account_id"]) for item in cookie_missing_accounts if item.get("account_id")}
    all_active = _facade()._list_active_dl302_accounts(db)
    dl2_drives = _facade()._effective_dl2_strm_drives(config.get("dl2_strm_drives"))
    diagnostics: list[dict[str, Any]] = []

    for account in all_active:
        acc_id = int(account.id)
        drive_type = str(account.drive_type or "")
        supported, unsupported_reason = _facade().account_supports_strm_302(account)
        if acc_id in missing_ids:
            supported = False
        scan_base_paths = _facade().extract_account_media_base_paths(account)
        sources = _facade().list_account_strm_sources(config, account) if supported else []
        cache_total, last_scanned = agg_map.get(acc_id, (0, None))

        rstate = refresh_status.get_status(acc_id) or {}
        r_status = str(rstate.get("status") or "idle")
        r_err = str(rstate.get("last_error") or "").strip() or None

        cache_media_count = _count_account_cached_media_fast(
            db,
            account_id=acc_id,
            sources=sources,
            cache_total=cache_total,
            last_scanned=last_scanned,
            is_refreshing=(r_status in {"queued", "running"}),
        )

        if not supported:
            status = "unsupported_cookie"
            status_message = "缺少网页 Cookie，已跳过生成（不支持 302 直链）"
        elif r_status in {"queued", "running"}:
            status = "refreshing"
            cur_p = str(rstate.get("current_path") or "").strip()
            status_message = f"正在刷新缓存（已扫 {int(rstate.get('scanned_dirs') or 0)} 目录 / {int(rstate.get('cached_items') or 0)} 项{f' · {cur_p}' if cur_p else ''}）"
        elif not scan_base_paths:
            status = "no_scan_path"
            status_message = "未配置默认媒体库 / STRM 目录（仅作 302 播放号，STRM 同步自动跳过）"
        elif not sources:
            status = "no_scan_path"
            status_message = "仅配置了暂存/转存目录（未配置默认媒体库目录，STRM 同步自动跳过）"
        elif r_status == "failed" and cache_media_count == 0:
            status = "refresh_failed"
            status_message = f"上次缓存刷新失败：{r_err or '未知错误'}"
        elif cache_media_count == 0:
            status = "empty_cache"
            status_message = (
                "扫描路径下暂无视频/CAS 缓存，请点击「刷新缓存」"
                if cache_total == 0
                else f"账号共 {cache_total} 条缓存，但扫描路径下未命中视频文件"
            )
        else:
            status = "ready"
            status_message = f"缓存就绪：{cache_media_count} 个可生成媒体文件"

        route_tag = _facade()._drive_route_for(drive_type, dl2_drives=dl2_drives) or ""
        diagnostics.append(
            {
                "account_id": acc_id,
                "account_name": str(account.name or ""),
                "drive_type": drive_type,
                "route_tag": route_tag,
                "supports_302": supported,
                "unsupported_reason": unsupported_reason,
                "scan_base_paths": scan_base_paths,
                "cache_total_entries": cache_total,
                "cache_media_count": cache_media_count,
                "last_scanned_at": _iso_dt(last_scanned),
                "refresh_status": {
                    "status": r_status,
                    "finished_at": rstate.get("finished_at"),
                    "updated_at": rstate.get("updated_at"),
                    "scanned_dirs": int(rstate.get("scanned_dirs") or 0),
                    "cached_items": int(rstate.get("cached_items") or 0),
                    "current_path": str(rstate.get("current_path") or ""),
                    "duration_ms": int(rstate.get("duration_ms") or 0),
                    "last_error": r_err,
                },
                "status": status,
                "status_message": status_message,
            }
        )
    return diagnostics


def _build_planned_tree_for_preview(
    db: Session,
    *,
    config: dict[str, Any],
    accounts: list[DriveAccount],
    prefix_url: str,
) -> tuple[dict[str, str], int]:
    effective_mode = str(config.get("strm_mode") or "auto")
    effective_prefix = prefix_url or "http://<待配置前缀>"
    if effective_mode == "independent":
        tree, _, collisions = _facade().build_independent_strm_tree(db, accounts, effective_prefix, config)
        return tree, int(collisions)
    tree, _ = _facade().build_auto_strm_tree(db, accounts, effective_prefix, config)
    return tree, 0


def _collect_dir_sidecar_flags(target_dir: Path) -> tuple[set[str], bool]:
    """统计指定目录内 NFO / 海报 / MediaInfo 侧车存在情况（返回 stem 集合与目录级海报标志）。"""
    nfo_stems: set[str] = set()
    mediainfo_stems: set[str] = set()
    has_dir_poster = False
    has_dir_nfo = False
    if not target_dir.exists() or not target_dir.is_dir():
        return set(), False
    try:
        for entry in os.scandir(target_dir):
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            low = entry.name.lower()
            if low in {"poster.jpg", "poster.png", "poster.webp", "folder.jpg", "cover.jpg"} or low.endswith("-poster.jpg"):
                has_dir_poster = True
            if low in {"movie.nfo", "tvshow.nfo"}:
                has_dir_nfo = True
            if low.endswith(".nfo"):
                nfo_stems.add(low[:-4])
            if low.endswith("-mediainfo.json"):
                mediainfo_stems.add(low[: -len("-mediainfo.json")])
            elif low.endswith(".mediainfo.json"):
                mediainfo_stems.add(low[: -len(".mediainfo.json")])
    except OSError as exc:
        logger.debug("扫描侧车文件标志跳过 dir=%s err=%s", target_dir, exc)
    # 用特殊前缀编码回传，减少额外对象创建
    flags: set[str] = set()
    if has_dir_nfo:
        flags.add("__DIR_NFO__")
    for s in nfo_stems:
        flags.add(f"nfo:{s}")
    for s in mediainfo_stems:
        flags.add(f"mi:{s}")
    return flags, has_dir_poster


class PreviewBusyError(RuntimeError):
    """重型预览（缓存预期视图 / 关键字搜索）已有请求在执行，拒绝叠加。"""


_preview_heavy_sem = threading.BoundedSemaphore(1)
_PREVIEW_HEAVY_WAIT_SEC = 3.0
_PREVIEW_DIFF_TTL_SEC = 120.0
_preview_diff_lock = threading.Lock()
_preview_diff_running = False
_preview_diff_cache: dict[str, Any] = {"at": 0.0, "summary": None, "prefix": None}


def _invalidate_preview_diff_cache() -> None:
    with _preview_diff_lock:
        _preview_diff_cache["summary"] = None
        _preview_diff_cache["prefix"] = None
        _preview_diff_cache["at"] = 0.0


def _invalidate_strm_derived_caches() -> None:
    """STRM 文件或目录缓存变化时丢弃派生缓存（预览差异统计、前缀审计、账号媒体计数）。"""
    _invalidate_preview_diff_cache()
    _facade().invalidate_strm_prefix_audit_cache()
    _invalidate_account_media_count_cache()


def _compute_diff_summary(
    planned_tree: dict[str, str],
    disk_strm_map: dict[str, dict[str, Any]],
    *,
    collisions: int,
    disk_scan_truncated: bool,
) -> dict[str, Any]:
    planned_keys = set(planned_tree.keys())
    disk_keys = set(disk_strm_map.keys())
    matched_count = 0
    pending_update_count = 0
    for k in planned_keys & disk_keys:
        if disk_strm_map[k]["url"] == planned_tree[k]:
            matched_count += 1
        else:
            pending_update_count += 1
    pending_add_count = len(planned_keys - disk_keys)
    disk_only_count = len(disk_keys - planned_keys)
    return {
        "planned_total": len(planned_tree),
        "disk_total": len(disk_strm_map),
        "matched_count": matched_count,
        "pending_add_count": pending_add_count,
        "pending_update_count": pending_update_count,
        "disk_only_count": disk_only_count,
        "collisions": collisions,
        "in_sync": pending_add_count == 0 and pending_update_count == 0 and disk_only_count == 0,
        "disk_scan_truncated": disk_scan_truncated,
    }


def _preview_diff_worker(derived_prefix: str) -> None:
    """后台单飞计算整库差异统计：短会话查完 DB 立即释放连接，再执行磁盘扫描。"""
    global _preview_diff_running
    from app.db.session import SessionLocal

    acquired = _preview_heavy_sem.acquire(blocking=False)
    try:
        if not acquired:
            return
        with SessionLocal() as short_db:
            config = _facade().load_effective_strm_config(short_db)
            accounts = _facade().list_strm_source_accounts(short_db)
            planned_tree, collisions = _build_planned_tree_for_preview(
                short_db, config=config, accounts=accounts, prefix_url=derived_prefix
            )
        root = Path(str(config.get("strm_root_dir") or "/strm"))
        disk_strm_map, truncated = _scan_disk_strm_index(root)
        summary = _compute_diff_summary(
            planned_tree, disk_strm_map, collisions=collisions, disk_scan_truncated=truncated
        )
        with _preview_diff_lock:
            _preview_diff_cache["summary"] = summary
            _preview_diff_cache["prefix"] = derived_prefix
            _preview_diff_cache["at"] = time.monotonic()
    except Exception:
        logger.warning("STRM 预览差异统计后台计算失败", exc_info=True)
    finally:
        if acquired:
            _preview_heavy_sem.release()
        with _preview_diff_lock:
            _preview_diff_running = False


def _reset_preview_diff_running() -> None:
    global _preview_diff_running
    with _preview_diff_lock:
        _preview_diff_running = False


def _get_preview_diff_summary(
    derived_prefix: str, *, spawn_bg: bool = True
) -> tuple[dict[str, Any] | None, bool]:
    """返回 (缓存的差异统计或 None, 是否正在后台计算)；缓存缺失/过期且允许后台计算时触发单飞线程。"""
    global _preview_diff_running
    should_submit = False
    with _preview_diff_lock:
        summary = _preview_diff_cache.get("summary")
        fresh = (
            summary is not None
            and _preview_diff_cache.get("prefix") == derived_prefix
            and (time.monotonic() - float(_preview_diff_cache.get("at") or 0.0)) < _PREVIEW_DIFF_TTL_SEC
        )
        if fresh:
            return summary, False
        if spawn_bg and not _preview_diff_running:
            _preview_diff_running = True
            should_submit = True
        running_now = bool(_preview_diff_running)

    if should_submit:
        try:
            from app.services.background_jobs import background_job_manager

            background_job_manager.submit(
                "strm_preview_bg",
                lambda _ctx: _preview_diff_worker(derived_prefix),
                name="STRM 预览差异统计",
                dedup_key="strm_preview_diff",
                on_duplicate="return_existing",
                max_concurrency=1,
                on_cancel=_reset_preview_diff_running,
                stoppable=False,
            )
        except Exception as exc:
            _reset_preview_diff_running()
            logger.debug("submit strm_preview_bg job skipped: %s", exc)
        with _preview_diff_lock:
            return _preview_diff_cache.get("summary"), bool(_preview_diff_running)
    return summary, running_now


def preview_strm_directory(
    db: Session | None,
    *,
    request: Request | None = None,
    dir_path: str = "",
    view: str = "disk",
    q: str = "",
    limit: int = 100,
    accounts_only: bool = False,
) -> dict[str, Any]:
    """只读预览 STRM 目录结构（支持磁盘实有逐层 / 缓存预期 Dry-Run 双视图）与各账号目录缓存刷新诊断。

    - db 为 None 时（HTTP 路由）内部开短会话并在磁盘遍历前归还连接池；
    - accounts_only=True（v2.56.1 方案 A）：仅返回配置快照与各网盘目录缓存状态，跳过磁盘遍历与后台全库差异统计，毫秒返回；
    - 默认磁盘视图且无关键字：仅扫描当前 dir_path 单层（O(当前层条目)），整库差异统计走后台单飞缓存；
    - 缓存预期视图 / 关键字搜索：由信号量限流最多 1 并发（其余抛 PreviewBusyError）。
    """
    rel_dir = _normalize_preview_rel_path(dir_path)
    eff_view = "planned" if str(view or "").strip().lower() == "planned" else "disk"
    keyword = str(q or "").strip().lower()

    own_session = db is None
    if own_session:
        from app.db.session import SessionLocal

        db = SessionLocal()
    try:
        if accounts_only or (eff_view == "disk" and not keyword):
            return _preview_strm_directory_light(
                db,
                request=request,
                rel_dir=rel_dir,
                limit=limit,
                release_db=own_session,
                accounts_only=bool(accounts_only),
            )
        if not _preview_heavy_sem.acquire(timeout=_PREVIEW_HEAVY_WAIT_SEC):
            raise PreviewBusyError("STRM 全量预览正在计算中，请稍后再试（或返回默认的磁盘视图逐层浏览）")
        try:
            return _preview_strm_directory_full(
                db,
                request=request,
                dir_path=dir_path,
                view=view,
                q=q,
                limit=limit,
                release_db=own_session,
            )
        finally:
            _preview_heavy_sem.release()
    finally:
        if own_session:
            db.close()


def _preview_strm_directory_light(
    db: Session,
    *,
    request: Request | None,
    rel_dir: str,
    limit: int,
    release_db: bool,
    accounts_only: bool = False,
) -> dict[str, Any]:
    """默认磁盘视图：短会话读配置与账号缓存诊断，随后立即释放连接，仅列举当前一层目录。"""
    from app.core.net_safety import is_path_within, validate_strm_root_path

    eff_limit = max(10, min(500, int(limit or 100)))
    config = _facade().load_effective_strm_config(db)
    effective_mode = "independent" if str(config.get("strm_mode") or "auto") == "independent" else "auto"
    effective_layout = "flat" if str(config.get("strm_layout") or "account") == "flat" else "account"
    root_dir = str(config.get("strm_root_dir") or "/strm")
    validate_strm_root_path(root_dir)
    root = Path(root_dir)
    configured_prefix = str(config.get("strm_prefix_url") or "").strip().rstrip("/")
    derived_prefix = configured_prefix or str(_facade().derive_request_prefix_url(request) or "").strip().rstrip("/")

    accounts = _facade().list_strm_source_accounts(db)
    cookie_missing_accounts = _facade().list_strm_cookie_missing_accounts(db)
    accounts_cache = _collect_accounts_cache_diagnostics(
        db,
        config=config,
        accounts=accounts,
        cookie_missing_accounts=cookie_missing_accounts,
    )
    if release_db:
        db.close()

    def _prefix_matches(url: str) -> bool:
        if not url or not url.startswith(("http://", "https://")):
            return False
        if not configured_prefix:
            return True
        return url.startswith(f"{configured_prefix}/")

    directories: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    total_files_in_dir = 0
    truncated = False

    if not accounts_only and root.exists() and root.is_dir():
        resolved_root = root.resolve()
        target_dir = (resolved_root / rel_dir).resolve() if rel_dir else resolved_root
        if rel_dir and not is_path_within(target_dir, resolved_root, strict_child=True):
            raise ValueError("指定目录超出已配置的 STRM 根目录范围")
        if target_dir.exists() and target_dir.is_dir():
            sidecar_flags, has_dir_poster = _collect_dir_sidecar_flags(target_dir)
            has_dir_nfo = "__DIR_NFO__" in sidecar_flags

            raw_dirs: list[os.DirEntry] = []
            raw_files: list[os.DirEntry] = []
            try:
                for entry in sorted(os.scandir(target_dir), key=lambda e: e.name.lower()):
                    name = entry.name
                    if not name or name.startswith(".") or name == ".trash":
                        continue
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        raw_dirs.append(entry)
                    elif entry.is_file(follow_symlinks=False):
                        raw_files.append(entry)
            except OSError as exc:
                logger.debug("列举 STRM 目录失败 dir=%s err=%s", target_dir, exc)

            for d_entry in raw_dirs:
                d_rel = f"{rel_dir}/{d_entry.name}" if rel_dir else d_entry.name
                child_cnt = 0
                try:
                    child_cnt = sum(
                        1
                        for sub in os.scandir(d_entry.path)
                        if not sub.name.startswith(".") and sub.name != ".trash"
                    )
                except OSError as exc:
                    logger.debug("统计子目录项数跳过 dir=%s err=%s", d_entry.path, exc)
                directories.append(
                    {
                        "name": d_entry.name,
                        "rel_path": d_rel,
                        "strm_count": 0,
                        "child_count": child_cnt,
                        "pending_add_count": 0,
                        "pending_update_count": 0,
                    }
                )

            raw_files.sort(key=lambda e: (0 if e.name.lower().endswith(".strm") else 1, e.name.lower()))
            total_files_in_dir = len(raw_files)
            truncated = total_files_in_dir > eff_limit
            for f_entry in raw_files[:eff_limit]:
                f_rel = f"{rel_dir}/{f_entry.name}" if rel_dir else f_entry.name
                kind = _classify_preview_file_kind(f_entry.name)
                ext = Path(f_entry.name).suffix.lower()
                try:
                    fst = f_entry.stat(follow_symlinks=False)
                    f_size = int(fst.st_size)
                    f_mtime = _iso_mtime(fst.st_mtime)
                except OSError as exc:
                    logger.debug("读取文件元数据失败 path=%s err=%s", f_entry.path, exc)
                    f_size = None
                    f_mtime = None
                if kind == "strm":
                    try:
                        with open(f_entry.path, "r", encoding="utf-8", errors="replace") as fh:
                            disk_u = fh.readline().strip()
                    except OSError as exc:
                        logger.debug("读取 .strm 首行失败 path=%s err=%s", f_entry.path, exc)
                        disk_u = ""
                    stem_low = Path(f_entry.name).stem.lower()
                    files.append(
                        {
                            "name": f_entry.name,
                            "rel_path": f_rel,
                            "kind": "strm",
                            "size": f_size,
                            "mtime": f_mtime,
                            "url": disk_u,
                            "decoded_url": unquote(disk_u),
                            "planned_url": None,
                            "disk_url": disk_u,
                            "route_tag": _extract_route_tag(disk_u),
                            "prefix_ok": _prefix_matches(disk_u),
                            "sync_state": "unchecked",
                            "previewable": True,
                            "has_nfo": has_dir_nfo or f"nfo:{stem_low}" in sidecar_flags,
                            "has_poster": has_dir_poster,
                            "has_mediainfo": f"mi:{stem_low}" in sidecar_flags,
                        }
                    )
                else:
                    files.append(
                        {
                            "name": f_entry.name,
                            "rel_path": f_rel,
                            "kind": kind,
                            "size": f_size,
                            "mtime": f_mtime,
                            "url": None,
                            "decoded_url": None,
                            "planned_url": None,
                            "disk_url": None,
                            "route_tag": "",
                            "prefix_ok": True,
                            "sync_state": "sidecar",
                            "previewable": ext in _PREVIEW_TEXT_EXTS,
                            "has_nfo": False,
                            "has_poster": False,
                            "has_mediainfo": False,
                        }
                    )

    if accounts_only:
        cached_summary, computing = _get_preview_diff_summary(derived_prefix, spawn_bg=False)
    else:
        cached_summary, computing = _get_preview_diff_summary(derived_prefix, spawn_bg=release_db)
    if cached_summary is not None:
        diff_summary = {**cached_summary, "computed": True, "computing": computing}
    else:
        diff_summary = {
            "planned_total": 0,
            "disk_total": 0,
            "matched_count": 0,
            "pending_add_count": 0,
            "pending_update_count": 0,
            "disk_only_count": 0,
            "collisions": 0,
            "in_sync": False,
            "disk_scan_truncated": False,
            "computed": False,
            "computing": computing,
        }

    return {
        "view": "disk",
        "dir_path": rel_dir,
        "q": "",
        "breadcrumbs": _build_breadcrumbs(rel_dir),
        "config_snapshot": {
            "strm_enabled": bool(config.get("strm_enabled")),
            "strm_mode": effective_mode,
            "strm_layout": effective_layout,
            "strm_root_dir": root_dir,
            "root_exists": root.exists() and root.is_dir(),
            "strm_prefix_url": configured_prefix,
            "effective_prefix_url": derived_prefix,
            "prefix_ready": bool(configured_prefix),
            "dl2_strm_drives": sorted(_facade()._effective_dl2_strm_drives(config.get("dl2_strm_drives"))),
            "strm_source_priority": str(config.get("strm_source_priority") or "video_first"),
            "strm_include_cas_root_dir": bool(config.get("strm_include_cas_root_dir")),
        },
        "diff_summary": diff_summary,
        "accounts_cache": accounts_cache,
        "directories": directories,
        "files": files,
        "total_files_in_dir": total_files_in_dir,
        "truncated": truncated,
    }


def _preview_strm_directory_full(
    db: Session,
    *,
    request: Request | None = None,
    dir_path: str = "",
    view: str = "disk",
    q: str = "",
    limit: int = 100,
    release_db: bool = False,
) -> dict[str, Any]:
    """整库视图（缓存预期 / 关键字搜索）：先完成全部 DB 读取并归还连接，再执行磁盘扫描。"""
    from app.core.net_safety import is_path_within, validate_strm_root_path

    rel_dir = _normalize_preview_rel_path(dir_path)
    eff_view = "planned" if str(view or "").strip().lower() == "planned" else "disk"
    keyword = str(q or "").strip().lower()
    eff_limit = max(10, min(500, int(limit or 100)))

    config = _facade().load_effective_strm_config(db)
    effective_mode = "independent" if str(config.get("strm_mode") or "auto") == "independent" else "auto"
    effective_layout = "flat" if str(config.get("strm_layout") or "account") == "flat" else "account"
    root_dir = str(config.get("strm_root_dir") or "/strm")
    validate_strm_root_path(root_dir)
    root = Path(root_dir)
    configured_prefix = str(config.get("strm_prefix_url") or "").strip().rstrip("/")
    derived_prefix = configured_prefix or str(_facade().derive_request_prefix_url(request) or "").strip().rstrip("/")

    accounts = _facade().list_strm_source_accounts(db)
    cookie_missing_accounts = _facade().list_strm_cookie_missing_accounts(db)
    planned_tree, collisions = _build_planned_tree_for_preview(
        db,
        config=config,
        accounts=accounts,
        prefix_url=derived_prefix,
    )
    accounts_cache = _collect_accounts_cache_diagnostics(
        db,
        config=config,
        accounts=accounts,
        cookie_missing_accounts=cookie_missing_accounts,
    )
    if release_db:
        db.close()

    disk_strm_map, disk_scan_truncated = _scan_disk_strm_index(root)

    full_diff = _compute_diff_summary(
        planned_tree,
        disk_strm_map,
        collisions=collisions,
        disk_scan_truncated=disk_scan_truncated,
    )
    with _preview_diff_lock:
        _preview_diff_cache["summary"] = full_diff
        _preview_diff_cache["prefix"] = derived_prefix
        _preview_diff_cache["at"] = time.monotonic()

    directories: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    total_files_in_dir = 0
    truncated = False

    def _sync_state_for_strm(rel: str) -> tuple[str, str | None, str | None]:
        planned_u = planned_tree.get(rel)
        disk_info = disk_strm_map.get(rel)
        disk_u = disk_info["url"] if disk_info else None
        if planned_u is not None and disk_u is not None:
            return ("matched" if planned_u == disk_u else "pending_update"), planned_u, disk_u
        if planned_u is not None:
            return "pending_add", planned_u, None
        return "disk_only", None, disk_u

    def _prefix_matches(url: str) -> bool:
        if not url or not url.startswith(("http://", "https://")):
            return False
        if not configured_prefix:
            return True
        return url.startswith(f"{configured_prefix}/")

    if eff_view == "planned":
        if keyword:
            matched_items = [
                (rel, url)
                for rel, url in sorted(planned_tree.items())
                if keyword in rel.lower() or keyword in unquote(url).lower()
            ]
            total_files_in_dir = len(matched_items)
            truncated = total_files_in_dir > eff_limit
            for rel, planned_u in matched_items[:eff_limit]:
                state, _, disk_u = _sync_state_for_strm(rel)
                files.append(
                    {
                        "name": PurePosixPath(rel).name,
                        "rel_path": rel,
                        "kind": "strm",
                        "size": disk_strm_map[rel]["size"] if rel in disk_strm_map else None,
                        "mtime": _iso_mtime(disk_strm_map[rel]["mtime"]) if rel in disk_strm_map else None,
                        "url": planned_u,
                        "decoded_url": unquote(planned_u),
                        "planned_url": planned_u,
                        "disk_url": disk_u,
                        "route_tag": _extract_route_tag(planned_u),
                        "prefix_ok": _prefix_matches(planned_u),
                        "sync_state": state,
                        "previewable": rel in disk_strm_map,
                        "has_nfo": False,
                        "has_poster": False,
                        "has_mediainfo": False,
                    }
                )
        else:
            dir_stats: dict[str, dict[str, int]] = {}
            prefix_filter = f"{rel_dir}/" if rel_dir else ""
            direct_files: list[tuple[str, str]] = []
            for rel, planned_u in sorted(planned_tree.items()):
                if prefix_filter:
                    if not rel.startswith(prefix_filter):
                        continue
                    rest = rel[len(prefix_filter) :]
                else:
                    rest = rel
                if "/" in rest:
                    child_dir = rest.split("/", 1)[0]
                    st = dir_stats.setdefault(
                        child_dir,
                        {"strm_count": 0, "pending_add_count": 0, "pending_update_count": 0},
                    )
                    st["strm_count"] += 1
                    state, _, _ = _sync_state_for_strm(rel)
                    if state == "pending_add":
                        st["pending_add_count"] += 1
                    elif state == "pending_update":
                        st["pending_update_count"] += 1
                else:
                    direct_files.append((rel, planned_u))

            for dname in sorted(dir_stats.keys()):
                d_rel = f"{rel_dir}/{dname}" if rel_dir else dname
                st = dir_stats[dname]
                directories.append(
                    {
                        "name": dname,
                        "rel_path": d_rel,
                        "strm_count": st["strm_count"],
                        "child_count": st["strm_count"],
                        "pending_add_count": st["pending_add_count"],
                        "pending_update_count": st["pending_update_count"],
                    }
                )

            total_files_in_dir = len(direct_files)
            truncated = total_files_in_dir > eff_limit
            for rel, planned_u in direct_files[:eff_limit]:
                state, _, disk_u = _sync_state_for_strm(rel)
                files.append(
                    {
                        "name": PurePosixPath(rel).name,
                        "rel_path": rel,
                        "kind": "strm",
                        "size": disk_strm_map[rel]["size"] if rel in disk_strm_map else None,
                        "mtime": _iso_mtime(disk_strm_map[rel]["mtime"]) if rel in disk_strm_map else None,
                        "url": planned_u,
                        "decoded_url": unquote(planned_u),
                        "planned_url": planned_u,
                        "disk_url": disk_u,
                        "route_tag": _extract_route_tag(planned_u),
                        "prefix_ok": _prefix_matches(planned_u),
                        "sync_state": state,
                        "previewable": rel in disk_strm_map,
                        "has_nfo": False,
                        "has_poster": False,
                        "has_mediainfo": False,
                    }
                )
    else:
        # disk 视图
        if keyword:
            matched_disk = [
                (rel, info)
                for rel, info in sorted(disk_strm_map.items())
                if keyword in rel.lower() or keyword in unquote(info["url"]).lower()
            ]
            total_files_in_dir = len(matched_disk)
            truncated = total_files_in_dir > eff_limit
            for rel, info in matched_disk[:eff_limit]:
                state, planned_u, disk_u = _sync_state_for_strm(rel)
                url_val = disk_u or ""
                files.append(
                    {
                        "name": PurePosixPath(rel).name,
                        "rel_path": rel,
                        "kind": "strm",
                        "size": info["size"],
                        "mtime": _iso_mtime(info["mtime"]),
                        "url": url_val,
                        "decoded_url": unquote(url_val),
                        "planned_url": planned_u,
                        "disk_url": url_val,
                        "route_tag": _extract_route_tag(url_val),
                        "prefix_ok": _prefix_matches(url_val),
                        "sync_state": state,
                        "previewable": True,
                        "has_nfo": False,
                        "has_poster": False,
                        "has_mediainfo": False,
                    }
                )
        elif root.exists() and root.is_dir():
            resolved_root = root.resolve()
            target_dir = (resolved_root / rel_dir).resolve() if rel_dir else resolved_root
            if rel_dir and not is_path_within(target_dir, resolved_root, strict_child=True):
                raise ValueError("指定目录超出已配置的 STRM 根目录范围")
            if target_dir.exists() and target_dir.is_dir():
                # 预统计当前目录下各直接子目录包含的 .strm 及待变更数
                prefix_filter = f"{rel_dir}/" if rel_dir else ""
                sub_strm_counts: dict[str, dict[str, int]] = {}
                for rel in disk_strm_map:
                    if prefix_filter:
                        if not rel.startswith(prefix_filter):
                            continue
                        rest = rel[len(prefix_filter) :]
                    else:
                        rest = rel
                    if "/" in rest:
                        dname = rest.split("/", 1)[0]
                        st = sub_strm_counts.setdefault(
                            dname,
                            {"strm_count": 0, "pending_add_count": 0, "pending_update_count": 0},
                        )
                        st["strm_count"] += 1
                        state, _, _ = _sync_state_for_strm(rel)
                        if state == "pending_update":
                            st["pending_update_count"] += 1
                for rel in planned_tree:
                    if rel in disk_strm_map:
                        continue
                    if prefix_filter:
                        if not rel.startswith(prefix_filter):
                            continue
                        rest = rel[len(prefix_filter) :]
                    else:
                        rest = rel
                    if "/" in rest:
                        dname = rest.split("/", 1)[0]
                        st = sub_strm_counts.setdefault(
                            dname,
                            {"strm_count": 0, "pending_add_count": 0, "pending_update_count": 0},
                        )
                        st["pending_add_count"] += 1

                sidecar_flags, has_dir_poster = _collect_dir_sidecar_flags(target_dir)
                has_dir_nfo = "__DIR_NFO__" in sidecar_flags

                raw_dirs: list[os.DirEntry] = []
                raw_files: list[os.DirEntry] = []
                try:
                    for entry in sorted(os.scandir(target_dir), key=lambda e: e.name.lower()):
                        name = entry.name
                        if not name or name.startswith(".") or name == ".trash":
                            continue
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            raw_dirs.append(entry)
                        elif entry.is_file(follow_symlinks=False):
                            raw_files.append(entry)
                except OSError as exc:
                    logger.debug("列举 STRM 目录失败 dir=%s err=%s", target_dir, exc)

                for d_entry in raw_dirs:
                    d_rel = f"{rel_dir}/{d_entry.name}" if rel_dir else d_entry.name
                    st_info = sub_strm_counts.get(d_entry.name) or {}
                    child_cnt = 0
                    try:
                        child_cnt = sum(
                            1
                            for sub in os.scandir(d_entry.path)
                            if not sub.name.startswith(".") and sub.name != ".trash"
                        )
                    except OSError as exc:
                        logger.debug("统计子目录项数跳过 dir=%s err=%s", d_entry.path, exc)
                    directories.append(
                        {
                            "name": d_entry.name,
                            "rel_path": d_rel,
                            "strm_count": int(st_info.get("strm_count") or 0),
                            "child_count": child_cnt,
                            "pending_add_count": int(st_info.get("pending_add_count") or 0),
                            "pending_update_count": int(st_info.get("pending_update_count") or 0),
                        }
                    )

                # .strm 文件优先展示，其余侧车按名称排序
                raw_files.sort(key=lambda e: (0 if e.name.lower().endswith(".strm") else 1, e.name.lower()))
                total_files_in_dir = len(raw_files)
                truncated = total_files_in_dir > eff_limit
                for f_entry in raw_files[:eff_limit]:
                    f_rel = f"{rel_dir}/{f_entry.name}" if rel_dir else f_entry.name
                    kind = _classify_preview_file_kind(f_entry.name)
                    ext = Path(f_entry.name).suffix.lower()
                    try:
                        fst = f_entry.stat(follow_symlinks=False)
                        f_size = int(fst.st_size)
                        f_mtime = _iso_mtime(fst.st_mtime)
                    except OSError as exc:
                        logger.debug("读取文件元数据失败 path=%s err=%s", f_entry.path, exc)
                        f_size = None
                        f_mtime = None
                    if kind == "strm":
                        state, planned_u, disk_u = _sync_state_for_strm(f_rel)
                        if disk_u is None:
                            try:
                                raw_t = Path(f_entry.path).read_text(encoding="utf-8", errors="replace")
                                disk_u = (raw_t.splitlines() or [""])[0].strip()
                            except OSError as exc:
                                logger.debug("读取 .strm 首行失败 path=%s err=%s", f_entry.path, exc)
                                disk_u = ""
                        stem_low = Path(f_entry.name).stem.lower()
                        files.append(
                            {
                                "name": f_entry.name,
                                "rel_path": f_rel,
                                "kind": "strm",
                                "size": f_size,
                                "mtime": f_mtime,
                                "url": disk_u,
                                "decoded_url": unquote(disk_u),
                                "planned_url": planned_u,
                                "disk_url": disk_u,
                                "route_tag": _extract_route_tag(disk_u),
                                "prefix_ok": _prefix_matches(disk_u),
                                "sync_state": state,
                                "previewable": True,
                                "has_nfo": has_dir_nfo or f"nfo:{stem_low}" in sidecar_flags,
                                "has_poster": has_dir_poster,
                                "has_mediainfo": f"mi:{stem_low}" in sidecar_flags,
                            }
                        )
                    else:
                        files.append(
                            {
                                "name": f_entry.name,
                                "rel_path": f_rel,
                                "kind": kind,
                                "size": f_size,
                                "mtime": f_mtime,
                                "url": None,
                                "decoded_url": None,
                                "planned_url": None,
                                "disk_url": None,
                                "route_tag": "",
                                "prefix_ok": True,
                                "sync_state": "sidecar",
                                "previewable": ext in _PREVIEW_TEXT_EXTS,
                                "has_nfo": False,
                                "has_poster": False,
                                "has_mediainfo": False,
                            }
                        )

    return {
        "view": eff_view,
        "dir_path": rel_dir,
        "q": str(q or "").strip(),
        "breadcrumbs": _build_breadcrumbs(rel_dir),
        "config_snapshot": {
            "strm_enabled": bool(config.get("strm_enabled")),
            "strm_mode": effective_mode,
            "strm_layout": effective_layout,
            "strm_root_dir": root_dir,
            "root_exists": root.exists() and root.is_dir(),
            "strm_prefix_url": configured_prefix,
            "effective_prefix_url": derived_prefix,
            "prefix_ready": bool(configured_prefix),
            "dl2_strm_drives": sorted(_facade()._effective_dl2_strm_drives(config.get("dl2_strm_drives"))),
            "strm_source_priority": str(config.get("strm_source_priority") or "video_first"),
            "strm_include_cas_root_dir": bool(config.get("strm_include_cas_root_dir")),
        },
        "diff_summary": {**full_diff, "computed": True, "computing": False},
        "accounts_cache": accounts_cache,
        "directories": directories,
        "files": files,
        "total_files_in_dir": total_files_in_dir,
        "truncated": truncated,
    }


def _resolve_single_planned_strm_url(
    db: Session,
    *,
    config: dict[str, Any],
    accounts: list[DriveAccount],
    prefix_url: str,
    clean_rel: str,
) -> str | None:
    """P2-2 (M-21): 单文件 O(1) 反推预期 STRM 播放地址，替代全库建树避免 PB 级 OOM 与慢查询。"""
    if not accounts or not clean_rel:
        return None
    target_stem = PurePosixPath(clean_rel).stem
    if not target_stem:
        return None
    account_ids = [int(a.id) for a in accounts if getattr(a, "id", None) is not None]
    if not account_ids:
        return None

    escaped_stem = (
        target_stem.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    rows = db.execute(
        select(
            DriveAccountLsdirCache.account_id,
            DriveAccountLsdirCache.full_path,
            DriveAccountLsdirCache.fid,
            DriveAccountLsdirCache.pick_code,
            DriveAccountLsdirCache.size,
        )
        .where(
            DriveAccountLsdirCache.account_id.in_(account_ids),
            DriveAccountLsdirCache.is_dir.is_(False),
            DriveAccountLsdirCache.name.like(f"{escaped_stem}.%", escape="\\"),
        )
        .limit(200)
    ).all()
    if not rows:
        return None

    rows_by_acc: dict[int, list[tuple[str, str | None, str | None, int]]] = {}
    for aid, fpath, raw_fid, raw_pc, raw_size in rows:
        if aid is None or not fpath:
            continue
        rows_by_acc.setdefault(int(aid), []).append(
            (str(fpath), str(raw_fid) if raw_fid else None, str(raw_pc) if raw_pc else None, int(raw_size or 0))
        )

    fac = _facade()
    effective_mode = str(config.get("strm_mode") or "auto")
    effective_prefix = prefix_url or "http://<待配置前缀>"
    cas_root_dir = str(config.get("cas_root_dir") or "").strip()
    url_token = str(config.get("dl2_url_token") or "").strip()
    embed_fid_anchor = bool(config.get("strm_embed_fid_anchor", True))
    layout = str(config.get("strm_layout") or "account")
    dl2_drives = fac._effective_dl2_strm_drives(config.get("dl2_strm_drives"))

    for account in accounts:
        aid = int(account.id)
        cand_rows = rows_by_acc.get(aid)
        if not cand_rows:
            continue
        output_subdir = fac.extract_dl302_strm_output_subdir(account)
        sources = fac.list_account_strm_sources(config, account, include_staging=False)
        if not sources:
            continue
        drive_route = ""
        if effective_mode == "independent":
            drive_route = fac._drive_route_for(str(account.drive_type or ""), dl2_drives=dl2_drives)
            if not drive_route:
                continue
        account_dir = fac._sanitize_path_segment(str(account.name or "").strip() or f"account-{aid}")
        for source in sources:
            for raw_full_path, raw_fid, raw_pc, raw_size in cand_rows:
                if fac._is_internal_legacy_casx_path(raw_full_path):
                    continue
                if fac.is_staging_path(raw_full_path):
                    continue
                if not fac._is_allowed_media_file_path(raw_full_path, source.allowed_exts):
                    continue
                full_path = fac._normalize_relative_media_path(raw_full_path)
                relative_path = fac._to_relative_media_path(full_path, source.scan_base_path)
                output_relative_path = fac._normalize_strm_output_relative_path(relative_path)
                if not relative_path or not output_relative_path:
                    continue
                is_cas = full_path.lower().endswith(".cas")
                if is_cas and not fac._is_cas_file_playable_locally(
                    full_path, relative_path, cas_root_dir
                ):
                    continue
                strm_rel = fac._media_path_to_strm_relative_path(output_relative_path)
                scoped_rel = fac._join_relative_output(output_subdir, strm_rel) if output_subdir else strm_rel
                if effective_mode == "independent" and layout != "flat":
                    output_key = fac._join_relative_output(account_dir, scoped_rel)
                else:
                    output_key = scoped_rel
                if output_key != clean_rel:
                    continue
                url_path = full_path if source.use_full_path_for_url else relative_path
                if effective_mode == "independent":
                    planned = fac._append_dl2_url_token(
                        fac.render_account_strm_url(
                            effective_prefix,
                            str(account.drive_type),
                            str(account.name),
                            url_path,
                            dl2_drives=dl2_drives,
                        ),
                        url_token,
                    )
                    if embed_fid_anchor and not is_cas:
                        planned = fac._append_strm_anchor_params(
                            planned,
                            drive_type=str(account.drive_type),
                            fid=raw_fid,
                            pick_code=raw_pc,
                            account_id=aid,
                            file_size=raw_size,
                            url_token=url_token,
                        )
                    return planned
                return fac._append_dl2_url_token(
                    fac.render_auto_strm_url(effective_prefix, url_path),
                    url_token,
                )
    return None


def preview_strm_file(
    db: Session | None,
    *,
    request: Request | None = None,
    rel_path: str,
) -> dict[str, Any]:
    """只读查看 STRM 目录下单个文本文件（.strm / .nfo / -mediainfo.json / 字幕）详情与伴随侧车。"""
    from app.core.errors import bad_request, not_found
    from app.core.net_safety import is_path_within, validate_strm_root_path
    from app.db.session import SessionLocal

    try:
        clean_rel = _normalize_preview_rel_path(rel_path)
    except ValueError as exc:
        raise bad_request("STRM_ROOT_OUT_OF_BOUNDS", str(exc)) from exc
    if not clean_rel:
        raise bad_request("STRM_ROOT_OUT_OF_BOUNDS", "请指定有效的文件相对路径")

    if db is not None:
        config = _facade().load_effective_strm_config(db)
    else:
        with SessionLocal() as short_db:
            config = _facade().load_effective_strm_config(short_db)
    root_dir = str(config.get("strm_root_dir") or "/strm")
    try:
        validate_strm_root_path(root_dir)
    except ValueError as exc:
        raise bad_request("STRM_ROOT_OUT_OF_BOUNDS", str(exc)) from exc
    root = Path(root_dir).resolve()
    rel_parts = [p for p in clean_rel.split("/") if p]
    if any(p.startswith(".") for p in rel_parts):
        raise bad_request("STRM_PREVIEW_UNSUPPORTED_FILE", "隐藏文件或隐藏目录不支持在线预览")
    raw_target = root.joinpath(*rel_parts)
    # 须在 resolve() 之前检查路径及其父级是否包含符号链接，防止软链逃逸或死代码判断
    probe_cur = root
    for seg in rel_parts:
        probe_cur = probe_cur / seg
        if probe_cur.is_symlink():
            raise bad_request("STRM_ROOT_OUT_OF_BOUNDS", "不允许预览符号链接路径")
    target = raw_target.resolve()
    if not is_path_within(target, root, strict_child=True):
        raise bad_request("STRM_ROOT_OUT_OF_BOUNDS", "指定文件超出已配置的 STRM 根目录范围")
    if not target.exists() or not target.is_file():
        raise not_found("STRM_PREVIEW_FILE_NOT_FOUND", f"文件不存在：{clean_rel}")

    ext = target.suffix.lower()
    if not _is_allowed_preview_text_file(target):
        raise bad_request("STRM_PREVIEW_UNSUPPORTED_FILE", f"不支持预览该类型文件（{ext or '无后缀'}）")

    st = target.stat()
    with target.open("rb") as fh:
        raw_bytes = fh.read(_PREVIEW_MAX_FILE_BYTES)
    truncated = st.st_size > _PREVIEW_MAX_FILE_BYTES
    content = raw_bytes.decode("utf-8", errors="replace")

    configured_prefix = str(config.get("strm_prefix_url") or "").strip().rstrip("/")
    derived_prefix = configured_prefix or str(_facade().derive_request_prefix_url(request) or "").strip().rstrip("/")

    strm_url: str | None = None
    decoded_url: str | None = None
    route_tag = ""
    prefix_ok = True
    planned_url: str | None = None
    sync_state = "sidecar"

    if ext == ".strm":
        first_line = (content.splitlines() or [""])[0].strip()
        strm_url = first_line
        decoded_url = unquote(first_line)
        route_tag = _extract_route_tag(first_line)
        prefix_ok = bool(first_line.startswith(("http://", "https://"))) and (
            not configured_prefix or first_line.startswith(f"{configured_prefix}/")
        )
        if db is not None:
            accounts = _facade().list_strm_source_accounts(db)
            planned_url = _resolve_single_planned_strm_url(
                db,
                config=config,
                accounts=accounts,
                prefix_url=derived_prefix,
                clean_rel=clean_rel,
            )
        else:
            with SessionLocal() as short_db:
                accounts = _facade().list_strm_source_accounts(short_db)
                planned_url = _resolve_single_planned_strm_url(
                    short_db,
                    config=config,
                    accounts=accounts,
                    prefix_url=derived_prefix,
                    clean_rel=clean_rel,
                )
        if planned_url is None:
            sync_state = "disk_only"
        elif planned_url == first_line:
            sync_state = "matched"
        else:
            sync_state = "pending_update"

    siblings: list[dict[str, Any]] = []
    parent_rel = str(PurePosixPath(clean_rel).parent)
    if parent_rel == ".":
        parent_rel = ""
    try:
        for entry in sorted(os.scandir(target.parent), key=lambda e: e.name.lower()):
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            sib_rel = f"{parent_rel}/{entry.name}" if parent_rel else entry.name
            sib_ext = Path(entry.name).suffix.lower()
            try:
                sib_size = int(entry.stat(follow_symlinks=False).st_size)
            except OSError as exc:
                logger.debug("读取侧车文件大小失败 path=%s err=%s", entry.path, exc)
                sib_size = None
            siblings.append(
                {
                    "name": entry.name,
                    "rel_path": sib_rel,
                    "kind": _classify_preview_file_kind(entry.name),
                    "size": sib_size,
                    "previewable": sib_ext in _PREVIEW_TEXT_EXTS,
                    "is_current": sib_rel == clean_rel,
                }
            )
            if len(siblings) >= 40:
                break
    except OSError as exc:
        logger.debug("列举同目录侧车文件失败 dir=%s err=%s", target.parent, exc)

    return {
        "rel_path": clean_rel,
        "name": target.name,
        "kind": _classify_preview_file_kind(target.name),
        "ext": ext,
        "size": int(st.st_size),
        "mtime": _iso_mtime(st.st_mtime),
        "truncated": truncated,
        "content": content,
        "strm_url": strm_url,
        "decoded_url": decoded_url,
        "route_tag": route_tag,
        "configured_prefix": configured_prefix,
        "prefix_ok": prefix_ok,
        "planned_url": planned_url,
        "sync_state": sync_state,
        "siblings": siblings,
    }
