"""v2.9.0 / F-067: 磁力离线下载完整调度闭环（115 实调提交、定时轮询进度、完成后唤醒离线监控整理）。"""

from __future__ import annotations

from datetime import datetime, timezone
import ipaddress
import json
import logging
import re
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.net_safety import humanize_adapter_error
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.services import operation_logs
from app.services.drive_accounts import list_drive_accounts, resolve_drive_account_config

logger = logging.getLogger(__name__)

_BTIH_RE = re.compile(r"btih:([a-zA-Z0-9]{32,40})", re.IGNORECASE)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_extra(task: Task) -> dict[str, Any]:
    try:
        data = json.loads(task.extra_json or "{}")
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.debug("offline_downloads _load_extra json failed: %s", exc)
        return {}


def _save_extra(task: Task, extra: dict[str, Any]) -> None:
    task.extra_json = json.dumps(extra, ensure_ascii=False)


def get_offline_state(task: Task) -> dict[str, Any]:
    extra = _load_extra(task)
    st = extra.get("offline_state")
    if isinstance(st, dict):
        return dict(st)
    return {
        "status": "pending",
        "info_hash": "",
        "percent": 0.0,
        "submitted_at": None,
        "completed_at": None,
        "last_polled_at": None,
        "error": None,
        "linked_organize_triggered": False,
        "linked_source_id": None,
    }


def _adapter_cls(drive_type: str | None):
    return AdapterFactory.ADAPTER_MAP.get(str(drive_type or "").strip().lower())


def list_offline_capable_accounts(db: Session) -> list[dict[str, Any]]:
    """返回所有已启用且适配器声明 supports_offline=True 的网盘账号（按优先级排序）。"""
    out: list[dict[str, Any]] = []
    for acc in list_drive_accounts(db):
        if not acc.enabled:
            continue
        cls = _adapter_cls(acc.drive_type)
        if cls is not None and bool(getattr(cls, "supports_offline", False)):
            schemes = tuple(str(s).lower() for s in getattr(cls, "offline_supported_schemes", ("magnet",)))
            out.append(
                {
                    "id": int(acc.id),
                    "name": acc.name,
                    "drive_type": acc.drive_type,
                    "priority": int(getattr(acc, "priority", 100) or 100),
                    "runtime_status": acc.runtime_status or "unknown",
                    "supported_schemes": list(schemes),
                }
            )
    return out


def get_offline_supported_schemes(db: Session, account_name: str | None = None) -> tuple[str, ...]:
    """根据目标离线网盘类型返回允许的离线链接协议集合（如 115 支持 magnet/http/https/ed2k/ftp，其他盘默认仅 magnet）。"""
    clean_name = str(account_name or "").strip()
    accounts = list_drive_accounts(db)
    if clean_name:
        acc = next((a for a in accounts if a.name == clean_name), None)
        if acc is not None:
            cls = _adapter_cls(acc.drive_type)
            if cls is None or not bool(getattr(cls, "supports_offline", False)):
                raise bad_request("OFFLINE_UNSUPPORTED", f"网盘类型「{acc.drive_type}」暂不支持离线下载")
            return tuple(str(s).lower() for s in getattr(cls, "offline_supported_schemes", ("magnet",)))
        return ("magnet",)

    for acc in accounts:
        if not acc.enabled:
            continue
        cls = _adapter_cls(acc.drive_type)
        if cls is not None and bool(getattr(cls, "supports_offline", False)):
            return tuple(str(s).lower() for s in getattr(cls, "offline_supported_schemes", ("magnet",)))
    return ("magnet",)


def _is_blocked_direct_host(host: str) -> bool:
    h = str(host or "").strip().lower().rstrip(".")
    if not h or h in ("localhost", "localhost.localdomain") or h.endswith(".local"):
        return True
    ip = None
    try:
        ip = ipaddress.ip_address(h)
    except ValueError as exc:
        logger.debug("offline direct host is domain (%s): %s", h, exc)
    if ip is not None:
        return bool(
            ip.is_private
            or ip.is_loopback
            or ip.is_unspecified
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
        )
    return False


