"""v2.41.1: 手动整理增强服务（目录递归展开 + 命名模板/综艺覆写 + 云盘/本地统一异步进度与一键回滚 + MP v2 风格一键文件夹/文件手动刮削）。

零 DB 迁移，复用存量 `drive_account_lsdir_cache`、`operation_logs`、`strm_scrape_items`、`background_job_manager`。
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import shutil
import threading
from types import SimpleNamespace
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import validate_local_organize_path
from app.db.session import SessionLocal
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.models.strm_scrape import StrmScrapeItem
from app.services import magic_regex as magic_regex_service
from app.services import operation_logs, system_settings as sys_settings
from app.services.account_resolver import resolve_write_adapter
from app.services.background_jobs import JobContext, background_job_manager
from app.services.library_repair import service as library_repair_service
from app.services.media_post import nfo as nfo_service
from app.services.media_sync_hooks import sync_after_storage_mutation
from app.services.monitor_organize import applier, classify, identify, naming
from app.services.strm_scrape import scraper as strm_scraper
from app.services.tmdb_cache import get_tmdb_detail_cached
from app.services.tmdb_settings import (
    DEFAULT_GUESSIT_TMDB_MOVIE_RENAME_TEMPLATE,
    DEFAULT_GUESSIT_TMDB_TV_RENAME_TEMPLATE,
)

logger = logging.getLogger(__name__)

MANUAL_ORGANIZE_JOB_NS = "manual_organize"
MAX_EXPAND_ITEMS = 300
AUTO_ASYNC_THRESHOLD = 15

VIDEO_EXTS: frozenset[str] = frozenset(
    {
        ".mp4",
        ".mkv",
        ".avi",
        ".mov",
        ".wmv",
        ".flv",
        ".webm",
        ".m4v",
        ".ts",
        ".m2ts",
        ".mpg",
        ".mpeg",
        ".rmvb",
        ".rm",
        ".iso",
        ".3gp",
        ".vob",
        ".ogm",
    }
)

PRESET_STANDARD_TV = DEFAULT_GUESSIT_TMDB_TV_RENAME_TEMPLATE
PRESET_STANDARD_MOVIE = DEFAULT_GUESSIT_TMDB_MOVIE_RENAME_TEMPLATE
PRESET_MULTI_VERSION_TV = "{title}.S{season}E{episode}.{media_tags}{ext}"
PRESET_MULTI_VERSION_MOVIE = "{title_dot}.{year}.{media_tags}{ext}"


def _norm_path(path: str | None) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    if not text:
        return ""
    if not text.startswith("/") and not re.match(r"^[A-Za-z]:/", text):
        text = "/" + text
    return text.rstrip("/") or "/"


def _join_path(*parts: str | None) -> str:
    cleaned = [str(p or "").strip().replace("\\", "/").strip("/") for p in parts if str(p or "").strip()]
    if not cleaned:
        return ""
    raw = str(parts[0] or "").strip().replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", raw):
        return "/".join(cleaned)
    return "/" + "/".join(cleaned)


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


def _safe_json_loads(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception as exc:
        logger.debug("parse operation_log detail_json failed: %s", exc)
        return {}


def _resolve_drive_account(db: Session, account_id: int | None, account_name: str = "") -> DriveAccount | None:
    if account_id:
        acc = db.get(DriveAccount, int(account_id))
        if acc is not None:
            return acc
    clean_name = str(account_name or "").strip()
    if clean_name:
        return db.execute(select(DriveAccount).where(DriveAccount.name == clean_name)).scalars().first()
    return None


# ---------------------------------------------------------------------------
# 1. 手动整理配置项与目标库下拉预设
# ---------------------------------------------------------------------------
def get_manual_organize_options(db: Session) -> dict[str, Any]:
    """返回前端「手动整理」抽屉所需的目标库预设、魔法正则规则与当前全局命名摘要。"""
    from app.services import file_manager

    presets: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    # 0) v2.41.3: 优先读取各网盘账号自身配置的「默认媒体库根目录」与「默认转存目录」（彻底解耦监控任务依赖）
    from app.services.drive_accounts import resolve_drive_account_config

    all_accounts = db.execute(select(DriveAccount).order_by(DriveAccount.priority.asc(), DriveAccount.id.asc())).scalars().all()
    accounts_by_name = {str(a.name): a for a in all_accounts if getattr(a, "name", None)}
    for acc in all_accounts:
        acc_name = str(getattr(acc, "name", "") or "").strip()
        if not acc_name:
            continue
        cfg = resolve_drive_account_config(acc)
        for cfg_key, tag, src_tag in (
            ("default_library_root", "默认媒体库", "account_library"),
            ("default_transfer_dir", "默认转存目录", "account_transfer"),
        ):
            p = _norm_path(cfg.get(cfg_key) or "")
            if not p or p == "/":
                continue
            key = f"cloud|{acc_name}|{p.lower()}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            presets.append(
                {
                    "label": f"{acc_name} {tag}（{p}）",
                    "path": p,
                    "storage_kind": "cloud",
                    "account_id": int(acc.id),
                    "account_name": acc_name,
                    "source": src_tag,
                }
            )

    # 1) 监控整理任务已配置的 target_root
    sources_by_id = {int(s.id): s for s in db.execute(select(MonitorSource)).scalars().all()}
    tasks = db.execute(select(MonitorOrganizeTask).order_by(MonitorOrganizeTask.id.asc())).scalars().all()
    for t in tasks:
        tr = _norm_path(getattr(t, "target_root", "") or "")
        if not tr or tr == "/":
            continue
        src = sources_by_id.get(int(t.source_id)) if getattr(t, "source_id", None) else None
        src_type = str(getattr(src, "source_type", "account") or "account").strip().lower()
        is_local = src_type == "local"
        acc_name = "" if is_local else str(getattr(src, "account_name", "") or "")
        acc = accounts_by_name.get(acc_name)
        storage_kind = "local" if is_local else "cloud"
        key = f"{storage_kind}|{acc_name}|{tr.lower()}"
        if key in seen_keys:
            continue
        seen_keys.add(key)
        presets.append(
            {
                "label": f"{t.name}（{tr}）",
                "path": tr,
                "storage_kind": storage_kind,
                "account_id": int(acc.id) if acc is not None else None,
                "account_name": acc_name,
                "source": "monitor_task",
            }
        )

    # 2) 已授权本地目录根
    try:
        storage_info = file_manager.list_storage_sources(db)
        for item in storage_info.get("sources") or []:
            if item.get("storage_kind") == "local":
                rp = _norm_path(item.get("root_path") or "")
                if not rp:
                    continue
                key = f"local||{rp.lower()}"
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                presets.append(
                    {
                        "label": f"{item.get('label') or '本地目录'}（{rp}）",
                        "path": rp,
                        "storage_kind": "local",
                        "account_id": None,
                        "account_name": "",
                        "source": "local_root",
                    }
                )
    except Exception as exc:
        logger.debug("get_manual_organize_options load local roots failed: %s", exc)

    # 3) 魔法正则规则列表
    try:
        magic_rules = [
            {"key": str(r["key"]), "label": str(r.get("label") or r["key"])}
            for r in magic_regex_service.list_enabled_effective_rules_for_picker(db)
            if str(r.get("key") or "").startswith("$") and str(r.get("key")) != "$BLACK_WORD"
        ]
    except Exception as exc:
        logger.debug("get_manual_organize_options load magic rules failed: %s", exc)
        magic_rules = []

    tpl = naming.resolve_templates(db)
    v_mode = sys_settings.get_variety_episode_mode(db)
    v_extra_policy, _ = sys_settings.get_variety_extra_config(db)
    try:
        custom_naming_templates = list(
            sys_settings.get_naming_center_advanced_config(db).get("custom_naming_templates") or []
        )
    except Exception as exc:
        logger.debug("get_manual_organize_options load custom_naming_templates failed: %s", exc)
        custom_naming_templates = []

    return {
        "target_presets": presets,
        "magic_regex_rules": magic_rules,
        "custom_naming_templates": custom_naming_templates,
        "auto_async_threshold": AUTO_ASYNC_THRESHOLD,
        "global_naming": {
            "movie_dir": tpl.movie_dir,
            "tv_dir": tpl.tv_dir,
            "season_folder": tpl.season_folder,
            "movie_file": tpl.movie_file,
            "tv_file": tpl.tv_file,
            "variety_mode": v_mode,
            "variety_extra_policy": v_extra_policy,
        },
    }


# ---------------------------------------------------------------------------
# 2. 文件夹递归展开（云盘优先 0 风控缓存 + 本地安全 os.walk）与体积过滤
# ---------------------------------------------------------------------------
_MAX_LIVE_EXPAND_DIR_REQUESTS = 12


def _expand_cloud_dir_live_with_cache(
    db: Session,
    acc: DriveAccount,
    adapter: Any,
    dir_path: str,
    *,
    dir_fid: str = "",
    cap: int = MAX_EXPAND_ITEMS,
    max_dir_requests: int = _MAX_LIVE_EXPAND_DIR_REQUESTS,
) -> tuple[list[dict[str, Any]], bool, str]:
    """第十区 A-4：点云盘文件夹「整理」时默认有界实时拉取（1~12 次请求）并顺手回写 lsdir_cache；
    超出目录请求阈值或接口异常时返回 (hits, False, reason) 交由上层平滑回退缓存。"""
    from app.services.drive_accounts import utc_naive_now
    from app.services.drive_account_lsdir_cache import upsert_drive_account_lsdir_items

    start_fid = str(dir_fid or "").strip() or applier.resolve_fid_with_fallback(adapter, dir_path)
    if not start_fid:
        return [], False, "resolve_fid_failed"
    found: list[dict[str, Any]] = []
    queue: deque[tuple[str, str, int]] = deque([(start_fid, _norm_path(dir_path), 0)])
    visited: set[str] = {start_fid}
    dir_requests = 0
    now = utc_naive_now()
    while queue and len(found) < cap:
        if dir_requests >= max_dir_requests:
            return found, False, f"exceeded_dir_cap:{max_dir_requests}"
        cur_fid, cur_path, depth = queue.popleft()
        dir_requests += 1
        try:
            raw_resp = adapter.ls_dir(cur_fid, max_items=500)
        except Exception as exc:
            logger.warning("expand_cloud_dir_live ls_dir failed path=%s err=%s", cur_path, exc)
            return found, False, f"ls_dir_error:{type(exc).__name__}"
        if isinstance(raw_resp, list):
            entries = raw_resp
        elif isinstance(raw_resp, dict):
            data_obj = raw_resp.get("data")
            if isinstance(data_obj, dict):
                entries = data_obj.get("list") or data_obj.get("items") or []
            elif isinstance(data_obj, list):
                entries = data_obj
            else:
                entries = raw_resp.get("list") or raw_resp.get("items") or []
        else:
            entries = []
        # 顺手将本层实时列表回写 lsdir_cache（Write-Through）
        try:
            upsert_drive_account_lsdir_items(
                db,
                account_id=int(acc.id),
                drive_type=str(acc.drive_type or ""),
                parent_fid=str(cur_fid),
                parent_path=cur_path,
                items=[e for e in entries if isinstance(e, dict)],
                scanned_at=now,
            )
            db.flush()
        except Exception as cache_exc:
            logger.debug("expand_cloud_dir_live cache write-back skipped path=%s: %s", cur_path, cache_exc)
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            ename = str(entry.get("file_name") or entry.get("name") or "").strip()
            efid = str(entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id") or "").strip()
            if not ename:
                continue
            is_dir = bool(entry.get("dir") or entry.get("is_dir"))
            child_path = _join_path(cur_path, ename)
            if is_dir:
                if depth < 4 and efid and efid not in visited:
                    visited.add(efid)
                    queue.append((efid, child_path, depth + 1))
                continue
            ext = os.path.splitext(ename)[1].lower()
            if ext not in VIDEO_EXTS:
                continue
            found.append(
                {
                    "path": child_path,
                    "name": ename,
                    "fid": efid,
                    "size": int(entry.get("size") or 0),
                    "is_dir": False,
                }
            )
            if len(found) >= cap:
                break
    return found, True, ""


def _expand_cloud_dir_live(adapter: Any, dir_path: str, *, dir_fid: str = "", cap: int = MAX_EXPAND_ITEMS) -> list[dict[str, Any]]:
    """缓存未命中时的有界实时遍历（最多 4 层、最多 cap 个视频），防风控爆扫。"""
    start_fid = str(dir_fid or "").strip() or applier.resolve_fid_with_fallback(adapter, dir_path)
    if not start_fid:
        return []
    found: list[dict[str, Any]] = []
    queue: deque[tuple[str, str, int]] = deque([(start_fid, _norm_path(dir_path), 0)])
    visited: set[str] = {start_fid}
    while queue and len(found) < cap:
        cur_fid, cur_path, depth = queue.popleft()
        try:
            raw_resp = adapter.ls_dir(cur_fid, max_items=500)
        except Exception as exc:
            logger.warning("expand_cloud_dir_live ls_dir failed path=%s err=%s", cur_path, exc)
            continue
        # v2.41.4 P0-3: 兼容真实网盘适配器返回 dict {"code":0,"data":{"list":[...]}} 与单测直接返回 list
        if isinstance(raw_resp, list):
            entries = raw_resp
        elif isinstance(raw_resp, dict):
            data_obj = raw_resp.get("data")
            if isinstance(data_obj, dict):
                entries = data_obj.get("list") or data_obj.get("items") or []
            elif isinstance(data_obj, list):
                entries = data_obj
            else:
                entries = raw_resp.get("list") or raw_resp.get("items") or []
        else:
            entries = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            ename = str(entry.get("file_name") or entry.get("name") or "").strip()
            efid = str(entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id") or "").strip()
            if not ename:
                continue
            is_dir = bool(entry.get("dir") or entry.get("is_dir"))
            child_path = _join_path(cur_path, ename)
            if is_dir:
                if depth < 4 and efid and efid not in visited:
                    visited.add(efid)
                    queue.append((efid, child_path, depth + 1))
                continue
            ext = os.path.splitext(ename)[1].lower()
            if ext not in VIDEO_EXTS:
                continue
            found.append(
                {
                    "path": child_path,
                    "name": ename,
                    "fid": efid,
                    "size": int(entry.get("size") or 0),
                    "is_dir": False,
                }
            )
            if len(found) >= cap:
                break
    return found


def expand_manual_items(
    db: Session,
    *,
    storage_kind: str,
    account_id: int | None,
    account_name: str,
    items: list[dict[str, Any]],
    min_file_size_mb: float = 0.0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """展开传入条目中的文件夹（支持文件 + 文件夹混合选择），并按最小体积过滤。"""
    expanded: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    expanded_dir_count = 0
    live_expanded_dirs = 0
    live_fallback_reasons: list[str] = []
    truncated = False

    acc = _resolve_drive_account(db, account_id, account_name) if storage_kind == "cloud" else None
    live_adapter: Any = None

    def _add_file_item(entry: dict[str, Any]) -> None:
        nonlocal truncated
        if len(expanded) >= MAX_EXPAND_ITEMS:
            truncated = True
            return
        fp = _norm_path(entry.get("path") or entry.get("origin_path") or "")
        if not fp:
            return
        key = fp.lower()
        if key in seen_paths:
            return
        seen_paths.add(key)
        expanded.append(entry)

    for raw in items:
        raw_path = _norm_path(raw.get("path") or raw.get("origin_path") or "")
        is_dir = bool(raw.get("is_dir"))
        if not is_dir and storage_kind == "local" and raw_path:
            try:
                validate_local_organize_path(raw_path, field_name="path")
                if Path(raw_path).is_dir():
                    is_dir = True
            except Exception as exc:
                logger.debug("local is_dir probe skipped path=%s err=%s", raw_path, exc)

        if not is_dir:
            _add_file_item(dict(raw))
            continue

        if not raw_path:
            continue
        expanded_dir_count += 1

        if storage_kind == "local":
            validate_local_organize_path(raw_path, field_name="path")
            root_p = Path(raw_path)
            if not root_p.is_dir():
                continue
            local_hits: list[dict[str, Any]] = []
            for cur_root, dirnames, filenames in os.walk(root_p, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
                for fname in sorted(filenames):
                    if fname.startswith("."):
                        continue
                    ext = os.path.splitext(fname)[1].lower()
                    if ext not in VIDEO_EXTS:
                        continue
                    full_p = Path(cur_root) / fname
                    if full_p.is_symlink():
                        continue
                    try:
                        fsize = int(full_p.stat().st_size)
                    except OSError:
                        fsize = 0
                    local_hits.append(
                        {
                            "path": _norm_path(str(full_p)),
                            "name": fname,
                            "fid": "",
                            "size": fsize,
                            "is_dir": False,
                        }
                    )
                    if len(local_hits) >= MAX_EXPAND_ITEMS:
                        truncated = True
                        break
                if len(local_hits) >= MAX_EXPAND_ITEMS:
                    break
            for hit in local_hits:
                _add_file_item(hit)
        else:
            if acc is None:
                raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "未找到对应的云盘账号，无法展开云端目录")
            cloud_hits: list[dict[str, Any]] = []
            live_ok = False
            live_fallback_reason = ""
            # 第十区 A-4：默认先走有界实时展开并回写缓存（1~12 次请求），避免旧缓存漏掉刚转存/刚上传的新文件
            try:
                if live_adapter is None:
                    live_adapter, _ = resolve_write_adapter(
                        db,
                        str(acc.name or ""),
                        prefer_drive_type=str(acc.drive_type or ""),
                    )
                cloud_hits, live_ok, live_fallback_reason = _expand_cloud_dir_live_with_cache(
                    db,
                    acc,
                    live_adapter,
                    raw_path,
                    dir_fid=str(raw.get("fid") or ""),
                    cap=MAX_EXPAND_ITEMS,
                )
            except Exception as live_exc:
                live_ok = False
                live_fallback_reason = f"adapter_unavailable:{type(live_exc).__name__}"
                logger.warning("expand_manual_items live expand fallback to cache path=%s err=%s", raw_path, live_exc)

            if not live_ok:
                prefix = raw_path.rstrip("/") + "/"
                escaped = _escape_like(prefix)
                cache_rows = (
                    db.execute(
                        select(DriveAccountLsdirCache)
                        .where(
                            DriveAccountLsdirCache.account_id == int(acc.id),
                            DriveAccountLsdirCache.is_dir.is_(False),
                            DriveAccountLsdirCache.full_path.like(escaped + "%", escape="\\"),
                        )
                        .order_by(DriveAccountLsdirCache.full_path.asc())
                        .limit(MAX_EXPAND_ITEMS + 50)
                    )
                    .scalars()
                    .all()
                )
                cache_hits: list[dict[str, Any]] = []
                for crow in cache_rows:
                    cname = str(crow.name or "").strip()
                    ext = os.path.splitext(cname)[1].lower()
                    if ext not in VIDEO_EXTS:
                        continue
                    cache_hits.append(
                        {
                            "path": _norm_path(crow.full_path),
                            "name": cname,
                            "fid": str(crow.fid or ""),
                            "size": int(crow.size or 0),
                            "is_dir": False,
                        }
                    )
                if cache_hits:
                    cloud_hits = cache_hits
                    if live_fallback_reason:
                        live_fallback_reasons.append(live_fallback_reason)
            else:
                live_expanded_dirs += 1
            for hit in cloud_hits:
                _add_file_item(hit)

    # 最小体积过滤（单位 MB）
    min_mb = max(0.0, float(min_file_size_mb or 0.0))
    filtered_small_count = 0
    if min_mb > 0:
        min_bytes = int(min_mb * 1024 * 1024)
        kept: list[dict[str, Any]] = []
        for it in expanded:
            sz = int(it.get("size") or 0)
            if sz == 0 and storage_kind == "local":
                p_str = _norm_path(it.get("path") or it.get("origin_path") or "")
                try:
                    if p_str and Path(p_str).is_file():
                        sz = int(Path(p_str).stat().st_size)
                except OSError:
                    sz = 0
            if sz > 0 and sz < min_bytes:
                filtered_small_count += 1
                continue
            kept.append(it)
        expanded = kept

    return expanded, {
        "expanded_dir_count": expanded_dir_count,
        "live_expanded_dirs": live_expanded_dirs,
        "live_fallback_reasons": live_fallback_reasons,
        "filtered_small_count": filtered_small_count,
        "truncated": truncated,
    }


# ---------------------------------------------------------------------------
# 3. 命名模板预设 / 分类去套娃 / 综艺整组编集覆写
# ---------------------------------------------------------------------------
def resolve_manual_templates(
    db: Session,
    *,
    naming_preset: str = "global",
    custom_tv_template: str = "",
    custom_movie_template: str = "",
    magic_regex_key: str = "",
) -> tuple[naming.NamingTemplates, dict[str, dict[str, str]] | None]:
    preset = str(naming_preset or "global").strip().lower()
    base = naming.resolve_templates(db)
    magic_map: dict[str, dict[str, str]] | None = None

    if preset == "standard":
        return (
            naming.NamingTemplates(
                movie_dir=base.movie_dir,
                tv_dir=base.tv_dir,
                season_folder=base.season_folder,
                movie_file=PRESET_STANDARD_MOVIE,
                tv_file=PRESET_STANDARD_TV,
            ),
            None,
        )
    if preset == "multi_version":
        return (
            naming.NamingTemplates(
                movie_dir=base.movie_dir,
                tv_dir=base.tv_dir,
                season_folder=base.season_folder,
                movie_file=PRESET_MULTI_VERSION_MOVIE,
                tv_file=PRESET_MULTI_VERSION_TV,
            ),
            None,
        )
    if preset == "magic_regex":
        mkey = str(magic_regex_key or "").strip()
        if mkey and not mkey.startswith("$"):
            mkey = "$" + mkey
        magic_map = magic_regex_service.get_enabled_magic_regex_map(db)
        return (
            naming.NamingTemplates(
                movie_dir=base.movie_dir,
                tv_dir=base.tv_dir,
                season_folder=base.season_folder,
                movie_file=mkey or base.movie_file,
                tv_file=mkey or base.tv_file,
            ),
            magic_map,
        )
    if preset == "custom":
        tv_tpl = str(custom_tv_template or "").strip() or base.tv_file
        mv_tpl = str(custom_movie_template or "").strip() or base.movie_file
        if tv_tpl.startswith("$") or mv_tpl.startswith("$"):
            magic_map = magic_regex_service.get_enabled_magic_regex_map(db)
        return (
            naming.NamingTemplates(
                movie_dir=base.movie_dir,
                tv_dir=base.tv_dir,
                season_folder=base.season_folder,
                movie_file=mv_tpl,
                tv_file=tv_tpl,
            ),
            magic_map,
        )

    # global
    if base.tv_file.startswith("$") or base.movie_file.startswith("$"):
        magic_map = magic_regex_service.get_enabled_magic_regex_map(db)
    return base, magic_map


def derive_manual_category(
    db: Session,
    *,
    media_type: str,
    tmdb_id: int | None,
    explicit_category: str,
    classify_by_type: bool,
    classify_by_category: bool,
    target_root: str,
    origin_path: str,
) -> str:
    """结合显式分类、按类型/按类别开关与目标根路径去套娃逻辑，推导最终分类相对段。"""
    cat = str(explicit_category or "").strip()
    if not cat and classify_by_category:
        details: dict[str, Any] | None = None
        if tmdb_id and media_type in ("movie", "tv"):
            try:
                configured, t_details, _uw, _ew, _ck = get_tmdb_detail_cached(
                    db,
                    media_type=media_type,  # type: ignore[arg-type]
                    tmdb_id=int(tmdb_id),
                )
                if configured and isinstance(t_details, dict):
                    details = t_details
            except Exception as exc:
                logger.debug("derive_manual_category tmdb lookup failed: %s", exc)
        try:
            rules_map = classify.load_rules(db, media_type=media_type, create_defaults=True)
            rules = rules_map.get(media_type) or []
            matched_rule = None
            if details:
                matched_rule, _ = classify.match_rule(rules, details)
            if matched_rule is None and origin_path:
                segs = classify.path_segments(origin_path)
                matched_rule = classify.match_rule_by_path(rules, segs)
            if matched_rule is not None:
                raw_target = str(getattr(matched_rule, "target", "") or getattr(matched_rule, "name", "") or "").strip()
                cat = raw_target.strip("/")
        except Exception as exc:
            logger.debug("derive_manual_category classify failed: %s", exc)
    elif not cat and classify_by_type:
        cat = "电影" if media_type == "movie" else "电视剧"

    if cat and target_root:
        cat = library_repair_service._dedup_category_against_root(target_root, cat)
    return cat


def resolve_manual_target_dir(
    *,
    target_root: str,
    category: str,
    folder_name: str,
    season_folder: str,
    media_type: str,
    action: str,
    parent_dir: str,
) -> str:
    """推导最终目标目录：避免 target_root 已含作品目录/季目录时发生双重套娃。"""
    if action == "rename" or not target_root:
        return parent_dir or "/"
    root_norm = _norm_path(target_root)
    leaf = root_norm.rstrip("/").rsplit("/", 1)[-1].strip().lower() if root_norm != "/" else ""
    if leaf and folder_name and leaf == folder_name.strip().lower():
        # 用户直接选了具体作品目录（如 /影视/综艺/现在就出发 (2023)），不再重复拼接作品目录名
        return library_repair_service._resolve_custom_target_dir(
            root_norm,
            media_type=media_type,
            season_folder=season_folder,
            do_rename=True,
        )
    if leaf and re.fullmatch(r"season\s*\d+|specials?", leaf, re.I):
        if season_folder and leaf != season_folder.strip().lower():
            parent = root_norm.rstrip("/").rsplit("/", 1)[0] or "/"
            return _join_path(parent, season_folder)
        return root_norm
    dir_parts = [p for p in (category, folder_name, season_folder) if p]
    return _join_path(root_norm, *dir_parts)


def _apply_variety_needs_confirm_row(
    db: Session,
    *,
    row: dict[str, Any],
    vplan: dict[str, Any],
    group_title: str,
    raw_mode: str,
    target_root: str,
    action: str,
    category_str: str,
    folder_name: str,
    tmdb_id_override: int | None,
    item_overrides_map: dict[str, dict[str, Any]] | None,
    ep_meta_cache: dict[str, dict[tuple[int, int], tuple[str, str]]],
) -> None:
    """处理 `tmdb_season` 等模式下的单条待确认行：填充候选预览并在命中人工确认覆写时生成最终目标路径。"""
    parent_dir = row["origin_path"].rsplit("/", 1)[0] if "/" in row["origin_path"] else "/"
    cand_season = vplan.get("candidate_season") if vplan.get("candidate_season") is not None else vplan.get("season")
    cand_episode = vplan.get("candidate_episode") if vplan.get("candidate_episode") is not None else vplan.get("episode")
    cand_file_name = str(vplan.get("candidate_file_name") or "").strip()
    if cand_season is not None:
        row["candidate_season"] = int(cand_season)
    if cand_episode is not None:
        row["candidate_episode"] = int(cand_episode)
    if cand_season is not None and cand_episode is not None and cand_file_name:
        cand_dir = resolve_manual_target_dir(
            target_root=target_root,
            category=category_str,
            folder_name=folder_name,
            season_folder=f"Season {int(cand_season):02d}",
            media_type="tv",
            action=action,
            parent_dir=parent_dir,
        )
        row["candidate_target_name"] = cand_file_name
        row["candidate_target_path"] = _join_path(cand_dir, cand_file_name)

    ov_key = str(row.get("origin_path") or "").strip()
    ov = (item_overrides_map or {}).get(ov_key)
    if isinstance(ov, dict) and bool(ov.get("confirm", True)):
        ov_s = ov.get("season")
        ov_e = ov.get("episode")
        eff_s = int(ov_s) if ov_s is not None else (int(cand_season) if cand_season is not None else None)
        eff_e = int(ov_e) if ov_e is not None else (int(cand_episode) if cand_episode is not None else None)
        if eff_s is not None and eff_e is not None and eff_s >= 0 and eff_e >= 1:
            same_as_cand = (
                cand_season is not None
                and cand_episode is not None
                and eff_s == int(cand_season)
                and eff_e == int(cand_episode)
            )
            if same_as_cand and cand_file_name:
                confirmed_name = cand_file_name
            else:
                from app.services.monitor_organize import tmdb_season_matcher

                ext = os.path.splitext(str(row.get("origin_name") or ""))[1] or ".mp4"
                s00_pad = int(vplan.get("s00_pad") or 2)
                min_w = s00_pad if eff_s == 0 else 2
                if same_as_cand:
                    ov_air_date = str(vplan.get("tmdb_air_date") or vplan.get("parsed_date") or "")
                    ov_tmdb_title = str(vplan.get("tmdb_title") or "")
                else:
                    if "loaded" not in ep_meta_cache:
                        eff_tid_for_meta = (
                            int(tmdb_id_override)
                            if tmdb_id_override not in (None, "") and str(tmdb_id_override).isdigit()
                            else None
                        )
                        ep_meta_cache["loaded"] = (
                            tmdb_season_matcher.load_tmdb_episode_meta_map(db, tmdb_id=eff_tid_for_meta)
                            if raw_mode == "tmdb_season" and eff_tid_for_meta is not None
                            else {}
                        )
                    meta_hit = ep_meta_cache["loaded"].get((eff_s, eff_e))
                    if meta_hit is not None:
                        ov_air_date = str(meta_hit[0] or vplan.get("parsed_date") or "")
                        ov_tmdb_title = str(meta_hit[1] or "")
                    else:
                        ov_air_date = str(vplan.get("parsed_date") or "")
                        ov_tmdb_title = ""
                    row["tmdb_air_date"] = ov_air_date
                    row["tmdb_title"] = ov_tmdb_title
                confirmed_name = tmdb_season_matcher.format_tmdb_season_filename(
                    show_title=group_title or "video",
                    season=eff_s,
                    episode=eff_e,
                    air_date=ov_air_date,
                    tmdb_title=ov_tmdb_title,
                    quality=str(vplan.get("quality") or ""),
                    ext=ext,
                    min_ep_width=min_w,
                )
            dst_dir = resolve_manual_target_dir(
                target_root=target_root,
                category=category_str,
                folder_name=folder_name,
                season_folder=f"Season {eff_s:02d}",
                media_type="tv",
                action=action,
                parent_dir=parent_dir,
            )
            row["needs_confirm"] = False
            row["confirmed_by_user"] = True
            row["season"] = eff_s
            row["episode"] = eff_e
            row["target_dir"] = dst_dir
            row["target_name"] = confirmed_name
            row["target_path"] = _join_path(dst_dir, confirmed_name)
            base_reason = str(row.get("match_reason") or "").strip()
            row["match_reason"] = (
                f"{base_reason}（已人工确认 S{eff_s:02d}E{eff_e:02d}）"
                if base_reason
                else f"已人工确认 S{eff_s:02d}E{eff_e:02d}"
            )
            return

    row["needs_confirm"] = True
    row["target_dir"] = parent_dir or "/"
    row["target_name"] = row["origin_name"]
    row["target_path"] = row["origin_path"]


def apply_variety_batch_overrides(
    db: Session,
    planned: list[dict[str, Any]],
    *,
    variety_mode: str,
    variety_extra_policy: str,
    target_root: str,
    action: str,
    category_str: str,
    folder_name_map: dict[int, str],
    tmdb_id_override: int | None = None,
    plan_warnings: list[str] | None = None,
    item_overrides_map: dict[str, dict[str, Any]] | None = None,
    tmdb_season_skip_unmatched: bool = False,
) -> None:
    """对手动整理规划结果应用综艺/全季编集覆写（date_seq / slot / tmdb_season / keep_name + 加更/先导去向），云盘与本地共用。"""
    raw_mode = str(variety_mode or "global").strip().lower()
    if raw_mode in ("", "global"):
        return
    if raw_mode not in ("date_seq", "slot", "tmdb_season", "keep_name"):
        return

    global_extra_policy, extra_kws = sys_settings.get_variety_extra_config(db)
    eff_extra_policy = str(variety_extra_policy or "").strip().lower() or global_extra_policy

    tv_indices = [idx for idx, row in enumerate(planned) if row.get("media_type") == "tv" and not row.get("excluded")]
    if not tv_indices:
        return

    # 按作品标题分组，组内排序编号
    groups: dict[str, list[int]] = {}
    for idx in tv_indices:
        key = str(planned[idx].get("title") or "video").strip().lower()
        groups.setdefault(key, []).append(idx)

    for _gkey, idxs in groups.items():
        first = planned[idxs[0]]
        group_title = str(first.get("title") or "video")
        members: list[dict[str, Any]] = []
        for idx in idxs:
            row = planned[idx]
            parent_dir = row["origin_path"].rsplit("/", 1)[0] if "/" in row["origin_path"] else ""
            members.append(
                {
                    "file": {
                        "fid": str(idx),
                        "name": row["origin_name"],
                    },
                    "season": row.get("season"),
                    "parent_dir": parent_dir,
                }
            )
        if raw_mode == "tmdb_season":
            from app.services.monitor_organize import tmdb_season_matcher

            eff_tid = int(tmdb_id_override) if tmdb_id_override not in (None, "") else None
            if eff_tid is None:
                if plan_warnings is not None:
                    plan_warnings.append("已选「TMDB 全季与特别篇精准归档」，请先填写或通过「搜片」锁定 TMDB ID 后再预览")
                for idx in idxs:
                    row = planned[idx]
                    row["needs_confirm"] = True
                    row["match_reason"] = "未锁定 TMDB ID，无法拉取全季分集表"
                    row["target_dir"] = row["origin_path"].rsplit("/", 1)[0] or "/"
                    row["target_name"] = row["origin_name"]
                    row["target_path"] = row["origin_path"]
                continue
            plan_map = tmdb_season_matcher.plan_tmdb_season_group(
                db,
                members,
                tmdb_id=eff_tid,
                show_title=group_title,
                extra_policy=eff_extra_policy,
                skip_unmatched=bool(tmdb_season_skip_unmatched),
            )
        else:
            plan_map = library_repair_service._plan_variety_group_renames(
                members,
                title=group_title,
                variety_mode=raw_mode,
                extra_policy=eff_extra_policy,
                extra_keywords=extra_kws,
            )
        ep_meta_cache: dict[str, dict[tuple[int, int], tuple[str, str]]] = {}
        for idx in idxs:
            row = planned[idx]
            vplan = plan_map.get(str(idx))
            if not vplan:
                continue
            if "confidence" in vplan:
                row["confidence"] = vplan["confidence"]
            if vplan.get("tmdb_title"):
                row["tmdb_title"] = vplan["tmdb_title"]
            if vplan.get("tmdb_air_date"):
                row["tmdb_air_date"] = vplan["tmdb_air_date"]
            if vplan.get("reason"):
                row["match_reason"] = str(vplan["reason"])
            if vplan.get("excluded"):
                row["excluded"] = True
                row["excluded_reason"] = str(vplan.get("reason") or "按衍生策略跳过")
                row["target_dir"] = row["origin_path"].rsplit("/", 1)[0] or "/"
                row["target_name"] = row["origin_name"]
                row["target_path"] = row["origin_path"]
                continue
            if vplan.get("needs_confirm"):
                _apply_variety_needs_confirm_row(
                    db,
                    row=row,
                    vplan=vplan,
                    group_title=group_title,
                    raw_mode=raw_mode,
                    target_root=target_root,
                    action=action,
                    category_str=category_str,
                    folder_name=folder_name_map.get(idx, ""),
                    tmdb_id_override=tmdb_id_override,
                    item_overrides_map=item_overrides_map,
                    ep_meta_cache=ep_meta_cache,
                )
                continue
            new_season = int(vplan.get("season") if vplan.get("season") is not None else (row.get("season") or 1))
            if vplan.get("episode") is not None:
                row["episode"] = int(vplan["episode"])
            new_name = row["origin_name"] if raw_mode == "keep_name" else str(vplan.get("file_name") or row["target_name"])
            season_folder = f"Season {new_season:02d}"
            parent_dir = row["origin_path"].rsplit("/", 1)[0] if "/" in row["origin_path"] else "/"
            dst_dir = resolve_manual_target_dir(
                target_root=target_root,
                category=category_str,
                folder_name=folder_name_map.get(idx, ""),
                season_folder=season_folder,
                media_type="tv",
                action=action,
                parent_dir=parent_dir,
            )
            row["season"] = new_season
            row["target_dir"] = dst_dir
            row["target_name"] = new_name
            row["target_path"] = _join_path(dst_dir, new_name)


# ---------------------------------------------------------------------------
# 4. 统一批次历史与一键回滚（云盘 + 本地 + 兼容旧 library_repair 批次）
# ---------------------------------------------------------------------------
def list_organize_batches(db: Session, *, limit: int = 30) -> dict[str, Any]:
    cap = max(1, min(100, int(limit or 30)))
    rows = (
        db.execute(
            select(OperationLog)
            .where(
                or_(
                    (OperationLog.module == "organize_records") & (OperationLog.action == "manual_organize"),
                    (OperationLog.module == "library_repair") & (OperationLog.action == "apply"),
                )
            )
            .order_by(OperationLog.id.desc())
            .limit(cap)
        )
        .scalars()
        .all()
    )

    rollback_rows = (
        db.execute(
            select(OperationLog.module, OperationLog.target_id, OperationLog.status)
            .where(
                OperationLog.module.in_(("organize_records", "library_repair")),
                OperationLog.action == "rollback",
            )
            .order_by(OperationLog.id.desc())
            .limit(300)
        )
        .all()
    )
    rolled_back_ids: set[str] = set()
    for _mod, tid, st in rollback_rows:
        if tid and str(st or "") in ("success", "partial"):
            rolled_back_ids.add(str(tid))

    items: list[dict[str, Any]] = []
    for row in rows:
        detail = _safe_json_loads(row.detail_json)
        is_legacy = row.module == "library_repair"
        moves = detail.get("moves") if isinstance(detail.get("moves"), list) else []
        storage_kind = "cloud" if is_legacy else str(detail.get("storage_kind") or "cloud")
        acc_name = str(detail.get("account_name") or row.target_name or "")
        succeeded = int(detail.get("succeeded") if detail.get("succeeded") is not None else detail.get("applied") or len(moves))
        failed = int(detail.get("failed") or 0)
        bid_str = str(row.id)
        is_rb = bid_str in rolled_back_ids or bool(detail.get("rolled_back"))
        can_rb = bool(moves) and not is_rb
        sample_moves = [
            {
                "origin_path": str(m.get("origin_path") or m.get("src_path") or ""),
                "target_path": str(m.get("target_path") or m.get("dst_path") or ""),
            }
            for m in moves[:3]
            if isinstance(m, dict)
        ]
        items.append(
            {
                "batch_id": int(row.id),
                "source_module": "library_repair" if is_legacy else "manual_organize",
                "source_label": "批量重整(旧)" if is_legacy else ("云盘手动整理" if storage_kind == "cloud" else "本地手动整理"),
                "storage_kind": storage_kind,
                "account_id": detail.get("account_id"),
                "account_name": acc_name,
                "action": str(detail.get("action") or ("repair" if is_legacy else "move")),
                "summary": str(row.summary or ""),
                "status": str(row.status or ""),
                "succeeded": succeeded,
                "failed": failed,
                "move_count": len(moves),
                "can_rollback": can_rb,
                "rolled_back": is_rb,
                "created_at": _to_utc_iso(getattr(row, "created_at", None)),
                "sample_moves": sample_moves,
            }
        )
    return {"items": items, "total": len(items)}


def rollback_organize_batch(
    db: Session,
    *,
    batch_id: int,
    actor: str = "",
    defer_media_sync: bool = False,
) -> dict[str, Any]:
    """一键回滚单次手动整理（云盘 + 本地）或旧版批量重整批次。"""
    from app.services import organize_records

    row = db.get(OperationLog, int(batch_id))
    if row is None:
        raise not_found("ORGANIZE_BATCH_NOT_FOUND", f"未找到整理批次 #{batch_id}")

    if row.module == "library_repair" and row.action == "apply":
        res = library_repair_service.rollback_library_repair(
            db,
            batch_id=int(batch_id),
            refresh_strm=not defer_media_sync,
        )
        return {
            "ok": bool(res.get("ok", True)),
            "batch_id": int(batch_id),
            "source_module": "library_repair",
            "storage_kind": "cloud",
            "restored": int(res.get("restored") or res.get("rolled_back") or 0),
            "failed": int(res.get("failed") or 0),
            "errors": list(res.get("errors") or []),
            "message": str(res.get("message") or "旧版批量重整批次已回滚"),
        }

    if not (row.module == "organize_records" and row.action == "manual_organize"):
        raise bad_request("VALIDATION_ERROR", f"批次 #{batch_id} 不是可回滚的手动整理记录")

    # 检查是否已回滚过
    existing_rb = (
        db.execute(
            select(OperationLog).where(
                OperationLog.module == "organize_records",
                OperationLog.action == "rollback",
                OperationLog.target_id == str(batch_id),
                OperationLog.status.in_(("success", "partial")),
            )
        )
        .scalars()
        .first()
    )
    if existing_rb is not None:
        raise bad_request("ALREADY_ROLLED_BACK", f"批次 #{batch_id} 已执行过回滚，请勿重复操作")

    detail = _safe_json_loads(row.detail_json)
    moves = detail.get("moves") if isinstance(detail.get("moves"), list) else []
    if not moves:
        raise bad_request("NOTHING_TO_ROLLBACK", f"批次 #{batch_id} 没有可回滚的文件变更记录")

    storage_kind = str(detail.get("storage_kind") or "cloud").strip().lower()
    account_id = detail.get("account_id")
    account_name = str(detail.get("account_name") or "").strip()

    adapter = None
    resolved_acc_id: int | None = int(account_id) if account_id else None
    resolved_acc_name = account_name
    if storage_kind == "cloud":
        acc = _resolve_drive_account(db, resolved_acc_id, account_name)
        if acc is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "回滚失败：未找到原批次对应的云盘账号")
        resolved_acc_id = int(acc.id)
        resolved_acc_name = str(acc.name or "")
        adapter, _ = resolve_write_adapter(db, resolved_acc_name, prefer_drive_type=str(acc.drive_type or ""))

    restored = 0
    failed = 0
    errors: list[str] = []
    touched_paths: list[str] = []
    rollback_dir_cache: dict[str, str] = {}

    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key

    rollback_lock_paths = [
        p
        for mv in moves
        if isinstance(mv, dict)
        for p in (_norm_path(mv.get("origin_path") or ""), _norm_path(mv.get("target_path") or ""))
        if p
    ] or ["/"]
    rollback_write_key = normalize_account_key(resolved_acc_name, is_local=(storage_kind == "local"))

    with acquire_account_write(
        rollback_write_key,
        paths=rollback_lock_paths,
        owner=f"manual_organize_rollback:{batch_id}",
        wait_seconds=60.0,
    ):
        try:
            for mv in reversed(moves):
                if not isinstance(mv, dict):
                    continue
                origin_path = _norm_path(mv.get("origin_path") or "")
                target_path = _norm_path(mv.get("target_path") or "")
                origin_name = str(mv.get("origin_name") or (origin_path.rsplit("/", 1)[-1] if origin_path else "")).strip()
                target_name = str(mv.get("target_name") or (target_path.rsplit("/", 1)[-1] if target_path else "")).strip()
                eff_action = str(mv.get("eff_action") or "move").strip().lower()
                if not origin_path or not target_path:
                    continue

                if storage_kind == "local":
                    try:
                        validate_local_organize_path(origin_path, field_name="origin_path")
                        validate_local_organize_path(target_path, field_name="target_path")
                        src_now = Path(target_path)
                        dst_orig = Path(origin_path)
                        if eff_action in ("hardlink", "symlink", "copy"):
                            if src_now.is_symlink() or src_now.is_file():
                                if dst_orig.exists():
                                    src_now.unlink()
                                    restored += 1
                                    touched_paths.append(target_path)
                                else:
                                    raise FileNotFoundError(f"原文件已不存在，为防数据丢失拒绝删除副本：{dst_orig}")
                            else:
                                raise FileNotFoundError(f"目标副本不存在：{src_now}")
                        else:
                            if not src_now.exists():
                                raise FileNotFoundError(f"当前位置文件不存在：{src_now}")
                            if dst_orig.exists() and str(dst_orig) != str(src_now):
                                raise FileExistsError(f"原位置已存在同名文件：{dst_orig}")
                            dst_orig.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(src_now), str(dst_orig))
                            restored += 1
                            touched_paths.extend([target_path, origin_path])
                    except Exception as exc:
                        failed += 1
                        errors.append(f"本地回滚失败 {target_path} -> {origin_path}: {exc}")
                else:
                    try:
                        fid = str(mv.get("fid") or "").strip() or applier.resolve_fid_with_fallback(adapter, target_path)
                        if not fid:
                            raise ValueError(f"云盘未找到待回滚文件：{target_path}")
                        origin_dir = origin_path.rsplit("/", 1)[0] or "/"
                        target_dir = target_path.rsplit("/", 1)[0] or "/"
                        if target_dir != origin_dir:
                            if getattr(adapter, "supports_move", True) is False:
                                raise ValueError("该网盘不支持移动，无法回滚目录迁移")
                            orig_dir_fid = applier.ensure_dir_path(adapter, origin_dir, rollback_dir_cache)
                            if not orig_dir_fid:
                                raise ValueError(f"云盘还原目录失败：{origin_dir}")
                            mresp = adapter.move_files([fid], orig_dir_fid)
                            if isinstance(mresp, dict) and mresp.get("code") not in (None, 0):
                                raise ValueError(f"云盘回滚移动失败：code={mresp.get('code')} {mresp.get('message') or ''}")
                        if origin_name and target_name != origin_name:
                            rresp = adapter.rename(fid, origin_name)
                            if isinstance(rresp, dict) and rresp.get("code") not in (None, 0):
                                raise ValueError(f"云盘回滚重命名失败：code={rresp.get('code')} {rresp.get('message') or ''}")
                        restored += 1
                        touched_paths.extend([target_path, origin_path])
                    except Exception as exc:
                        failed += 1
                        errors.append(f"云盘回滚失败 {target_path} -> {origin_path}: {exc}")
        finally:
            if storage_kind == "cloud" and resolved_acc_id and touched_paths:
                organize_records.invalidate_lsdir_cache_for_paths(db, account_id=resolved_acc_id, paths=touched_paths)
                acc_obj = db.get(DriveAccount, int(resolved_acc_id))
                if acc_obj is not None:
                    from app.services.cache_freshness_coordinator import notify_mutation

                    parent_dirs = [os.path.dirname(p) or "/" for p in touched_paths if p]
                    notify_mutation(
                        acc_obj,
                        parent_dirs or ["/"],
                        write_through_done=False,
                        invalidate_adapter_cache=True,
                        source="manual_organize:rollback",
                    )

    operation_logs.write_operation_log(
        db,
        module="organize_records",
        action="rollback",
        status="success" if failed == 0 else ("partial" if restored > 0 else "failed"),
        trigger="manual",
        target_type="manual_organize_batch",
        target_id=str(batch_id),
        target_name=f"回滚批次 #{batch_id}",
        summary=f"手动整理回滚（{storage_kind}）：已还原 {restored} / 失败 {failed}",
        detail={
            "batch_id": int(batch_id),
            "actor": actor,
            "storage_kind": storage_kind,
            "restored": restored,
            "failed": failed,
            "errors": errors[:20],
        },
    )
    db.flush()

    pending_sync: dict[str, Any] | None = None
    if restored > 0:
        pending_sync = {
            "storage_kind": storage_kind,
            "account_id": resolved_acc_id,
            "touched_paths": touched_paths,
            "trigger": "organize_records.manual_organize_rollback",
            "rebuild_strm": (storage_kind == "cloud"),
            "refresh_media": True,
        }
        if not defer_media_sync:
            sync_after_storage_mutation(db, **pending_sync)

    out: dict[str, Any] = {
        "ok": failed == 0,
        "batch_id": int(batch_id),
        "source_module": "manual_organize",
        "storage_kind": storage_kind,
        "restored": restored,
        "failed": failed,
        "errors": errors,
        "message": f"回滚完成：已还原 {restored} 个文件" + (f"，失败 {failed} 个" if failed else ""),
    }
    if defer_media_sync and pending_sync is not None:
        out["_media_sync_payload"] = pending_sync
    return out


# ---------------------------------------------------------------------------
# 5. 云盘 + 本地统一异步后台整理作业（自动进度条 + 安全停止）
# ---------------------------------------------------------------------------
def submit_manual_organize_job(payload: dict[str, Any], *, actor: str = "") -> dict[str, Any]:
    """将大目录手动整理提交给 BackgroundJobManager（云盘 + 本地双端支持，可安全停止与断线续看）。"""
    from app.services import organize_records

    storage_kind = str(payload.get("storage_kind") or "cloud").strip().lower()
    acc_tag = str(payload.get("account_id") or payload.get("account_name") or "local")
    item_cnt = len(payload.get("items") or [])
    job_name = f"手动整理（{'本地' if storage_kind == 'local' else '云盘'} · {item_cnt} 项）"

    def _worker(ctx: JobContext) -> dict[str, Any]:
        sess = SessionLocal()
        pending_sync: dict[str, Any] | None = None
        try:
            ctx.update(stage="planning", done=0, total=max(1, item_cnt), message="正在展开目录并计算整理计划…")

            def _on_progress(done: int, total: int, current_name: str) -> None:
                ctx.update(
                    stage="applying",
                    done=done,
                    total=total,
                    message=f"正在整理 ({done}/{total})：{current_name}",
                )

            res = organize_records.apply_manual_organize(
                sess,
                payload,
                actor=actor,
                defer_media_sync=True,
                progress_cb=_on_progress,
                cancel_event=ctx.cancel_event,
            )
            pending_sync = res.pop("_media_sync_payload", None)
            sess.commit()

            if isinstance(pending_sync, dict):
                ctx.update(stage="syncing", message="正在同步刷新 STRM 与媒体库…")
                try:
                    sync_after_storage_mutation(sess, **pending_sync)
                except Exception as sync_exc:
                    logger.warning("manual_organize async media sync failed: %s", sync_exc)

            stopped = bool(res.get("stopped"))
            succeeded = int(res.get("succeeded") or 0)
            skipped = int(res.get("skipped") or 0)
            failed = int(res.get("failed") or 0)
            summary_msg = (
                f"已安全停止（已整理 {succeeded} / 跳过 {skipped} / 失败 {failed}）"
                if stopped
                else f"整理完成：成功 {succeeded} / 跳过 {skipped} / 失败 {failed}"
            )
            ctx.finish(
                status="cancelled" if stopped else ("completed" if failed == 0 else "failed"),
                stage="done",
                done=succeeded + skipped + failed,
                total=max(1, succeeded + skipped + failed),
                message=summary_msg,
                result=res,
                error=(f"{failed} 个文件整理失败" if failed > 0 and not stopped else None),
            )
            return res
        except Exception:
            try:
                sess.rollback()
            except Exception as rb_exc:
                logger.debug("manual_organize job rollback warning: %s", rb_exc)
            raise
        finally:
            sess.close()

    snap = background_job_manager.submit(
        MANUAL_ORGANIZE_JOB_NS,
        _worker,
        name=job_name,
        dedup_key=f"manual_organize:{storage_kind}:{acc_tag}",
        on_duplicate="return_existing",
        max_concurrency=2,
        stoppable=True,
        persist_oplog=False,
    )
    return {
        "ok": True,
        "async": True,
        "job_id": snap["job_id"],
        "job": snap,
    }


def get_manual_organize_state() -> dict[str, Any]:
    jobs = background_job_manager.list_jobs(MANUAL_ORGANIZE_JOB_NS, limit=10)
    active = next((j for j in jobs if not j.get("finished")), None)
    latest = jobs[0] if jobs else None
    return {
        "running": active is not None,
        "active_job": active,
        "latest_job": latest,
        "jobs": jobs,
    }


def get_manual_organize_job(job_id: str) -> dict[str, Any]:
    snap = background_job_manager.get(MANUAL_ORGANIZE_JOB_NS, job_id)
    if snap is None:
        raise not_found("MANUAL_ORGANIZE_JOB_NOT_FOUND", f"未找到整理后台任务 {job_id}")
    return snap


def cancel_manual_organize_job(job_id: str) -> dict[str, Any]:
    snap = background_job_manager.cancel(
        MANUAL_ORGANIZE_JOB_NS,
        job_id,
        message="收到停止指令，将在当前文件处理完成后安全中止…",
    )
    if snap is None:
        raise not_found("MANUAL_ORGANIZE_JOB_NOT_FOUND", f"未找到整理后台任务 {job_id}")
    return snap


# ---------------------------------------------------------------------------
# 6. MP v2 风格一键文件夹/文件手动刮削（云盘 STRM + 本地 STRM + 本地实盘视频三合一）
# ---------------------------------------------------------------------------
def _scrape_local_video_file(
    db: Session,
    video_path: Path,
    *,
    media_type: str,
    tmdb_id: int | None,
    title: str,
    year: int | None,
    overwrite: bool,
    download_images: bool,
) -> tuple[bool, str]:
    """对本地非 STRM 真实视频文件直接生成 movie.nfo / tvshow.nfo + <stem>.nfo 与海报。"""
    parsed = identify.parse_media_name(video_path.name, parent_dir=str(video_path.parent))
    eff_mt = media_type if media_type in ("movie", "tv") else (parsed.media_type or "tv")
    eff_tmdb_id = int(tmdb_id) if tmdb_id else None
    eff_title = title.strip() or parsed.title or video_path.stem
    eff_year = year if year is not None else parsed.year
    eff_season = parsed.season if eff_mt == "tv" else None
    eff_episode = parsed.episode if eff_mt == "tv" else None

    if not eff_tmdb_id:
        res = identify.identify_file(
            db,
            file_name=video_path.name,
            parent_dir=str(video_path.parent),
            directory_title=identify.work_title_from_parent(str(video_path.parent)),
            media_type_hint=eff_mt,
            use_tmdb=True,
            ai_enabled=False,
        )
        if res.media_type in ("movie", "tv"):
            eff_mt = res.media_type
        if res.tmdb_id:
            try:
                eff_tmdb_id = int(res.tmdb_id)
            except (TypeError, ValueError):
                eff_tmdb_id = None
        if res.title:
            eff_title = res.title
        if res.year:
            eff_year = res.year
        if res.season is not None:
            eff_season = res.season
        if res.episode is not None:
            eff_episode = res.episode

    if eff_mt not in ("movie", "tv") or not eff_tmdb_id:
        return False, f"未能匹配到 TMDB ID：{video_path.name}"

    configured, details, _uw, _ew, _ck = get_tmdb_detail_cached(
        db,
        media_type=eff_mt,  # type: ignore[arg-type]
        tmdb_id=int(eff_tmdb_id),
    )
    if not configured or not isinstance(details, dict):
        return False, f"TMDB 未配置或未拉取到详情（ID={eff_tmdb_id}）"

    parent_dir = video_path.parent
    stem = video_path.stem
    proxy_item = SimpleNamespace(
        title=str(details.get("title") or details.get("name") or eff_title),
        year=eff_year,
        season=eff_season,
        episode=eff_episode,
        tmdb_id=eff_tmdb_id,
        file_name=video_path.name,
        target_name=video_path.name,
        origin_name=video_path.name,
    )
    try:
        if eff_mt == "movie":
            nfo_path = parent_dir / "movie.nfo"
            if overwrite or not nfo_path.exists():
                nfo_path.write_bytes(nfo_service.render_movie_nfo(proxy_item, details))
            if download_images:
                nfo_service.download_artwork_for_dir(parent_dir, details, overwrite=overwrite)
        else:
            show_dir = parent_dir.parent if parent_dir.name.lower().startswith("season") else parent_dir
            tvshow_nfo = show_dir / "tvshow.nfo"
            if overwrite or not tvshow_nfo.exists():
                tvshow_nfo.write_bytes(nfo_service.render_tvshow_nfo(proxy_item, details))
            ep_nfo = parent_dir / f"{stem}.nfo"
            if overwrite or not ep_nfo.exists():
                ep_nfo.write_bytes(nfo_service.render_episode_nfo(proxy_item, details))
            if download_images:
                nfo_service.download_artwork_for_dir(show_dir, details, overwrite=overwrite)
    except OSError as exc:
        return False, f"写入本地 NFO 失败：{exc}"
    return True, "scraped"


def run_manual_scrape(
    db: Session,
    *,
    storage_kind: str = "cloud",
    account_id: int | None = None,
    account_name: str = "",
    paths: list[str],
    is_dirs: list[bool] | None = None,
    media_type: str = "auto",
    tmdb_id: int | None = None,
    title: str = "",
    year: int | None = None,
    overwrite: bool = True,
    download_images: bool = True,
) -> dict[str, Any]:
    """MP v2 风格一键文件夹/文件手动刮削：支持绑定指定 TMDB ID 或自动识别。"""
    from app.services import organize_records

    clean_paths = [_norm_path(p) for p in (paths or []) if str(p or "").strip()]
    if not clean_paths:
        raise bad_request("VALIDATION_ERROR", "至少需要 1 个待刮削的文件或文件夹路径")

    eff_mt = str(media_type or "auto").strip().lower()
    if eff_mt not in ("auto", "movie", "tv"):
        eff_mt = "auto"

    strm_root = strm_scraper.resolve_strm_root(db)
    matched_items: list[StrmScrapeItem] = []
    seen_item_ids: set[int] = set()

    if strm_root.is_dir():
        try:
            strm_scraper.refresh_index(db, strm_root=str(strm_root))
        except Exception as exc:
            logger.warning("run_manual_scrape refresh_index warning: %s", exc)

        strm_root_res = strm_root.resolve()
        matched_rels: set[str] = set()
        pseudo_records: list[dict[str, Any]] = []

        for idx, p_str in enumerate(clean_paths):
            dir_flag = bool(is_dirs[idx]) if (is_dirs and idx < len(is_dirs)) else False
            if storage_kind == "local":
                try:
                    validate_local_organize_path(p_str, field_name="paths")
                    cand = Path(p_str).resolve()
                    if cand == strm_root_res or strm_root_res in cand.parents:
                        rel = "" if cand == strm_root_res else cand.relative_to(strm_root_res).as_posix()
                        if cand.is_dir():
                            dir_flag = True
                            stmt = select(StrmScrapeItem)
                            if rel:
                                stmt = stmt.where(
                                    or_(
                                        StrmScrapeItem.dir_rel == rel,
                                        StrmScrapeItem.dir_rel.like(f"{_escape_like(rel)}/%", escape="\\"),
                                    )
                                )
                            for it in db.scalars(stmt.limit(500)).all():
                                matched_rels.add(it.rel_path)
                        else:
                            matched_rels.add(rel)
                        continue
                except Exception as exc:
                    logger.debug("run_manual_scrape local strm probe skipped path=%s err=%s", p_str, exc)

            pseudo_records.append({"target_path": p_str, "origin_path": p_str, "is_dir": dir_flag})
            if not dir_flag:
                # 兜底：若用户传了文件夹但未传 is_dirs，也按目录前缀试一次
                pseudo_records.append({"target_path": p_str, "origin_path": p_str, "is_dir": True})

        if pseudo_records:
            strm_hits = organize_records.find_matching_strm_files(db, pseudo_records)
            for hit in strm_hits:
                try:
                    matched_rels.add(hit.resolve().relative_to(strm_root_res).as_posix())
                except ValueError as rel_exc:
                    logger.debug("run_manual_scrape skip out-of-root hit=%s err=%s", hit, rel_exc)
                    continue

        if matched_rels:
            for offset in range(0, len(matched_rels), 200):
                chunk = list(matched_rels)[offset : offset + 200]
                for it in db.scalars(select(StrmScrapeItem).where(StrmScrapeItem.rel_path.in_(chunk))).all():
                    if int(it.id) not in seen_item_ids:
                        seen_item_ids.add(int(it.id))
                        matched_items.append(it)

    scraped = 0
    skipped = 0
    failed = 0
    errors: list[str] = []

    if matched_items:
        mode = "overwrite" if overwrite else "missing_only"
        for it in matched_items:
            if tmdb_id:
                target_mt = eff_mt if eff_mt in ("movie", "tv") else (it.media_type if it.media_type in ("movie", "tv") else "tv")
                _upd, outcome = strm_scraper.rematch_item(
                    db,
                    int(it.id),
                    media_type=target_mt,
                    tmdb_id=int(tmdb_id),
                    title=title or None,
                    year=year,
                    lock=True,
                    rescrape=True,
                    download_images=download_images,
                    strm_root=str(strm_root),
                )
            else:
                if eff_mt in ("movie", "tv"):
                    it.media_type = eff_mt
                _upd, outcome = strm_scraper.scrape_one(
                    db,
                    int(it.id),
                    mode=mode,
                    download_images=download_images,
                    strm_root=str(strm_root),
                )
            if outcome == "scraped":
                scraped += 1
            elif outcome == "skipped":
                skipped += 1
            else:
                failed += 1
                if it.error:
                    errors.append(f"{it.file_name}: {it.error}")
        db.flush()
        msg = f"刮削完成：命中 {len(matched_items)} 个 STRM（成功 {scraped} / 跳过 {skipped} / 失败 {failed}）"
        return {
            "ok": failed == 0,
            "mode": "strm",
            "matched": len(matched_items),
            "scraped": scraped,
            "skipped": skipped,
            "failed": failed,
            "errors": errors[:20],
            "message": msg,
        }

    # 本地非 STRM 真实视频目录/文件直刮
    if storage_kind == "local":
        local_videos: list[Path] = []
        for p_str in clean_paths:
            validate_local_organize_path(p_str, field_name="paths")
            p_obj = Path(p_str)
            if p_obj.is_file() and p_obj.suffix.lower() in VIDEO_EXTS:
                local_videos.append(p_obj)
            elif p_obj.is_dir():
                for cur_root, dirnames, filenames in os.walk(p_obj, followlinks=False):
                    dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
                    for fname in sorted(filenames):
                        fp = Path(cur_root) / fname
                        if not fp.is_symlink() and fp.suffix.lower() in VIDEO_EXTS:
                            local_videos.append(fp)
                            if len(local_videos) >= 200:
                                break
                    if len(local_videos) >= 200:
                        break
        if local_videos:
            for vp in local_videos:
                ok_one, msg_one = _scrape_local_video_file(
                    db,
                    vp,
                    media_type=eff_mt,
                    tmdb_id=tmdb_id,
                    title=title,
                    year=year,
                    overwrite=overwrite,
                    download_images=download_images,
                )
                if ok_one:
                    scraped += 1
                else:
                    failed += 1
                    errors.append(msg_one)
            return {
                "ok": failed == 0,
                "mode": "local_video",
                "matched": len(local_videos),
                "scraped": scraped,
                "skipped": 0,
                "failed": failed,
                "errors": errors[:20],
                "message": f"本地目录刮削完成：命中 {len(local_videos)} 个视频（成功 {scraped} / 失败 {failed}）",
            }

    return {
        "ok": False,
        "mode": "strm" if storage_kind == "cloud" else "local",
        "matched": 0,
        "scraped": 0,
        "skipped": 0,
        "failed": 0,
        "errors": [],
        "message": (
            "未在本地 STRM 目录中找到对应的 .strm 文件，请先生成 STRM 后再刮削"
            if storage_kind == "cloud"
            else "目标路径下未找到可刮削的 .strm 或视频文件"
        ),
    }
