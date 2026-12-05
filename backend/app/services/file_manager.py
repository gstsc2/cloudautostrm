"""v2.39.12: 统一「文件管理」中心服务（8 大网盘 + 授权本地媒体目录统一浏览 + 零风控两层搜索 + 缓存防幽灵自愈）。"""

from __future__ import annotations

from datetime import datetime, timezone
import fnmatch
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import validate_local_organize_path
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_source import MonitorSource
from app.services.account_resolver import resolve_write_adapter
from app.services.account_write_coordinator import (
    acquire_account_write,
    find_overlapping_active_writes,
    get_write_epoch,
    normalize_account_key,
    paths_overlap,
)
from app.services.dl302_strm import load_effective_strm_config
from app.services.drive_accounts import utc_naive_now
from app.services.media_sync_hooks import resolve_strm_root_dir, sync_after_storage_mutation
from app.services.drive_browse import (
    _bool_is_dir,
    _pick_children_count,
    _pick_fid,
    _pick_name,
    _pick_size,
)
from app.services.monitor_organize import applier
from app.services.organize_records import invalidate_lsdir_cache_for_paths

logger = logging.getLogger(__name__)

# 云端实时搜索冷却（防频繁触发网盘风控/验证码）：同账号 5 秒冷却，带线程锁与容量上限
_CLOUD_SEARCH_COOLDOWN_SEC = 5.0
_CLOUD_SEARCH_LOCK = threading.RLock()
_LAST_CLOUD_SEARCH_AT: dict[int, float] = {}
_MAX_CLOUD_SEARCH_ENTRIES = 512

# 第十区 B-6：分区差异化软 TTL（高频变动区 2 分钟 / 常规区 10 分钟 / 媒体库冷区 30 分钟）
_HOT_ZONE_SOFT_TTL_SEC = 120
_NORMAL_ZONE_SOFT_TTL_SEC = 600
_COLD_ZONE_SOFT_TTL_SEC = 1800
_DEFAULT_HOT_PREFIXES = ("/离线下载", "/转存", "/转存目录", "/inbox", "/downloads", "/来自：分享")
_DEFAULT_COLD_PREFIXES = ("/媒体库", "/影视", "/电影", "/电视剧", "/剧集", "/综艺", "/动漫", "/纪录片", "/media", "/library")


def _compute_cache_age_seconds(dt: datetime | None) -> int | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt_utc = dt.replace(tzinfo=timezone.utc)
    else:
        dt_utc = dt.astimezone(timezone.utc)
    delta = (datetime.now(timezone.utc) - dt_utc).total_seconds()
    return max(0, int(delta))


def classify_cache_zone(db: Session, acc: DriveAccount, dir_path: str) -> tuple[str, int]:
    """判定指定云盘路径属于高频变动区(hot) / 冷存储媒体库(cold) / 常规区(normal)及软 TTL。"""
    norm = _norm_cloud_path(dir_path)
    cfg: dict[str, Any] = {}
    try:
        raw_cfg = acc.config_json
        if raw_cfg:
            parsed = json.loads(raw_cfg)
            if isinstance(parsed, dict):
                cfg = parsed
    except (ValueError, TypeError) as exc:
        logger.debug("file_manager classify_cache_zone ignore invalid config_json acc=%s: %s", acc.id, exc)

    hot_roots: list[str] = []
    cold_roots: list[str] = []
    for k in ("default_transfer_dir", "transfer_dir", "offline_dir"):
        val = str(cfg.get(k) or "").strip()
        if val and val != "/":
            hot_roots.append(_norm_cloud_path(val))
    for k in ("default_library_root", "library_root", "static_lsdir_cache_path"):
        val = str(cfg.get(k) or "").strip()
        if val and val != "/":
            cold_roots.append(_norm_cloud_path(val))

    try:
        mon_rows = (
            db.execute(
                select(MonitorSource.dir_path).where(
                    MonitorSource.enabled.is_(True),
                    MonitorSource.account_name == str(acc.name or ""),
                )
            )
            .scalars()
            .all()
        )
        for mp in mon_rows:
            p = str(mp or "").strip()
            if p and p != "/":
                hot_roots.append(_norm_cloud_path(p))
    except Exception as exc:
        logger.debug("file_manager classify_cache_zone query monitor_sources skipped: %s", exc)

    def _matches_any(roots: list[str] | tuple[str, ...]) -> bool:
        norm_l = norm.lower()
        for r in roots:
            rl = r.lower().rstrip("/")
            if not rl:
                continue
            if norm_l == rl or norm_l.startswith(rl + "/"):
                return True
        return False

    if _matches_any(hot_roots) or _matches_any(_DEFAULT_HOT_PREFIXES):
        return "hot", _HOT_ZONE_SOFT_TTL_SEC
    if _matches_any(cold_roots) or _matches_any(_DEFAULT_COLD_PREFIXES):
        return "cold", _COLD_ZONE_SOFT_TTL_SEC
    return "normal", _NORMAL_ZONE_SOFT_TTL_SEC


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _to_utc_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _norm_cloud_path(path: str | None) -> str:
    text = str(path or "/").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    if not text.startswith("/"):
        text = "/" + text
    return text.rstrip("/") or "/"


def _build_breadcrumbs(path: str, *, root_label: str = "根目录", root_path: str = "/") -> list[dict[str, str]]:
    crumbs = [{"name": root_label, "path": root_path}]
    norm = path.replace("\\", "/")
    base = root_path.replace("\\", "/").rstrip("/")
    rel = norm[len(base) :].strip("/") if (base and norm.startswith(base)) else norm.strip("/")
    acc = base
    for seg in [s for s in rel.split("/") if s]:
        acc = f"{acc}/{seg}" if acc else f"/{seg}"
        crumbs.append({"name": seg, "path": acc})
    return crumbs