def validate_offline_url(db: Session, raw_url: str, *, account_name: str | None = None) -> str:
    """D-39: 按目标网盘能力校验离线下载链接（115 放开 http/https/ed2k/ftp + magnet，其余盘保持磁力限制）。"""
    clean = str(raw_url or "").strip()
    allowed = get_offline_supported_schemes(db, account_name)
    magnet_only = allowed == ("magnet",)

    def _reject(detail: str | None = None) -> None:
        if magnet_only:
            raise bad_request("OFFLINE_MAGNET_REQUIRED", detail or "请输入合法的 magnet:? 磁力链接")
        schemes_txt = " / ".join(allowed)
        raise bad_request(
            "OFFLINE_URL_INVALID",
            detail or f"请输入合法的离线下载链接（当前网盘支持：{schemes_txt}）",
        )

    if not clean or any(ch.isspace() for ch in clean):
        _reject()

    low = clean.lower()
    if low.startswith("magnet:?"):
        if "magnet" in allowed and len(clean) > 8:
            return clean
        _reject()

    if low.startswith("ed2k://"):
        if "ed2k" in allowed and len(clean) > 8:
            return clean
        _reject()

    parsed = urlparse(clean)
    scheme = (parsed.scheme or "").lower()
    if scheme in ("http", "https", "ftp") and scheme in allowed:
        host = (parsed.hostname or "").strip()
        if not host:
            _reject("请输入包含有效主机名的直链地址")
        if _is_blocked_direct_host(host):
            _reject("离线直链不支持本地回环、.local 或私有内网地址")
        return clean

    _reject()
    return clean


def resolve_offline_account(db: Session, account_name: str | None) -> DriveAccount:
    clean_name = str(account_name or "").strip()
    accounts = list_drive_accounts(db)
    if clean_name:
        acc = next((a for a in accounts if a.name == clean_name), None)
        if acc is None:
            raise bad_request("OFFLINE_ACCOUNT_NOT_FOUND", f"未找到网盘账号「{clean_name}」")
        if not acc.enabled:
            raise bad_request("OFFLINE_ACCOUNT_DISABLED", f"网盘账号「{clean_name}」已停用")
        cls = _adapter_cls(acc.drive_type)
        if cls is None or not bool(getattr(cls, "supports_offline", False)):
            raise bad_request("OFFLINE_UNSUPPORTED", f"网盘类型「{acc.drive_type}」暂不支持磁力离线下载")
        return acc

    for acc in accounts:
        if not acc.enabled:
            continue
        cls = _adapter_cls(acc.drive_type)
        if cls is not None and bool(getattr(cls, "supports_offline", False)):
            return acc
    raise bad_request("OFFLINE_ACCOUNT_REQUIRED", "当前没有已启用且支持磁力离线下载的网盘账号（如 115 网盘）")


def build_offline_adapter(account: DriveAccount) -> Any:
    cfg = resolve_drive_account_config(account)
    cookie = AdapterRegistry.serialize_config(account.drive_type, cfg)
    adapter = AdapterFactory.create_adapter(
        account.drive_type,
        cookie=cookie,
        config=cfg,
        account_name=account.name,
        no_login=True,
    )
    if adapter is None:
        raise bad_request("OFFLINE_ADAPTER_ERROR", f"无法初始化 {account.drive_type} 适配器")
    return adapter


def extract_info_hash(magnet_url: str) -> str:
    m = _BTIH_RE.search(str(magnet_url or ""))
    return m.group(1).lower() if m else ""


# 兼容旧私有符号别名
_resolve_offline_account = resolve_offline_account
_build_offline_adapter = build_offline_adapter
_extract_info_hash = extract_info_hash


def _trigger_linked_organize_for_offline(db: Session, task: Task, account_name: str) -> dict[str, Any]:
    """离线任务完成后，自动寻找同账号下匹配的监控源（优先目录前缀匹配）并触发扫描与关联整理任务。"""
    savepath = "/" + str(task.savepath or "/离线下载").strip().strip("/")
    sources = (
        db.execute(
            select(MonitorSource)
            .where(MonitorSource.enabled.is_(True), MonitorSource.account_name == account_name)
            .order_by(MonitorSource.id.asc())
        )
        .scalars()
        .all()
    )
    matched_source: MonitorSource | None = None
    for src in sources:
        sdir = "/" + str(src.dir_path or "").strip().strip("/")
        if savepath == sdir or savepath.startswith(sdir.rstrip("/") + "/") or sdir.startswith(savepath.rstrip("/") + "/"):
            matched_source = src
            break
    if matched_source is None:
        matched_source = next((s for s in sources if str(getattr(s, "source_type", "") or "").lower() == "offline"), None)
    if matched_source is None:
        return {"triggered": False, "reason": "no_matching_monitor_source"}

    org_tasks = (
        db.execute(
            select(MonitorOrganizeTask)
            .where(MonitorOrganizeTask.source_id == matched_source.id, MonitorOrganizeTask.enabled.is_(True))
            .order_by(MonitorOrganizeTask.id.asc())
        )
        .scalars()
        .all()
    )
    triggered_task_ids: list[int] = []
    try:
        from app.services.monitor_organize import runner as org_runner

        for ot in org_tasks:
            try:
                org_runner.run_task(db, ot, trigger="offline_complete")
                triggered_task_ids.append(int(ot.id))
            except Exception as exc:
                logger.warning("离线完成唤醒整理任务 #%s 失败: %s", ot.id, exc)
    except Exception as exc:
        logger.warning("离线完成联动整理导入/执行异常: %s", exc)
        return {"triggered": False, "source_id": int(matched_source.id), "error": str(exc)}

    return {
        "triggered": bool(triggered_task_ids),
        "source_id": int(matched_source.id),
        "source_name": matched_source.name,
        "organize_task_ids": triggered_task_ids,
    }


