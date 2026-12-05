"""v2.45.7: 静态大库父目录 mtime 低频轻探针（可选定时巡检，默认关闭）。

设计要点：
1. 零 DB 迁移，通过 TypedConfigStore 落盘于 SystemConfig(`static_library_probe_config`)；
2. 短会话读取账号静态大库根目录配置后立即释放 DB 连接，网盘 I/O 期间 0 占用连接池；
3. 每个账号仅对静态大库根目录执行 1 次单层 `ls_dir`（99% 未变动目录 0 递归请求），
   提取一级子目录的 `mtime` / 修改时间指纹送入 `cache_freshness_coordinator.probe_parent_mtime_changed`；
4. 首次探针仅建立基线不误刷，后续巡检仅对指纹发生变化的子目录派发防抖增量补刷（`notify_mutation`），
   并与 `account_write_coordinator` 写协调锁互斥避让防撞车。
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import PurePosixPath
import threading
import time
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.services import task_heartbeat
from app.services.account_write_coordinator import find_overlapping_active_writes, normalize_account_key
from app.services.cache_freshness_coordinator import notify_mutation, probe_parent_mtime_changed
from app.services.dl302_settings import extract_dl302_static_cache_base_path
from app.services.system_config_store import TypedConfigStore

logger = logging.getLogger(__name__)

STATIC_LIBRARY_PROBE_CONFIG_KEY = "static_library_probe_config"


class StaticLibraryProbeConfig(BaseModel):
    enabled: bool = False
    interval_minutes: int = Field(default=360, ge=30, le=10080)
    max_top_dirs_per_account: int = Field(default=30, ge=1, le=200)
    account_ids: list[int] = Field(default_factory=list)
    trigger_strm_sync: bool = True


_PROBE_CONFIG_STORE = TypedConfigStore(
    STATIC_LIBRARY_PROBE_CONFIG_KEY,
    StaticLibraryProbeConfig,
    description="静态大库父目录 mtime 低频轻探针配置",
)

_RUN_LOCK = threading.Lock()
_STATE_LOCK = threading.Lock()
_RUNTIME_STATE: dict[str, Any] = {
    "running": False,
    "last_run_at": None,
    "last_trigger": None,
    "last_duration_ms": 0,
    "last_probed_accounts": 0,
    "last_probed_dirs": 0,
    "last_changed_dirs": [],
    "last_skipped_busy": 0,
    "last_errors": [],
    "last_summary": "",
    "total_runs": 0,
    "total_changed_hits": 0,
}

_MTIME_CANDIDATE_KEYS = (
    "updated_at",
    "update_time",
    "mtime",
    "last_modified",
    "l_updated_at",
    "modify_time",
    "edit_time",
    "utime",
    "last_update",
    "lastOpTime",
    "rev",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _norm_posix(path: str | None) -> str:
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        return "/"
    norm = str(PurePosixPath("/" + raw.lstrip("/")))
    return norm if norm == "/" else norm.rstrip("/")


def extract_dir_mtime_token(item: dict[str, Any]) -> str:
    """从各网盘单层目录条目中提取稳定的变更指纹（兼容 10 盘字段差异）。"""
    parts: list[str] = []
    for k in _MTIME_CANDIDATE_KEYS:
        val = item.get(k)
        if val not in (None, "", 0, "0"):
            parts.append(f"{k}={val}")
            break
    for count_key in ("include_items", "file_count", "sub_count", "size"):
        val = item.get(count_key)
        if val not in (None, "", 0, "0"):
            parts.append(f"{count_key}={val}")
            break
    fid = item.get("fid") or item.get("file_id") or item.get("id") or item.get("fs_id")
    if fid not in (None, ""):
        parts.append(f"fid={fid}")
    return "|".join(parts)


def _item_is_dir(item: dict[str, Any]) -> bool:
    for key in ("dir", "is_dir", "isDir", "folder", "is_folder"):
        val = item.get(key)
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return bool(val)
        if isinstance(val, str) and val.strip().lower() in {"1", "true", "yes"}:
            return True
    file_type = str(item.get("file_type") or item.get("type") or "").strip().lower()
    if file_type in {"dir", "folder", "directory", "0"}:
        return True
    category = item.get("category")
    if category == 0 and item.get("size") in (None, 0, "0"):
        return True
    return False


def _item_name(item: dict[str, Any]) -> str:
    for key in ("file_name", "name", "filename", "title"):
        val = str(item.get(key) or "").strip()
        if val:
            return val
    return ""


def _extract_lsdir_items(resp: Any) -> list[dict[str, Any]]:
    if isinstance(resp, list):
        return [x for x in resp if isinstance(x, dict)]
    if not isinstance(resp, dict):
        return []
    status = resp.get("status")
    if status is not None and status not in (200, "200"):
        raise RuntimeError(f"ls_dir status={status} message={resp.get('message') or ''}")
    code = resp.get("code")
    if code is not None and code not in (0, "0"):
        raise RuntimeError(f"ls_dir code={code} message={resp.get('message') or ''}")
    data = resp.get("data")
    if isinstance(data, dict):
        items = data.get("list") or data.get("items") or []
    elif isinstance(data, list):
        items = data
    else:
        items = resp.get("list") or []
    if not isinstance(items, list):
        return []
    return [x for x in items if isinstance(x, dict)]


def _resolve_root_fid(adapter: Any, dir_path: str) -> str | None:
    norm = _norm_posix(dir_path)
    if norm == "/":
        return "0"
    try:
        fid_list = adapter.get_fids([norm]) or []
    except Exception as exc:
        logger.debug("static probe resolve dir fid failed path=%s err=%s", norm, exc)
        return None
    for item in fid_list:
        if not isinstance(item, dict):
            continue
        item_path = item.get("file_path") or item.get("path") or item.get("filePath")
        if item_path and _norm_posix(str(item_path)) == norm:
            fid = item.get("fid") or item.get("file_id") or item.get("id")
            if fid:
                return str(fid).strip()
    if fid_list and isinstance(fid_list[0], dict):
        fid = fid_list[0].get("fid") or fid_list[0].get("file_id") or fid_list[0].get("id")
        if fid:
            return str(fid).strip()
    return None


def load_static_library_probe_config(db: Session) -> dict[str, Any]:
    return _PROBE_CONFIG_STORE.load(db, strict=False).model_dump()


def save_static_library_probe_config(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    current = load_static_library_probe_config(db)
    merged = {**current, **(payload or {})}
    raw_ids = merged.get("account_ids")
    if raw_ids is not None:
        try:
            merged["account_ids"] = sorted({int(x) for x in raw_ids if int(x) > 0})
        except (TypeError, ValueError) as exc:
            raise bad_request("STATIC_PROBE_CONFIG_INVALID", f"account_ids 参数无效：{exc}") from exc
    try:
        model = StaticLibraryProbeConfig.model_validate(merged)
    except Exception as exc:
        raise bad_request("STATIC_PROBE_CONFIG_INVALID", f"静态大库轻探针参数无效：{exc}") from exc
    _PROBE_CONFIG_STORE.save(db, model, commit=True)
    result = model.model_dump()
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager

        task_scheduler_manager.apply_static_library_probe_job(result)
    except Exception as exc:
        logger.warning("热重载静态大库父目录轻探针定时任务失败: %s", exc)
    return result


def snapshot_static_library_probe_runtime() -> dict[str, Any]:
    with _STATE_LOCK:
        return {
            **dict(_RUNTIME_STATE),
            "last_changed_dirs": list(_RUNTIME_STATE.get("last_changed_dirs") or []),
            "last_errors": list(_RUNTIME_STATE.get("last_errors") or []),
        }


def get_static_library_probe_status(db: Session) -> dict[str, Any]:
    return {
        "config": load_static_library_probe_config(db),
        "runtime": snapshot_static_library_probe_runtime(),
    }


def _collect_probe_targets(
    db: Session,
    *,
    requested_account_ids: list[int] | None,
    config_account_ids: list[int],
) -> list[dict[str, Any]]:
    """短会话收集需探测的活跃账号及静态大库根路径。"""
    filter_ids = set(int(x) for x in (requested_account_ids if requested_account_ids is not None else config_account_ids) if int(x) > 0)
    rows = db.execute(select(DriveAccount).order_by(DriveAccount.id.asc())).scalars().all()
    targets: list[dict[str, Any]] = []
    for acc in rows:
        if not bool(getattr(acc, "is_enabled", True)):
            continue
        if str(getattr(acc, "runtime_status", "") or "") != "active":
            continue
        if filter_ids and int(acc.id) not in filter_ids:
            continue
        static_root = extract_dl302_static_cache_base_path(acc)
        if not static_root:
            continue
        runtime_config = AdapterRegistry.parse_config_json(acc.drive_type, acc.config_json, acc.cookie)
        runtime_cookie = AdapterRegistry.serialize_config(acc.drive_type, runtime_config)
        targets.append(
            {
                "id": int(acc.id),
                "name": str(acc.name or ""),
                "drive_type": str(acc.drive_type or ""),
                "static_root": _norm_posix(static_root),
                "runtime_config": runtime_config,
                "runtime_cookie": runtime_cookie,
            }
        )
    return targets


def _create_probe_adapter(target: dict[str, Any]) -> Any:
    adapter = AdapterFactory.create_adapter(
        target["drive_type"],
        target["runtime_cookie"],
        config=target["runtime_config"],
        account_name=target["name"],
    )
    if adapter is None:
        raise RuntimeError(f"适配器不可用 drive_type={target['drive_type']}")
    if not getattr(adapter, "is_active", False):
        if not adapter.init():
            raise RuntimeError(f"适配器初始化失败 account={target['name']}")
    return adapter


def run_static_library_mtime_probe(
    db: Session | None = None,
    *,
    trigger: str = "manual",
    account_ids: list[int] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """执行一轮静态大库父目录 mtime 低频轻探针（网盘 I/O 期间不持 DB 连接）。"""
    from app.db.session import SessionLocal
    from app.services.quota_scheduler import is_scheduler_paused

    if trigger == "schedule":
        with SessionLocal() as check_db:
            if is_scheduler_paused(check_db):
                return {"ok": True, "skipped": True, "reason": "scheduler_paused"}

    if not _RUN_LOCK.acquire(blocking=False):
        return {"ok": True, "skipped": True, "reason": "already_running"}

    started_mono = time.monotonic()
    with _STATE_LOCK:
        _RUNTIME_STATE["running"] = True

    try:
        # 1) 短会话读取配置与账号列表后立即释放连接
        if db is not None:
            cfg = load_static_library_probe_config(db)
            targets = _collect_probe_targets(
                db,
                requested_account_ids=account_ids,
                config_account_ids=list(cfg.get("account_ids") or []),
            )
        else:
            with SessionLocal() as short_db:
                cfg = load_static_library_probe_config(short_db)
                targets = _collect_probe_targets(
                    short_db,
                    requested_account_ids=account_ids,
                    config_account_ids=list(cfg.get("account_ids") or []),
                )

        max_top_dirs = max(1, min(200, int(cfg.get("max_top_dirs_per_account", 30) or 30)))
        trigger_strm = bool(cfg.get("trigger_strm_sync", True))

        probed_accounts = 0
        probed_dirs = 0
        skipped_busy = 0
        changed_records: list[dict[str, Any]] = []
        errors: list[str] = []
        triggered_account_ids: list[int] = []

        # 2) 纯网盘单层轻探测（0 DB 持锁）
        for target in targets:
            acc_id = int(target["id"])
            acc_name = str(target["name"])
            static_root = str(target["static_root"])

            active_writes = find_overlapping_active_writes(
                normalize_account_key(acc_name),
                static_root,
            )
            if active_writes:
                skipped_busy += 1
                logger.info(
                    "static mtime probe skipped busy account=%s root=%s active_writes=%d",
                    acc_name,
                    static_root,
                    len(active_writes),
                )
                continue

            try:
                adapter = _create_probe_adapter(target)
                root_fid = _resolve_root_fid(adapter, static_root)
                if not root_fid:
                    errors.append(f"{acc_name}({static_root}): 无法解析静态根目录 fid")
                    continue
                resp = adapter.ls_dir(root_fid)
                items = _extract_lsdir_items(resp)
            except Exception as exc:
                msg = f"{acc_name}({static_root}): {exc}"
                errors.append(msg)
                logger.warning("static mtime probe ls_dir failed %s", msg)
                continue

            probed_accounts += 1
            dir_items = [it for it in items if _item_is_dir(it)][:max_top_dirs]
            account_changed: list[str] = []

            for item in dir_items:
                child_name = _item_name(item)
                if not child_name or child_name.startswith("."):
                    continue
                child_path = f"/{child_name}" if static_root == "/" else f"{static_root}/{child_name}"
                token = extract_dir_mtime_token(item)
                if not token:
                    continue
                probed_dirs += 1
                if probe_parent_mtime_changed(target, child_path, token):
                    account_changed.append(child_path)
                    changed_records.append(
                        {
                            "account_id": acc_id,
                            "account_name": acc_name,
                            "drive_type": target["drive_type"],
                            "path": child_path,
                            "token": token,
                        }
                    )

            if account_changed and not dry_run:
                notify_mutation(
                    target,
                    account_changed,
                    write_through_done=False,
                    invalidate_adapter_cache=True,
                    debounce_seconds=5.0,
                    source="static_mtime_probe",
                )
                triggered_account_ids.append(acc_id)

        strm_job_id: str | None = None
        if triggered_account_ids and trigger_strm and not dry_run:
            try:
                from app.services.dl302_strm import submit_strm_sync_job

                with SessionLocal() as strm_db:
                    job_snap = submit_strm_sync_job(
                        strm_db,
                        mode="incremental",
                        account_ids=triggered_account_ids,
                        refresh_first=False,
                        prune_orphans=False,
                        trigger="static_mtime_probe",
                    )
                    if isinstance(job_snap, dict):
                        strm_job_id = str(job_snap.get("job_id") or "") or None
            except Exception as exc:
                logger.warning("static mtime probe trigger incremental strm sync failed: %s", exc)

        duration_ms = max(0, int((time.monotonic() - started_mono) * 1000))
        summary = (
            f"轻探针完成：扫描 {probed_accounts} 账号 / {probed_dirs} 个顶层目录，"
            f"命中变更 {len(changed_records)} 个，避让写锁 {skipped_busy} 个，错误 {len(errors)} 个"
        )
        now_iso = _utc_now_iso()
        with _STATE_LOCK:
            _RUNTIME_STATE["last_run_at"] = now_iso
            _RUNTIME_STATE["last_trigger"] = trigger
            _RUNTIME_STATE["last_duration_ms"] = duration_ms
            _RUNTIME_STATE["last_probed_accounts"] = probed_accounts
            _RUNTIME_STATE["last_probed_dirs"] = probed_dirs
            _RUNTIME_STATE["last_changed_dirs"] = [r["path"] for r in changed_records[:50]]
            _RUNTIME_STATE["last_skipped_busy"] = skipped_busy
            _RUNTIME_STATE["last_errors"] = errors[:20]
            _RUNTIME_STATE["last_summary"] = summary
            _RUNTIME_STATE["total_runs"] = int(_RUNTIME_STATE.get("total_runs") or 0) + 1
            _RUNTIME_STATE["total_changed_hits"] = int(_RUNTIME_STATE.get("total_changed_hits") or 0) + len(changed_records)

        return {
            "ok": True,
            "dry_run": bool(dry_run),
            "trigger": trigger,
            "probed_accounts": probed_accounts,
            "probed_dirs": probed_dirs,
            "changed_count": len(changed_records),
            "changed_dirs": changed_records,
            "skipped_busy": skipped_busy,
            "errors": errors,
            "strm_job_id": strm_job_id,
            "duration_ms": duration_ms,
            "summary": summary,
        }
    finally:
        with _STATE_LOCK:
            _RUNTIME_STATE["running"] = False
        _RUN_LOCK.release()


def run_static_library_mtime_probe_job() -> None:
    """APScheduler 定时入口（附心跳登记）。"""
    with task_heartbeat.start_task(
        "static_library_mtime_probe",
        kind="lsdir_scan",
        module="lsdir_scan",
        action="static_mtime_probe",
        name="静态大库父目录 mtime 轻探针",
        stage="probing",
        progress="探测静态大库一级目录变更",
        stoppable=False,
        timeout_seconds=1800.0,
    ) as hb:
        res = run_static_library_mtime_probe(None, trigger="schedule", dry_run=False)
        hb.beat("done", progress=str(res.get("summary") or "完成"))


def write_probe_run_audit(
    *,
    actor_user_id: int | None,
    target_id: str,
    ip: str | None,
    user_agent: str | None,
    success: bool,
) -> None:
    """短会话写入手动触发静态大库轻探针的审计日志（避免 HTTP 路由在网盘 I/O 期间持 DB 会话）。"""
    from app.db.session import SessionLocal
    from app.services import audit

    try:
        with SessionLocal() as adb:
            audit.write_audit_log(
                adb,
                actor_user_id=actor_user_id,
                action="dl302.static_probe.run",
                target_type="static_library_probe",
                target_id=target_id,
                ip=ip,
                user_agent=user_agent,
                success=bool(success),
            )
            adb.commit()
    except Exception as exc:
        logger.debug("write_probe_run_audit failed: %s", exc)