def collect_authorized_local_roots(db: Session) -> list[dict[str, str]]:
    roots: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(raw_path: str | None, label: str) -> None:
        text = str(raw_path or "").strip()
        if not text:
            return
        try:
            validate_local_organize_path(text, field_name="dir_path")
        except ValueError as exc:
            logger.debug("file_manager skip unauthorized local root %s: %s", text, exc)
            return
        norm = str(Path(text))
        if norm in seen:
            return
        seen.add(norm)
        roots.append({"path": norm, "label": label})

    for src in db.execute(select(MonitorSource)).scalars().all():
        if str(src.source_type or "").strip().lower() in ("local", "offline"):
            _add(src.dir_path, f"本地 · {src.name}")

    try:
        strm_root = resolve_strm_root_dir(db)
        if strm_root.exists() and strm_root.is_dir():
            _add(str(strm_root), "本地 · STRM 媒体库")
    except Exception as exc:
        logger.debug("file_manager load strm root skipped: %s", exc)

    env_roots = str(os.getenv("MONITOR_LOCAL_ALLOWED_ROOTS") or "").strip()
    for seg in [x.strip() for x in env_roots.split(",") if x.strip()]:
        if os.path.isdir(seg):
            _add(seg, f"本地 · {os.path.basename(seg.rstrip('/\\')) or seg}")

    return roots


_collect_authorized_local_roots = collect_authorized_local_roots


def list_storage_sources(db: Session) -> dict[str, Any]:
    """列出文件管理可选的全部存储源（8 大网盘账号 + 授权本地媒体目录）。"""
    sources: list[dict[str, Any]] = []

    accounts = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .all()
    )
    cache_stats_rows = db.execute(
        select(
            DriveAccountLsdirCache.account_id,
            func.count(DriveAccountLsdirCache.id),
            func.max(DriveAccountLsdirCache.scanned_at),
        ).group_by(DriveAccountLsdirCache.account_id)
    ).all()
    stats_map = {int(r[0]): (int(r[1] or 0), r[2]) for r in cache_stats_rows}

    for acc in accounts:
        cnt, latest_scan = stats_map.get(int(acc.id), (0, None))
        sources.append(
            {
                "source_key": f"account:{acc.id}",
                "storage_kind": "cloud",
                "account_id": int(acc.id),
                "account_name": str(acc.name),
                "drive_type": str(acc.drive_type),
                "label": f"{acc.name} ({acc.drive_type})",
                "root_path": "/",
                "runtime_status": str(acc.runtime_status or "unknown"),
                "cached_entries": cnt,
                "cached_at": _to_utc_iso(latest_scan),
            }
        )

    for idx, loc in enumerate(_collect_authorized_local_roots(db), start=1):
        sources.append(
            {
                "source_key": f"local:{idx}",
                "storage_kind": "local",
                "account_id": None,
                "account_name": "",
                "drive_type": "local",
                "label": loc["label"],
                "root_path": loc["path"],
                "runtime_status": "active" if os.path.isdir(loc["path"]) else "missing",
                "cached_entries": 0,
                "cached_at": None,
            }
        )

    return {"sources": sources}


def _resolve_source(db: Session, source_key: str) -> dict[str, Any]:
    raw_key = str(source_key or "").strip()
    candidates = [raw_key]
    # 兼容历史/缓存前端传入的 cloud:<id> 别名，统一映射到真实 account:<id>
    if raw_key.startswith("cloud:"):
        candidates.append(f"account:{raw_key.split(':', 1)[1]}")
    all_src = list_storage_sources(db)["sources"]
    for s in all_src:
        if s["source_key"] in candidates:
            return s
    raise not_found("FILE_MANAGER_SOURCE_NOT_FOUND", f"未找到存储源：{source_key}")


def _browse_local_dir(root_path: str, req_path: str) -> dict[str, Any]:
    root = Path(root_path).resolve()
    target = Path(req_path).resolve() if req_path else root
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise bad_request("FILE_MANAGER_PATH_FORBIDDEN", "安全限制：路径超出授权本地媒体目录范围") from exc

    if not target.exists() or not target.is_dir():
        raise not_found("FILE_MANAGER_PATH_NOT_FOUND", f"本地目录不存在：{target}")

    items: list[dict[str, Any]] = []
    for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        try:
            st = entry.stat()
            size = 0 if entry.is_dir() else int(st.st_size)
            mtime = _to_utc_iso(datetime.fromtimestamp(st.st_mtime, tz=timezone.utc))
        except OSError as exc:
            logger.debug("file_manager stat skipped for %s: %s", entry, exc)
            size = 0
            mtime = None
        items.append(
            {
                "fid": str(entry),
                "name": entry.name,
                "path": str(entry),
                "is_dir": entry.is_dir(),
                "size": size,
                "updated_at": mtime,
                "children_count": None,
                "from_cache": False,
            }
        )
    local_writes = find_overlapping_active_writes("local", str(target))
    return {
        "storage_kind": "local",
        "path": str(target),
        "breadcrumbs": _build_breadcrumbs(str(target), root_label=root.name or str(root), root_path=str(root)),
        "from_cache": False,
        "data_source": "live",
        "cached_at": None,
        "cache_age_seconds": 0,
        "cache_zone": "local",
        "cache_soft_ttl_seconds": 0,
        "cache_stale": False,
        "active_writes": local_writes,
        "items": items,
    }