def submit_offline_task(db: Session, task: Task, *, trigger: str = "manual") -> dict[str, Any]:
    """向网盘提交磁力离线下载任务并写回任务扩展状态。"""
    if str(task.task_type or "") != "offline":
        raise bad_request("TASK_NOT_OFFLINE", "仅离线下载任务支持提交磁力离线")

    account = _resolve_offline_account(db, task.account_name)
    if not task.account_name:
        task.account_name = account.name

    state = get_offline_state(task)
    save_dir = task.savepath or "/离线下载"
    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
    from app.services.cache_freshness_coordinator import notify_mutation

    try:
        adapter = _build_offline_adapter(account)
        with acquire_account_write(
            normalize_account_key(account.name),
            paths=[save_dir],
            owner=f"offline_submit:{task.id}",
            wait_seconds=60.0,
        ):
            res = adapter.submit_offline([task.shareurl], save_dir=save_dir)
        notify_mutation(
            account,
            [save_dir],
            write_through_done=False,
            invalidate_adapter_cache=False,
            source=f"offline_download:submit:{task.id}",
            wake_monitor=False,
        )
        info_hash = str(res.get("task_id") or _extract_info_hash(task.shareurl) or "").strip()
        state.update(
            {
                "status": "downloading",
                "info_hash": info_hash,
                "percent": 0.0,
                "submitted_at": _now_iso(),
                "last_polled_at": _now_iso(),
                "error": None,
                "wp_path_id": res.get("wp_path_id"),
            }
        )
        extra = _load_extra(task)
        extra["offline_state"] = state
        _save_extra(task, extra)
        operation_logs.write_operation_log(
            db,
            module="offline_download",
            action="submit",
            status="success",
            trigger=trigger,
            target_type="task",
            target_id=str(task.id),
            target_name=task.taskname,
            summary=f"[{account.name}] 提交离线下载成功：{task.taskname} → {task.savepath}",
            detail={"account_name": account.name, "info_hash": info_hash, "savepath": task.savepath},
        )
        db.flush()
        return {"ok": True, "task_id": int(task.id), "account_name": account.name, "offline_state": state}
    except Exception as exc:
        err_msg = humanize_adapter_error(exc)
        state.update({"status": "failed", "error": err_msg, "last_polled_at": _now_iso()})
        extra = _load_extra(task)
        extra["offline_state"] = state
        _save_extra(task, extra)
        operation_logs.write_operation_log(
            db,
            module="offline_download",
            action="submit",
            status="failed",
            trigger=trigger,
            target_type="task",
            target_id=str(task.id),
            target_name=task.taskname,
            summary=f"[{account.name}] 提交离线下载失败：{err_msg}",
            error_message=err_msg,
        )
        db.flush()
        return {"ok": False, "task_id": int(task.id), "account_name": account.name, "error": err_msg, "offline_state": state}


