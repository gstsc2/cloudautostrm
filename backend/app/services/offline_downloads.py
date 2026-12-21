"""v2.9.0 / F-067: 磁力离线下载完整调度闭环（115 实调提交、定时轮询进度、完成后唤醒离线监控整理）。"""

from __future__ import annotations

from datetime import datetime, timezone
import base64
import ipaddress
import json
import logging
import re
import threading
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, conflict
from app.core.net_safety import humanize_adapter_error, scrub_sensitive_text
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.services import operation_logs
from app.services.drive_accounts import list_drive_accounts, resolve_drive_account_config
from app.services.ingest_account_guard import acquire_offline_write

logger = logging.getLogger(__name__)

_BTIH_RE = re.compile(r"btih:([a-zA-Z0-9]{32,40})", re.IGNORECASE)

_OFFLINE_PENDING_LOCK = threading.Lock()
_HAS_PENDING_OFFLINE: bool | None = None
_OFFLINE_DIRTY_GEN: int = 0


def has_pending_offline_hint() -> bool | None:
    with _OFFLINE_PENDING_LOCK:
        return _HAS_PENDING_OFFLINE


def _set_pending_offline_hint(value: bool | None) -> None:
    global _HAS_PENDING_OFFLINE
    with _OFFLINE_PENDING_LOCK:
        _HAS_PENDING_OFFLINE = value


def mark_pending_offline_tasks_dirty() -> None:
    """标记离线任务状态已变更（代数单调递增，防并发 poll 写回陈旧 False 负缓存）。"""
    global _HAS_PENDING_OFFLINE, _OFFLINE_DIRTY_GEN
    with _OFFLINE_PENDING_LOCK:
        _OFFLINE_DIRTY_GEN += 1
        _HAS_PENDING_OFFLINE = True


def reset_pending_offline_hint_for_tests() -> None:
    global _HAS_PENDING_OFFLINE, _OFFLINE_DIRTY_GEN
    with _OFFLINE_PENDING_LOCK:
        _OFFLINE_DIRTY_GEN += 1
        _HAS_PENDING_OFFLINE = None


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
    """返回所有已启用、非灾备/只读子号且适配器声明 supports_offline=True 的网盘账号（按优先级排序）。"""
    from app.services.drive_account_roles import get_account_role, is_non_ingest_role

    out: list[dict[str, Any]] = []
    for acc in list_drive_accounts(db):
        if not acc.enabled or is_non_ingest_role(get_account_role(acc)):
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
    from app.services.drive_account_roles import ensure_account_allows_ingest, get_account_role, is_non_ingest_role

    clean_name = str(account_name or "").strip()
    accounts = list_drive_accounts(db)
    if clean_name:
        acc = next((a for a in accounts if a.name == clean_name), None)
        if acc is not None:
            ensure_account_allows_ingest(db, account=acc, scene="离线下载")
            cls = _adapter_cls(acc.drive_type)
            if cls is None or not bool(getattr(cls, "supports_offline", False)):
                raise bad_request("OFFLINE_UNSUPPORTED", f"网盘类型「{acc.drive_type}」暂不支持离线下载")
            return tuple(str(s).lower() for s in getattr(cls, "offline_supported_schemes", ("magnet",)))
        return ("magnet",)

    for acc in accounts:
        if not acc.enabled or is_non_ingest_role(get_account_role(acc)):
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
        if scheme == "ftp" and (parsed.username is not None or "\\" in clean or any(ord(c) < 32 for c in clean)):
            _reject("FTP 直链不能包含账号、密码或非法字符")
        if not host:
            _reject("请输入包含有效主机名的直链地址")
        if _is_blocked_direct_host(host):
            _reject("离线直链不支持本地回环、.local 或私有内网地址")
        return clean

    _reject()
    return clean


_UNWRITABLE_RUNTIME_STATUSES = frozenset(
    {"error", "invalid", "expired", "inactive", "disabled", "frozen", "offline", "unauthorized"}
)