def _cache_rows_for_dir(db: Session, account_id: int, dir_path: str) -> tuple[list[dict[str, Any]], datetime | None]:
    norm = _norm_cloud_path(dir_path)
    prefix = "/" if norm == "/" else norm.rstrip("/") + "/"
    escaped_prefix = _escape_like(prefix)
    rows = (
        db.execute(
            select(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.full_path.like(escaped_prefix + "%", escape="\\"),
            )
        )
        .scalars()
        .all()
    )
    direct: list[dict[str, Any]] = []
    latest_ts: datetime | None = None
    for r in rows:
        rel = str(r.full_path or "")[len(prefix) :].strip("/")
        if not rel or "/" in rel:
            continue
        if r.scanned_at is not None and (latest_ts is None or r.scanned_at > latest_ts):
            latest_ts = r.scanned_at
        direct.append(
            {
                "fid": str(r.fid or ""),
                "name": str(r.name or rel),
                "path": str(r.full_path),
                "is_dir": bool(r.is_dir),
                "size": int(r.size or 0),
                "updated_at": _to_utc_iso(r.updated_at_remote or r.scanned_at),
                "children_count": r.children_count,
                "from_cache": True,
            }
        )
    direct.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return direct, latest_ts


def _refresh_single_cloud_dir(db: Session, acc: DriveAccount, dir_path: str) -> dict[str, Any]:
    """只实时拉取当前这 1 层目录（1 次 API 请求，防风控）并立即覆写本层 lsdir_cache 清理幽灵项。"""
    norm = _norm_cloud_path(dir_path)
    acc_id = int(acc.id)
    acc_name = str(acc.name or "")
    acc_drive_type = str(acc.drive_type or "")
    adapter, _ = resolve_write_adapter(db, acc_name, prefer_drive_type=acc_drive_type)
    dir_fid = "0" if norm == "/" else applier.resolve_fid_with_fallback(adapter, norm)
    if not dir_fid:
        # 幽灵目录自愈：云端已不存在则立刻剔除缓存
        invalidate_lsdir_cache_for_paths(db, account_id=acc_id, paths=[norm])
        db.commit()
        raise not_found("FILE_MANAGER_PATH_NOT_FOUND", f"云端目录已不存在（已自动清理过期缓存）：{norm}")

    acc_write_key = normalize_account_key(acc_name)
    epoch_before = get_write_epoch(acc_write_key, norm)
    raw_resp = adapter.ls_dir(dir_fid, max_items=0) or {}
    raw_list = ((raw_resp.get("data") or {}).get("list") or []) if isinstance(raw_resp, dict) else []
    now = utc_naive_now()
    prefix = "/" if norm == "/" else norm.rstrip("/") + "/"
    zone, soft_ttl = classify_cache_zone(db, acc, norm)
    active_writes = find_overlapping_active_writes(acc_write_key, norm)
    skip_cache_write = (get_write_epoch(acc_write_key, norm) != epoch_before) or bool(active_writes)

    direct_by_path: dict[str, DriveAccountLsdirCache] = {}
    if not skip_cache_write:
        # 先清理该层旧的直接子项缓存（不误删深层已缓存子树，仅把本层已消失的幽灵及其子孙剔除）
        escaped_prefix = _escape_like(prefix)
        existing_rows = (
            db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(acc.id),
                    DriveAccountLsdirCache.full_path.like(escaped_prefix + "%", escape="\\"),
                )
            )
            .scalars()
            .all()
        )
        for er in existing_rows:
            rel = str(er.full_path or "")[len(prefix) :].strip("/")
            if rel and "/" not in rel:
                direct_by_path[str(er.full_path)] = er

    items: list[dict[str, Any]] = []
    live_paths: set[str] = set()
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        name = _pick_name(entry).strip()
        if not name:
            continue
        fid = _pick_fid(entry)
        is_dir = _bool_is_dir(entry)
        size = _pick_size(entry) or 0
        child_cnt = _pick_children_count(entry)
        full_p = f"{prefix}{name}"
        live_paths.add(full_p)
        if not skip_cache_write:
            row = direct_by_path.get(full_p)
            if row is None:
                row = DriveAccountLsdirCache(
                    account_id=int(acc.id),
                    drive_type=str(acc.drive_type),
                    parent_fid=str(dir_fid),
                    fid=fid,
                    full_path=full_p,
                    name=name,
                    is_dir=is_dir,
                    size=size,
                    children_count=child_cnt,
                    scanned_at=now,
                )
                db.add(row)
            else:
                row.fid = fid
                row.parent_fid = str(dir_fid)
                row.is_dir = is_dir
                row.size = size
                row.children_count = child_cnt
                row.scanned_at = now
        items.append(
            {
                "fid": fid,
                "name": name,
                "path": full_p,
                "is_dir": is_dir,
                "size": size,
                "updated_at": _to_utc_iso(now),
                "children_count": child_cnt,
                "from_cache": False,
            }
        )

    if not skip_cache_write:
        # 剔除本层已在云端消失的幽灵行；若消失项是目录则递归清理其全部子孙缓存
        stale_dir_paths: list[str] = []
        for stale_path, stale_row in direct_by_path.items():
            if stale_path not in live_paths:
                if bool(stale_row.is_dir):
                    stale_dir_paths.append(stale_path)
                db.delete(stale_row)
        if stale_dir_paths:
            invalidate_lsdir_cache_for_paths(db, account_id=acc_id, paths=stale_dir_paths)
        db.flush()

    items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return {
        "storage_kind": "cloud",
        "account_id": int(acc.id),
        "account_name": str(acc.name),
        "drive_type": str(acc.drive_type),
        "path": norm,
        "breadcrumbs": _build_breadcrumbs(norm, root_label=str(acc.name), root_path="/"),
        "from_cache": False,
        "data_source": "live",
        "cached_at": _to_utc_iso(now),
        "cache_age_seconds": 0,
        "cache_zone": zone,
        "cache_soft_ttl_seconds": soft_ttl,
        "cache_stale": False,
        "active_writes": active_writes,
        "items": items,
    }