def poll_offline_tasks(db: Session, *, trigger: str = "scheduler") -> dict[str, Any]:
    """轮询所有进行中的离线下载任务，更新进度并在完成后自动唤醒对应监控源整理。"""
    tasks = (
        db.execute(
            select(Task)
            .where(Task.task_type == "offline", Task.enabled.is_(True))
            .order_by(Task.id.desc())
        )
        .scalars()
        .all()
    )
    checked = 0
    completed = 0
    failed = 0
    organize_woken = 0
    details: list[dict[str, Any]] = []

    for task in tasks:
        state = get_offline_state(task)
        cur_status = str(state.get("status") or "pending").lower()
        if cur_status not in ("downloading", "submitted", "running"):
            continue
        info_hash = str(state.get("info_hash") or _extract_info_hash(task.shareurl)).strip()
        if not info_hash:
            continue

        checked += 1
        try:
            account = _resolve_offline_account(db, task.account_name)
            adapter = _build_offline_adapter(account)
            q = adapter.query_offline(info_hash) or {}
            q_state = str(q.get("state") or "pending").lower()
            pct = float(q.get("percent") if q.get("percent") is not None else (100.0 if q_state == "done" else state.get("percent") or 0.0))
            state["last_polled_at"] = _now_iso()
            state["percent"] = round(pct, 1)

            if q_state == "done":
                state["status"] = "completed"
                state["percent"] = 100.0
                state["completed_at"] = _now_iso()
                state["error"] = None
                completed += 1
                ad_filter_summary: dict[str, Any] = {"skipped": True}
                try:
                    from app.services.offline_ad_filter import filter_offline_directory, get_ad_filter_config

                    ad_rules = get_ad_filter_config(db)
                    if ad_rules.get("enabled"):
                        ad_filter_summary = filter_offline_directory(
                            adapter,
                            task.savepath or "/离线下载",
                            rules=ad_rules,
                            dry_run=False,
                        )
                        state["ad_filter_result"] = {
                            "scanned_files": ad_filter_summary.get("scanned_files", 0),
                            "deleted_count": ad_filter_summary.get("deleted_count", 0),
                            "deleted_dirs": ad_filter_summary.get("deleted_dirs", 0),
                        }
                except Exception as ad_exc:
                    logger.warning("离线完成广告文件过滤异常 task=%s: %s", task.id, ad_exc)
                    ad_filter_summary = {"ok": False, "error": str(ad_exc)}

                handoff = {"triggered": False}
                if not state.get("linked_organize_triggered"):
                    handoff = _trigger_linked_organize_for_offline(db, task, account.name)
                    if handoff.get("triggered"):
                        state["linked_organize_triggered"] = True
                        state["linked_source_id"] = handoff.get("source_id")
                        organize_woken += 1
                # v2.50.0 (M-14): 离线下载完成后经统一变更协调中枢广播，唤醒全部匹配的监控源并刷新目录缓存
                try:
                    from app.services.cache_freshness_coordinator import notify_mutation

                    notify_mutation(
                        account,
                        [str(task.savepath or "/离线下载").strip() or "/离线下载"],
                        write_through_done=False,
                        invalidate_adapter_cache=True,
                        source=f"offline_download:completed:{task.id}",
                        wake_monitor=True,
                    )
                except Exception as hook_exc:
                    logger.debug("offline completed unified hub notify skipped task=%s err=%s", task.id, hook_exc)
                operation_logs.write_operation_log(
                    db,
                    module="offline_download",
                    action="completed",
                    status="success",
                    trigger=trigger,
                    target_type="task",
                    target_id=str(task.id),
                    target_name=task.taskname,
                    summary=(
                        f"[{account.name}] 离线下载完成：{task.taskname}"
                        + (
                            f"（清理广告 {ad_filter_summary.get('deleted_count', 0)} 个）"
                            if not ad_filter_summary.get("skipped")
                            else ""
                        )
                        + f"（联动整理：{'已唤醒' if handoff.get('triggered') else '未匹配监控源'}）"
                    ),
                    detail={"info_hash": info_hash, "ad_filter": ad_filter_summary, "handoff": handoff},
                )
            elif q_state == "failed":
                state["status"] = "failed"
                state["error"] = str(q.get("error") or "离线下载失败")
                failed += 1
            else:
                state["status"] = "downloading"
                state["error"] = None

            extra = _load_extra(task)
            extra["offline_state"] = state
            _save_extra(task, extra)
            details.append({"task_id": int(task.id), "taskname": task.taskname, "status": state["status"], "percent": state["percent"]})
        except Exception as exc:
            err_msg = humanize_adapter_error(exc)
            state["last_polled_at"] = _now_iso()
            state["error"] = err_msg
            extra = _load_extra(task)
            extra["offline_state"] = state
            _save_extra(task, extra)
            details.append({"task_id": int(task.id), "taskname": task.taskname, "status": "error", "error": err_msg})

    db.commit()
    return {
        "ok": True,
        "checked": checked,
        "completed": completed,
        "failed": failed,
        "organize_woken": organize_woken,
        "items": details,
    }


def list_offline_tasks_view(db: Session) -> dict[str, Any]:
    rows = (
        db.execute(select(Task).where(Task.task_type == "offline").order_by(Task.id.desc()))
        .scalars()
        .all()
    )
    items = [
        {
            "id": int(t.id),
            "task_uid": t.task_uid,
            "taskname": t.taskname,
            "shareurl": t.shareurl,
            "savepath": t.savepath,
            "account_name": t.account_name,
            "enabled": bool(t.enabled),
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "offline_state": get_offline_state(t),
        }
        for t in rows
    ]
    return {
        "items": items,
        "accounts": list_offline_capable_accounts(db),
    }