def resolve_offline_account(db: Session, account_name: str | None) -> DriveAccount:
    from app.services.drive_account_roles import ensure_account_allows_ingest, get_account_role, is_non_ingest_role

    clean_name = str(account_name or "").strip()
    accounts = list_drive_accounts(db)
    if clean_name:
        acc = next((a for a in accounts if a.name == clean_name), None)
        if acc is None:
            raise bad_request("OFFLINE_ACCOUNT_NOT_FOUND", f"未找到网盘账号「{clean_name}」")
        if not acc.enabled:
            raise bad_request("OFFLINE_ACCOUNT_DISABLED", f"网盘账号「{clean_name}」已停用")
        ensure_account_allows_ingest(db, account=acc, scene="离线下载")
        cls = _adapter_cls(acc.drive_type)
        if cls is None or not bool(getattr(cls, "supports_offline", False)):
            raise bad_request("OFFLINE_UNSUPPORTED", f"网盘类型「{acc.drive_type}」暂不支持磁力离线下载")
        return acc

    candidates: list[DriveAccount] = []
    for acc in accounts:
        if not acc.enabled or is_non_ingest_role(get_account_role(acc)):
            continue
        status = str(getattr(acc, "runtime_status", "") or "").strip().lower()
        if status in _UNWRITABLE_RUNTIME_STATUSES:
            continue
        cls = _adapter_cls(acc.drive_type)
        if cls is not None and bool(getattr(cls, "supports_offline", False)):
            candidates.append(acc)
    if candidates:
        active = next(
            (a for a in candidates if str(getattr(a, "runtime_status", "") or "").strip().lower() == "active"),
            None,
        )
        return active if active is not None else candidates[0]
    raise bad_request(
        "OFFLINE_ACCOUNT_REQUIRED",
        "当前没有已启用且可写的离线下载网盘账号（如 115 主号；已自动跳过只读播放子号与灾备盘）",
    )


def resolve_default_offline_savepath(db: Session, account: DriveAccount) -> str:
    """为离线任务解析安全默认保存目录（优先离线监控源 → 账号暂存/离线目录 → 账号监控源 → /离线下载）。"""
    from app.services.savepath_reanchor import normalize_cloud_path

    sources = (
        db.execute(
            select(MonitorSource)
            .where(MonitorSource.enabled.is_(True), MonitorSource.account_name == account.name)
            .order_by(MonitorSource.id.asc())
        )
        .scalars()
        .all()
    )
    for src in sources:
        if str(getattr(src, "source_type", "") or "").strip().lower() == "offline":
            p = normalize_cloud_path(getattr(src, "dir_path", None))
            if p and p != "/":
                return p
    cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
    if isinstance(cfg, dict):
        for key in ("offline_dir", "default_transfer_dir", "incoming_dir", "staging_root"):
            p = normalize_cloud_path(cfg.get(key))
            if p and p != "/":
                return p
    for src in sources:
        p = normalize_cloud_path(getattr(src, "dir_path", None))
        if p and p != "/":
            return p
    return "/离线下载"