def browse_storage_dir(
    db: Session,
    *,
    source_key: str,
    path: str = "",
    refresh: bool = False,
    intent: str = "browse",
) -> dict[str, Any]:
    """统一浏览本地或云盘目录（接入 cache_freshness_coordinator：dir_picker 45s 自动单层快刷，browse 超软 TTL 单飞后台静默刷新）。"""
    from app.services.cache_freshness_coordinator import ensure_fresh

    src = _resolve_source(db, source_key)
    if src["storage_kind"] == "local":
        return _browse_local_dir(src["root_path"], path or src["root_path"])

    acc = db.get(DriveAccount, int(src["account_id"]))
    if acc is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
    norm = _norm_cloud_path(path or "/")
    zone, soft_ttl = classify_cache_zone(db, acc, norm)
    active_writes = find_overlapping_active_writes(normalize_account_key(str(acc.name or "")), norm)
    cached_items, cached_ts = _cache_rows_for_dir(db, int(acc.id), norm)
    age_sec = _compute_cache_age_seconds(cached_ts)
    is_stale = age_sec is not None and age_sec >= soft_ttl

    acc_id = int(acc.id)

    def _bg_single_layer_refresh() -> Any:
        from app.db.session import SessionLocal

        with SessionLocal() as bg_db:
            bg_acc = bg_db.get(DriveAccount, acc_id)
            if bg_acc is None:
                return None
            out = _refresh_single_cloud_dir(bg_db, bg_acc, norm)
            bg_db.commit()
            return out

    eff_intent = str(intent or "browse").strip().lower()
    use_sync_fn = bool(refresh or not cached_items or eff_intent in {"dir_picker", "pre_write"})
    decision = ensure_fresh(
        db,
        acc,
        norm,
        intent=eff_intent,
        force=bool(refresh),
        cache_age_seconds=float(age_sec) if age_sec is not None else None,
        soft_ttl_seconds=float(soft_ttl),
        cache_empty=not bool(cached_items),
        refresh_fn=(lambda: _refresh_single_cloud_dir(db, acc, norm)) if use_sync_fn else _bg_single_layer_refresh,
    )
    if decision.refreshed and isinstance(decision.result, dict):
        result_out = dict(decision.result)
        result_out["freshness_action"] = decision.action
        return result_out
    if cached_items:
        return {
            "storage_kind": "cloud",
            "account_id": acc_id,
            "account_name": str(acc.name),
            "drive_type": str(acc.drive_type),
            "path": norm,
            "breadcrumbs": _build_breadcrumbs(norm, root_label=str(acc.name), root_path="/"),
            "from_cache": True,
            "data_source": "cache",
            "cached_at": _to_utc_iso(cached_ts),
            "cache_age_seconds": age_sec,
            "cache_zone": zone,
            "cache_soft_ttl_seconds": soft_ttl,
            "cache_stale": is_stale,
            "active_writes": active_writes,
            "freshness_action": decision.action,
            "items": cached_items,
        }
    return _refresh_single_cloud_dir(db, acc, norm)


