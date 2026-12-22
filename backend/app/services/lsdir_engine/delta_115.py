"""v2.48.1: 115 生活事件（life_behavior）工业级增量同步、分类语义落库与一键诊断模块。

对标 p115client + P115StrmHelper 真实运行机制：
1. 真实端点：ProAPI (`https://proapi.115.com/ios/behavior/detail`) 为主、WebAPI (`https://webapi.115.com/behavior/detail`) 兜底；
   支持 HTTP 405 双向自动切换与 3 次连续 405 → 24 小时 WebAPI 兜底窗口；
2. 自动确保开启开关：支持调用 `life.115.com/api/1.0/web/1.0/calendar/setoption` (`locus=1, open_life=1`)；
3. 双游标精确去重：同时推进 `last_event_id` (`from_id`) 与 `last_event_ts` (`from_time`)，按发生时间正序语义化处理；
4. 完整分类语义：
   - 上传 / 接收分享 / 复制文件 (`1, 2, 14, 23`)：已知父目录直接 O(1) 增量写入（含 `pick_code`/`sha1`/`size`），未知父目录通过 `get_dir_path_by_cid` 反查路径；
   - 新建目录 / 复制目录 (`17, 18`) 及目录型新增：有界深度定向同步新子树；
   - 移动 (`5, 6`) / 改名 (`20, 24`)：原地更新缓存并用 `_migrate_renamed_directory_descendants` 批量迁移目录后代前缀；
   - 删除 (`22`)：命中本地缓存精准移除（目录连带清理后代），未知 `fid` 时 Fail-Closed 不误删；
5. 全链路联动：落库后可选触发异步 STRM 增量重建，并联动 `monitor_organize.internal_hook` 唤醒命中的 115 监控整理源。
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import has_real_115_web_cookie as _has_real_115_web_cookie
from app.core.settings import settings
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.drive_account_lsdir_cache import (
    _migrate_renamed_directory_descendants, _set_relocated_path,
    _normalize_parent_path,
    delete_drive_account_lsdir_cache_subtree_by_path,
    upsert_drive_account_lsdir_items,
)
from .cache_versions import generation, match_paths, path_fields, real_path


def _new_strm_op(**kwargs: Any) -> Any:
    """Lazy import avoids incremental_ops -> lsdir_engine.cache_versions init cycle."""
    from app.services.dl302_strm_parts.incremental_ops import IncrementalStrmOp

    return IncrementalStrmOp(**kwargs)


def _apply_strm_ops(*args: Any, **kwargs: Any) -> dict[str, Any]:
    from app.services.dl302_strm_parts.incremental_ops import apply_incremental_strm_ops

    return apply_incremental_strm_ops(*args, **kwargs)

logger = logging.getLogger(__name__)

# v2.50.0 (M-21): 游标文件读写进程内互斥锁，配合唯一临时文件名防 Windows 竞态
_CURSOR_IO_LOCK = threading.Lock()
_SETOPTION_FAILURE_BACKOFF_SECONDS = 6 * 3600


def _busy_delta_result(account_id: int) -> dict[str, Any]:
    return {
        "ok": True,
        "skipped_busy": True,
        "account_id": int(account_id),
        "total_events": 0,
        "mutation_events": 0,
        "direct_ops": 0,
        "refreshed_dirs": 0,
        "cached_items": 0,
        "failed_dirs": 0,
        "strm_triggered": False,
        "message": "该账号正在扫描目录或同步生活事件，本次跳过，稍后再试",
    }


def cleanup_115_account_runtime_state(account_id: int) -> None:
    """v2.50.0 (m-04): 账号删除后清理 115 生活事件游标文件、互斥锁与实时守护内存状态。"""
    aid = int(account_id)
    with _CURSOR_IO_LOCK:
        path = _cursor_file_path(aid)
        try:
            if path.exists():
                path.unlink()
        except OSError as exc:
            logger.debug("cleanup 115 life cursor file skipped account_id=%s err=%s", aid, exc)
    try:
        from app.services.lsdir_engine.life_115_daemon import life_115_realtime_daemon

        life_115_realtime_daemon.cleanup_account_state(aid)
    except Exception as exc:
        logger.debug("cleanup 115 realtime daemon state skipped account_id=%s err=%s", aid, exc)

# 115 生活事件写变更类型（对齐 p115client / P115StrmHelper 完整写事件码）
LIFE_MUTATION_BEHAVIOR_TYPES: frozenset[int] = frozenset({1, 2, 5, 6, 14, 17, 18, 20, 22, 23, 24})
LIFE_CREATE_TYPES: frozenset[int] = frozenset({1, 2, 14, 17, 18, 23})
LIFE_MOVE_TYPES: frozenset[int] = frozenset({5, 6})
LIFE_RENAME_TYPES: frozenset[int] = frozenset({20, 24})
LIFE_DELETE_TYPES: frozenset[int] = frozenset({22})

LIFE_BEHAVIOR_TYPE_LABELS: dict[int, str] = {
    1: "上传图片",
    2: "上传文件",
    3: "标星图片",
    4: "标星文件",
    5: "移动图片",
    6: "移动文件",
    7: "浏览图片",
    8: "浏览视频",
    9: "浏览音频",
    10: "浏览文档",
    14: "接收分享",
    17: "新建目录",
    18: "复制目录",
    19: "目录标签",
    20: "目录改名",
    22: "删除文件",
    23: "复制文件",
    24: "文件改名",
}

_DEFAULT_LOOKBACK_SECONDS = 300
_MAX_DIRS_PER_DELTA = 50
_MAX_RECENT_EVENTS = 50
_MAX_REMOTE_PATH_LOOKUPS = 25
_MAX_SUBTREE_SYNC_DEPTH = 3
PROAPI_405_THRESHOLD = 3
WEB_FALLBACK_DURATION_SECONDS = 24 * 60 * 60


def _cursor_file_path(account_id: int) -> Path:
    base_dir = Path(settings.resolved_app_data_dir) / "cache" / "drive_account_lsdir_scan"
    return base_dir / f"account_{int(account_id)}_115_life_cursor.json"


def _write_cursor_payload_locked(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")  # media-fs-perm: allowed-private-data
    os.replace(tmp_path, path)


def load_115_life_cursor(account_id: int) -> dict[str, Any]:
    with _CURSOR_IO_LOCK:
        path = _cursor_file_path(account_id)
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError, TypeError) as exc:
            logger.debug("115 life cursor read skipped account_id=%s err=%s", account_id, exc)
            return {}


def save_115_life_cursor(
    account_id: int,
    cursor_ts: int,
    *,
    cursor_id: int | None = None,
    last_events: int = 0,
    last_mutation_events: int = 0,
    last_refreshed_dirs: int = 0,
    last_direct_ops: int = 0,
    last_strm_ops: dict[str, int] | None = None,
    active_channel: str | None = None,
    proapi_405_count: int | None = None,
    web_fallback_until: int | None = None,
    life_option_enabled: bool | None = None,
    setoption_failed_at: int | None = None,
    recent_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    with _CURSOR_IO_LOCK:
        path = _cursor_file_path(account_id)
        existing: dict[str, Any] = {}
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    existing = raw
            except (OSError, ValueError, TypeError):
                existing = {}
        payload: dict[str, Any] = {
            "account_id": int(account_id),
            "last_event_ts": int(cursor_ts),
            "last_event_id": int(cursor_id if cursor_id is not None else existing.get("last_event_id") or 0),
            "updated_at": int(time.time()),
            "last_events": int(last_events),
            "last_mutation_events": int(last_mutation_events),
            "last_refreshed_dirs": int(last_refreshed_dirs),
            "last_direct_ops": int(last_direct_ops),
            "last_strm_ops": dict(last_strm_ops) if last_strm_ops is not None else dict(existing.get("last_strm_ops") or {}),
            "active_channel": str(active_channel or existing.get("active_channel") or "proapi"),
            "proapi_405_count": int(proapi_405_count if proapi_405_count is not None else existing.get("proapi_405_count") or 0),
            "web_fallback_until": int(web_fallback_until if web_fallback_until is not None else existing.get("web_fallback_until") or 0),
            "life_option_enabled": bool(life_option_enabled) if life_option_enabled is not None else bool(existing.get("life_option_enabled", False)),
            "setoption_failed_at": int(setoption_failed_at if setoption_failed_at is not None else existing.get("setoption_failed_at") or 0),
            "recent_events": list(recent_events if recent_events is not None else (existing.get("recent_events") or []))[:_MAX_RECENT_EVENTS],
        }
        _write_cursor_payload_locked(path, payload)
        return payload


def update_115_life_health_meta(
    account_id: int,
    *,
    active_channel: str | None = None,
    proapi_405_count: int | None = None,
    web_fallback_until: int | None = None,
    life_option_enabled: bool | None = None,
    setoption_failed_at: int | None = None,
) -> dict[str, Any]:
    """v2.50.0 (M-21): 体检仅原子更新通道/开关元数据，严禁覆写并发推进中的业务游标 `last_event_ts`/`last_event_id`。"""
    with _CURSOR_IO_LOCK:
        path = _cursor_file_path(account_id)
        existing: dict[str, Any] = {}
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    existing = raw
            except (OSError, ValueError, TypeError):
                existing = {}
        payload = dict(existing)
        payload["account_id"] = int(account_id)
        if active_channel is not None:
            payload["active_channel"] = str(active_channel)
        if proapi_405_count is not None:
            payload["proapi_405_count"] = int(proapi_405_count)
        if web_fallback_until is not None:
            payload["web_fallback_until"] = int(web_fallback_until)
        if life_option_enabled is not None:
            payload["life_option_enabled"] = bool(life_option_enabled)
        if setoption_failed_at is not None:
            payload["setoption_failed_at"] = int(setoption_failed_at)
        _write_cursor_payload_locked(path, payload)
        return payload


def reset_115_life_cursor(account_id: int, *, lookback_hours: int = 0) -> dict[str, Any]:
    """v2.50.0 (UX-05): 重置 115 生活事件游标（可指定回溯小时数重新补同步）。"""
    now_ts = int(time.time())
    eff_hours = max(0, min(int(lookback_hours or 0), 168))
    target_ts = max(0, now_ts - eff_hours * 3600) if eff_hours > 0 else 0
    return save_115_life_cursor(
        int(account_id),
        target_ts,
        cursor_id=0,
        last_events=0,
        last_mutation_events=0,
        last_refreshed_dirs=0,
        last_direct_ops=0,
    )


def resolve_preferred_life_channel(state: dict[str, Any], now_ts: int | None = None) -> str:
    cur_ts = int(now_ts if now_ts is not None else time.time())
    fallback_until = int(state.get("web_fallback_until") or 0)
    if fallback_until > cur_ts:
        return "webapi"
    return "proapi"


def compute_405_failover_state(
    state: dict[str, Any],
    ev_res: dict[str, Any],
    *,
    now_ts: int | None = None,
) -> tuple[str, int, int]:
    """根据本次拉取结果更新 `(active_channel, proapi_405_count, web_fallback_until)`（对齐 P115StrmHelper 24h 容灾）。"""
    cur_ts = int(now_ts if now_ts is not None else time.time())
    proapi_405_count = int(state.get("proapi_405_count") or 0)
    web_fallback_until = int(state.get("web_fallback_until") or 0)
    if web_fallback_until <= cur_ts:
        web_fallback_until = 0

    channel_used = str(ev_res.get("channel") or ev_res.get("source") or "proapi").strip().lower()
    if channel_used not in ("proapi", "webapi"):
        channel_used = "webapi" if channel_used == "web" else "proapi"

    if ev_res.get("ok"):
        if bool(ev_res.get("webapi_405")):
            web_fallback_until = 0
            proapi_405_count = 0
        elif channel_used == "proapi":
            proapi_405_count = 0
            web_fallback_until = 0
        elif bool(ev_res.get("proapi_405")):
            proapi_405_count += 1
            if proapi_405_count >= PROAPI_405_THRESHOLD:
                web_fallback_until = cur_ts + WEB_FALLBACK_DURATION_SECONDS
                proapi_405_count = 0
                logger.warning("115 生活事件 ProAPI 连续 %s 次 405，自动切入 24 小时 WebAPI 兜底模式", PROAPI_405_THRESHOLD)
    return channel_used, proapi_405_count, web_fallback_until


def _join_posix(parent_path: str, name: str) -> str:
    base = _normalize_parent_path(parent_path)
    clean_name = str(name or "").strip().strip("/")
    if not clean_name:
        return base
    return f"/{clean_name}" if base == "/" else f"{base}/{clean_name}"


def _parent_posix(full_path: str) -> str:
    norm = _normalize_parent_path(full_path)
    if norm == "/" or "/" not in norm.lstrip("/"):
        return "/"
    return norm.rsplit("/", 1)[0] or "/"


def _ts_to_dt(ts_val: int) -> datetime | None:
    if int(ts_val or 0) <= 0:
        return None
    try:
        return datetime.fromtimestamp(int(ts_val), tz=timezone.utc)
    except (OSError, OverflowError, ValueError) as exc:
        logger.debug("115 life timestamp convert skipped ts=%s err=%s", ts_val, exc)
        return None


def _resolve_affected_cached_dirs(
    db: Session,
    *,
    account_id: int,
    candidate_fids: list[str],
    max_dirs: int = _MAX_DIRS_PER_DELTA,
) -> list[tuple[str, str]]:
    """通过 `(account_id, fid)` 索引把事件中的父目录 fid 映射为本地缓存目录 `(fid, full_path)`。"""
    clean_fids = [str(f).strip() for f in candidate_fids if str(f or "").strip()]
    if not clean_fids:
        return []
    resolved: dict[str, str] = {}
    if "0" in clean_fids:
        resolved["0"] = "/"
    non_root = [f for f in dict.fromkeys(clean_fids) if f != "0"]
    for start in range(0, len(non_root), 200):
        chunk = non_root[start : start + 200]
        rows = db.execute(
            select(
                DriveAccountLsdirCache.fid,
                real_path(),
                DriveAccountLsdirCache.is_dir,
            ).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.fid.in_(chunk),
            )
        ).all()
        for fid_val, full_path, is_dir in rows:
            if not bool(is_dir):
                continue
            fstr = str(fid_val or "").strip()
            pstr = _normalize_parent_path(str(full_path or ""))
            if fstr and pstr:
                resolved[fstr] = pstr
    items = list(resolved.items())
    items.sort(key=lambda pair: (len(pair[1]), pair[1]))
    return items[: max(1, int(max_dirs or _MAX_DIRS_PER_DELTA))]


def _lookup_row_by_fid(db: Session, account_id: int, fid: str) -> DriveAccountLsdirCache | None:
    fstr = str(fid or "").strip()
    if not fstr:
        return None
    return (
        db.execute(
            select(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.fid == fstr,
            )
        )
        .scalars()
        .first()
    )


def _ensure_ancestor_dirs(
    db: Session,
    *,
    account_id: int,
    ancestors: list[tuple[str, str]],
    dir_fid_cache: dict[str, str | None],
) -> None:
    """将远端反查到的缺失祖先目录补写入本地缓存，确保后续事件 O(1) 命中。"""
    if len(ancestors) <= 1:
        return
    prev_fid = "0"
    now_dt = datetime.now(timezone.utc)
    for anc_fid, anc_path in ancestors:
        fstr = str(anc_fid or "").strip()
        pnorm = _normalize_parent_path(anc_path)
        if not fstr or fstr == "0" or pnorm == "/":
            prev_fid = "0"
            continue
        dir_fid_cache[fstr] = pnorm
        existing = _lookup_row_by_fid(db, account_id, fstr)
        if existing is None:
            by_path = (
                db.execute(
                    select(DriveAccountLsdirCache).where(
                        DriveAccountLsdirCache.account_id == int(account_id),
                        match_paths(db, [pnorm]),
                    )
                )
                .scalars()
                .first()
            )
            if by_path is None:
                db.add(
                    DriveAccountLsdirCache(
                        account_id=int(account_id),
                        drive_type="115",
                        parent_fid=prev_fid,
                        fid=fstr,
                        **path_fields(pnorm, mysql=db.get_bind().dialect.name in ("mysql", "mariadb")),
                        name=pnorm.rsplit("/", 1)[-1][:512],
                        is_dir=True,
                        scanned_at=now_dt,
                    )
                )
                db.flush()
        prev_fid = fstr


def _load_account_sync_scope_roots(db: Session, account: DriveAccount) -> list[str]:
    """v2.50.0 (M-20): 提取账号显式同步/监控范围根路径（不依赖 parent_fid='0' 全盘兜底）。"""
    from app.models.monitor_source import MonitorSource
    from app.services.dl302_settings import (
        extract_dl302_cache_base_paths,
        extract_dl302_static_cache_base_path,
        extract_dl302_strm_scan_base_paths,
    )

    roots: list[str] = []
    seen: set[str] = set()

    def _add(raw_p: str | None) -> None:
        if not raw_p or not str(raw_p).strip():
            return
        norm = _normalize_parent_path(str(raw_p))
        if norm and norm not in seen:
            seen.add(norm)
            roots.append(norm)

    try:
        for p in extract_dl302_cache_base_paths(account):
            _add(p)
        _add(extract_dl302_static_cache_base_path(account))
        for p in extract_dl302_strm_scan_base_paths(account):
            _add(p)
    except Exception as exc:
        logger.debug("115 life scope extract from dl302_settings skipped account_id=%s err=%s", getattr(account, "id", None), exc)

    acc_name = str(getattr(account, "name", "") or "").strip()
    if acc_name:
        try:
            ms_paths = db.scalars(
                select(MonitorSource.dir_path).where(
                    MonitorSource.enabled.is_(True),
                    MonitorSource.account_name == acc_name,
                )
            ).all()
            for mp in ms_paths:
                _add(mp)
        except Exception as exc:
            logger.debug("115 life scope extract from MonitorSource skipped account=%s err=%s", acc_name, exc)
    return roots


def _path_in_scope_roots(path: str, scope_roots: list[str]) -> bool:
    if not scope_roots:
        return False
    norm = _normalize_parent_path(path)
    for root in scope_roots:
        if root == "/" or norm == root or norm.startswith(root + "/"):
            return True
    return False


def _migrate_dir_fid_cache_prefix(
    dir_fid_cache: dict[str, tuple[str, str | None]],
    old_path: str,
    new_path: str,
) -> None:
    """v2.50.0 (M-21): 目录改名/移动后同步迁移 dir_fid_cache 内所有后代目录路径。"""
    old_norm = _normalize_parent_path(old_path)
    new_norm = _normalize_parent_path(new_path)
    if old_norm == "/" or old_norm == new_norm:
        return
    old_pref = old_norm + "/"
    for k, (st, val) in list(dir_fid_cache.items()):
        if not val or st != "in_scope":
            continue
        if val == old_norm:
            dir_fid_cache[k] = ("in_scope", new_norm)
        elif val.startswith(old_pref):
            suffix = val[len(old_norm):]
            dir_fid_cache[k] = ("in_scope", _normalize_parent_path(new_norm + suffix))


def _prune_dir_fid_cache_prefix(
    dir_fid_cache: dict[str, tuple[str, str | None]],
    deleted_path: str,
) -> None:
    """v2.50.0 (M-21): 目录删除/移出范围后同步剔除 dir_fid_cache 内所有后代条目。"""
    del_norm = _normalize_parent_path(deleted_path)
    if del_norm == "/":
        return
    del_pref = del_norm + "/"
    for k, (_st, val) in list(dir_fid_cache.items()):
        if val and (val == del_norm or val.startswith(del_pref)):
            dir_fid_cache.pop(k, None)


def _pre_resolve_unknown_dir_fids(
    *,
    events: list[dict[str, Any]],
    known_fids: set[str],
    adapter: Any,
    max_lookups: int = _MAX_REMOTE_PATH_LOOKUPS,
) -> dict[str, dict[str, Any] | None]:
    """v2.50.0 (M-20): 在开启任何 DB 写锁前预先对未知目录 fid 执行远端 get_dir_path_by_cid 反查。"""
    if not hasattr(adapter, "get_dir_path_by_cid") or max_lookups <= 0:
        return {}
    unknown_fids: list[str] = []
    seen: set[str] = set()
    for ev in reversed(events):
        if not isinstance(ev, dict):
            continue
        btype = int(ev.get("behavior_type") or 0)
        if btype not in LIFE_MUTATION_BEHAVIOR_TYPES:
            continue
        pid = str(ev.get("parent_id") or "").strip()
        if pid and pid != "0" and pid not in known_fids and pid not in seen:
            seen.add(pid)
            unknown_fids.append(pid)
        is_dir = bool(ev.get("is_dir")) or btype in (17, 18, 20)
        fid = str(ev.get("file_id") or "").strip()
        if is_dir and fid and fid != "0" and fid not in known_fids and fid not in seen:
            seen.add(fid)
            unknown_fids.append(fid)

    resolved_map: dict[str, dict[str, Any] | None] = {}
    for cand_fid in unknown_fids[:max_lookups]:
        try:
            info = adapter.get_dir_path_by_cid(cand_fid)
            if isinstance(info, dict) and str(info.get("path") or "").strip():
                resolved_map[cand_fid] = info
            else:
                resolved_map[cand_fid] = None
        except Exception as exc:
            logger.debug("115 life pre-resolve cid=%s failed err=%s", cand_fid, exc)
            resolved_map[cand_fid] = None
    return resolved_map


def _resolve_dir_path_tristate(
    db: Session,
    *,
    account_id: int,
    fid: str,
    adapter: Any,
    dir_fid_cache: dict[str, tuple[str, str | None]],
    remote_budget: list[int],
    scope_roots: list[str],
    pre_resolved: dict[str, dict[str, Any] | None] | None = None,
) -> tuple[str, str | None]:
    """v2.50.0 (B-14/M-20): 三态解析目录归属 `("in_scope" | "out_of_scope" | "unresolved", path)`。

    - `"in_scope"`: 确认为同步/缓存范围内的目录；
    - `"out_of_scope"`: 远端明确反查到完整路径且不在同步范围与已缓存祖先树内；
    - `"unresolved"`: 远端反查失败/额度耗尽/适配器不支持（Fail-Closed，绝不触发误删）。
    """
    fstr = str(fid or "").strip()
    if not fstr:
        return "unresolved", None
    if fstr == "0":
        if scope_roots and "/" not in scope_roots:
            return "out_of_scope", "/"
        return "in_scope", "/"
    if fstr in dir_fid_cache:
        return dir_fid_cache[fstr]

    row = _lookup_row_by_fid(db, account_id, fstr)
    if row is not None and bool(row.is_dir):
        pnorm = _normalize_parent_path(row.full_path_overflow or row.full_path)
        dir_fid_cache[fstr] = ("in_scope", pnorm)
        return "in_scope", pnorm

    info: dict[str, Any] | None = None
    if pre_resolved is not None and fstr in pre_resolved:
        info = pre_resolved[fstr]
    else:
        if remote_budget[0] <= 0 or not hasattr(adapter, "get_dir_path_by_cid"):
            dir_fid_cache[fstr] = ("unresolved", None)
            return "unresolved", None
        remote_budget[0] -= 1
        try:
            raw_info = adapter.get_dir_path_by_cid(fstr)
            info = raw_info if isinstance(raw_info, dict) and str(raw_info.get("path") or "").strip() else None
        except Exception as exc:
            logger.debug("115 life remote cid lookup failed cid=%s err=%s", fstr, exc)
            info = None

    if not isinstance(info, dict) or not str(info.get("path") or "").strip():
        dir_fid_cache[fstr] = ("unresolved", None)
        return "unresolved", None

    resolved_path = _normalize_parent_path(str(info["path"]))
    ancestors = list(info.get("ancestors") or [])
    anc_fids = [str(af).strip() for af, _ in ancestors if str(af or "").strip() and str(af).strip() != "0"]

    # 仅依据显式 scope_roots 或已有缓存祖先判断归属（彻底移除 parent_fid == '0' 全盘兜底，避免私密目录误入库）
    in_scope = _path_in_scope_roots(resolved_path, scope_roots)
    if not in_scope and anc_fids:
        hit = db.execute(
            select(DriveAccountLsdirCache.id).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.fid.in_(anc_fids),
            ).limit(1)
        ).first()
        in_scope = hit is not None

    if not in_scope:
        dir_fid_cache[fstr] = ("out_of_scope", resolved_path)
        return "out_of_scope", resolved_path

    # 补写缺失祖先目录（传入扁平映射给 _ensure_ancestor_dirs，再回填三态缓存）
    anc_flat: dict[str, str | None] = {}
    _ensure_ancestor_dirs(db, account_id=account_id, ancestors=ancestors, dir_fid_cache=anc_flat)
    for af, ap in anc_flat.items():
        if ap:
            dir_fid_cache[af] = ("in_scope", ap)
    dir_fid_cache[fstr] = ("in_scope", resolved_path)
    return "in_scope", resolved_path


def _upsert_single_event_row(
    db: Session,
    *,
    account_id: int,
    parent_fid: str,
    parent_path: str,
    file_id: str,
    file_name: str,
    is_dir: bool,
    file_size: int = 0,
    pick_code: str = "",
    sha1: str = "",
    update_time: int = 0,
) -> str:
    """将单条 115 生活事件直接增量落入 `DriveAccountLsdirCache`（0 次多余 `ls_dir`）。"""
    full_path = _join_posix(parent_path, file_name)
    now_dt = datetime.now(timezone.utc)
    remote_dt = _ts_to_dt(update_time)
    row = _lookup_row_by_fid(db, account_id, file_id)
    fields = path_fields(full_path, mysql=db.get_bind().dialect.name in ("mysql", "mariadb"))
    by_path = db.scalar(select(DriveAccountLsdirCache).where(
        DriveAccountLsdirCache.account_id == int(account_id),
        match_paths(db, [full_path]),
    ))
    if row is not None and by_path is not None and row.id != by_path.id:
        # v2.50.0 (m-07): 冲突目标为目录时连带清理旧目录子树，避免残留孤儿后代
        if bool(by_path.is_dir):
            delete_drive_account_lsdir_cache_subtree_by_path(
                db, account_id=int(account_id), full_path=_normalize_parent_path(by_path.full_path_overflow or by_path.full_path)
            )
        else:
            db.delete(by_path)
        db.flush()
    target = row or by_path
    if target is None:
        target = DriveAccountLsdirCache(
            account_id=int(account_id),
            drive_type="115",
            parent_fid=str(parent_fid or "0"),
            fid=str(file_id),
            pick_code=str(pick_code or "")[:128] or None,
            content_hash=str(sha1 or "")[:128] or None,
            **fields, source_epoch=generation(now_dt),
            name=str(file_name)[:512],
            is_dir=bool(is_dir),
            size=None if is_dir else max(0, int(file_size or 0)),
            updated_at_remote=remote_dt,
            scanned_at=now_dt,
        )
        db.add(target)
    else:
        old_path = _normalize_parent_path(target.full_path_overflow or target.full_path)
        target.parent_fid = str(parent_fid or "0")
        target.fid = str(file_id)
        target.full_path, target.full_path_overflow = fields["full_path"], fields["full_path_overflow"]
        target.source_epoch = (target.source_epoch or 0) + 1
        target.name = str(file_name)[:512]
        target.is_dir = bool(is_dir)
        if pick_code:
            target.pick_code = str(pick_code)[:128]
        if sha1:
            target.content_hash = str(sha1)[:128]
        if not is_dir and int(file_size or 0) > 0:
            target.size = int(file_size)
        if remote_dt is not None:
            target.updated_at_remote = remote_dt
        target.scanned_at = now_dt
        db.flush()
        if bool(is_dir) and old_path != "/" and old_path != full_path:
            _migrate_renamed_directory_descendants(
                db,
                account_id=int(account_id),
                old_full_path=old_path,
                new_full_path=full_path,
            )
    db.flush()
    return full_path


def _apply_semantic_life_events(
    db: Session,
    *,
    account_id: int,
    events: list[dict[str, Any]],
    adapter: Any,
    max_dirs: int,
    scope_roots: list[str] | None = None,
    pre_resolved: dict[str, dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """按发生时间正序分类处理全部 115 写事件，输出直接变更统计、待刷新目录队列与事件流水。"""
    eff_scope_roots = list(scope_roots or [])
    dir_fid_cache: dict[str, tuple[str, str | None]] = {}
    remote_budget = [_MAX_REMOTE_PATH_LOOKUPS]
    # 预先批量加载已知父目录 fid → path，减少单条 SQL 往返
    seed_fids: list[str] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        if int(ev.get("behavior_type") or 0) not in LIFE_MUTATION_BEHAVIOR_TYPES:
            continue
        pid = str(ev.get("parent_id") or "").strip()
        if pid:
            seed_fids.append(pid)
        if bool(ev.get("is_dir")) and str(ev.get("file_id") or "").strip():
            seed_fids.append(str(ev["file_id"]).strip())
    for dfid, dpath in _resolve_affected_cached_dirs(db, account_id=account_id, candidate_fids=seed_fids, max_dirs=max(max_dirs * 4, 200)):
        if dfid == "0":
            if eff_scope_roots and "/" not in eff_scope_roots:
                dir_fid_cache["0"] = ("out_of_scope", "/")
            else:
                dir_fid_cache["0"] = ("in_scope", "/")
        else:
            dir_fid_cache[dfid] = ("in_scope", dpath)

    # M-20: 若未预先远端反查，在产生任何 DB 写锁（db.add/flush）前先批量完成未知 cid 远端查询
    if pre_resolved is None:
        known_fids = {k for k, (st, _v) in dir_fid_cache.items() if st == "in_scope"}
        pre_resolved = _pre_resolve_unknown_dir_fids(
            events=events,
            known_fids=known_fids,
            adapter=adapter,
            max_lookups=_MAX_REMOTE_PATH_LOOKUPS,
        )

    dirs_to_refresh: dict[str, tuple[str, bool]] = {}  # fid -> (dir_path, recursive_subtree)
    affected_paths: set[str] = set()
    monitor_wakeup_paths: set[str] = set()
    unresolved_parent_paths: set[str] = set()
    strm_ops: list[Any] = []
    event_logs: list[dict[str, Any]] = []
    counts = {
        "mutation": 0,
        "created": 0,
        "moved": 0,
        "renamed": 0,
        "deleted": 0,
        "direct_ops": 0,
        "skipped_outside": 0,
        "unresolved_dirs": 0,
    }

    # 按时间正序回放（behavior/detail 返回的是倒序）
    for ev in reversed(events):
        if not isinstance(ev, dict):
            continue
        btype = int(ev.get("behavior_type") or 0)
        if btype not in LIFE_MUTATION_BEHAVIOR_TYPES:
            continue
        counts["mutation"] += 1
        fid = str(ev.get("file_id") or "").strip()
        pid = str(ev.get("parent_id") or "").strip()
        fname = str(ev.get("file_name") or "").strip()
        is_dir = bool(ev.get("is_dir")) or btype in (17, 18, 20)
        fsize = int(ev.get("file_size") or 0)
        pick_code = str(ev.get("pick_code") or "").strip()
        sha1 = str(ev.get("sha1") or "").strip()
        utime = int(ev.get("update_time") or 0)
        label = LIFE_BEHAVIOR_TYPE_LABELS.get(btype, f"事件#{btype}")

        action_note = "ignored"
        target_path_display = fname or fid or pid

        if btype in LIFE_DELETE_TYPES:
            existing = _lookup_row_by_fid(db, account_id, fid) if fid else None
            if existing is not None:
                old_path = _normalize_parent_path(existing.full_path_overflow or existing.full_path)
                old_parent = _parent_posix(old_path)
                if bool(existing.is_dir):
                    delete_drive_account_lsdir_cache_subtree_by_path(db, account_id=account_id, full_path=old_path)
                    _prune_dir_fid_cache_prefix(dir_fid_cache, old_path)
                else:
                    db.execute(delete(DriveAccountLsdirCache).where(DriveAccountLsdirCache.id == existing.id))
                    db.flush()
                counts["deleted"] += 1
                counts["direct_ops"] += 1
                affected_paths.add(old_parent)
                # M-22: 删除事件不唤醒监控整理（只更新缓存与可选 STRM）
                strm_ops.append(_new_strm_op(op="delete", full_path=old_path, is_dir=bool(existing.is_dir), fid=fid))
                target_path_display = old_path
                action_note = "deleted"
            else:
                p_status, parent_path = (
                    _resolve_dir_path_tristate(
                        db,
                        account_id=account_id,
                        fid=pid,
                        adapter=adapter,
                        dir_fid_cache=dir_fid_cache,
                        remote_budget=remote_budget,
                        scope_roots=eff_scope_roots,
                        pre_resolved=pre_resolved,
                    )
                    if pid
                    else ("unresolved", None)
                )
                if p_status == "in_scope" and parent_path and not fid:
                    dirs_to_refresh.setdefault(pid, (parent_path, False))
                    action_note = "queued_parent_refresh"
                else:
                    counts["skipped_outside"] += 1
                    action_note = "skipped_unknown"

        elif btype in LIFE_RENAME_TYPES:
            existing = _lookup_row_by_fid(db, account_id, fid) if fid else None
            if existing is not None and fname:
                old_path = _normalize_parent_path(existing.full_path_overflow or existing.full_path)
                parent_path = _parent_posix(old_path)
                new_path = _join_posix(parent_path, fname)
                if new_path != old_path:
                    dup = (
                        db.execute(
                            select(DriveAccountLsdirCache).where(
                                DriveAccountLsdirCache.account_id == int(account_id),
                                match_paths(db, [new_path]),
                                DriveAccountLsdirCache.id != existing.id,
                            )
                        )
                        .scalars()
                        .first()
                    )
                    if dup is not None:
                        if bool(dup.is_dir):
                            delete_drive_account_lsdir_cache_subtree_by_path(
                                db, account_id=account_id, full_path=_normalize_parent_path(dup.full_path_overflow or dup.full_path)
                            )
                            _prune_dir_fid_cache_prefix(dir_fid_cache, _normalize_parent_path(dup.full_path_overflow or dup.full_path))
                        else:
                            db.delete(dup)
                        db.flush()
                    existing.name = fname[:512]
                    _set_relocated_path(existing, new_path)
                    if utime > 0:
                        existing.updated_at_remote = _ts_to_dt(utime)
                    existing.scanned_at = datetime.now(timezone.utc)
                    db.flush()
                    if bool(existing.is_dir):
                        _migrate_renamed_directory_descendants(
                            db, account_id=account_id, old_full_path=old_path, new_full_path=new_path
                        )
                        _migrate_dir_fid_cache_prefix(dir_fid_cache, old_path, new_path)
                        dir_fid_cache[fid] = ("in_scope", new_path)
                    counts["renamed"] += 1
                    counts["direct_ops"] += 1
                    affected_paths.add(parent_path)
                    affected_paths.add(new_path if bool(existing.is_dir) else parent_path)
                    monitor_wakeup_paths.add(new_path if bool(existing.is_dir) else parent_path)
                    strm_ops.append(
                        _new_strm_op(
                            op="move",
                            full_path=new_path,
                            old_path=old_path,
                            is_dir=bool(existing.is_dir),
                            fid=fid,
                            pick_code=str(existing.pick_code or ""),
                            file_size=int(existing.size or 0),
                        )
                    )
                    target_path_display = f"{old_path} -> {new_path}"
                    action_note = "renamed"
                else:
                    action_note = "unchanged"
            else:
                p_status, parent_path = (
                    _resolve_dir_path_tristate(
                        db,
                        account_id=account_id,
                        fid=pid,
                        adapter=adapter,
                        dir_fid_cache=dir_fid_cache,
                        remote_budget=remote_budget,
                        scope_roots=eff_scope_roots,
                        pre_resolved=pre_resolved,
                    )
                    if pid
                    else ("unresolved", None)
                )
                if p_status == "in_scope" and parent_path:
                    dirs_to_refresh.setdefault(pid, (parent_path, False))
                    target_path_display = parent_path
                    action_note = "queued_parent_refresh"
                else:
                    counts["skipped_outside"] += 1
                    action_note = "skipped_outside"

        elif btype in LIFE_MOVE_TYPES:
            existing = _lookup_row_by_fid(db, account_id, fid) if fid else None
            dst_status, new_parent_path = (
                _resolve_dir_path_tristate(
                    db,
                    account_id=account_id,
                    fid=pid,
                    adapter=adapter,
                    dir_fid_cache=dir_fid_cache,
                    remote_budget=remote_budget,
                    scope_roots=eff_scope_roots,
                    pre_resolved=pre_resolved,
                )
                if pid
                else ("unresolved", None)
            )
            if existing is not None and dst_status == "in_scope" and new_parent_path is not None:
                old_path = _normalize_parent_path(existing.full_path_overflow or existing.full_path)
                old_parent = _parent_posix(old_path)
                eff_name = fname or existing.name
                new_path = _upsert_single_event_row(
                    db,
                    account_id=account_id,
                    parent_fid=pid,
                    parent_path=new_parent_path,
                    file_id=fid,
                    file_name=eff_name,
                    is_dir=bool(existing.is_dir),
                    file_size=fsize or int(existing.size or 0),
                    pick_code=pick_code or str(existing.pick_code or ""),
                    sha1=sha1 or str(existing.content_hash or ""),
                    update_time=utime,
                )
                if bool(existing.is_dir):
                    _migrate_dir_fid_cache_prefix(dir_fid_cache, old_path, new_path)
                    dir_fid_cache[fid] = ("in_scope", new_path)
                counts["moved"] += 1
                counts["direct_ops"] += 1
                affected_paths.add(old_parent)
                affected_paths.add(new_parent_path)
                monitor_wakeup_paths.add(new_parent_path)
                strm_ops.append(
                    _new_strm_op(
                        op="move",
                        full_path=new_path,
                        old_path=old_path,
                        is_dir=bool(existing.is_dir),
                        fid=fid,
                        pick_code=pick_code or str(existing.pick_code or ""),
                        file_size=fsize or int(existing.size or 0),
                    )
                )
                target_path_display = f"{old_path} -> {new_path}"
                action_note = "moved"
            elif existing is not None and dst_status == "out_of_scope":
                # 仅在远端明确确认目标目录在同步范围外时才移除旧缓存与 .strm（B-14）
                old_path = _normalize_parent_path(existing.full_path_overflow or existing.full_path)
                old_parent = _parent_posix(old_path)
                if bool(existing.is_dir):
                    delete_drive_account_lsdir_cache_subtree_by_path(db, account_id=account_id, full_path=old_path)
                    _prune_dir_fid_cache_prefix(dir_fid_cache, old_path)
                else:
                    db.execute(delete(DriveAccountLsdirCache).where(DriveAccountLsdirCache.id == existing.id))
                    db.flush()
                counts["moved"] += 1
                counts["direct_ops"] += 1
                affected_paths.add(old_parent)
                # M-22: 移出同步范围不唤醒监控整理
                strm_ops.append(_new_strm_op(op="delete", full_path=old_path, is_dir=bool(existing.is_dir), fid=fid))
                target_path_display = old_path
                action_note = "moved_out_removed"
            elif existing is not None and dst_status == "unresolved":
                # B-14 Fail-Closed: 目标目录反查失败/额度耗尽，严禁删除本地缓存与 .strm，留待下次定向对账
                old_path = _normalize_parent_path(existing.full_path_overflow or existing.full_path)
                old_parent = _parent_posix(old_path)
                counts["unresolved_dirs"] += 1
                unresolved_parent_paths.add(old_parent)
                target_path_display = old_path
                action_note = "skipped_unresolved_dst"
            elif dst_status == "in_scope" and new_parent_path is not None:
                if fid and fname and not is_dir and pick_code and (fsize > 0 or sha1):
                    new_path = _upsert_single_event_row(
                        db,
                        account_id=account_id,
                        parent_fid=pid,
                        parent_path=new_parent_path,
                        file_id=fid,
                        file_name=fname,
                        is_dir=False,
                        file_size=fsize,
                        pick_code=pick_code,
                        sha1=sha1,
                        update_time=utime,
                    )
                    counts["moved"] += 1
                    counts["direct_ops"] += 1
                    affected_paths.add(new_parent_path)
                    monitor_wakeup_paths.add(new_parent_path)
                    strm_ops.append(
                        _new_strm_op(
                            op="upsert",
                            full_path=new_path,
                            is_dir=False,
                            fid=fid,
                            pick_code=pick_code,
                            file_size=fsize,
                        )
                    )
                    target_path_display = new_path
                    action_note = "moved_in_direct"
                else:
                    dirs_to_refresh[pid] = (new_parent_path, True)
                    if is_dir and fid and fname:
                        child_path = _upsert_single_event_row(
                            db,
                            account_id=account_id,
                            parent_fid=pid,
                            parent_path=new_parent_path,
                            file_id=fid,
                            file_name=fname,
                            is_dir=True,
                            update_time=utime,
                        )
                        dir_fid_cache[fid] = ("in_scope", child_path)
                        dirs_to_refresh[fid] = (child_path, True)
                    target_path_display = new_parent_path
                    action_note = "queued_move_refresh"
            else:
                if dst_status == "unresolved":
                    counts["unresolved_dirs"] += 1
                    action_note = "skipped_unresolved"
                else:
                    counts["skipped_outside"] += 1
                    action_note = "skipped_outside"

        else:  # LIFE_CREATE_TYPES: 1, 2, 14, 17, 18, 23
            p_status, parent_path = (
                _resolve_dir_path_tristate(
                    db,
                    account_id=account_id,
                    fid=pid,
                    adapter=adapter,
                    dir_fid_cache=dir_fid_cache,
                    remote_budget=remote_budget,
                    scope_roots=eff_scope_roots,
                    pre_resolved=pre_resolved,
                )
                if pid
                else ("unresolved", None)
            )
            if p_status == "in_scope" and parent_path is not None:
                if not is_dir and fid and fname and pick_code and (fsize > 0 or sha1):
                    new_path = _upsert_single_event_row(
                        db,
                        account_id=account_id,
                        parent_fid=pid,
                        parent_path=parent_path,
                        file_id=fid,
                        file_name=fname,
                        is_dir=False,
                        file_size=fsize,
                        pick_code=pick_code,
                        sha1=sha1,
                        update_time=utime,
                    )
                    counts["created"] += 1
                    counts["direct_ops"] += 1
                    affected_paths.add(parent_path)
                    monitor_wakeup_paths.add(parent_path)
                    strm_ops.append(
                        _new_strm_op(
                            op="upsert",
                            full_path=new_path,
                            is_dir=False,
                            fid=fid,
                            pick_code=pick_code,
                            file_size=fsize,
                        )
                    )
                    target_path_display = new_path
                    action_note = "created_direct"
                elif is_dir and fid and fname:
                    child_path = _upsert_single_event_row(
                        db,
                        account_id=account_id,
                        parent_fid=pid,
                        parent_path=parent_path,
                        file_id=fid,
                        file_name=fname,
                        is_dir=True,
                        update_time=utime,
                    )
                    dir_fid_cache[fid] = ("in_scope", child_path)
                    counts["created"] += 1
                    counts["direct_ops"] += 1
                    affected_paths.add(parent_path)
                    affected_paths.add(child_path)
                    monitor_wakeup_paths.add(child_path)
                    if btype in (2, 14, 18):
                        dirs_to_refresh[fid] = (child_path, True)
                    target_path_display = child_path
                    action_note = "created_dir"
                else:
                    # 最小事件载荷（无 file_name，例如精简接口或单测桩）：退回单层刷新父目录
                    dirs_to_refresh.setdefault(pid, (parent_path, False))
                    cached_self = dir_fid_cache.get(fid) if is_dir and fid else None
                    if cached_self and cached_self[0] == "in_scope" and cached_self[1]:
                        dirs_to_refresh.setdefault(fid, (str(cached_self[1]), False))
                    target_path_display = parent_path
                    action_note = "queued_parent_refresh"
            elif is_dir and fid:
                d_status, dir_path = _resolve_dir_path_tristate(
                    db,
                    account_id=account_id,
                    fid=fid,
                    adapter=adapter,
                    dir_fid_cache=dir_fid_cache,
                    remote_budget=remote_budget,
                    scope_roots=eff_scope_roots,
                    pre_resolved=pre_resolved,
                )
                if d_status == "in_scope" and dir_path:
                    dirs_to_refresh.setdefault(fid, (dir_path, btype in (2, 14, 18)))
                    target_path_display = dir_path
                    action_note = "queued_dir_refresh"
                else:
                    if d_status == "unresolved":
                        counts["unresolved_dirs"] += 1
                        action_note = "skipped_unresolved"
                    else:
                        counts["skipped_outside"] += 1
                        action_note = "skipped_outside"
            else:
                if p_status == "unresolved":
                    counts["unresolved_dirs"] += 1
                    action_note = "skipped_unresolved"
                else:
                    counts["skipped_outside"] += 1
                    action_note = "skipped_outside"

        event_logs.append(
            {
                "id": str(ev.get("id") or ""),
                "behavior_type": btype,
                "label": label,
                "file_name": fname or target_path_display,
                "path": target_path_display,
                "is_dir": is_dir,
                "action": action_note,
                "update_time": utime,
            }
        )

    return {
        "counts": counts,
        "dirs_to_refresh": dirs_to_refresh,
        "affected_paths": affected_paths,
        "monitor_wakeup_paths": monitor_wakeup_paths,
        "unresolved_parent_paths": unresolved_parent_paths,
        "strm_ops": strm_ops,
        "event_logs": list(reversed(event_logs)),  # 最新在前，便于前端展示
    }


def _refresh_queued_dirs(
    db: Session,
    *,
    account_id: int,
    adapter: Any,
    dirs_to_refresh: dict[str, tuple[str, bool]],
    max_dirs: int,
) -> tuple[int, int, int, list[str], list[str], list[str]]:
    """执行排队目录的单层或有界递归（`max_depth=3`）刷新落库；超深/超额被截断目录回传给缓存协调器补刷。"""
    queue: list[tuple[str, str, int, bool]] = []
    seen_fids: set[str] = set()
    sorted_items = sorted(dirs_to_refresh.items(), key=lambda kv: (len(kv[1][0]), kv[1][0]))
    for dfid, (dpath, rec) in sorted_items:
        queue.append((dfid, dpath, 0, rec))

    seen_gen = time.time_ns() // 1000
    refreshed_dirs = cached_items = failed_dirs = 0
    refreshed_paths: list[str] = []
    errors: list[str] = []
    truncated_dirs: list[str] = []
    cap = max(1, int(max_dirs or _MAX_DIRS_PER_DELTA))

    while queue and refreshed_dirs < cap:
        dir_fid, dir_path, depth, recursive = queue.pop(0)
        if dir_fid in seen_fids:
            continue
        seen_fids.add(dir_fid)
        try:
            from app.extensions.runtime.drive_op import ProtocolDriftError, infer_adapter_channel
            from app.services.drive_account_lsdir_cache import normalize_lsdir_items
            from .completeness import require_complete
            from app.services.lsdir_engine.cliff_guard import (
                extract_listing_items_strict,
                record_and_alert_protocol_drift,
                should_freeze_cliff_drop,
            )

            listing = adapter.ls_dir(dir_fid, max_items=0)
            if not isinstance(listing, dict) or int(listing.get("code", 1)) != 0:
                failed_dirs += 1
                errors.append(f"{dir_path}: {(listing or {}).get('message') or 'ls_dir failed'}")
                continue
            ch = infer_adapter_channel(adapter, None)
            try:
                require_complete(listing, drive_type="115", channel=ch, require_evidence=True)
                items = extract_listing_items_strict("ls_dir", listing, drive_type="115", channel=ch)
            except ProtocolDriftError as drift_exc:
                failed_dirs += 1
                errors.append(f"{dir_path}: {drift_exc}")
                record_and_alert_protocol_drift(
                    account_key=f"delta115:{account_id}",
                    drive_type="115",
                    channel=ch,
                    path=dir_path,
                    reason=str(drift_exc),
                )
                continue
            norm_items = normalize_lsdir_items(dir_path, items)
            frozen, existing_cnt = should_freeze_cliff_drop(
                db,
                account_id=int(account_id),
                parent_fid=dir_fid,
                parent_path=dir_path,
                incoming_count=len(norm_items),
                force_empty_overwrite=False,
            )
            if frozen:
                failed_dirs += 1
                errors.append(f"{dir_path}: cliff_drop_frozen(existing={existing_cnt})")
                record_and_alert_protocol_drift(
                    account_key=f"delta115:{account_id}",
                    drive_type="115",
                    channel=ch,
                    path=dir_path,
                    reason=f"delta_115_cliff_drop_frozen:{dir_path}:existing={existing_cnt}",
                )
                continue
            upserted = upsert_drive_account_lsdir_items(
                db,
                account_id=int(account_id), drive_type="115",
                parent_fid=dir_fid, parent_path=dir_path,
                items=items, seen_gen=seen_gen, prune_missing=True,
            )
            db.commit()
            refreshed_dirs += 1
            cached_items += len(upserted)
            refreshed_paths.append(dir_path)

            if recursive:
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    it_is_dir = bool(it.get("dir")) or str(it.get("file_type")) == "0"
                    it_fid = str(it.get("fid") or "").strip()
                    it_name = str(it.get("file_name") or it.get("name") or "").strip()
                    if it_is_dir and it_fid and it_name and it_fid not in seen_fids:
                        sub_p = _join_posix(dir_path, it_name)
                        if depth < _MAX_SUBTREE_SYNC_DEPTH:
                            queue.append((it_fid, sub_p, depth + 1, True))
                        else:
                            truncated_dirs.append(sub_p)
        except Exception as exc:
            db.rollback()
            failed_dirs += 1
            errors.append(f"{dir_path}: {exc}")
            logger.warning("115 life delta dir refresh failed account_id=%s path=%s err=%s", account_id, dir_path, exc)

    # M-21: 若因 max_dirs 上限仍有队列剩余，统一交给缓存新鲜度协调器后台补刷，防止静默漏文件
    for _rem_fid, rem_path, _rem_depth, _rem_rec in queue:
        if rem_path not in truncated_dirs:
            truncated_dirs.append(rem_path)

    return refreshed_dirs, cached_items, failed_dirs, refreshed_paths, errors, truncated_dirs


def sync_115_life_behavior_delta(
    db: Session,
    account_id: int,
    *,
    since_ts: int | None = None,
    lookback_hours: int | None = None,
    reset_cursor: bool = False,
    trigger_strm: bool = True,
    max_dirs: int = _MAX_DIRS_PER_DELTA,
    adapter: Any = None,
    ensure_calendar_option: bool = False,
    delete_sync_strm: bool | None = None,
) -> dict[str, Any]:
    """拉取 115 生活事件并按事件类型语义化增量更新本地目录缓存，可选联动 STRM 与监控整理。"""
    from app.services.cache_freshness_coordinator import acquire_account_scan_domain

    with acquire_account_scan_domain(account_id, owner="delta_115", blocking=False) as acquired:
        if not acquired:
            return _busy_delta_result(account_id)
        return _sync_115_life_behavior_delta_impl(
            db,
            account_id,
            since_ts=since_ts,
            lookback_hours=lookback_hours,
            reset_cursor=reset_cursor,
            trigger_strm=trigger_strm,
            max_dirs=max_dirs,
            adapter=adapter,
            ensure_calendar_option=ensure_calendar_option,
            delete_sync_strm=delete_sync_strm,
        )


def _resolve_life_delta_window(
    *,
    now_ts: int,
    saved_cursor: dict[str, Any],
    since_ts: int | None = None,
    lookback_hours: int | None = None,
    reset_cursor: bool = False,
) -> tuple[int, int]:
    """v2.50.0 (B-13/UX-05): 解析并校验 115 生活事件拉取起始时间与游标 ID，拦截未来/毫秒时间戳。"""
    if since_ts is not None:
        if int(since_ts) > now_ts + 300:
            raise bad_request("VALIDATION_ERROR", "since_ts 不能超过当前时间（请传入秒级 Unix 时间戳而非毫秒）")
        if int(since_ts) > 0:
            return int(since_ts), 0
    if lookback_hours is not None and int(lookback_hours) > 0:
        eff_hours = max(1, min(int(lookback_hours), 168))
        return max(0, now_ts - eff_hours * 3600), 0
    if reset_cursor:
        return max(0, now_ts - _DEFAULT_LOOKBACK_SECONDS), 0
    if int(saved_cursor.get("last_event_ts") or 0) > 0:
        return int(saved_cursor["last_event_ts"]), int(saved_cursor.get("last_event_id") or 0)
    return max(0, now_ts - _DEFAULT_LOOKBACK_SECONDS), 0


def _pull_life_events_phase(
    *,
    account_id: int,
    account_name: str,
    runtime_config: dict[str, Any],
    runtime_cookie: str,
    adapter: Any,
    saved_cursor: dict[str, Any],
    begin_time: int,
    from_id: int,
    now_ts: int,
    ensure_calendar_option: bool,
) -> dict[str, Any]:
    """v2.50.0 (M-20): 纯网络拉取阶段（不依赖 DB 会话，避免跨网盘 I/O 持有连接池）。"""
    if adapter is None:
        adapter = AdapterFactory.create_adapter(
            "115",
            runtime_cookie,
            config=runtime_config,
            account_name=account_name,
        )
        if adapter is None:
            raise bad_request("ADAPTER_UNAVAILABLE", "115 网盘适配器不可用")
        if not getattr(adapter, "is_active", False):
            if not adapter.init():
                raise bad_request("DRIVE_ACCOUNT_INACTIVE", "115 网盘登录态初始化失败，请检查 Cookie")

    if not hasattr(adapter, "list_life_behavior_events"):
        raise bad_request("DRIVE_ADAPTER_UNSUPPORTED", "当前 115 适配器不支持生活事件增量接口")

    life_option_enabled = bool(saved_cursor.get("life_option_enabled", False))
    setoption_failed_at = int(saved_cursor.get("setoption_failed_at") or 0)
    in_setoption_backoff = (
        not ensure_calendar_option
        and setoption_failed_at > 0
        and (now_ts - setoption_failed_at) < _SETOPTION_FAILURE_BACKOFF_SECONDS
    )
    if (ensure_calendar_option or (not life_option_enabled and not in_setoption_backoff)) and hasattr(
        adapter, "ensure_life_calendar_enabled"
    ):
        try:
            opt_res = adapter.ensure_life_calendar_enabled()
            if isinstance(opt_res, dict) and opt_res.get("ok"):
                life_option_enabled = True
                setoption_failed_at = 0
            else:
                setoption_failed_at = now_ts
        except Exception as exc:
            setoption_failed_at = now_ts
            logger.debug("115 life_calendar_setoption skipped account_id=%s err=%s", account_id, exc)

    prefer_channel = resolve_preferred_life_channel(saved_cursor, now_ts=now_ts)
    try:
        # B-13: 传 end_time=0（不设上界截止），避免本机/115 时钟偏差漏掉最新几秒事件
        ev_res = adapter.list_life_behavior_events(
            begin_time=begin_time,
            end_time=0,
            limit=200,
            from_id=from_id,
            prefer_channel=prefer_channel,
        )
    except TypeError:
        # 兼容极简单测桩仅接收 begin_time/end_time/limit
        ev_res = adapter.list_life_behavior_events(begin_time=begin_time, end_time=0, limit=200)

    return {
        "adapter": adapter,
        "ev_res": ev_res,
        "prefer_channel": prefer_channel,
        "life_option_enabled": life_option_enabled,
        "setoption_failed_at": setoption_failed_at,
    }


def _apply_life_events_and_finalize(
    db: Session,
    *,
    account: DriveAccount,
    saved_cursor: dict[str, Any],
    pull_data: dict[str, Any],
    begin_time: int,
    from_id: int,
    now_ts: int,
    trigger_strm: bool,
    max_dirs: int,
    delete_sync_strm: bool | None,
    pre_resolved: dict[str, dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    account_id = int(account.id)
    adapter = pull_data["adapter"]
    ev_res = pull_data["ev_res"]
    prefer_channel = str(pull_data["prefer_channel"] or "proapi")
    life_option_enabled = bool(pull_data["life_option_enabled"])
    setoption_failed_at = int(pull_data.get("setoption_failed_at") or 0)

    if not isinstance(ev_res, dict) or not ev_res.get("ok"):
        err_msg = str((ev_res or {}).get("error") or "115 生活事件拉取失败")
        if setoption_failed_at > 0:
            update_115_life_health_meta(account_id, setoption_failed_at=setoption_failed_at)
        return {
            "ok": False,
            "account_id": account_id,
            "begin_time": begin_time,
            "end_time": now_ts,
            "channel": prefer_channel,
            "total_events": 0,
            "mutation_events": 0,
            "direct_ops": 0,
            "matched_dirs": [],
            "refreshed_dirs": 0,
            "cached_items": 0,
            "failed_dirs": 0,
            "unresolved_dirs": 0,
            "truncated": False,
            "cursor_ts": begin_time,
            "cursor_id": from_id,
            "strm_triggered": False,
            "message": err_msg,
        }

    channel_used, next_405_count, next_fallback_until = compute_405_failover_state(saved_cursor, ev_res, now_ts=now_ts)
    events = list(ev_res.get("events") or [])
    events_truncated = bool(ev_res.get("truncated"))
    scope_roots = _load_account_sync_scope_roots(db, account)

    applied = _apply_semantic_life_events(
        db,
        account_id=account_id,
        events=events,
        adapter=adapter,
        max_dirs=max_dirs,
        scope_roots=scope_roots,
        pre_resolved=pre_resolved,
    )
    counts = applied["counts"]
    dirs_to_refresh = applied["dirs_to_refresh"]
    affected_paths: set[str] = applied["affected_paths"]
    monitor_wakeup_paths: set[str] = set(applied.get("monitor_wakeup_paths") or ())
    unresolved_parent_paths: set[str] = set(applied.get("unresolved_parent_paths") or ())
    strm_ops: list[Any] = list(applied.get("strm_ops") or [])
    new_event_logs: list[dict[str, Any]] = applied["event_logs"]

    if counts["direct_ops"] > 0:
        db.commit()

    refreshed_dirs, cached_items, failed_dirs, refreshed_paths, errors, truncated_dirs = _refresh_queued_dirs(
        db,
        account_id=account_id,
        adapter=adapter,
        dirs_to_refresh=dirs_to_refresh,
        max_dirs=max_dirs,
    )
    affected_paths.update(refreshed_paths)
    monitor_wakeup_paths.update(refreshed_paths)
    for rpath in refreshed_paths:
        strm_ops.append(_new_strm_op(op="upsert", full_path=rpath, is_dir=True))

    max_event_ts = int(ev_res.get("max_time") or begin_time)
    max_event_id = max(from_id, int(ev_res.get("max_id") or 0))
    if max_event_id == 0:
        for ev in events:
            try:
                eid = int(ev.get("event_id") or ev.get("id") or 0)
            except (TypeError, ValueError):
                eid = 0
            if eid > max_event_id:
                max_event_id = eid

    # B-13: 有事件时推进至 max_event_ts；空轮询时仅保守推进至 now_ts - 60（绝不超越 115 最终一致性延迟窗口）
    if events:
        next_cursor_ts = max(begin_time, max_event_ts)
    else:
        next_cursor_ts = max(begin_time, max(0, now_ts - 60))
    merged_recent = (new_event_logs + list(saved_cursor.get("recent_events") or []))[:_MAX_RECENT_EVENTS]

    changed_total = refreshed_dirs + counts["direct_ops"]
    strm_triggered = False
    strm_direct_summary: dict[str, Any] = {
        "applied": False,
        "added": 0,
        "updated": 0,
        "removed": 0,
        "media_refresh_triggered": False,
        "sidecar_mirror_triggered": False,
        "post_ingest_queued": False,
    }
    if trigger_strm and changed_total > 0:
        # M-1: 解析该账号是否允许删除事件联动删本地 .strm（统一默认 False，保护存量不误删）
        allow_del = delete_sync_strm
        if allow_del is None:
            acc_cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
            raw_del = acc_cfg.get("life_delete_sync_strm")
            allow_del = False if raw_del is None or str(raw_del).strip() == "" else _parse_bool_flag(raw_del)
        try:
            inc_res = _apply_strm_ops(
                db,
                account=account,
                ops=strm_ops,
                allow_delete=bool(allow_del),
                trigger="115_life_delta",
            )
            media_trig = bool(inc_res.get("media_refresh_triggered"))
            sidecar_trig = bool(inc_res.get("sidecar_mirror_triggered"))
            strm_direct_summary = {
                "applied": bool(inc_res.get("applied")),
                "added": int(inc_res.get("added") or 0),
                "updated": int(inc_res.get("updated") or 0),
                "removed": int(inc_res.get("removed") or 0),
                "media_refresh_triggered": media_trig,
                "sidecar_mirror_triggered": sidecar_trig,
                "post_ingest_queued": bool(media_trig or sidecar_trig),
            }
            if bool(inc_res.get("applied")):
                strm_triggered = (
                    strm_direct_summary["added"] + strm_direct_summary["updated"] + strm_direct_summary["removed"] > 0
                )
            if bool(inc_res.get("needs_full_rebuild")):
                from app.services.dl302_strm import schedule_async_strm_rebuild

                schedule_async_strm_rebuild(trigger="115_life_delta", persist_prefix_if_empty=False)
                strm_triggered = True
        except Exception as exc:
            logger.warning("115 life delta O(1) strm apply failed, falling back to async rebuild err=%s", exc)
            try:
                from app.services.dl302_strm import schedule_async_strm_rebuild

                schedule_async_strm_rebuild(trigger="115_life_delta", persist_prefix_if_empty=False)
                strm_triggered = True
            except Exception as fb_exc:
                logger.debug("115 life delta schedule strm fallback skipped account_id=%s err=%s", account_id, fb_exc)

    # B-13: 命中 max_pages 截断时 Fail-Closed 禁止推进游标跳过未消费事件，并通知缓存新鲜度协调器对账
    if failed_dirs == 0 and not events_truncated:
        save_115_life_cursor(
            account_id,
            next_cursor_ts,
            cursor_id=max_event_id,
            last_events=len(events),
            last_mutation_events=counts["mutation"],
            last_refreshed_dirs=refreshed_dirs,
            last_direct_ops=counts["direct_ops"],
            last_strm_ops={
                "added": int(strm_direct_summary.get("added") or 0),
                "updated": int(strm_direct_summary.get("updated") or 0),
                "removed": int(strm_direct_summary.get("removed") or 0),
            },
            active_channel=channel_used,
            proapi_405_count=next_405_count,
            web_fallback_until=next_fallback_until,
            life_option_enabled=life_option_enabled,
            setoption_failed_at=setoption_failed_at,
            recent_events=merged_recent,
        )
    else:
        next_cursor_ts = begin_time
        max_event_id = from_id
        if (
            saved_cursor
            or next_405_count > 0
            or next_fallback_until > 0
            or setoption_failed_at > 0
            or bool(life_option_enabled)
        ):
            update_115_life_health_meta(
                account_id,
                active_channel=channel_used,
                proapi_405_count=next_405_count,
                web_fallback_until=next_fallback_until,
                life_option_enabled=life_option_enabled,
                setoption_failed_at=setoption_failed_at,
            )

    # 统一变更协调中枢接入：
    # 1) 仅增/改/移入/定向刷新的目录唤醒匹配监控源（排除删除与移出事件 M-22）；
    # 2) 被深度/上限截断的子树、截断事件范围与反查失败目录回灌脏目录队列后台安全补刷（B-13/B-14/M-21）
    try:
        from app.services.cache_freshness_coordinator import notify_mutation

        acc_meta = {"id": account_id, "name": str(account.name or ""), "drive_type": "115"}
        if monitor_wakeup_paths and account.name:
            notify_mutation(
                acc_meta,
                sorted(monitor_wakeup_paths),
                write_through_done=True,
                invalidate_adapter_cache=False,
                source="115_life_delta",
                wake_monitor=True,
            )
        reconcile_dirs = sorted(set(truncated_dirs) | unresolved_parent_paths)
        if events_truncated:
            reconcile_dirs = sorted(set(reconcile_dirs) | set(scope_roots or ["/"]))
        if reconcile_dirs:
            notify_mutation(
                acc_meta,
                reconcile_dirs,
                write_through_done=False,
                invalidate_adapter_cache=False,
                source="115_life_delta:reconcile",
                wake_monitor=False,
            )
    except Exception as exc:
        logger.debug("115 life delta unified hub emit skipped account_id=%s err=%s", account_id, exc)

    ok = failed_dirs == 0 and not events_truncated
    channel_label = "WebAPI兜底" if channel_used == "webapi" else "ProAPI"
    msg = (
        f"115 生活事件增量同步完成（{channel_label}）：事件 {len(events)} 条（写变更 {counts['mutation']} 条），"
        f"直接更新 {counts['direct_ops']} 条（增 {counts['created']} / 移 {counts['moved']} / 改 {counts['renamed']} / 删 {counts['deleted']}），"
        f"定向刷新 {refreshed_dirs}/{len(dirs_to_refresh)} 目录、更新 {cached_items} 项"
    )
    if counts["unresolved_dirs"] > 0:
        msg += f"；{counts['unresolved_dirs']} 条未知目标目录已保护跳过未删"
    if truncated_dirs:
        msg += f"；{len(truncated_dirs)} 个深层/超限子树已转入后台补刷"
    if events_truncated:
        msg += "；事件页数触发上限（游标已保护未推进，并已入队后台对账）"
    if errors:
        msg += f"；失败 {failed_dirs} 个：{'; '.join(errors[:3])}"
    return {
        "ok": ok,
        "account_id": account_id,
        "begin_time": begin_time,
        "end_time": now_ts,
        "channel": channel_used,
        "fallback_triggered": bool(ev_res.get("fallback_triggered")),
        "web_fallback_until": next_fallback_until,
        "total_events": len(events),
        "mutation_events": counts["mutation"],
        "direct_ops": counts["direct_ops"],
        "breakdown": {
            "created": counts["created"],
            "moved": counts["moved"],
            "renamed": counts["renamed"],
            "deleted": counts["deleted"],
            "skipped_outside": counts["skipped_outside"],
            "unresolved_dirs": counts["unresolved_dirs"],
        },
        "matched_dirs": sorted({p for p, _ in dirs_to_refresh.values()} | affected_paths),
        "refreshed_paths": refreshed_paths,
        "refreshed_dirs": refreshed_dirs,
        "cached_items": cached_items,
        "failed_dirs": failed_dirs,
        "unresolved_dirs": counts["unresolved_dirs"],
        "truncated": events_truncated,
        "truncated_dirs": truncated_dirs,
        "cursor_ts": next_cursor_ts,
        "cursor_id": max_event_id,
        "strm_triggered": strm_triggered,
        "strm_direct": strm_direct_summary,
        "recent_events": new_event_logs[:20],
        "message": msg,
    }


def _sync_115_life_behavior_delta_impl(
    db: Session,
    account_id: int,
    *,
    since_ts: int | None = None,
    lookback_hours: int | None = None,
    reset_cursor: bool = False,
    trigger_strm: bool = True,
    max_dirs: int = _MAX_DIRS_PER_DELTA,
    adapter: Any = None,
    ensure_calendar_option: bool = False,
    delete_sync_strm: bool | None = None,
) -> dict[str, Any]:
    account = db.get(DriveAccount, int(account_id))
    if account is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", f"未找到网盘账号 id={account_id}")
    if str(account.drive_type or "").strip().lower() != "115":
        raise bad_request("DRIVE_ADAPTER_UNSUPPORTED", "仅 115 网盘账号支持生活事件秒级增量同步")
    if not bool(account.enabled):
        raise bad_request("DRIVE_ACCOUNT_DISABLED", "该 115 网盘账号已禁用，请先启用后再执行生活事件同步")

    now_ts = int(time.time())
    saved_cursor = load_115_life_cursor(int(account_id))
    begin_time, from_id = _resolve_life_delta_window(
        now_ts=now_ts,
        saved_cursor=saved_cursor,
        since_ts=since_ts,
        lookback_hours=lookback_hours,
        reset_cursor=reset_cursor,
    )
    runtime_config = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
    runtime_cookie = AdapterRegistry.serialize_config(account.drive_type, runtime_config)
    pull_data = _pull_life_events_phase(
        account_id=int(account_id),
        account_name=str(account.name or ""),
        runtime_config=runtime_config,
        runtime_cookie=runtime_cookie,
        adapter=adapter,
        saved_cursor=saved_cursor,
        begin_time=begin_time,
        from_id=from_id,
        now_ts=now_ts,
        ensure_calendar_option=ensure_calendar_option,
    )
    return _apply_life_events_and_finalize(
        db,
        account=account,
        saved_cursor=saved_cursor,
        pull_data=pull_data,
        begin_time=begin_time,
        from_id=from_id,
        now_ts=now_ts,
        trigger_strm=trigger_strm,
        max_dirs=max_dirs,
        delete_sync_strm=delete_sync_strm,
    )


def get_115_life_status_for_api(account_id: int) -> dict[str, Any]:
    """v2.48.1: 返回 115 账号生活事件配置、双游标、405 通道兜底状态与最近 50 条事件流水。"""
    from app.db.session import SessionLocal

    with SessionLocal() as db:
        account = db.get(DriveAccount, int(account_id))
        if account is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", f"未找到网盘账号 id={account_id}")
        if str(account.drive_type or "").strip().lower() != "115":
            raise bad_request("DRIVE_ADAPTER_UNSUPPORTED", "仅 115 网盘账号支持生活事件状态查询")
        cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
        acc_name = str(account.name or "")
        acc_enabled = bool(account.enabled)
        enabled_flag = _parse_bool_flag(cfg.get("life_delta_enabled"))
        interval_min = _parse_interval_minutes(cfg.get("life_delta_interval_minutes"), default=5)
        realtime_flag = _parse_bool_flag(cfg.get("life_realtime_enabled"))
        from app.services.lsdir_engine.life_115_daemon import (
            life_115_realtime_daemon,
            parse_realtime_interval_seconds,
        )

        realtime_sec = parse_realtime_interval_seconds(cfg.get("life_realtime_interval_seconds"))
        raw_del = cfg.get("life_delete_sync_strm")
        delete_sync_strm = False if raw_del is None or str(raw_del).strip() == "" else _parse_bool_flag(raw_del)
        fast_flat_flag = _parse_bool_flag(cfg.get("fast_flat_scan_enabled"))
        has_cookie = _has_real_115_web_cookie(cfg, account.cookie)

    now_ts = int(time.time())
    state = load_115_life_cursor(int(account_id))
    web_fallback_until = int(state.get("web_fallback_until") or 0)
    in_web_fallback = web_fallback_until > now_ts
    return {
        "ok": True,
        "account_id": int(account_id),
        "account_name": acc_name,
        "enabled": acc_enabled,
        "has_cookie": has_cookie,
        "life_delta_enabled": enabled_flag,
        "life_delta_interval_minutes": interval_min,
        "life_realtime_enabled": realtime_flag,
        "life_realtime_interval_seconds": realtime_sec,
        "life_delete_sync_strm": delete_sync_strm,
        "fast_flat_scan_enabled": fast_flat_flag,
        "realtime_daemon": life_115_realtime_daemon.status(),
        "life_option_enabled": bool(state.get("life_option_enabled", False)),
        "active_channel": "webapi" if in_web_fallback else str(state.get("active_channel") or "proapi"),
        "in_web_fallback": in_web_fallback,
        "web_fallback_until": web_fallback_until if in_web_fallback else 0,
        "proapi_405_count": int(state.get("proapi_405_count") or 0),
        "last_event_ts": int(state.get("last_event_ts") or 0),
        "last_event_id": int(state.get("last_event_id") or 0),
        "updated_at": int(state.get("updated_at") or 0),
        "last_events": int(state.get("last_events") or 0),
        "last_mutation_events": int(state.get("last_mutation_events") or 0),
        "last_refreshed_dirs": int(state.get("last_refreshed_dirs") or 0),
        "last_direct_ops": int(state.get("last_direct_ops") or 0),
        "last_strm_ops": dict(state.get("last_strm_ops") or {}),
        "recent_events": list(state.get("recent_events") or [])[:_MAX_RECENT_EVENTS],
    }


def check_115_life_health_for_api(
    *,
    account_id: int,
    lookback_hours: int = 24,
    ensure_enable: bool = True,
    actor_user_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """v2.48.1: 115 生活事件一键体检诊断（对标 P115StrmHelper::MonitorLifeTest，无 Depends(get_db) 跨网盘 I/O）。"""
    from app.db.session import SessionLocal
    from app.services import audit

    with SessionLocal() as db:
        account = db.get(DriveAccount, int(account_id))
        if account is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", f"未找到网盘账号 id={account_id}")
        if str(account.drive_type or "").strip().lower() != "115":
            raise bad_request("DRIVE_ADAPTER_UNSUPPORTED", "仅 115 网盘账号支持生活事件诊断")
        runtime_config = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
        runtime_cookie = AdapterRegistry.serialize_config(account.drive_type, runtime_config)
        acc_name = str(account.name or "")

    steps: list[dict[str, Any]] = []
    sample_events: list[dict[str, Any]] = []
    overall_ok = True
    channel_used = "proapi"

    adapter = AdapterFactory.create_adapter("115", runtime_cookie, config=runtime_config, account_name=acc_name)
    has_real_cookie = (
        adapter._has_web_cookie()
        if (adapter is not None and hasattr(adapter, "_has_web_cookie"))
        else bool(getattr(adapter, "cookie", ""))
    )
    if adapter is None or not has_real_cookie:
        steps.append({"step": "auth", "label": "Cookie 与登录态", "ok": False, "detail": "未配置有效 115 Cookie（生活事件依赖网页 Cookie 会话，仅配 OpenAPI Token 不支持）"})
        return {"ok": False, "account_id": int(account_id), "account_name": acc_name, "steps": steps, "sample_events": [], "message": "缺少有效 115 Cookie"}

    try:
        logged_in = bool(getattr(adapter, "is_active", False) or adapter.init())
    except Exception as exc:
        logged_in = False
        steps.append({"step": "auth", "label": "Cookie 与登录态", "ok": False, "detail": f"登录校验异常: {exc}"})
    else:
        steps.append(
            {
                "step": "auth",
                "label": "Cookie 与登录态",
                "ok": logged_in,
                "detail": "115 会话有效" if logged_in else "115 登录态失效，请重新扫码更新 Cookie",
            }
        )
    if not logged_in:
        return {"ok": False, "account_id": int(account_id), "account_name": acc_name, "steps": steps, "sample_events": [], "message": "115 登录态失效"}

    life_option_ok = False
    if ensure_enable and hasattr(adapter, "ensure_life_calendar_enabled"):
        opt_res = adapter.ensure_life_calendar_enabled()
        life_option_ok = bool(isinstance(opt_res, dict) and opt_res.get("ok"))
        steps.append(
            {
                "step": "setoption",
                "label": "115「最近操作」开关（calendar/setoption）",
                "ok": life_option_ok,
                "detail": str((opt_res or {}).get("message") or (opt_res or {}).get("error") or "未知响应"),
            }
        )
        if not life_option_ok:
            overall_ok = False

    now_ts = int(time.time())
    eff_hours = max(1, min(int(lookback_hours or 24), 168))
    since_ts = max(0, now_ts - eff_hours * 3600)
    saved_state = load_115_life_cursor(int(account_id))
    prefer_ch = resolve_preferred_life_channel(saved_state, now_ts=now_ts)

    ev_res = adapter.list_life_behavior_events(
        begin_time=since_ts,
        end_time=now_ts,
        limit=64,
        from_id=0,
        prefer_channel=prefer_ch,
        max_pages=2,
        include_ignored=False,
    )
    if isinstance(ev_res, dict) and ev_res.get("ok"):
        channel_used, next_405, next_fb = compute_405_failover_state(saved_state, ev_res, now_ts=now_ts)
        raw_events = list(ev_res.get("events") or [])
        mut_cnt = sum(1 for e in raw_events if int(e.get("behavior_type") or 0) in LIFE_MUTATION_BEHAVIOR_TYPES)
        detail_txt = f"拉取成功（通道：{channel_used}，最近 {eff_hours} 小时捕获 {len(raw_events)} 条事件 / 写变更 {mut_cnt} 条）"
        if ev_res.get("fallback_triggered"):
            detail_txt += "；主通道触发 405 已自动切换兜底通道"
        steps.append({"step": "pull", "label": "生活事件明细拉取（behavior/detail）", "ok": True, "detail": detail_txt})
        for ev in raw_events[:30]:
            bt = int(ev.get("behavior_type") or 0)
            sample_events.append(
                {
                    "id": str(ev.get("id") or ""),
                    "behavior_type": bt,
                    "label": LIFE_BEHAVIOR_TYPE_LABELS.get(bt, f"事件#{bt}"),
                    "file_id": str(ev.get("file_id") or ""),
                    "parent_id": str(ev.get("parent_id") or ""),
                    "file_name": str(ev.get("file_name") or ""),
                    "pick_code": str(ev.get("pick_code") or ""),
                    "is_dir": bool(ev.get("is_dir")),
                    "update_time": int(ev.get("update_time") or 0),
                }
            )
        # v2.50.0 (M-21): 仅原子更新通道与开关体检元数据，绝不覆盖并发推进中的业务游标
        update_115_life_health_meta(
            int(account_id),
            active_channel=channel_used,
            proapi_405_count=next_405,
            web_fallback_until=next_fb,
            life_option_enabled=life_option_ok or bool(saved_state.get("life_option_enabled", False)),
            setoption_failed_at=0 if life_option_ok else None,
        )
    else:
        overall_ok = False
        steps.append(
            {
                "step": "pull",
                "label": "生活事件明细拉取（behavior/detail）",
                "ok": False,
                "detail": str((ev_res or {}).get("error") or "生活事件接口返回失败"),
            }
        )

    msg = f"115 生活事件体检{'通过' if overall_ok else '存在异常'}（通道：{channel_used}，样本 {len(sample_events)} 条）"
    if actor_user_id is not None:
        with SessionLocal() as db:
            audit.write_audit_log(
                db,
                actor_user_id=int(actor_user_id),
                action="drive_account.115_life_check",
                target_type="drive_account",
                target_id=str(account_id),
                ip=ip,
                user_agent=user_agent,
                success=overall_ok,
                detail=msg[:200],
            )
            db.commit()

    return {
        "ok": overall_ok,
        "account_id": int(account_id),
        "account_name": acc_name,
        "channel": channel_used,
        "lookback_hours": eff_hours,
        "steps": steps,
        "sample_events": sample_events,
        "message": msg,
    }


def _run_115_life_delta_split_sessions(
    account_id: int,
    *,
    since_ts: int | None = None,
    lookback_hours: int | None = None,
    reset_cursor: bool = False,
    trigger_strm: bool = True,
    actor_user_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """v2.50.0 (M-20): 三段式短会话执行 115 生活事件同步，拉取与远端 cid 反查期间 0 DB 连接占用。"""
    from app.db.session import SessionLocal
    from app.services import audit

    from app.services.cache_freshness_coordinator import acquire_account_scan_domain

    with acquire_account_scan_domain(account_id, owner="delta_115", blocking=False) as acquired:
        if not acquired:
            return _busy_delta_result(account_id)
        # Phase 1: 短会话读取账号配置并立即关闭连接
        with SessionLocal() as db:
            account = db.get(DriveAccount, int(account_id))
            if account is None:
                raise not_found("DRIVE_ACCOUNT_NOT_FOUND", f"未找到网盘账号 id={account_id}")
            if str(account.drive_type or "").strip().lower() != "115":
                raise bad_request("DRIVE_ADAPTER_UNSUPPORTED", "仅 115 网盘账号支持生活事件秒级增量同步")
            if not bool(account.enabled):
                raise bad_request("DRIVE_ACCOUNT_DISABLED", "该 115 网盘账号已禁用，请先启用后再执行生活事件同步")
            acc_name = str(account.name or "")
            runtime_config = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
            runtime_cookie = AdapterRegistry.serialize_config(account.drive_type, runtime_config)

        now_ts = int(time.time())
        saved_cursor = load_115_life_cursor(int(account_id))
        begin_time, from_id = _resolve_life_delta_window(
            now_ts=now_ts,
            saved_cursor=saved_cursor,
            since_ts=since_ts,
            lookback_hours=lookback_hours,
            reset_cursor=reset_cursor,
        )

        # Phase 2: 纯网络 I/O（不持有任何 DB 连接）
        pull_data = _pull_life_events_phase(
            account_id=int(account_id),
            account_name=acc_name,
            runtime_config=runtime_config,
            runtime_cookie=runtime_cookie,
            adapter=None,
            saved_cursor=saved_cursor,
            begin_time=begin_time,
            from_id=from_id,
            now_ts=now_ts,
            ensure_calendar_option=False,
        )

        pre_resolved: dict[str, dict[str, Any] | None] | None = None
        ev_res = pull_data.get("ev_res")
        if isinstance(ev_res, dict) and ev_res.get("ok"):
            events = list(ev_res.get("events") or [])
            seed_fids: list[str] = []
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                if int(ev.get("behavior_type") or 0) not in LIFE_MUTATION_BEHAVIOR_TYPES:
                    continue
                pid = str(ev.get("parent_id") or "").strip()
                if pid:
                    seed_fids.append(pid)
                if bool(ev.get("is_dir")) and str(ev.get("file_id") or "").strip():
                    seed_fids.append(str(ev["file_id"]).strip())
            with SessionLocal() as db_probe:
                known_fids = {
                    dfid
                    for dfid, _dp in _resolve_affected_cached_dirs(
                        db_probe,
                        account_id=int(account_id),
                        candidate_fids=seed_fids,
                        max_dirs=max(_MAX_DIRS_PER_DELTA * 4, 200),
                    )
                }
            pre_resolved = _pre_resolve_unknown_dir_fids(
                events=events,
                known_fids=known_fids,
                adapter=pull_data["adapter"],
                max_lookups=_MAX_REMOTE_PATH_LOOKUPS,
            )

        # Phase 3: 短会话语义落库 + 定向刷新 + O(1) STRM + 审计
        with SessionLocal() as db, _commit_before_cursor(db, account_id):
            account = db.get(DriveAccount, int(account_id))
            if account is None:
                raise not_found("DRIVE_ACCOUNT_NOT_FOUND", f"未找到网盘账号 id={account_id}")
            res = _apply_life_events_and_finalize(db, account=account, saved_cursor=saved_cursor, pull_data=pull_data,
                begin_time=begin_time, from_id=from_id, now_ts=now_ts, trigger_strm=bool(trigger_strm),
                max_dirs=_MAX_DIRS_PER_DELTA, delete_sync_strm=None, pre_resolved=pre_resolved)
            if actor_user_id is not None:
                audit.write_audit_log(db, actor_user_id=int(actor_user_id), action="drive_account.115_life_delta",
                    target_type="drive_account", target_id=str(account_id), ip=ip, user_agent=user_agent,
                    success=bool(res.get("ok")), detail=str(res.get("message") or "")[:200])
            return res


def _short_session_cursor(save):
    """Defer the shared finalizer's cursor only in the polling account's context."""
    from contextlib import ExitStack, contextmanager
    from contextvars import ContextVar
    from functools import wraps
    current = ContextVar("pending_115_life_cursor", default=None)

    @wraps(save)
    def stage(account_id, cursor_ts, **fields):
        pending = current.get()
        if pending is None or pending["account_id"] != account_id:
            return save(account_id, cursor_ts, **fields)
        pending.update(cursor_ts=cursor_ts, **fields)

    @contextmanager
    def commit(db, account_id):
        pending = {"account_id": int(account_id)}
        with ExitStack() as scope:
            scope.callback(current.reset, current.set(pending))
            yield
        db.commit()
        if "cursor_ts" in pending:
            save(**pending)
    return stage, commit


save_115_life_cursor, _commit_before_cursor = _short_session_cursor(save_115_life_cursor)


def run_115_life_delta_short_session(account_id: int, *, since_ts: int | None = None,
    lookback_hours: int | None = None, reset_cursor: bool = False, trigger_strm: bool = True) -> dict[str, Any]:
    """供内部调度调用的三段式短会话包装，避免长时 HTTP 期间持有 DB 连接。"""
    return _run_115_life_delta_split_sessions(int(account_id), since_ts=since_ts, lookback_hours=lookback_hours,
        reset_cursor=reset_cursor, trigger_strm=trigger_strm)


def run_115_life_delta_for_api(
    *,
    account_id: int,
    since_ts: int | None = None,
    lookback_hours: int | None = None,
    reset_cursor: bool = False,
    trigger_strm: bool = True,
    actor_user_id: int | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """v2.50.0: 供路由层调用的三段式短会话入口（无 Depends(get_db) 跨越网盘 I/O，写审计日志后立即提交）。"""
    return _run_115_life_delta_split_sessions(
        int(account_id),
        since_ts=since_ts,
        lookback_hours=lookback_hours,
        reset_cursor=reset_cursor,
        trigger_strm=bool(trigger_strm),
        actor_user_id=actor_user_id,
        ip=ip,
        user_agent=user_agent,
    )


def _parse_bool_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _parse_interval_minutes(raw: Any, default: int = 5) -> int:
    try:
        val = int(float(str(raw or default).strip()))
    except (TypeError, ValueError):
        val = default
    return max(2, min(val, 60))


def poll_enabled_115_life_delta_accounts(*, now_ts: int | None = None) -> dict[str, Any]:
    """v2.48.0: 定时巡检已开启 `life_delta_enabled` 的 115 账号（尊重熔断冷却、活跃写锁与单账号间隔）。"""
    from app.db.session import SessionLocal
    from app.extensions.runtime.drive_op import account_health_gatekeeper
    from app.services import quota_scheduler
    from app.services.account_write_coordinator import find_overlapping_active_writes, normalize_account_key

    cur_ts = int(now_ts if now_ts is not None else time.time())
    candidates: list[tuple[int, str, int]] = []
    with SessionLocal() as db:
        if quota_scheduler.is_scheduler_paused(db):
            return {"ok": True, "checked": 0, "ran": 0, "skipped_paused": True, "results": []}
        rows = db.scalars(
            select(DriveAccount).where(
                DriveAccount.enabled.is_(True),
                DriveAccount.drive_type == "115",
            )
        ).all()
        for acc in rows:
            cfg = AdapterRegistry.parse_config_json(acc.drive_type, acc.config_json, acc.cookie)
            if not _parse_bool_flag(cfg.get("life_delta_enabled")):
                continue
            # M-2: 已开启高频实时守护的账号交由 life_115_realtime_daemon 托管，跳过定时重复拉取
            if _parse_bool_flag(cfg.get("life_realtime_enabled")):
                continue
            iv_min = _parse_interval_minutes(cfg.get("life_delta_interval_minutes"), default=5)
            raw_ck = str(cfg.get("cookie") or acc.cookie or "").strip()
            ck_hash = hashlib.sha256(raw_ck.encode("utf-8", errors="ignore")).hexdigest()[:12] if raw_ck else ""
            candidates.append((int(acc.id), str(acc.name or ""), iv_min, ck_hash))

    if not candidates:
        return {"ok": True, "checked": 0, "ran": 0, "results": []}

    ran = 0
    skipped = 0
    results: list[dict[str, Any]] = []
    for acc_id, acc_name, iv_min, ck_hash in candidates:
        health_key = f"115:{acc_name or acc_id}"
        in_cool = account_health_gatekeeper.get_cooldown_remaining(health_key) > 0 or (
            bool(ck_hash) and account_health_gatekeeper.get_cooldown_remaining(f"115:{ck_hash}") > 0
        )
        if in_cool:
            skipped += 1
            continue
        write_key = normalize_account_key(acc_name) if acc_name else f"cloud:id:{acc_id}"
        if find_overlapping_active_writes(write_key, "/"):
            skipped += 1
            continue
        saved = load_115_life_cursor(acc_id)
        last_upd = int(saved.get("updated_at") or 0)
        if last_upd > 0 and (cur_ts - last_upd) < (iv_min * 60 - 5):
            skipped += 1
            continue
        try:
            res = run_115_life_delta_short_session(acc_id, trigger_strm=True)
            ran += 1
            results.append(
                {
                    "account_id": acc_id,
                    "ok": bool(res.get("ok")),
                    "channel": str(res.get("channel") or "proapi"),
                    "direct_ops": int(res.get("direct_ops") or 0),
                    "refreshed_dirs": int(res.get("refreshed_dirs") or 0),
                    "mutation_events": int(res.get("mutation_events") or 0),
                }
            )
        except Exception as exc:
            logger.warning("115 life delta scheduled poll failed account_id=%s err=%s", acc_id, exc)
            results.append({"account_id": acc_id, "ok": False, "error": str(exc)[:160]})
    return {"ok": True, "checked": len(candidates), "ran": ran, "skipped": skipped, "results": results}