def reconcile_offline_task_remote(
    db: Session,
    task: Task,
    *,
    account: DriveAccount,
    info_hash: str,
) -> dict[str, Any] | None:
    """对账远端离线队列：若 info_hash 已在网盘下载中或已完成，则直接归正本地状态不再重复提交。"""
    ih = str(info_hash or "").strip()
    if not ih:
        return None
    adapter = _build_offline_adapter(account)
    query_fn = getattr(adapter, "query_offline", None)
    if not callable(query_fn):
        return None
    q = query_fn(ih) or {}
    if not isinstance(q, dict):
        return None
    q_state = str(q.get("state") or "").strip().lower()
    pct = float(q.get("percent") or 0.0)
    remote_exists = (
        bool(q.get("found"))
        or q_state in ("running", "downloading", "done", "completed")
        or bool(q.get("files"))
        or pct > 0.0
    )
    if not remote_exists:
        return None
    state = get_offline_state(task)
    state.pop("receipt", None)  # 对账命中的存量任务没有本次提交证明。
    now_iso = _now_iso()
    if q_state in ("done", "completed"):
        state.update(
            {
                "status": "completed",
                "info_hash": ih,
                "percent": 100.0,
                "completed_at": state.get("completed_at") or now_iso,
                "last_polled_at": now_iso,
                "error": None,
            }
        )
    else:
        state.update(
            {
                "status": "downloading",
                "info_hash": ih,
                "percent": round(pct, 1),
                "submitted_at": state.get("submitted_at") or now_iso,
                "last_polled_at": now_iso,
                "error": None,
            }
        )
        mark_pending_offline_tasks_dirty()
    extra = _load_extra(task)
    extra["offline_state"] = state
    _save_extra(task, extra)
    if not task.account_name:
        task.account_name = account.name
    db.flush()
    return {
        "ok": True,
        "reconciled": True,
        "task_id": int(task.id),
        "account_name": account.name,
        "offline_state": state,
    }


def build_offline_adapter(account: DriveAccount) -> Any:
    cfg = resolve_drive_account_config(account)
    cookie = AdapterRegistry.serialize_config(account.drive_type, cfg)
    adapter = AdapterFactory.create_adapter(
        account.drive_type,
        cookie=cookie,
        config=cfg,
        account_name=account.name,
        no_login=True,
        generation=(account.id, account.credential_epoch),
    )
    if adapter is None:
        raise bad_request("OFFLINE_ADAPTER_ERROR", f"无法初始化 {account.drive_type} 适配器")
    return adapter


def extract_info_hash(magnet_url: str) -> str:
    m = _BTIH_RE.search(str(magnet_url or ""))
    if not m:
        return ""
    raw = m.group(1).strip()
    if len(raw) == 32:
        try:
            return base64.b32decode(raw.upper()).hex().lower()
        except Exception as exc:
            logger.debug("extract_info_hash base32 decode failed raw=%r: %s", raw, exc)
            return raw.lower()
    return raw.lower()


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
            .where(MonitorSource.enabled.is_(True), MonitorSource.account_name == account_name,
                   MonitorSource.poll_seconds > 0, MonitorSource.source_type != "local")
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


def create_offline_task(db: Session, *, shareurl: str, force: bool = False, **fields) -> Task:
    from app.services.tasks import create_task

    url = validate_offline_url(db, shareurl, account_name=fields.get("account_name"))
    if not url.lower().startswith("ftp://"):
        return create_task(db, task_type="offline", shareurl=url, force=force, enabled=True, **fields)

    # FTP 是 115 离线直链，通用网盘分享文案清洗器会丢弃它。先校验、查重，
    # 再通过任务服务创建禁用草稿以保留账号角色校验，同一事务内填入直链并启用。
    if not force:
        duplicate = db.scalar(select(Task).where(Task.task_type == "offline", Task.shareurl == url))
        if duplicate is not None:
            raise conflict("TASK_DUPLICATE_SHAREURL", f"已存在相同链接的任务「{duplicate.taskname}」")
    task = create_task(db, task_type="offline", shareurl="", enabled=False, force=True, **fields)
    task.shareurl = url
    task.enabled = True
    db.flush()
    return task