def search_storage_files(
    db: Session,
    *,
    source_key: str,
    path: str = "",
    q: str = "",
    case_sensitive: bool = False,
    cloud_live: bool = False,
) -> dict[str, Any]:
    """零风控两层跨子目录搜索：本地直接递归；云盘默认搜本地 lsdir_cache（0 请求），显式 cloud_live=True 才走单次原生搜+冷却。"""
    query = str(q or "").strip()
    if not query:
        return {"items": [], "mode": "empty", "cloud_search_supported": True, "message": ""}

    src = _resolve_source(db, source_key)
    has_wc = ("*" in query) or ("?" in query)
    pat = query if has_wc else f"*{query}*"

    def _matches(name: str) -> bool:
        if case_sensitive:
            return fnmatch.fnmatchcase(name, pat) if has_wc else (query in name)
        return fnmatch.fnmatchcase(name.lower(), pat.lower()) if has_wc else (query.lower() in name.lower())

    if src["storage_kind"] == "local":
        root = Path(src["root_path"]).resolve()
        start = Path(path).resolve() if path else root
        try:
            start.relative_to(root)
        except ValueError as exc:
            raise bad_request("FILE_MANAGER_PATH_FORBIDDEN", "搜索目录超出授权本地媒体目录范围") from exc
        hits: list[dict[str, Any]] = []
        for dirpath, dirnames, filenames in os.walk(start):
            for d in dirnames:
                if _matches(d):
                    fp = os.path.join(dirpath, d)
                    hits.append({"fid": fp, "name": d, "path": fp, "is_dir": True, "size": 0, "updated_at": None, "from_cache": False})
            for fn in filenames:
                if _matches(fn):
                    fp = os.path.join(dirpath, fn)
                    try:
                        sz = os.path.getsize(fp)
                    except OSError as exc:
                        logger.debug("file_manager search getsize skipped %s: %s", fp, exc)
                        sz = 0
                    hits.append({"fid": fp, "name": fn, "path": fp, "is_dir": False, "size": sz, "updated_at": None, "from_cache": False})
                if len(hits) >= 300:
                    break
            if len(hits) >= 300:
                break
        return {"items": hits, "mode": "local_recursive", "cloud_search_supported": True, "message": f"本地递归命中 {len(hits)} 项"}

    acc = db.get(DriveAccount, int(src["account_id"]))
    if acc is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
    norm = _norm_cloud_path(path or "/")

    if cloud_live:
        if len(query.replace("*", "").replace("?", "")) < 2:
            raise bad_request("VALIDATION_ERROR", "云端实时搜索至少需要输入 2 个有效字符，避免触发网盘风控")
        now_mono = time.monotonic()
        with _CLOUD_SEARCH_LOCK:
            last_t = _LAST_CLOUD_SEARCH_AT.get(int(acc.id), 0.0)
            if now_mono - last_t < _CLOUD_SEARCH_COOLDOWN_SEC:
                wait_s = int(_CLOUD_SEARCH_COOLDOWN_SEC - (now_mono - last_t)) + 1
                raise bad_request("FILE_MANAGER_SEARCH_COOLDOWN", f"云端搜索冷却中，请 {wait_s} 秒后再试（本地缓存搜索无冷却）")
            _LAST_CLOUD_SEARCH_AT[int(acc.id)] = now_mono
            if len(_LAST_CLOUD_SEARCH_AT) > _MAX_CLOUD_SEARCH_ENTRIES:
                cutoff = now_mono - max(_CLOUD_SEARCH_COOLDOWN_SEC * 12, 300.0)
                for k, ts in list(_LAST_CLOUD_SEARCH_AT.items()):
                    if ts < cutoff:
                        _LAST_CLOUD_SEARCH_AT.pop(k, None)
                while len(_LAST_CLOUD_SEARCH_AT) > _MAX_CLOUD_SEARCH_ENTRIES:
                    oldest_k = min(_LAST_CLOUD_SEARCH_AT, key=_LAST_CLOUD_SEARCH_AT.get)  # type: ignore[arg-type]
                    _LAST_CLOUD_SEARCH_AT.pop(oldest_k, None)

        adapter, _ = resolve_write_adapter(db, str(acc.name or ""), prefer_drive_type=str(acc.drive_type or ""))
        search_fn = getattr(adapter, "search_files", None) or getattr(adapter, "search", None)
        if callable(search_fn):
            try:
                raw_resp = search_fn(query) or {}
                raw_list = ((raw_resp.get("data") or {}).get("list") or []) if isinstance(raw_resp, dict) else (raw_resp if isinstance(raw_resp, list) else [])
                live_hits = [
                    {
                        "fid": _pick_fid(e),
                        "name": _pick_name(e),
                        "path": str(e.get("full_path") or e.get("path") or f"/{_pick_name(e)}"),
                        "is_dir": _bool_is_dir(e),
                        "size": _pick_size(e) or 0,
                        "updated_at": None,
                        "from_cache": False,
                    }
                    for e in raw_list
                    if isinstance(e, dict) and _pick_name(e)
                ]
                return {
                    "items": live_hits[:200],
                    "mode": "cloud_live",
                    "cloud_search_supported": True,
                    "message": f"云端单次原生搜索命中 {len(live_hits)} 项",
                }
            except Exception as exc:
                logger.warning("file_manager cloud live search fallback to cache acc=%s err=%s", acc.name, exc)

    # 默认 0 风险：在本地 lsdir_cache 毫秒检索
    prefix = "/" if norm == "/" else norm.rstrip("/") + "/"
    escaped_prefix = _escape_like(prefix)
    stmt = select(DriveAccountLsdirCache).where(
        DriveAccountLsdirCache.account_id == int(acc.id),
        DriveAccountLsdirCache.full_path.like(escaped_prefix + "%", escape="\\"),
    )
    rows = db.execute(stmt).scalars().all()
    cache_hits: list[dict[str, Any]] = []
    for r in rows:
        if _matches(str(r.name or "")) or _matches(str(r.full_path or "")):
            cache_hits.append(
                {
                    "fid": str(r.fid or ""),
                    "name": str(r.name or ""),
                    "path": str(r.full_path or ""),
                    "is_dir": bool(r.is_dir),
                    "size": int(r.size or 0),
                    "updated_at": _to_utc_iso(r.updated_at_remote or r.scanned_at),
                    "from_cache": True,
                }
            )
            if len(cache_hits) >= 300:
                break
    msg = (
        f"当前网盘不支持原生云端搜，已从本地缓存检索命中 {len(cache_hits)} 项（0 风控）"
        if cloud_live
        else f"本地目录缓存秒搜命中 {len(cache_hits)} 项（0 网络请求 / 0 风控）"
    )
    return {
        "items": cache_hits,
        "mode": "cloud_cache",
        "cloud_search_supported": not cloud_live,
        "message": msg,
    }


def _write_through_mkdir_cache(
    db: Session,
    *,
    account_id: int,
    drive_type: str,
    parent_path: str,
    new_path: str,
    clean_name: str,
    dir_fid: str,
) -> None:
    """Write-Through：新建云盘文件夹后原地写入单条缓存，避免删父目录缓存留下空洞。"""
    now = utc_naive_now()
    parent_row = (
        db.execute(
            select(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.full_path == parent_path,
            )
        )
        .scalars()
        .first()
    )
    parent_fid = "0" if parent_path == "/" else (str(parent_row.fid) if parent_row is not None else "")
    existing = (
        db.execute(
            select(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.full_path == new_path,
            )
        )
        .scalars()
        .first()
    )
    if existing is None:
        db.add(
            DriveAccountLsdirCache(
                account_id=int(account_id),
                drive_type=str(drive_type or ""),
                parent_fid=parent_fid or None,
                fid=str(dir_fid),
                full_path=new_path,
                name=clean_name,
                is_dir=True,
                size=0,
                scanned_at=now,
            )
        )
    else:
        existing.fid = str(dir_fid)
        existing.name = clean_name
        existing.is_dir = True
        existing.scanned_at = now


def _write_through_rename_cache(
    db: Session,
    *,
    account_id: int,
    old_path: str,
    new_path: str,
    new_name: str,
) -> None:
    """Write-Through：重命名文件或目录后原地迁移该节点及其全部子孙路径缓存。"""
    now = utc_naive_now()
    old_prefix = old_path.rstrip("/") + "/"
    new_prefix = new_path.rstrip("/") + "/"
    escaped_old = _escape_like(old_prefix)
    # 先清理目标路径上可能存在的陈旧冲突行，防 UniqueConstraint 冲突
    escaped_new = _escape_like(new_prefix)
    db.execute(
        delete(DriveAccountLsdirCache).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            (DriveAccountLsdirCache.full_path == new_path)
            | DriveAccountLsdirCache.full_path.like(escaped_new + "%", escape="\\"),
        )
    )
    rows = (
        db.execute(
            select(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                (DriveAccountLsdirCache.full_path == old_path)
                | DriveAccountLsdirCache.full_path.like(escaped_old + "%", escape="\\"),
            )
        )
        .scalars()
        .all()
    )
    for r in rows:
        fp = str(r.full_path or "")
        if fp == old_path:
            r.full_path = new_path
            r.name = new_name
            r.scanned_at = now
        elif fp.startswith(old_prefix):
            r.full_path = new_prefix + fp[len(old_prefix) :]
            r.scanned_at = now


