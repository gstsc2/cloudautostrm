"""v2.45.0: CAS 自动化服务（默认关闭、双模式增量 + 4 道防风控护栏）。

模式 A（入库事件防抖增量）：
- 追剧转存 / 监控整理 / 跨盘同步完成后，将新增目录或文件投入按账号聚合的防抖队列（默认 60s）；
- 仅挑选尚无本地可播放 `.cas` 清单的视频文件，复用 `native_cas.submit_native_cas_task` 增量生成，
  并可选限定跨盘自动秒传备源目标（如天翼 189 / 移动 139）。

模式 B（夜间低峰定时补漏）：
- 接入 `task_scheduler_manager`（默认 03:30 Asia/Shanghai），按账号媒体根目录增量补齐缺失 `.cas`。

4 道防风控护栏：
1. `fast_compute_only`（默认开启）：仅命中本地 WAL 哈希缓存时秒建，不发起拉流下载；
2. 单轮预算上限：`max_files_per_run` 与 `max_bytes_per_run_gb`，超额自动顺延至下轮；
3. 允许流式算哈希的低峰时间窗（`quiet_window_enabled` + `quiet_window_start/end`）；
4. 与 `account_write_coordinator` 写协调锁互斥，遇活跃写入自动跳过或延后不撞车。
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import PurePosixPath
import re
import threading
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.playback_contract import rel_media_path
from app.models.drive_account import DriveAccount
from app.services import core_client, pro_engine_bridge
from app.services.account_write_coordinator import find_overlapping_active_writes, normalize_account_key
from app.services.dl302_cas import collect_cas_target_files, extract_account_media_base_paths
from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config
from app.services.system_config_store import TypedConfigStore

logger = logging.getLogger(__name__)

CAS_AUTOMATION_CONFIG_KEY = "cas_automation_config"
_TIME_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


class CasAutomationConfig(BaseModel):
    enabled: bool = False
    event_trigger_enabled: bool = False
    debounce_seconds: int = Field(default=60, ge=10, le=600)
    schedule_enabled: bool = False
    schedule_hour: int = Field(default=3, ge=0, le=23)
    schedule_minute: int = Field(default=30, ge=0, le=59)
    fast_compute_only: bool = True
    max_files_per_run: int = Field(default=20, ge=1, le=500)
    max_bytes_per_run_gb: int = Field(default=50, ge=1, le=1000)
    quiet_window_enabled: bool = False
    quiet_window_start: str = "01:00"
    quiet_window_end: str = "06:30"
    account_ids: list[int] = Field(default_factory=list)
    target_account_ids: list[int] = Field(default_factory=list)
    target_account_mode: Literal["auto", "whitelist"] = Field(
        default_factory=lambda data: "whitelist" if data.get("target_account_ids") else "auto"
    )


_CAS_AUTO_STORE = TypedConfigStore(
    CAS_AUTOMATION_CONFIG_KEY,
    CasAutomationConfig,
    description="CAS 自动化增量任务配置",
)

_STATE_LOCK = threading.RLock()
_PENDING_EVENTS: dict[int, dict[str, Any]] = {}
_TIMERS: dict[int, threading.Timer] = {}
_SHUTTING_DOWN = False
_RUNTIME_STATE: dict[str, Any] = {
    "last_run_at": None,
    "last_trigger": None,
    "last_summary": "",
    "last_submitted_tasks": [],
    "last_deferred_files": 0,
    "last_skipped_busy": 0,
}


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_hhmm(raw: object, default: str) -> str:
    text = str(raw or "").strip()
    m = _TIME_HHMM_RE.match(text)
    if not m:
        raise bad_request("CAS_AUTO_CONFIG_INVALID", f"时间格式必须为 HH:MM（如 {default}）")
    return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"


def _parse_hhmm_minutes(hhmm: str) -> int:
    m = _TIME_HHMM_RE.match(str(hhmm or "").strip())
    if not m:
        return 0
    return int(m.group(1)) * 60 + int(m.group(2))


def is_within_quiet_window(cfg: dict[str, Any], now_dt: datetime | None = None) -> bool:
    """判断当前是否处于允许流式算哈希的低峰时间窗内（支持跨零点窗口，如 23:00~06:30）。"""
    if not bool(cfg.get("quiet_window_enabled", False)):
        return True
    cur = now_dt or datetime.now(_SHANGHAI_TZ)
    if cur.tzinfo is not None:
        cur = cur.astimezone(_SHANGHAI_TZ)
    cur_min = cur.hour * 60 + cur.minute
    start_min = _parse_hhmm_minutes(str(cfg.get("quiet_window_start") or "01:00"))
    end_min = _parse_hhmm_minutes(str(cfg.get("quiet_window_end") or "06:30"))
    if start_min == end_min:
        return True
    if start_min < end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


def load_cas_automation_config(db: Session) -> dict[str, Any]:
    # 配置损坏不能回落到允许所有目标的默认值。
    model = _CAS_AUTO_STORE.load(db, strict=True)
    return model.model_dump()


def save_cas_automation_config(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    current = load_cas_automation_config(db)
    merged = {**current, **(payload or {})}
    merged["quiet_window_start"] = _normalize_hhmm(merged.get("quiet_window_start"), "01:00")
    merged["quiet_window_end"] = _normalize_hhmm(merged.get("quiet_window_end"), "06:30")
    merged["account_ids"] = sorted({int(x) for x in (merged.get("account_ids") or []) if int(x) > 0})
    targets = merged.get("target_account_ids") or []
    if any(type(x) is not int or x <= 0 for x in targets):
        raise bad_request("CAS_AUTO_CONFIG_INVALID", "请选择有效的秒传目标账号")
    # 旧客户端只提交列表，清空或过滤失效账号不能撤销已保存的白名单。
    mode = (payload or {}).get("target_account_mode")
    if mode is None:
        mode = "whitelist" if targets else current["target_account_mode"]
    merged["target_account_mode"] = mode
    if mode == "auto":
        targets = []
    merged["target_account_ids"] = sorted(set(targets))
    try:
        model = CasAutomationConfig.model_validate(merged)
    except Exception as exc:
        raise bad_request("CAS_AUTO_CONFIG_INVALID", f"CAS 自动化参数无效：{exc}") from exc
    _CAS_AUTO_STORE.save(db, model, commit=True)
    result = model.model_dump()
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager

        task_scheduler_manager.apply_cas_auto_schedule_job(result)
    except Exception as exc:
        logger.warning("热重载 CAS 定时补漏任务失败: %s", exc)
    return result


def _normalize_posix_path(raw: object) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    normalized = str(PurePosixPath(text))
    if not normalized.startswith("/"):
        normalized = "/" + normalized.lstrip("/")
    return normalized.rstrip("/") or "/"


def _select_missing_cas_files_with_budget(
    db: Session,
    *,
    account_id: int,
    base_paths: list[str],
    cas_root_dir: str,
    dir_paths: list[str] | None = None,
    file_paths: list[str] | None = None,
    max_files: int = 20,
    max_bytes: int = 50 * 1024 * 1024 * 1024,
) -> tuple[list[str], int, int]:
    """筛选尚未生成可播放 `.cas` 的视频文件，并严格执行单轮文件数 + 体积预算上限。

    返回 `(selected_file_paths, already_has_cas_count, deferred_by_budget_count)`。
    """
    candidates = collect_cas_target_files(
        db,
        account_id=int(account_id),
        base_paths=base_paths,
        dir_paths=dir_paths,
        file_paths=file_paths,
    )
    selected: list[str] = []
    already_done = 0
    deferred = 0
    accumulated_bytes = 0
    limit_files = max(1, int(max_files or 20))
    limit_bytes = max(1, int(max_bytes or 1))

    normalized_items: list[tuple[str, str, int]] = []
    rel_paths_to_check: list[str] = []
    for item in candidates:
        fpath = str(item.get("file_path") or "").strip()
        if not fpath:
            continue
        rel_path = rel_media_path(fpath, base_paths)
        fsize = max(0, int(item.get("size") or 0))
        normalized_items.append((fpath, rel_path, fsize))
        if rel_path:
            rel_paths_to_check.append(rel_path)

    exists_map = (
        core_client.has_playable_cas_manifests_batch(rel_paths_to_check, cas_root_dir=cas_root_dir)
        if rel_paths_to_check
        else {}
    )

    for fpath, rel_path, fsize in normalized_items:
        if rel_path and exists_map.get(rel_path):
            already_done += 1
            continue
        if len(selected) >= limit_files:
            deferred += 1
            continue
        if selected and (accumulated_bytes + fsize) > limit_bytes:
            deferred += 1
            continue
        selected.append(fpath)
        accumulated_bytes += fsize

    return selected, already_done, deferred


def run_cas_automation_for_account(
    db: Session,
    *,
    account_id: int,
    dir_paths: list[str] | None = None,
    file_paths: list[str] | None = None,
    trigger: str = "manual",
    cfg: dict[str, Any] | None = None,
    force_ignore_quiet: bool = False,
    run_async: bool = True,
) -> dict[str, Any]:
    if not pro_engine_bridge.is_pro_active():
        return {"account_id": int(account_id), "submitted": False, "skipped": True, "reason": "pro_required"}
    if core_client.get_core_mode() == "absent":
        return {
            "account_id": int(account_id),
            "submitted": False,
            "skipped": True,
            "reason": "CORE_ENGINE_UNAVAILABLE",
        }
    effective_cfg = dict(cfg) if cfg is not None else load_cas_automation_config(db)
    configured = effective_cfg.get("target_account_ids") or []
    mode = effective_cfg.get("target_account_mode")
    target_ids = None
    if mode == "whitelist" or (mode is None and configured):
        target_ids = [x for x in configured if type(x) is int and x > 0 and x != int(account_id)]
        if mode == "whitelist" and target_ids:
            target_ids = list(db.scalars(select(DriveAccount.id).where(
                DriveAccount.id.in_(target_ids), DriveAccount.enabled.is_(True)
            ).order_by(DriveAccount.id)))
    if target_ids == [] or mode not in (None, "auto", "whitelist"):
        return {"account_id": int(account_id), "submitted": False, "skipped": True,
                "reason": "no_eligible_targets"}
    dl_cfg = load_dl302_config(get_or_create_dl302_setting(db))
    cas_root_dir = str(dl_cfg.get("cas_root_dir") or "").strip()
    if not cas_root_dir:
        return {
            "account_id": int(account_id),
            "submitted": False,
            "reason": "cas_root_dir_missing",
            "message": "尚未配置 CAS 文件生成目录",
        }

    account = db.execute(
        select(DriveAccount).where(DriveAccount.id == int(account_id))
    ).scalars().first()
    if account is None or not bool(account.enabled):
        return {
            "account_id": int(account_id),
            "submitted": False,
            "reason": "account_unavailable",
        }

    base_paths = extract_account_media_base_paths(account)
    if not base_paths:
        return {
            "account_id": int(account_id),
            "submitted": False,
            "reason": "no_media_base_paths",
        }

    # P2-2 (M-23): 活跃任务去重——同账号已有 pending/running/paused CAS 任务时拒绝并发重提
    try:
        recent_tasks = core_client.list_cas_tasks(
            drive_type=str(account.drive_type or ""),
            account=str(account.name or ""),
            limit=5,
        )
        active_task = next(
            (t for t in recent_tasks if str(t.get("status") or "").lower() in {"pending", "running", "paused"}),
            None,
        )
        if active_task is not None:
            return {
                "account_id": int(account_id),
                "account_name": str(account.name or ""),
                "submitted": False,
                "reason": "task_already_active",
                "task_id": str(active_task.get("task_id") or ""),
            }
    except Exception as dedup_exc:
        logger.debug("CAS 自动化活跃任务去重检查跳过 account_id=%s err=%s", account_id, dedup_exc)

    # 护栏 4：检查重叠写锁，避免与正在进行的追剧/监控整理撞车
    scope_paths = [p for p in (dir_paths or []) if p] or base_paths
    account_key = normalize_account_key(str(account.name or ""))
    active_writes: list[dict[str, Any]] = []
    for sp in scope_paths:
        active_writes.extend(find_overlapping_active_writes(account_key, sp))
    if active_writes:
        logger.info(
            "CAS 自动化跳过账号 #%s（%s）：存在 %d 个活跃写锁",
            account_id,
            account.name,
            len(active_writes),
        )
        return {
            "account_id": int(account_id),
            "submitted": False,
            "reason": "write_lock_busy",
            "active_writes": len(active_writes),
        }

    # 护栏 3：静默低峰窗与小带宽云服务器零下载护栏判断
    fast_only = bool(effective_cfg.get("fast_compute_only", True))
    quiet_forced_fast = False
    cloud_vps_guarded = False
    try:
        from app.core.routing_v2_contracts import RoutingPolicyV2
        from app.services.routing_v2.policy_store import latest as _latest_policy

        pol_row = _latest_policy(db)
        if pol_row is not None and getattr(pol_row, "policy_json", ""):
            if RoutingPolicyV2.model_validate_json(pol_row.policy_json).deployment.environment == "cloud_vps":
                cloud_vps_guarded = True
                fast_only = True
    except Exception as pol_exc:
        logger.debug("CAS 自动化读取部署环境失败，跳过小带宽护栏判定 err=%s", pol_exc)
    if not fast_only and not force_ignore_quiet and not is_within_quiet_window(effective_cfg):
        fast_only = True
        quiet_forced_fast = True

    max_files = int(effective_cfg.get("max_files_per_run") or 20)
    max_bytes = int(effective_cfg.get("max_bytes_per_run_gb") or 50) * 1024 * 1024 * 1024
    selected_files, already_done, deferred = _select_missing_cas_files_with_budget(
        db,
        account_id=int(account_id),
        base_paths=base_paths,
        cas_root_dir=cas_root_dir,
        dir_paths=dir_paths,
        file_paths=file_paths,
        max_files=max_files,
        max_bytes=max_bytes,
    )
    if not selected_files:
        return {
            "account_id": int(account_id),
            "submitted": False,
            "reason": "all_up_to_date",
            "already_has_cas": already_done,
            "deferred": deferred,
        }

    task = core_client.submit_cas_task(
        db,
        account=account,
        base_paths=base_paths,
        cas_root_dir=cas_root_dir,
        fast_compute=True,
        fast_compute_only=fast_only,
        target_account_ids=target_ids,
        file_paths=selected_files,
        run_async=run_async,
    )
    return {
        "account_id": int(account_id),
        "account_name": str(account.name or ""),
        "submitted": True,
        "task_id": str(task.get("task_id") or ""),
        "selected_files": len(selected_files),
        "already_has_cas": already_done,
        "deferred": deferred,
        "fast_compute_only": fast_only,
        "quiet_forced_fast": quiet_forced_fast,
        "trigger": trigger,
    }


def run_cas_auto_reconcile(
    *,
    trigger: str = "schedule",
    force_ignore_quiet: bool = False,
    account_id: int | None = None,
    run_async: bool = True,
) -> dict[str, Any]:
    """模式 B（夜间低峰定时补漏）与手动「立即执行一次」统一入口。"""
    if not pro_engine_bridge.is_pro_active():
        return {"ok": True, "skipped": True, "reason": "pro_required", "results": []}
    if core_client.get_core_mode() == "absent":
        return {"ok": True, "skipped": True, "reason": "CORE_ENGINE_UNAVAILABLE", "results": []}

    from app.db.session import SessionLocal
    from app.services import operation_logs
    from app.services.task_heartbeat import start_task

    with SessionLocal() as db:
        cfg = load_cas_automation_config(db)
        if trigger == "schedule" and (not cfg.get("enabled") or not cfg.get("schedule_enabled")):
            return {"ok": True, "skipped": True, "reason": "disabled", "results": []}

        if account_id is not None:
            target_account_ids = [int(account_id)]
        else:
            configured_ids = [int(x) for x in (cfg.get("account_ids") or []) if int(x) > 0]
            if configured_ids:
                target_account_ids = configured_ids
            else:
                rows = db.execute(
                    select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.id.asc())
                ).scalars().all()
                target_account_ids = [int(acc.id) for acc in rows if extract_account_media_base_paths(acc)]

        results: list[dict[str, Any]] = []
        submitted_tasks: list[str] = []
        deferred_total = 0
        busy_total = 0
        with start_task(
            "cas_auto_reconcile",
            kind="cas_auto",
            name=f"CAS 自动化增量补漏（{len(target_account_ids)} 账号）",
        ) as hb:
            for idx, aid in enumerate(target_account_ids, start=1):
                hb.beat(f"检查账号 #{aid} ({idx}/{len(target_account_ids)})")
                res = run_cas_automation_for_account(
                    db,
                    account_id=aid,
                    trigger=trigger,
                    cfg=cfg,
                    force_ignore_quiet=force_ignore_quiet,
                    run_async=run_async,
                )
                results.append(res)
                if res.get("submitted") and res.get("task_id"):
                    submitted_tasks.append(str(res["task_id"]))
                deferred_total += int(res.get("deferred") or 0)
                if res.get("reason") == "write_lock_busy":
                    busy_total += 1

        summary = (
            f"CAS 自动补漏完成（trigger={trigger}）：检查 {len(target_account_ids)} 账号，"
            f"提交 {len(submitted_tasks)} 批任务，预算顺延 {deferred_total} 个，写锁避让 {busy_total} 次"
        )
        with _STATE_LOCK:
            _RUNTIME_STATE["last_run_at"] = _now_utc_iso()
            _RUNTIME_STATE["last_trigger"] = trigger
            _RUNTIME_STATE["last_summary"] = summary
            _RUNTIME_STATE["last_submitted_tasks"] = submitted_tasks[:20]
            _RUNTIME_STATE["last_deferred_files"] = deferred_total
            _RUNTIME_STATE["last_skipped_busy"] = busy_total

        if submitted_tasks or trigger == "manual":
            operation_logs.write_operation_log(
                None,
                module="dl302_cas",
                action="auto_reconcile",
                status="success",
                trigger=trigger,
                summary=summary,
                detail={"results": results},
            )
        return {
            "ok": True,
            "summary": summary,
            "submitted_tasks": submitted_tasks,
            "deferred_files": deferred_total,
            "skipped_busy": busy_total,
            "results": results,
        }


_TIMER_TOKENS: dict[int, int] = {}
_BUSY_RETRY_COUNTS: dict[int, int] = {}
_MAX_BUSY_RETRIES = 3


def _execute_cas_flush(
    aid: int,
    dir_paths: list[str],
    file_paths: list[str],
    sources: list[str],
    *,
    db: Session | None = None,
) -> dict[str, Any]:
    from app.db.session import SessionLocal

    def _run_with_db(wdb: Session) -> dict[str, Any]:
        cfg = load_cas_automation_config(wdb)
        if not cfg.get("enabled") or not cfg.get("event_trigger_enabled"):
            return {"submitted": False, "skipped": True, "reason": "disabled"}
        configured_ids = [int(x) for x in (cfg.get("account_ids") or []) if int(x) > 0]
        if configured_ids and aid not in configured_ids:
            return {"submitted": False, "skipped": True, "reason": "account_not_selected"}
        res = run_cas_automation_for_account(
            wdb,
            account_id=aid,
            dir_paths=dir_paths or None,
            file_paths=file_paths or None,
            trigger=f"event:{','.join(sources[:3]) or 'write'}",
            cfg=cfg,
            force_ignore_quiet=False,
            run_async=True,
        )
        requeue_delay = 0
        with _STATE_LOCK:
            _RUNTIME_STATE["last_run_at"] = _now_utc_iso()
            _RUNTIME_STATE["last_trigger"] = "event"
            if res.get("submitted"):
                _BUSY_RETRY_COUNTS.pop(aid, None)
                _RUNTIME_STATE["last_summary"] = (
                    f"入库事件自动触发 CAS（账号 #{aid}）：提交 {res.get('selected_files', 0)} 个文件"
                )
                _RUNTIME_STATE["last_submitted_tasks"] = [str(res.get("task_id") or "")]
                _RUNTIME_STATE["last_deferred_files"] = int(res.get("deferred") or 0)
            elif res.get("reason") in {"write_lock_busy", "task_already_active"}:
                _RUNTIME_STATE["last_skipped_busy"] = int(_RUNTIME_STATE.get("last_skipped_busy") or 0) + 1
                retry_cnt = int(_BUSY_RETRY_COUNTS.get(aid, 0)) + 1
                if retry_cnt <= _MAX_BUSY_RETRIES and not _SHUTTING_DOWN:
                    _BUSY_RETRY_COUNTS[aid] = retry_cnt
                    requeue_delay = min(300, 30 * (2 ** (retry_cnt - 1)))
                    pending = _PENDING_EVENTS.setdefault(
                        aid,
                        {"dir_paths": set(), "file_paths": set(), "sources": set(), "enqueued_at": _now_utc_iso()},
                    )
                    pending["dir_paths"].update(dir_paths)
                    pending["file_paths"].update(file_paths)
                    pending["sources"].update(sources or ["busy_retry"])
                else:
                    _BUSY_RETRY_COUNTS.pop(aid, None)
            else:
                _BUSY_RETRY_COUNTS.pop(aid, None)

        if requeue_delay > 0:
            try:
                from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

                post_ingest_pipeline.enqueue(
                    PostIngestRequest(
                        account_id=aid,
                        storage_kind="cloud",
                        changed_paths=list(dir_paths),
                        cas_file_paths=list(file_paths),
                        trigger=f"busy_retry:{','.join(sources[:2]) or 'cas'}",
                        want_strm=False,
                        want_sidecar=False,
                        want_nfo=False,
                        want_media_refresh=False,
                        want_cas=True,
                        want_prewarm=False,
                        debounce_seconds=float(requeue_delay),
                    )
                )
            except Exception as rq_exc:
                logger.debug("CAS busy retry enqueue failed account_id=%s err=%s", aid, rq_exc)
            logger.info(
                "CAS 自动化遇忙已重入队 account_id=%s reason=%s delay=%ss",
                aid,
                res.get("reason"),
                requeue_delay,
            )
        out = dict(res)
        out["requeued"] = requeue_delay > 0
        out["requeue_delay"] = requeue_delay
        return out

    try:
        if db is not None:
            return _run_with_db(db)
        with SessionLocal() as wdb:
            return _run_with_db(wdb)
    except Exception as exc:
        logger.warning("CAS 入库防抖增量触发异常 account_id=%s err=%s", aid, exc)
        return {"submitted": False, "skipped": False, "error": str(exc)[:200]}


def _flush_account_event(account_id: int, expected_token: int | None = None) -> None:
    aid = int(account_id)
    with _STATE_LOCK:
        if expected_token is not None and _TIMER_TOKENS.get(aid) != expected_token:
            return
        _TIMERS.pop(aid, None)
        entry = _PENDING_EVENTS.pop(aid, None)
        if _SHUTTING_DOWN or not entry:
            return
    dir_paths = sorted(entry.get("dir_paths") or set())
    file_paths = sorted(entry.get("file_paths") or set())
    sources = sorted(entry.get("sources") or set())
    _execute_cas_flush(aid, dir_paths, file_paths, sources)


def enqueue_cas_auto_paths_from_pipeline(
    account_id: int,
    *,
    dir_paths: list[str] | None = None,
    file_paths: list[str] | None = None,
    source: str = "event",
    db: Session | None = None,
) -> dict[str, Any]:
    """PostIngestPipeline Stage 5 调用入口：消费同账号待处理 CAS 路径并保留四道护栏与遇忙退避。"""
    if not pro_engine_bridge.is_pro_active():
        return {"submitted": False, "skipped": True, "reason": "pro_required"}
    if core_client.get_core_mode() == "absent":
        return {"submitted": False, "skipped": True, "reason": "CORE_ENGINE_UNAVAILABLE"}
    aid = int(account_id or 0)
    if _SHUTTING_DOWN or aid <= 0:
        return {"submitted": False, "skipped": True, "reason": "inactive"}

    norm_dirs = {p for raw in (dir_paths or []) if (p := _normalize_posix_path(raw))}
    norm_files = {p for raw in (file_paths or []) if (p := _normalize_posix_path(raw))}
    sources_set = {str(source or "event")}
    with _STATE_LOCK:
        entry = _PENDING_EVENTS.pop(aid, None)
        if entry:
            norm_dirs.update(entry.get("dir_paths") or set())
            norm_files.update(entry.get("file_paths") or set())
            sources_set.update(entry.get("sources") or set())
    if not norm_dirs and not norm_files:
        return {"submitted": False, "skipped": True, "reason": "empty_paths"}

    return _execute_cas_flush(aid, sorted(norm_dirs), sorted(norm_files), sorted(sources_set), db=db)


def enqueue_cas_auto_paths(
    account_id: int,
    *,
    dir_paths: list[str] | None = None,
    file_paths: list[str] | None = None,
    source: str = "event",
    db: Session | None = None,
) -> dict[str, Any]:
    """模式 A 入口：在追剧/监控整理/跨盘同步写盘完成后投入 PostIngestPipeline 防抖聚合队列（仅开启 want_cas）。"""
    if not pro_engine_bridge.is_pro_active():
        return {"queued": False, "skipped": True, "reason": "pro_required"}
    if _SHUTTING_DOWN or int(account_id or 0) <= 0:
        return {"queued": False, "reason": "inactive"}

    if db is not None:
        cfg = load_cas_automation_config(db)
    else:
        from app.db.session import SessionLocal

        with SessionLocal() as tmp_db:
            cfg = load_cas_automation_config(tmp_db)

    if not cfg.get("enabled") or not cfg.get("event_trigger_enabled"):
        return {"queued": False, "reason": "disabled"}

    configured_ids = [int(x) for x in (cfg.get("account_ids") or []) if int(x) > 0]
    if configured_ids and int(account_id) not in configured_ids:
        return {"queued": False, "reason": "account_not_selected"}

    norm_dirs = [p for raw in (dir_paths or []) if (p := _normalize_posix_path(raw))]
    norm_files = [p for raw in (file_paths or []) if (p := _normalize_posix_path(raw))]
    if not norm_dirs and not norm_files:
        return {"queued": False, "reason": "empty_paths"}

    delay = max(10, min(600, int(cfg.get("debounce_seconds") or 60)))
    aid = int(account_id)
    with _STATE_LOCK:
        entry = _PENDING_EVENTS.setdefault(
            aid,
            {"dir_paths": set(), "file_paths": set(), "sources": set(), "enqueued_at": _now_utc_iso()},
        )
        entry["dir_paths"].update(norm_dirs)
        entry["file_paths"].update(norm_files)
        entry["sources"].add(str(source or "event"))
        old_timer = _TIMERS.pop(aid, None)
        if old_timer is not None:
            old_timer.cancel()
        _TIMER_TOKENS[aid] = int(_TIMER_TOKENS.get(aid, 0)) + 1

    from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

    enq = post_ingest_pipeline.enqueue(
        PostIngestRequest(
            account_id=aid,
            storage_kind="cloud",
            changed_paths=norm_dirs,
            cas_file_paths=norm_files,
            trigger=str(source or "event"),
            want_strm=False,
            want_sidecar=False,
            want_nfo=False,
            want_media_refresh=False,
            want_cas=True,
            want_prewarm=False,
            debounce_seconds=float(delay),
        )
    )
    if not (enq or {}).get("queued"):
        with _STATE_LOCK:
            _PENDING_EVENTS.pop(aid, None)
        return {"queued": False, "reason": str((enq or {}).get("reason") or "enqueue_rejected")}

    return {
        "queued": True,
        "account_id": aid,
        "debounce_seconds": delay,
        "dir_count": len(norm_dirs),
        "file_count": len(norm_files),
    }


def get_cas_automation_status(db: Session) -> dict[str, Any]:
    cfg = load_cas_automation_config(db)
    with _STATE_LOCK:
        pending = [
            {
                "account_id": aid,
                "dir_count": len(info.get("dir_paths") or ()),
                "file_count": len(info.get("file_paths") or ()),
                "sources": sorted(info.get("sources") or ()),
                "enqueued_at": info.get("enqueued_at"),
            }
            for aid, info in _PENDING_EVENTS.items()
        ]
        runtime = dict(_RUNTIME_STATE)
    runtime["within_quiet_window"] = is_within_quiet_window(cfg)
    runtime["pending_debounce"] = pending
    return {"config": cfg, "runtime": runtime}


def shutdown_cas_automation(*, wait: bool = False) -> None:
    _ = wait
    global _SHUTTING_DOWN
    with _STATE_LOCK:
        _SHUTTING_DOWN = True
        for timer in list(_TIMERS.values()):
            timer.cancel()
        _TIMERS.clear()
        _PENDING_EVENTS.clear()