def submit_offline_task(db: Session, task: Task, *, trigger: str = "manual") -> dict[str, Any]:
    """向网盘提交磁力离线下载任务并写回任务扩展状态。"""
    if str(task.task_type or "") != "offline":
        raise bad_request("TASK_NOT_OFFLINE", "仅离线下载任务支持提交磁力离线")

    account = _resolve_offline_account(db, task.account_name)
    if not task.account_name:
        task.account_name = account.name

    state = get_offline_state(task)
    save_dir = task.savepath or "/离线下载"
    from app.services.cache_freshness_coordinator import notify_mutation

    try:
        adapter = _build_offline_adapter(account)
        with acquire_offline_write(db, account, adapter, path=save_dir, owner=f"offline_submit:{task.id}"):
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
                "receipt": res.get("receipt") or {},
            }
        )
        extra = _load_extra(task)
        extra["offline_state"] = state
        _save_extra(task, extra)
        mark_pending_offline_tasks_dirty()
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
        err_msg = scrub_sensitive_text(humanize_adapter_error(exc))
        state.update(
            {
                "status": "failed",
                "receipt": {},
                "info_hash": str(state.get("info_hash") or _extract_info_hash(task.shareurl) or "").strip(),
                "error": err_msg,
                "last_polled_at": _now_iso(),
            }
        )
        extra = _load_extra(task)
        extra["offline_state"] = state
        _save_extra(task, extra)
        mark_pending_offline_tasks_dirty()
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


def _confirmed_outputs(state, query, *, task_shareurl: str | None = None):
    receipt = state.get("receipt") or {}
    digest = str(receipt.get("hash") or "").lower()
    parent = str(state.get("wp_path_id") or "")
    current_hash = str(_extract_info_hash(task_shareurl or "") or "").strip().lower() if task_shareurl else ""
    if current_hash and current_hash != digest:
        return set()
    if (not parent or parent == "0" or query.get("ambiguous")
            or not re.fullmatch(r"[0-9a-f]{40}|[a-z2-7]{32}", digest)
            or digest != str(state.get("info_hash")).lower()
            or digest != str(query.get("matched_hash")).lower()
            or parent != str(query.get("wp_path_id"))):
        return set()
    # 同一资源可被重复提交。仅信任回执绑定的输出或本次远端任务编号。
    remote = receipt.get("task_id")
    if remote and remote != query.get("remote_id"):
        return set()
    return {
        str(item["file_id"]) for item in query.get("files") or []
        if isinstance(item, dict) and item.get("file_id") and not (item.get("dir") or item.get("is_dir"))
        and (receipt.get("file_id") == str(item["file_id"]) if receipt.get("file_id") else remote and remote != "0")
    }