def mkdir_in_storage(db: Session, *, source_key: str, parent_path: str, name: str) -> dict[str, Any]:
    clean_name = str(name or "").strip().strip("/\\")
    if not clean_name or "/" in clean_name or "\\" in clean_name or clean_name in (".", ".."):
        raise bad_request("VALIDATION_ERROR", "文件夹名称不合法")
    src = _resolve_source(db, source_key)
    if src["storage_kind"] == "local":
        root = Path(src["root_path"]).resolve()
        parent = Path(parent_path or src["root_path"]).resolve()
        try:
            parent.relative_to(root)
        except ValueError as exc:
            raise bad_request("FILE_MANAGER_PATH_FORBIDDEN", "路径超出授权本地媒体目录") from exc
        new_dir = parent / clean_name
        with acquire_account_write("local", paths=[str(parent), str(new_dir)], owner="file_manager:mkdir", wait_seconds=5.0):
            new_dir.mkdir(parents=True, exist_ok=True)
        return {"ok": True, "path": str(new_dir)}

    acc = db.get(DriveAccount, int(src["account_id"]))
    if acc is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
    norm_parent = _norm_cloud_path(parent_path or "/")
    new_path = f"/{clean_name}" if norm_parent == "/" else f"{norm_parent}/{clean_name}"
    acc_id = int(acc.id)
    acc_name = str(acc.name or "")
    acc_drive_type = str(acc.drive_type or "")
    with acquire_account_write(
        normalize_account_key(acc_name),
        paths=[norm_parent, new_path],
        owner="file_manager:mkdir",
        wait_seconds=5.0,
    ):
        adapter, _ = resolve_write_adapter(db, acc_name, prefer_drive_type=acc_drive_type)
        dir_fid = applier.ensure_dir_path(adapter, new_path, {})
        if not dir_fid:
            raise bad_request("VALIDATION_ERROR", f"云盘创建文件夹失败：{new_path}")
        _write_through_mkdir_cache(
            db,
            account_id=acc_id,
            drive_type=acc_drive_type,
            parent_path=norm_parent,
            new_path=new_path,
            clean_name=clean_name,
            dir_fid=str(dir_fid),
        )
        db.flush()
    from app.services.cache_freshness_coordinator import notify_mutation

    notify_mutation(
        acc,
        [norm_parent, new_path],
        write_through_done=True,
        invalidate_adapter_cache=True,
        source="file_manager:mkdir",
    )
    return {"ok": True, "path": new_path, "fid": str(dir_fid)}


def rename_in_storage(
    db: Session,
    *,
    source_key: str,
    path: str,
    fid: str = "",
    new_name: str,
    defer_media_sync: bool = False,
) -> dict[str, Any]:
    clean_name = str(new_name or "").strip().strip("/\\")
    if not clean_name or "/" in clean_name or "\\" in clean_name or clean_name in (".", ".."):
        raise bad_request("VALIDATION_ERROR", "新名称不合法")
    src = _resolve_source(db, source_key)
    if src["storage_kind"] == "local":
        root = Path(src["root_path"]).resolve()
        raw_target = Path(path)
        target = raw_target.resolve()
        try:
            target.relative_to(root)
            raw_target.parent.resolve().relative_to(root)
        except ValueError as exc:
            raise bad_request("FILE_MANAGER_PATH_FORBIDDEN", "路径超出授权本地媒体目录") from exc
        if target == root:
            raise bad_request("FILE_MANAGER_PATH_FORBIDDEN", "禁止重命名授权根目录本身")
        if not raw_target.exists() and not raw_target.is_symlink():
            raise not_found("FILE_MANAGER_PATH_NOT_FOUND", "文件或目录不存在")
        dst = raw_target.with_name(clean_name)
        if dst == raw_target:
            return {"ok": True, "path": str(dst)}
        if dst.exists() or dst.is_symlink():
            raise bad_request("VALIDATION_ERROR", f"目标名称已存在，禁止覆盖：{clean_name}")
        with acquire_account_write("local", paths=[str(raw_target), str(dst)], owner="file_manager:rename", wait_seconds=5.0):
            raw_target.rename(dst)
        return {"ok": True, "path": str(dst)}

    acc = db.get(DriveAccount, int(src["account_id"]))
    if acc is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
    norm = _norm_cloud_path(path)
    parent = norm.rsplit("/", 1)[0] or "/"
    new_path = f"/{clean_name}" if parent == "/" else f"{parent}/{clean_name}"
    acc_id = int(acc.id)
    acc_name = str(acc.name or "")
    acc_drive_type = str(acc.drive_type or "")
    with acquire_account_write(
        normalize_account_key(acc_name),
        paths=[norm, new_path],
        owner="file_manager:rename",
        wait_seconds=5.0,
    ):
        adapter, _ = resolve_write_adapter(db, acc_name, prefer_drive_type=acc_drive_type)
        eff_fid = fid or applier.resolve_fid_with_fallback(adapter, norm)
        if not eff_fid:
            invalidate_lsdir_cache_for_paths(db, account_id=acc_id, paths=[norm])
            db.commit()
            from app.services.cache_freshness_coordinator import report_cache_miss_and_heal

            report_cache_miss_and_heal(db, acc, parent)
            raise not_found("FILE_MANAGER_PATH_NOT_FOUND", "云端文件已不存在，已自动清理过期缓存")
        adapter.rename(eff_fid, clean_name)
        _write_through_rename_cache(
            db,
            account_id=acc_id,
            old_path=norm,
            new_path=new_path,
            new_name=clean_name,
        )
        pending_sync = {
            "storage_kind": "cloud",
            "account_id": acc_id,
            "touched_paths": [norm, new_path],
            "trigger": "file_manager.rename",
            "rebuild_strm": True,
            "refresh_media": True,
        }
        if not defer_media_sync:
            sync_after_storage_mutation(db, **pending_sync)
        db.flush()
    from app.services.cache_freshness_coordinator import notify_mutation

    notify_mutation(
        acc,
        [parent, norm, new_path],
        write_through_done=True,
        invalidate_adapter_cache=True,
        source="file_manager:rename",
    )
    out: dict[str, Any] = {"ok": True, "path": new_path}
    if defer_media_sync:
        out["_media_sync_payload"] = pending_sync
    return out