def poll_offline_tasks(db: Session, *, trigger: str = "scheduler") -> dict[str, Any]:
    """轮询所有进行中的离线下载任务，更新进度并在完成后自动唤醒对应监控源整理。"""
    with _OFFLINE_PENDING_LOCK:
        gen_start = _OFFLINE_DIRTY_GEN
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
    still_active = False
    details: list[dict[str, Any]] = []
    pending_bus_events: list[dict[str, Any]] = []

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
                account_rejected = False
                try:
                    from app.services.offline_ad_filter import filter_offline_directory, get_ad_filter_config

                    ad_rules = get_ad_filter_config(db)
                    if ad_rules.get("enabled") or bool(_load_extra(task).get("ad_filter_enabled")):
                        with acquire_offline_write(db, account, adapter, path=task.savepath or "/",
                                                   owner=f"offline_filter:{task.id}"):
                            ad_filter_summary = filter_offline_directory(
                                adapter, task.savepath or "/", rules=ad_rules,
                                expected_root_fid=state.get("wp_path_id"),
                                task_fids=_confirmed_outputs(state, q, task_shareurl=task.shareurl),
                            )
                        state["ad_filter_result"] = {
                            "marked_count": ad_filter_summary.get("marked_count", 0),
                            "scanned_files": ad_filter_summary.get("scanned_files", 0),
                            "deleted_count": ad_filter_summary.get("deleted_count", 0),
                            "deleted_dirs": ad_filter_summary.get("deleted_dirs", 0),
                        }
                except Exception as ad_exc:
                    account_rejected = getattr(ad_exc, "code", None) == "OFFLINE_ACCOUNT_REQUIRED"
                    reason = scrub_sensitive_text(humanize_adapter_error(ad_exc))
                    logger.warning("离线完成广告文件过滤异常 task=%s: %s", task.id, reason)
                    ad_filter_summary = {"ok": False, "error": reason}
                    state["ad_filter_result"] = ad_filter_summary

                handoff = {"triggered": False}
                if not account_rejected and not state.get("linked_organize_triggered"):
                    handoff = _trigger_linked_organize_for_offline(db, task, account.name)
                    if handoff.get("triggered"):
                        state["linked_organize_triggered"] = True
                        state["linked_source_id"] = handoff.get("source_id")
                        organize_woken += 1
                # v2.66.0 (WP2-C2): 收集完成事件，待 db.commit() 释放 SQLite 写锁后再统一发射 StorageMutationEvent
                off_path = str(task.savepath or "/离线下载").strip() or "/离线下载"
                has_linked = bool(handoff.get("triggered"))
                summary = f"[{account.name}] 离线下载完成：{task.taskname}"
                if account_rejected:
                    summary += "（账号复核失败，已停止清理和联动整理）"
                else:
                    if not ad_filter_summary.get("skipped"):
                        summary += f"（清理广告 {ad_filter_summary.get('deleted_count', 0)} 个）"
                    summary += f"（联动整理：{'已唤醒' if has_linked else '未匹配监控源'}）"
                    pending_bus_events.append({
                        "task_id": int(task.id),
                        "source": "offline_download:linked" if has_linked else "offline_download:unmatched",
                        "ops": ["create"],
                        "paths": [off_path],
                        "account_id": int(account.id),
                        "account_name": str(account.name or ""),
                        "drive_type": str(account.drive_type or ""),
                        "write_through_done": False,
                        "flush_cache_first": not has_linked,
                        "rebuild_strm": not has_linked,
                        "refresh_media": not has_linked,
                        "wake_monitor": not has_linked,
                    })
                operation_logs.write_operation_log(
                    db,
                    module="offline_download",
                    action="completed",
                    status="success",
                    trigger=trigger,
                    target_type="task",
                    target_id=str(task.id),
                    target_name=task.taskname,
                    summary=summary,
                    detail={"info_hash": info_hash, "ad_filter": ad_filter_summary, "handoff": handoff},
                )
            elif q_state == "failed":
                state["status"] = "failed"
                state["error"] = str(q.get("error") or "离线下载失败")
                failed += 1
            else:
                state["status"] = "downloading"
                state["error"] = None
                still_active = True

            extra = _load_extra(task)
            extra["offline_state"] = state
            _save_extra(task, extra)
            details.append({"task_id": int(task.id), "taskname": task.taskname, "status": state["status"], "percent": state["percent"]})
        except Exception as exc:
            err_msg = humanize_adapter_error(exc)
            state["last_polled_at"] = _now_iso()
            state["error"] = err_msg
            still_active = True
            extra = _load_extra(task)
            extra["offline_state"] = state
            _save_extra(task, extra)
            details.append({"task_id": int(task.id), "taskname": task.taskname, "status": "error", "error": err_msg})

    db.commit()
    if pending_bus_events:
        from app.services.storage_mutation_bus import emit_simple_mutation

        for ev_kw in pending_bus_events:
            tid_ev = ev_kw.pop("task_id", 0)
            try:
                emit_simple_mutation(**ev_kw)
            except Exception as hook_exc:
                logger.debug("offline completed mutation bus notify skipped task=%s err=%s", tid_ev, hook_exc)
    with _OFFLINE_PENDING_LOCK:
        if still_active or _OFFLINE_DIRTY_GEN == gen_start:
            _HAS_PENDING_OFFLINE = still_active
    if completed:
        from app.services.workflow_engine import emit_workflow_event
        emit_workflow_event("offline_done", {"new_files": completed, "issues_count": failed, "trigger": trigger})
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