def evict_ghost_cache_entry(db: Session, *, source_key: str, path: str) -> dict[str, Any]:
    """显式清理单条已失效的幽灵缓存路径。"""
    src = _resolve_source(db, source_key)
    if src["storage_kind"] != "cloud" or not src.get("account_id"):
        return {"ok": True, "evicted": 0}
    evicted = invalidate_lsdir_cache_for_paths(db, account_id=int(src["account_id"]), paths=[path])
    db.flush()
    return {"ok": True, "evicted": evicted}


def preview_storage_delete(
    db: Session,
    *,
    source_key: str,
    items: list[dict[str, Any]],
    mode: str = "record_and_media",
) -> dict[str, Any]:
    """文件管理多选删除影响面预览（复用三档彻底清理语义）。"""
    from app.services.organize_records import find_matching_strm_files, find_related_drama_tasks

    src = _resolve_source(db, source_key)
    if not items:
        raise bad_request("VALIDATION_ERROR", "请至少选择 1 个文件或目录")

    pseudo_rows: list[dict[str, Any]] = []
    cloud_targets: list[dict[str, Any]] = []
    local_targets: list[str] = []
    for it in items:
        p = str(it.get("path") or "").strip()
        name = str(it.get("name") or (p.rsplit("/", 1)[-1] if "/" in p else p)).strip()
        if not p:
            continue
        pseudo_rows.append(
            {
                "title": Path(name).stem,
                "target_name": name,
                "origin_name": name,
                "target_path": p,
                "origin_path": p,
                "is_dir": bool(it.get("is_dir")),
                "account_id": src.get("account_id"),
                "tmdb_id": None,
                "source_kind": "file",
                "task_id": None,
            }
        )
        if src["storage_kind"] == "cloud":
            cloud_targets.append({"account_name": src["account_name"], "path": p, "fid": str(it.get("fid") or "")})
        else:
            local_targets.append(p)

    strm_hits = find_matching_strm_files(db, pseudo_rows) if mode == "thorough" else []
    related_tasks = find_related_drama_tasks(db, pseudo_rows) if mode == "thorough" else []
    warnings: list[str] = []
    if mode == "record_and_media":
        warnings.append("将删除所选云盘/本地文件或目录，并立即清理对应缓存防止幽灵项残留。")
    elif mode == "thorough":
        warnings.append("彻底清理防复活：将同步删除所选媒体文件、对应本地 .strm/.nfo，并可一键暂停关联追剧任务。")

    return {
        "mode": mode,
        "record_count": len(items),
        "cloud_files": cloud_targets[:50],
        "cloud_file_count": len(cloud_targets),
        "local_files": local_targets[:50],
        "local_file_count": len(local_targets),
        "strm_files": [str(p) for p in strm_hits[:50]],
        "strm_file_count": len(strm_hits),
        "related_tasks": [
            {"id": int(t.id), "taskname": str(t.taskname), "enabled": bool(t.enabled), "savepath": str(t.savepath or "")}
            for t in related_tasks
        ],
        "warnings": warnings,
    }


def execute_storage_delete(
    db: Session,
    *,
    source_key: str,
    items: list[dict[str, Any]],
    mode: str = "record_and_media",
    pause_related_tasks: bool = True,
    deleted_by: str = "",
    defer_media_sync: bool = False,
) -> dict[str, Any]:
    """执行文件管理多选删除（支持云盘回收站/本地删除 + 立即清缓存 + 可选连根清 STRM 与暂停追剧）。"""
    import shutil
    from app.services import drive_trash, operation_logs
    from app.services.organize_records import find_matching_strm_files, find_related_drama_tasks

    if mode not in ("record_only", "record_and_media", "thorough"):
        raise bad_request("VALIDATION_ERROR", f"不支持的删除档位：{mode}")
    src = _resolve_source(db, source_key)
    if not items:
        raise bad_request("VALIDATION_ERROR", "请至少选择 1 个文件或目录")

    deleted_cloud = 0
    deleted_local = 0
    deleted_strm = 0
    cache_evicted = 0
    paused_tasks: list[str] = []
    errors: list[str] = []

    pseudo_rows = [
        {
            "title": Path(str(it.get("name") or "")).stem,
            "target_name": str(it.get("name") or ""),
            "origin_name": str(it.get("name") or ""),
            "target_path": str(it.get("path") or ""),
            "origin_path": str(it.get("path") or ""),
            "is_dir": bool(it.get("is_dir")),
            "account_id": src.get("account_id"),
            "tmdb_id": None,
            "source_kind": "file",
            "task_id": None,
        }
        for it in items
    ]

    if mode in ("record_and_media", "thorough"):
        lock_acc_key = "local" if src["storage_kind"] == "local" else normalize_account_key(str(src.get("account_name") or ""))
        lock_paths = [str(it.get("path") or "").strip() for it in items if str(it.get("path") or "").strip()] or ["/"]
        with acquire_account_write(
            lock_acc_key,
            paths=lock_paths,
            owner=f"file_manager:delete_{mode}",
            wait_seconds=5.0,
        ):
            if src["storage_kind"] == "local":
                root = Path(src["root_path"]).resolve()
                for it in items:
                    p_raw = str(it.get("path") or "").strip()
                    if not p_raw:
                        continue
                    try:
                        raw_target = Path(p_raw)
                        # 先校验父目录在授权根内；软链仅 unlink 软链本身，绝不穿透 rmtree 目标目录
                        raw_target.parent.resolve().relative_to(root)
                        if raw_target.is_symlink():
                            raw_target.unlink()
                            deleted_local += 1
                            continue
                        target = raw_target.resolve()
                        target.relative_to(root)
                        if target == root:
                            raise ValueError("禁止删除授权根目录本身")
                        if target.is_dir():
                            shutil.rmtree(target)
                            deleted_local += 1
                        elif target.exists():
                            target.unlink()
                            deleted_local += 1
                    except Exception as exc:
                        errors.append(f"删除本地项失败 {p_raw}: {exc}")
            else:
                acc_id = int(src["account_id"])
                fids = [str(it.get("fid") or "") for it in items if str(it.get("fid") or "").strip()]
                paths = [_norm_cloud_path(str(it.get("path") or "")) for it in items if str(it.get("path") or "").strip()]
                trashed_now = 0
                try:
                    trash_res = drive_trash.trash_drive_files(
                        db,
                        account_id=acc_id,
                        fids=fids or None,
                        paths=paths or None,
                        dry_run=False,
                        confirm=True,
                        permanent=False,
                        deleted_by=deleted_by,
                        reason=f"文件管理删除({mode})",
                    )
                    trashed_now = int((trash_res or {}).get("trashed_count") or 0)
                    deleted_cloud += trashed_now
                    if not bool((trash_res or {}).get("ok", True)) or (paths and trashed_now == 0):
                        raw_errs = (trash_res or {}).get("errors") or []
                        err_hint = "; ".join(str(x) for x in raw_errs[:3]) if raw_errs else "云端未命中或移入回收站返回 0"
                        errors.append(f"删除云盘项未成功：{err_hint}")
                except Exception as exc:
                    errors.append(f"删除云盘项失败：{exc}")
                if trashed_now > 0:
                    cache_evicted += invalidate_lsdir_cache_for_paths(db, account_id=acc_id, paths=paths)
                if paths:
                    from app.services.cache_freshness_coordinator import notify_mutation

                    parent_dirs = [p.rsplit("/", 1)[0] or "/" for p in paths]
                    acc_row = db.get(DriveAccount, acc_id)
                    if acc_row is not None:
                        notify_mutation(
                            acc_row,
                            parent_dirs,
                            write_through_done=bool(trashed_now > 0 and not errors),
                            invalidate_adapter_cache=True,
                            source=f"file_manager:delete_{mode}",
                        )
    elif src["storage_kind"] == "cloud" and src.get("account_id"):
        # record_only 在文件管理里等价于仅清过期缓存
        paths = [_norm_cloud_path(str(it.get("path") or "")) for it in items if str(it.get("path") or "").strip()]
        cache_evicted += invalidate_lsdir_cache_for_paths(db, account_id=int(src["account_id"]), paths=paths)

    if mode == "thorough":
        for sp in find_matching_strm_files(db, pseudo_rows):
            try:
                if sp.is_file():
                    sp.unlink()
                    deleted_strm += 1
                for suf in (".nfo", "-thumb.jpg", "-mediainfo.json"):
                    side = sp.with_name(sp.stem + suf)
                    if side.is_file():
                        side.unlink()
            except OSError as exc:
                errors.append(f"清理 STRM 失败 {sp}: {exc}")
        if pause_related_tasks:
            for task in find_related_drama_tasks(db, pseudo_rows):
                if task.enabled:
                    task.enabled = False
                    paused_tasks.append(str(task.taskname))

    operation_logs.write_operation_log(
        db,
        module="file_manager",
        action=f"delete_{mode}",
        status="partial" if errors else "success",
        trigger="manual",
        target_type=src["storage_kind"],
        target_id=str(source_key),
        target_name=f"{len(items)} 项",
        summary=f"文件管理删除({mode})：云盘 {deleted_cloud}、本地 {deleted_local}、STRM {deleted_strm}、清缓存 {cache_evicted}、暂停追剧 {len(paused_tasks)}",
        detail={"errors": errors, "paused_tasks": paused_tasks},
    )
    db.flush()
    pending_sync: dict[str, Any] | None = None
    if deleted_cloud > 0 or deleted_local > 0 or deleted_strm > 0:
        pending_sync = {
            "storage_kind": str(src.get("storage_kind") or "local"),
            "account_id": int(src["account_id"]) if src.get("account_id") else None,
            "touched_paths": [str(it.get("path") or "") for it in items],
            "trigger": f"file_manager.delete_{mode}",
            "rebuild_strm": (src.get("storage_kind") == "cloud"),
            "refresh_media": True,
        }
        if not defer_media_sync:
            sync_after_storage_mutation(db, **pending_sync)
    out: dict[str, Any] = {
        "ok": len(errors) == 0,
        "mode": mode,
        "deleted_records": 0,
        "deleted_cloud": deleted_cloud,
        "deleted_local": deleted_local,
        "deleted_strm": deleted_strm,
        "cache_evicted": cache_evicted,
        "paused_tasks": paused_tasks,
        "errors": errors,
    }
    if defer_media_sync and pending_sync is not None:
        out["_media_sync_payload"] = pending_sync
    return out
