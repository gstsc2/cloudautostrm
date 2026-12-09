"""运行器：串联 扫描 → 识别 → 分类 → 命名 → 执行 → 刷库，并落库运行记录与计划明细。

日志分段刻意对齐现网 `/api/media-organize` 的口径（验证 TMDB → 扫描 → 分组 → 命名 → 完成），
方便前端直接沿用现网的进度展示。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
import random
import threading
import time
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.session import SessionLocal
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.plugin_registry import PluginRegistry
from app.models.drive_account import DriveAccount
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_lock import MonitorOrganizeTaskLock
from app.models.monitor_organize_override import MonitorOrganizeOverride
from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services import operation_logs, system_settings, task_heartbeat
from app.services.monitor_organize import applier, classify, episode_seq, identify, local_adapter, naming, planner, scanner
from app.services.notifications.sender import send_runtime as _send_runtime_notify
from app.services.tmdb_cache import get_tmdb_detail_cached

# 后处理流水线（STRM/NFO/刷库/通知）由另一条并行改动提供；
# 模块未就绪时必须能静默降级，不能让整理任务因为 import 失败而起不来。
try:  # pragma: no cover - 取决于并行分支是否已合入
    from app.services.media_post.pipeline import parse_post_actions, run_post_actions
except Exception:  # noqa: BLE001 - 模块未就绪/依赖缺失都按「不可用」处理
    parse_post_actions = None
    run_post_actions = None

logger = logging.getLogger(__name__)

REFRESH_PLUGINS = ("plex", "emby", "fnv")

# 同任务并发互斥锁与协同停止信号：
# - 数据库层（monitor_organize_task_locks）：跨进程/多 worker 持久化互斥与停止标记；
# - 进程内镜像（_ACTIVE_TASKS / _STOP_EVENTS）：零开销快速检测与同进程即时唤醒。
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_TASKS: dict[int, int] = {}
_STOP_EVENTS: dict[int, threading.Event] = {}
_DEFAULT_LOCK_TTL_SECONDS = 7200.0


def _lock_owner() -> str:
    return f"pid:{os.getpid()}:tid:{threading.get_ident()}"[:64]


def _db_get_active_lock_row(db: Session, task_id: int) -> MonitorOrganizeTaskLock | None:
    try:
        row = db.get(MonitorOrganizeTaskLock, int(task_id))
    except Exception as exc:
        logger.debug("read monitor_organize lock row failed: %s", exc)
        return None
    if row is None:
        return None
    if float(row.expires_at_epoch or 0.0) <= time.time():
        return None
    return row


def is_task_running(task_id: int, *, db: Session | None = None) -> bool:
    tid = int(task_id)
    with _ACTIVE_LOCK:
        if tid in _ACTIVE_TASKS:
            return True
    if db is not None:
        return _db_get_active_lock_row(db, tid) is not None
    try:
        with SessionLocal() as sess:
            return _db_get_active_lock_row(sess, tid) is not None
    except Exception as exc:
        logger.debug("check active task lock failed: %s", exc)
        return False


def get_active_run_id(task_id: int, *, db: Session | None = None) -> int | None:
    tid = int(task_id)
    with _ACTIVE_LOCK:
        local_rid = _ACTIVE_TASKS.get(tid)
        if local_rid is not None:
            return local_rid
    if db is not None:
        row = _db_get_active_lock_row(db, tid)
        return int(row.run_id) if row is not None else None
    try:
        with SessionLocal() as sess:
            row = _db_get_active_lock_row(sess, tid)
            return int(row.run_id) if row is not None else None
    except Exception as exc:
        logger.debug("get active task lock run_id failed: %s", exc)
        return None


def _acquire_db_lock(db: Session, task_id: int, run_id: int, *, ttl_seconds: float) -> None:
    tid = int(task_id)
    rid = int(run_id)
    now = time.time()
    exp = now + max(30.0, float(ttl_seconds))
    owner = _lock_owner()
    row = db.get(MonitorOrganizeTaskLock, tid)
    if row is not None:
        if int(row.run_id) != rid and float(row.expires_at_epoch or 0.0) > now:
            raise MonitorOrganizeError(f"整理任务 #{tid} 正在运行（run #{row.run_id}），请等待完成或先停止")
        row.run_id = rid
        row.owner = owner
        row.stop_requested = False
        row.locked_at_epoch = now
        row.expires_at_epoch = exp
        db.flush()
        return
    try:
        with db.begin_nested():
            db.add(
                MonitorOrganizeTaskLock(
                    task_id=tid,
                    run_id=rid,
                    owner=owner,
                    stop_requested=False,
                    locked_at_epoch=now,
                    expires_at_epoch=exp,
                )
            )
            db.flush()
    except IntegrityError as exc:
        raise MonitorOrganizeError(f"整理任务 #{tid} 正在运行，请等待完成或先停止") from exc


def renew_task_lock(
    task_id: int,
    run_id: int,
    *,
    db: Session | None = None,
    ttl_seconds: float = _DEFAULT_LOCK_TTL_SECONDS,
) -> bool:
    """v2.42.0: 为运行中的监控整理任务动态续期数据库级跨进程锁，防止长耗时扫盘/整理被误判过期。"""
    tid = int(task_id)
    rid = int(run_id)
    now = time.time()
    exp = now + max(30.0, float(ttl_seconds))
    try:
        if db is not None:
            row = db.get(MonitorOrganizeTaskLock, tid)
            if row is not None and int(row.run_id) == rid:
                row.expires_at_epoch = exp
                db.commit()
                return True
            return False
        with SessionLocal() as sess:
            row = sess.get(MonitorOrganizeTaskLock, tid)
            if row is not None and int(row.run_id) == rid:
                row.expires_at_epoch = exp
                sess.commit()
                return True
            return False
    except Exception as exc:
        logger.debug("monitor_organize renew_task_lock failed task=%s run=%s: %s", tid, rid, exc)
        return False


def acquire_task_lock(
    task_id: int,
    run_id: int,
    *,
    db: Session | None = None,
    ttl_seconds: float = _DEFAULT_LOCK_TTL_SECONDS,
) -> threading.Event:
    """为 task_id 占数据库级跨进程锁 + 进程内停止事件；已有活跃 run 时抛 MonitorOrganizeError。"""
    tid = int(task_id)
    rid = int(run_id)
    with _ACTIVE_LOCK:
        existing = _ACTIVE_TASKS.get(tid)
        if existing is not None and existing != rid:
            raise MonitorOrganizeError(f"整理任务 #{tid} 正在运行（run #{existing}），请等待完成或先停止")

    # 持久化跨进程锁（优先独立短事务提交以确保立即对其他进程可见；若调用方传入测试 session 则复用之）
    if db is not None:
        try:
            _acquire_db_lock(db, tid, rid, ttl_seconds=ttl_seconds)
        except MonitorOrganizeError:
            raise
        except Exception as exc:
            logger.debug("monitor_organize db lock skipped: %s", exc)
    else:
        try:
            with SessionLocal() as sess:
                _acquire_db_lock(sess, tid, rid, ttl_seconds=ttl_seconds)
                sess.commit()
        except MonitorOrganizeError:
            raise
        except Exception as exc:
            logger.debug("monitor_organize db lock fallback: %s", exc)

    with _ACTIVE_LOCK:
        existing = _ACTIVE_TASKS.get(tid)
        if existing is not None and existing != rid:
            raise MonitorOrganizeError(f"整理任务 #{tid} 正在运行（run #{existing}），请等待完成或先停止")
        _ACTIVE_TASKS[tid] = rid
        event = _STOP_EVENTS.get(rid)
        if event is None:
            event = threading.Event()
            _STOP_EVENTS[rid] = event
        return event


def release_task_lock(task_id: int, run_id: int, *, db: Session | None = None) -> None:
    tid = int(task_id)
    rid = int(run_id)
    with _ACTIVE_LOCK:
        if _ACTIVE_TASKS.get(tid) == rid:
            _ACTIVE_TASKS.pop(tid, None)
        _STOP_EVENTS.pop(rid, None)

    stmt = delete(MonitorOrganizeTaskLock).where(
        MonitorOrganizeTaskLock.task_id == tid,
        MonitorOrganizeTaskLock.run_id == rid,
    )
    if db is not None:
        try:
            db.execute(stmt)
            db.flush()
        except Exception as exc:
            logger.debug("monitor_organize db unlock skipped: %s", exc)
    else:
        try:
            with SessionLocal() as sess:
                sess.execute(stmt)
                sess.commit()
        except Exception as exc:
            logger.debug("monitor_organize db unlock fallback: %s", exc)


def request_stop(task_id: int, *, db: Session | None = None) -> int | None:
    """向正在运行的任务发出协同停止信号（同步写入 DB 跨进程标记与本地事件）；返回受影响的 run_id。"""
    tid = int(task_id)
    rid: int | None = None
    with _ACTIVE_LOCK:
        rid = _ACTIVE_TASKS.get(tid)
        if rid is not None:
            event = _STOP_EVENTS.get(rid)
            if event is not None:
                event.set()

    def _mark_db(sess: Session) -> int | None:
        row = _db_get_active_lock_row(sess, tid)
        if row is None:
            return None
        row.stop_requested = True
        sess.flush()
        return int(row.run_id)

    db_rid: int | None = None
    if db is not None:
        try:
            db_rid = _mark_db(db)
        except Exception:
            db_rid = None
    else:
        try:
            with SessionLocal() as sess:
                db_rid = _mark_db(sess)
                if db_rid is not None:
                    sess.commit()
        except Exception:
            db_rid = None
    return rid if rid is not None else db_rid


def is_stop_requested(run_id: int, *, db: Session | None = None) -> bool:
    rid = int(run_id)
    with _ACTIVE_LOCK:
        event = _STOP_EVENTS.get(rid)
        if event is not None and event.is_set():
            return True
    # P1-1 (B-02): 使用独立短会话查询停止标记，避免复用了外层长事务快照导致跨进程停止失效
    try:
        if db is not None:
            with Session(bind=db.get_bind()) as rdb:
                row = rdb.scalars(
                    select(MonitorOrganizeTaskLock).where(
                        MonitorOrganizeTaskLock.run_id == rid,
                        MonitorOrganizeTaskLock.stop_requested.is_(True),
                    )
                ).first()
                if row is not None:
                    return True
        else:
            with SessionLocal() as rdb:
                row = rdb.scalars(
                    select(MonitorOrganizeTaskLock).where(
                        MonitorOrganizeTaskLock.run_id == rid,
                        MonitorOrganizeTaskLock.stop_requested.is_(True),
                    )
                ).first()
                if row is not None:
                    return True
    except Exception as exc:
        logger.debug("check stop_requested in db failed: %s", exc)
    return False


def recover_running_monitor_organize_runs_on_startup(db: Session) -> int:
    """服务启动时回收异常中断遗留在 `running` 态的监控整理运行记录。"""
    rows = list(
        db.scalars(
            select(MonitorOrganizeRun).where(
                MonitorOrganizeRun.status == "running",
                MonitorOrganizeRun.finished_at.is_(None),
            )
        ).all()
    )
    if not rows:
        return 0
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for r in rows:
        r.status = "stopped"
        r.finished_at = now
        r.message = "stopped: server restarted"
        prev_log = (r.log_text or "").rstrip()
        r.log_text = (f"{prev_log}\n服务重启，自动回收未完成的运行状态。" if prev_log else "服务重启，自动回收未完成的运行状态。")[:200000]
    db.flush()
    return len(rows)


def release_all_monitor_organize_locks_on_startup(db: Session) -> int:
    """服务启动时清空残留的监控整理任务锁与进程内运行态镜像。"""
    with _ACTIVE_LOCK:
        _ACTIVE_TASKS.clear()
        _STOP_EVENTS.clear()
    res = db.execute(delete(MonitorOrganizeTaskLock))
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)

class MonitorOrganizeError(Exception):
    """运行期可预期的错误（会写进 run.message，由 API 转成 400）。"""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


# 兼容薄导出：保持历史调用方与单测引用零断链
_json_dumps = planner.json_dumps
_to_int = planner.to_int
_ext_of = planner.ext_of
_resolution_rank = planner.resolution_rank
_decide_media_type = planner.decide_media_type
_need_confirm = planner.need_confirm
_normalize_prepared_groups = planner.normalize_prepared_groups


def get_source_adapter(db: Session, source: MonitorSource) -> Any:
    """按监控源类型取适配器：local → LocalAdapter；account → 网盘账号适配器。"""
    if scanner.is_local_source(source):
        return local_adapter.LocalAdapter(source.dir_path)
    acc_name = str(getattr(source, "account_name", "") or "").strip()
    # v2.24 R2-145: 先按账号名查 drive_accounts，明确区分「账号不存在」「账号已停用」与「登录失败」
    if isinstance(db, Session):
        acc_row = db.scalars(select(DriveAccount).where(DriveAccount.name == acc_name)).first() if acc_name else None
        if acc_row is None:
            raise MonitorOrganizeError(
                f"网盘账号不存在或已被删除：{acc_name or '<空>'}",
                code="MONITOR_ACCOUNT_NOT_FOUND",
            )
        if not bool(acc_row.enabled):
            raise MonitorOrganizeError(
                f"网盘账号已停用：{acc_name}，请先在「网盘账号」中启用后再试",
                code="DRIVE_ACCOUNT_INACTIVE",
            )
    mgr = DatabaseAccountManager(db)
    task_spec = {"account_name": acc_name}
    # v2.23 R2-143: 与 task_executor.py:763 对齐，先登录初始化适配器，避免容器重启后缓存清空导致 is_active=False 永久哑火
    init_fn = getattr(mgr, "init_for_tasks", None)
    if callable(init_fn):
        init_fn([task_spec])
    adapter = mgr.get_adapter_for_task(task_spec)
    if adapter is None:
        # v2.22 R2-120 + v2.23 R2-143: 先读取 init 阶段记录的真实失败原因
        detail_err = mgr.get_last_init_error(task_spec)
        raw_adapter = mgr.get_adapter_for_task(task_spec, allow_inactive=True)
        if not detail_err and raw_adapter is not None:
            detail_err = (
                getattr(raw_adapter, "last_init_error", None)
                or getattr(raw_adapter, "last_error", None)
            )
        if not detail_err and raw_adapter is not None:
            # 兜底：无明确登录报错但适配器未标记 is_active 时按 allow_inactive 继续（不会绕过 disabled 账号）
            logger.warning(
                "[monitor] 账号 %s 未标记 active 但无登录报错，按 allow_inactive 继续",
                source.account_name,
            )
            adapter = raw_adapter
        else:
            reason = str(detail_err or "").strip() or "适配器登录失败，稍后重试"
            raise MonitorOrganizeError(f"取不到网盘账号适配器：{source.account_name}（{reason}）")
    dt = str(getattr(adapter, "DRIVE_TYPE", "") or "").strip().lower()
    if dt in {"quark", "uc"} and not str(getattr(adapter, "cookie", "") or "").strip():
        raise MonitorOrganizeError(
            f"账号「{source.account_name}」仅完成 TV 扫码（缺少网页 Cookie），无法扫描或云端整理目录；请在「网盘账号」点「编辑」粘贴浏览器 Cookie 后重试"
        )
    return adapter


def _dedupe_bucket_key(item: MonitorOrganizePlanItem) -> tuple[Any, ...] | None:
    """洗版择优的分组键：同作品 + 同年 + 同季 + 同集 + **同目标文件名**。

    为什么带上 `target_name`：命名模板会把分辨率/版本/片源这类「版本标记」洗掉，
    因此同一集的 2160p 与 1080p 会算出同一个目标名，正是「洗版」要处理的场景；
    反之「第1期（上）/（下）」「2010/2017 的同名电影」目标名不同，绝不能互相淘汰。
    判断不出集号的剧集文件（散集/合集）不参与择优。
    """
    title = str(item.title or "").strip()
    if not title:
        return None
    if (item.media_type or "") == "tv" and item.episode is None:
        return None
    return (
        item.media_type or "",
        title,
        item.year,
        item.season,
        item.episode,
        str(item.target_name or ""),
    )


def _load_refresh_config(task: MonitorOrganizeTask) -> dict[str, Any]:
    raw = (task.refresh_config or "").strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("refresh_config 不是合法 JSON，已忽略：task=%s", task.id)
        return {}
    return payload if isinstance(payload, dict) else {}


def _run_refresh_hook(db: Session, task: MonitorOrganizeTask, log: list[str]) -> None:
    """刷库钩子：按 task.refresh_config 选一个插件（plex / emby / fnv）刷新媒体库。"""
    config = _load_refresh_config(task)
    plugin_key = str(config.get("plugin") or "").strip().lower()
    if not plugin_key:
        return
    if plugin_key not in REFRESH_PLUGINS:
        log.append(f"刷库跳过：不支持的插件 {plugin_key}（可选 {'/'.join(REFRESH_PLUGINS)}）")
        return

    try:
        plugins = PluginRegistry(db).load_active_plugins()
    except Exception as exc:  # 插件表异常不应该让整个任务失败
        log.append(f"刷库失败：插件加载异常 {exc}")
        return

    instance = None
    for item in plugins:
        # 兼容两种 PluginRegistry 返回形态：ORM 对象（v1.0.9 基线）与 dict 快照（8-02 归档基线）
        definition = item.get("definition")
        if isinstance(definition, dict):
            module_name = str(definition.get("module_name") or "")
        else:
            module_name = str(getattr(definition, "module_name", "") or "")
        if module_name.lower() == plugin_key:
            instance = item.get("instance")
            break
    if instance is None:
        log.append(f"刷库跳过：插件 {plugin_key} 未安装或未启用")
        return

    try:
        if plugin_key == "plex":
            folder_path = str(config.get("folder_path") or task.target_root or "")
            if not folder_path:
                log.append("刷库跳过：plex 需要 folder_path")
                return
            instance.refresh(folder_path)
            log.append(f"刷库完成：plex 刷新 {folder_path}")
        elif plugin_key == "emby":
            emby_id = str(config.get("emby_id") or "").strip()
            if not emby_id:
                log.append("刷库跳过：emby 需要 emby_id")
                return
            instance.refresh(emby_id)
            log.append(f"刷库完成：emby 刷新 {emby_id}")
        else:  # fnv
            library_id = config.get("library_id")
            dir_list = config.get("dir_list")
            refresh = getattr(instance, "_refresh_library", None)
            if not callable(refresh):
                log.append("刷库跳过：fnv 插件缺少 _refresh_library")
                return
            if library_id in (None, ""):
                log.append("刷库跳过：fnv 需要 library_id")
                return
            refresh(_to_int(library_id), dir_list=dir_list)
            log.append(f"刷库完成：fnv 刷新库 {library_id}")
    except Exception as exc:
        logger.warning("刷库异常 task=%s plugin=%s: %s", task.id, plugin_key, exc)
        log.append(f"刷库失败：{exc}")


def _apply_dedupe_policy(
    db: Session,
    task: MonitorOrganizeTask,
    items: list[MonitorOrganizePlanItem],
    *,
    meta: dict[int, tuple[int, str]],
    resolution_ranks: dict[int, int],
    stats: dict[str, Any],
    log: list[str],
) -> int:
    """洗版择优（dedupe_policy=keep_best）：按可视化自定义洗版规则（分辨率/片源/特性标签/压制组/体积区间/黑名单）
    同作品同季同集只留最优一个进 apply；支持命中黑名单直接淘汰与淘汰项移入冗余区。
    """
    from app.services.monitor_organize import wash_rules as wash_rules_mod

    policy = str(getattr(task, "dedupe_policy", "off") or "off").strip().lower()
    conflict_pol = str(getattr(task, "conflict_policy", "") or "").strip().lower()
    rules = wash_rules_mod.parse_task_wash_rules(task)

    move_losers_to_redundant = False
    if conflict_pol in ("redundant", "upgrade"):
        from app.services.monitor_organize.redundant import parse_redundant_config

        rcfg = parse_redundant_config(task)
        move_losers_to_redundant = bool(rcfg.get("redundant_on_dedupe", False)) or conflict_pol == "upgrade"

    eliminated = 0
    # 1. 若开启「命中黑名单直接淘汰不入库」（如枪版 TC/TS/CAM），在组内比较前直接淘汰
    if (policy == "keep_best" or conflict_pol == "upgrade") and bool(rules.get("reject_excluded")):
        for item in items:
            if item.status != "planned":
                continue
            item_size = meta.get(id(item), (0, ""))[0]
            sc = wash_rules_mod.score_candidate(item.origin_name, item_size, rules)
            if sc.excluded:
                if move_losers_to_redundant:
                    item.action = "redundant"
                    item.reason = ((item.reason + "；") if item.reason else "") + (
                        f"洗版黑名单命中「{sc.matched_excluded}」→移入冗余区"
                    )
                else:
                    item.status = "skipped"
                    item.action = "none"
                    item.reason = ((item.reason + "；") if item.reason else "") + (
                        f"洗版黑名单命中「{sc.matched_excluded}」已跳过"
                    )
                    rec = db.get(MonitorFileRecord, item.file_record_id) if item.file_record_id else None
                    if rec is not None:
                        rec.status = "skipped"
                    stats["skipped"] += 1
                    stats["planned"] -= 1
                eliminated += 1

    if policy != "keep_best":
        stats["deduped"] = eliminated
        if eliminated:
            log.append(f"洗版黑名单：过滤 {eliminated} 个低质/枪版文件")
        return eliminated

    buckets: dict[tuple[Any, ...], list[MonitorOrganizePlanItem]] = {}
    for item in items:
        if item.status != "planned" or item.action == "redundant":
            continue
        key = _dedupe_bucket_key(item)
        if key is None:
            continue
        buckets.setdefault(key, []).append(item)

    scored_cache: dict[int, wash_rules_mod.CandidateScore] = {}
    for members in buckets.values():
        if len(members) < 2:
            continue
        for entry in members:
            e_size = meta.get(id(entry), (0, ""))[0]
            scored_cache[id(entry)] = wash_rules_mod.score_candidate(entry.origin_name, e_size, rules)
        ordered = sorted(
            members,
            key=lambda entry: (
                scored_cache[id(entry)].sort_key,
                resolution_ranks.get(id(entry), 0),
                meta.get(id(entry), (0, ""))[1],
            ),
            reverse=True,
        )
        winner = ordered[0]
        w_sum = scored_cache[id(winner)].summary
        for loser in ordered[1:]:
            l_sum = scored_cache[id(loser)].summary
            if move_losers_to_redundant:
                loser.action = "redundant"
                loser.reason = ((loser.reason + "；") if loser.reason else "") + (
                    f"洗版淘汰→移入冗余区（[{l_sum}] 败给 {winner.origin_name} [{w_sum}]）"
                )
            else:
                loser.status = "skipped"
                loser.action = "none"
                loser.reason = ((loser.reason + "；") if loser.reason else "") + (
                    f"洗版淘汰（[{l_sum}] 败给 {winner.origin_name} [{w_sum}]）"
                )
                loser_record = db.get(MonitorFileRecord, loser.file_record_id) if loser.file_record_id else None
                if loser_record is not None:
                    loser_record.status = "skipped"
                stats["skipped"] += 1
                stats["planned"] -= 1
            eliminated += 1

    stats["deduped"] = eliminated
    if eliminated:
        log.append(f"洗版择优：淘汰 {eliminated} 个低优先级版本（按自定义洗版规则保留最优版本）")
    return eliminated


def _compute_quality_flags(items: list[MonitorOrganizePlanItem], *, use_tmdb: bool) -> dict[str, Any]:
    """计算质量预检查标记（unmatched / ambiguous / mismatch）与告警文案。"""
    for item in items:
        item.quality_flag = None

    # 1. 多版本待确认：同 (media_type, title, year, season, episode) 出现多个非跳过项
    ep_buckets: dict[tuple[Any, ...], list[MonitorOrganizePlanItem]] = {}
    dir_works: dict[str, dict[tuple[str, str], list[MonitorOrganizePlanItem]]] = {}
    for item in items:
        if item.status == "skipped":
            continue
        title = str(item.title or "").strip()
        if title:
            ep_key = (item.media_type or "", title, item.year, item.season, item.episode)
            ep_buckets.setdefault(ep_key, []).append(item)
        parent_dir = os.path.dirname(str(item.origin_path or "").replace("\\", "/"))
        if parent_dir and title:
            dir_works.setdefault(parent_dir, {}).setdefault((item.media_type or "", title), []).append(item)

    warnings: list[str] = []
    # 2. 同目录少量文件错配：同一源目录 >=3 个文件且主作品占比 >50%，其余作品标 mismatch
    mismatch_dirs = 0
    for parent_dir, work_map in dir_works.items():
        if len(work_map) < 2:
            continue
        total_in_dir = sum(len(members) for members in work_map.values())
        if total_in_dir < 3:
            continue
        ranked = sorted(work_map.items(), key=lambda kv: len(kv[1]), reverse=True)
        major_count = len(ranked[0][1])
        if major_count > total_in_dir / 2:
            mismatch_dirs += 1
            for _, minority_items in ranked[1:]:
                for item in minority_items:
                    if not item.is_override:
                        item.quality_flag = "mismatch"
    if mismatch_dirs:
        warnings.append(f"{mismatch_dirs} 个源目录内有少量文件匹配到不同作品，建议人工核对")

    # 3. 多版本待确认（未标 mismatch 的）
    ambiguous_groups = 0
    for members in ep_buckets.values():
        if len(members) >= 2:
            ambiguous_groups += 1
            for item in members:
                if item.quality_flag is None:
                    item.quality_flag = "ambiguous"
    if ambiguous_groups:
        warnings.append(f"{ambiguous_groups} 组同季同集存在多个版本，建议核对或开启洗版去重")

    # 4. 未匹配 TMDB
    for item in items:
        if item.status == "skipped":
            continue
        if use_tmdb and not item.tmdb_id and item.quality_flag is None:
            item.quality_flag = "unmatched"

    counts = {
        "unmatched": sum(1 for item in items if item.quality_flag == "unmatched"),
        "ambiguous": sum(1 for item in items if item.quality_flag == "ambiguous"),
        "mismatch": sum(1 for item in items if item.quality_flag == "mismatch"),
        "warnings": warnings,
    }
    return counts


def _fetch_override_tmdb_details(db: Session, *, media_type: str | None, tmdb_id: int | None) -> dict[str, Any] | None:
    if not tmdb_id or media_type not in ("movie", "tv"):
        return None
    try:
        configured, details, _uw, _ew, _row = get_tmdb_detail_cached(
            db, media_type=media_type, tmdb_id=int(tmdb_id)  # type: ignore[arg-type]
        )
        return details if (configured and isinstance(details, dict)) else None
    except Exception as exc:
        logger.debug("load tmdb detail fallback failed: %s", exc)
        return None


def _load_locked_overrides(db: Session, task_id: int) -> dict[str, MonitorOrganizeOverride]:
    rows = db.scalars(
        select(MonitorOrganizeOverride).where(
            MonitorOrganizeOverride.task_id == int(task_id),
            MonitorOrganizeOverride.locked.is_(True),
        )
    ).all()
    return {str(row.fid): row for row in rows if row.fid}


def _recalculate_stats(run: MonitorOrganizeRun) -> None:
    """在看板人工修改计划项后，刷新 run.stats_json 中的计划/待确认/跳过/覆盖计数。"""
    try:
        stats = json.loads(run.stats_json or "{}")
        if not isinstance(stats, dict):
            stats = {}
    except json.JSONDecodeError:
        stats = {}
    items = list(run.items or [])
    stats["planned"] = sum(1 for item in items if item.status == "planned")
    stats["needs_confirm"] = sum(1 for item in items if item.status == "needs_confirm")
    stats["skipped"] = sum(1 for item in items if item.status == "skipped")
    stats["applied"] = sum(1 for item in items if item.status == "applied")
    stats["failed"] = sum(1 for item in items if item.status == "failed")
    stats["overrides"] = sum(1 for item in items if getattr(item, "is_override", False))
    stats["unmatched"] = sum(1 for item in items if getattr(item, "quality_flag", None) == "unmatched")
    stats["tmdb_unmatched"] = stats["unmatched"]
    stats["unmatched_label"] = "TMDB 未匹配"
    stats["ambiguous"] = sum(1 for item in items if getattr(item, "quality_flag", None) == "ambiguous")
    stats["mismatch"] = sum(1 for item in items if getattr(item, "quality_flag", None) == "mismatch")
    run.stats_json = _json_dumps(stats)


def apply_item_override(
    db: Session,
    task: MonitorOrganizeTask,
    run: MonitorOrganizeRun,
    item: MonitorOrganizePlanItem,
    *,
    media_type: str | None = None,
    title: str | None = None,
    year: int | None = None,
    season: int | None = None,
    episode: int | None = None,
    tmdb_id: int | None = None,
    category: str | None = None,
    skip: bool | None = None,
    locked: bool = True,
    note: str | None = None,
    provided_fields: set[str] | None = None,
    recalculate_run: bool = True,
    prefetched_details: dict[tuple[str, int], dict[str, Any] | None] | None = None,
    shared_rules_by_type: dict[str, Any] | None = None,
    shared_templates: Any = None,
    shared_magic_regex_map: dict[str, Any] | None = None,
) -> MonitorOrganizePlanItem:
    """对单条计划项应用人工修正并落库到 monitor_organize_overrides，立即重算目标路径。"""
    fields = provided_fields if provided_fields is not None else {
        k
        for k, v in (
            ("media_type", media_type),
            ("title", title),
            ("year", year),
            ("season", season),
            ("episode", episode),
            ("tmdb_id", tmdb_id),
            ("category", category),
            ("skip", skip),
            ("note", note),
        )
        if v is not None
    }

    override = db.scalars(
        select(MonitorOrganizeOverride).where(
            MonitorOrganizeOverride.task_id == task.id,
            MonitorOrganizeOverride.fid == item.fid,
        )
    ).first()
    if override is None:
        override = MonitorOrganizeOverride(
            task_id=task.id,
            file_record_id=item.file_record_id,
            fid=item.fid,
            origin_name=item.origin_name,
            media_type=item.media_type or None,
            title=item.title or None,
            year=item.year,
            season=item.season,
            episode=item.episode,
            tmdb_id=item.tmdb_id,
            category=item.category or None,
            skip=False,
            locked=bool(locked),
        )
        db.add(override)

    if "media_type" in fields and media_type in ("movie", "tv"):
        override.media_type = media_type
    if "title" in fields and title is not None:
        override.title = title.strip() or None
    if "year" in fields:
        override.year = year
    if "season" in fields:
        override.season = season
    if "episode" in fields:
        override.episode = episode
    if "tmdb_id" in fields:
        override.tmdb_id = tmdb_id
    if "category" in fields:
        override.category = (category or "").strip() or None
    if "skip" in fields and skip is not None:
        override.skip = bool(skip)
    if "note" in fields:
        override.note = (note or "").strip() or None
    override.locked = bool(locked)

    # 若指定了 tmdb_id 且未显式改标题/年份，尝试从 TMDB 详情自动补全标题、年份和分类
    eff_media_type = override.media_type or (item.media_type if item.media_type in ("movie", "tv") else None)
    details: dict[str, Any] | None = None
    if override.tmdb_id and eff_media_type in ("movie", "tv"):
        detail_key = (str(eff_media_type), int(override.tmdb_id))
        if prefetched_details is not None and detail_key in prefetched_details:
            details = prefetched_details[detail_key]
        else:
            details = _fetch_override_tmdb_details(db, media_type=eff_media_type, tmdb_id=override.tmdb_id)
            if prefetched_details is not None:
                prefetched_details[detail_key] = details
    if details:
        if "title" not in fields or not override.title:
            tmdb_title = str(details.get("title") or details.get("name") or "").strip()
            if tmdb_title:
                override.title = tmdb_title
        if "year" not in fields or override.year is None:
            date_str = str(details.get("release_date") or details.get("first_air_date") or "")
            if len(date_str) >= 4 and date_str[:4].isdigit():
                override.year = int(date_str[:4])

    source = db.get(MonitorSource, task.source_id) if task.source_id else None
    record = db.get(MonitorFileRecord, item.file_record_id) if item.file_record_id else None
    action_type = str(getattr(task, "action_type", "move") or "move").strip().lower()
    if action_type not in ("move", "rename"):
        action_type = "move"
    layout = naming.normalize_dir_layout(getattr(task, "dir_layout", "auto"))
    target_root = (task.target_root or "").strip() or (source.dir_path if source else "")
    apply_root = (source.dir_path if source else target_root) if action_type == "rename" else target_root

    item.media_type = eff_media_type or item.media_type
    item.title = (override.title or item.title or "")[:500]
    item.year = override.year
    item.season = override.season
    item.episode = override.episode
    item.tmdb_id = override.tmdb_id
    item.identify_stage = "manual"
    item.is_override = True

    if override.skip:
        item.action = "skip"
        item.status = "skipped"
        item.reason = f"人工已跳过（{override.note}）" if override.note else "人工已跳过/移出计划"
        if record is not None:
            record.status = "skipped"
    else:
        if shared_rules_by_type is not None:
            rules_by_type = shared_rules_by_type
        else:
            classify.upgrade_legacy_defaults(db)
            rules_by_type = classify.load_rules(db)
        rules = rules_by_type.get(eff_media_type or "", [])
        rule = classify.find_rule_by_name(rules, override.category) if override.category else None
        if rule is None and details is not None:
            rule, _ = classify.match_rule(rules, details)
        if rule is None and rules:
            rule, _ = classify.match_rule(rules, {})
        cat_name = override.category or (rule.name if rule else "未分类")
        cat_dir = (rule.target or "").strip("/") if rule else cat_name

        if shared_templates is not None:
            templates = shared_templates
        else:
            templates = naming.resolve_templates(
                db,
                movie_dir_template=task.movie_dir_template,
                tv_dir_template=task.tv_dir_template,
                season_folder_template=task.season_folder_template,
                movie_file_template=task.movie_rename_template,
                tv_file_template=task.tv_rename_template,
            )
        if shared_magic_regex_map is not None:
            magic_regex_map = shared_magic_regex_map
        else:
            from app.services.magic_regex import get_enabled_magic_regex_map

            magic_regex_map = get_enabled_magic_regex_map(db)
        identify_rules = naming.normalize_identify_rules(task.words_replace)
        plan = None
        if item.title and eff_media_type in ("movie", "tv"):
            plan = naming.build_name_plan(
                media_type=eff_media_type,
                title=item.title,
                year=item.year,
                season=item.season,
                episode=item.episode,
                ext=_ext_of(item.origin_name),
                category=cat_dir,
                tmdb_id=item.tmdb_id,
                templates=templates,
                identify_rules=identify_rules,
                origin_name=item.origin_name,
                magic_regex_map=magic_regex_map,
            )

        still_needs_confirm = (
            not item.title
            or eff_media_type not in ("movie", "tv")
            or (eff_media_type == "tv" and (item.season is None or item.episode is None))
            or plan is None
        )
        item.category = cat_name
        if plan is not None:
            parent_rel = (record.parent_rel or "") if record is not None else ""
            if action_type == "rename":
                item.target_dir = parent_rel.strip("/")
            else:
                item.target_dir = "/".join(
                    naming.derive_dir_parts(
                        layout=layout,
                        category=cat_dir,
                        folder_name=plan.folder_name,
                        season_folder=plan.season_folder,
                        source_parent_rel=parent_rel,
                    )
                )
            item.target_name = plan.file_name
        item.action = "none" if still_needs_confirm else action_type
        item.status = "needs_confirm" if still_needs_confirm else "planned"
        item.reason = f"人工校对锁定（{override.note}）" if override.note else "人工校对锁定"
        if record is not None:
            record.status = item.status
            record.dest_path = applier.norm_join(apply_root, item.target_dir or "", item.target_name or "") if plan else None

    if recalculate_run:
        _compute_quality_flags(list(run.items or []), use_tmdb=bool(task.use_tmdb))
        _recalculate_stats(run)
        db.flush()
    return item


def build_run_board(run: MonitorOrganizeRun) -> dict[str, Any]:
    """把运行计划明细按「作品 → 季 → 分集」分组，并汇总质量预检查指标。"""
    items = sorted(list(run.items or []), key=lambda x: (x.id or 0))
    work_buckets: dict[str, list[MonitorOrganizePlanItem]] = {}
    for item in items:
        mt = item.media_type or "unknown"
        if item.tmdb_id:
            wkey = f"{mt}:tmdb:{item.tmdb_id}"
        else:
            wkey = f"{mt}:title:{(item.title or item.origin_name).strip()}:{item.year or ''}"
        work_buckets.setdefault(wkey, []).append(item)

    works: list[dict[str, Any]] = []
    for wkey, members in work_buckets.items():
        first = members[0]
        seasons_map: dict[int, list[MonitorOrganizePlanItem]] = {}
        for m in members:
            sn = int(m.season) if m.season is not None else (-1 if (m.media_type or "") == "movie" else 0)
            seasons_map.setdefault(sn, []).append(m)
        seasons = [
            {
                "season": sn,
                "items": sorted(ep_list, key=lambda x: (x.episode is None, x.episode or 0, x.origin_name)),
            }
            for sn, ep_list in sorted(seasons_map.items(), key=lambda kv: kv[0])
        ]
        flags = sorted({str(m.quality_flag) for m in members if m.quality_flag})
        works.append(
            {
                "work_key": wkey,
                "media_type": first.media_type or "unknown",
                "title": first.title or first.origin_name,
                "year": first.year,
                "tmdb_id": first.tmdb_id,
                "category": first.category,
                "file_count": len(members),
                "needs_confirm": sum(1 for m in members if m.status == "needs_confirm"),
                "override_count": sum(1 for m in members if getattr(m, "is_override", False)),
                "quality_flags": flags,
                "seasons": seasons,
            }
        )

    works.sort(key=lambda w: (w["needs_confirm"] == 0, not bool(w["quality_flags"]), w["title"]))
    warnings: list[str] = []
    unmatched = sum(1 for item in items if item.quality_flag == "unmatched")
    ambiguous = sum(1 for item in items if item.quality_flag == "ambiguous")
    mismatch = sum(1 for item in items if item.quality_flag == "mismatch")
    if mismatch:
        warnings.append(f"{mismatch} 条疑似同目录错配，请优先核对")
    if ambiguous:
        warnings.append(f"{ambiguous} 条存在同集多版本待确认")
    if unmatched:
        warnings.append(f"{unmatched} 条未匹配 TMDB，可在看板手动换绑")

    return {
        "run_id": run.id,
        "task_id": run.task_id,
        "status": run.status,
        "mode": run.mode,
        "works": works,
        "precheck": {
            "total": len(items),
            "planned": sum(1 for item in items if item.status == "planned"),
            "needs_confirm": sum(1 for item in items if item.status == "needs_confirm"),
            "skipped": sum(1 for item in items if item.status == "skipped"),
            "override_count": sum(1 for item in items if getattr(item, "is_override", False)),
            "unmatched": unmatched,
            "tmdb_unmatched": unmatched,
            "unmatched_label": "TMDB 未匹配",
            "ambiguous": ambiguous,
            "mismatch": mismatch,
            "warnings": warnings,
        },
    }


@dataclass
class OrganizeRunContext:
    """Stage 1 装配的运行期上下文（集中承接只读 DB 配置、适配器与规划快照）。"""

    task: MonitorOrganizeTask
    source: MonitorSource
    run_mode: str
    dry_run: bool
    is_local: bool
    adapter: Any
    root_fid: str
    plan_config: planner.OrganizePlanConfig
    overrides_by_fid: dict[str, MonitorOrganizeOverride]
    dir_cache: dict[str, str]


def _init_run_stats() -> dict[str, Any]:
    return {
        "scanned_files": 0,
        "new_files": 0,
        "changed_files": 0,
        "movies": 0,
        "tv": 0,
        "planned": 0,
        "needs_confirm": 0,
        "applied": 0,
        "skipped": 0,
        "failed": 0,
        "dirs_scanned": 0,
        "deduped": 0,
        "cleaned_dirs": 0,
        "sidecars_moved": 0,
        "overrides": 0,
        "unmatched": 0,
        "tmdb_unmatched": 0,
        "unmatched_label": "TMDB 未匹配",
        "ambiguous": 0,
        "mismatch": 0,
        "waiting_settle": 0,
        "redundant_moved": 0,
        "redundant_failed": 0,
        "errors": [],
    }


def load_context(
    db: Session,
    task: MonitorOrganizeTask,
    *,
    source: MonitorSource,
    run_mode: str,
    adapter: Any,
    log: list[str],
) -> OrganizeRunContext:
    """Stage 1：读取任务/规则/覆盖配置与适配器，装配不可变规划快照。"""
    log.append(f"验证 TMDB 连通性：{'已开启' if task.use_tmdb else '已关闭'}")
    ai_config = identify.ai_provider.load_ai_config(db)
    log.append(f"AI 识别：{'可用' if (task.ai_enabled and ai_config.available) else '不可用（自动降级为规则+TMDB）'}")

    if adapter is None:
        try:
            adapter = get_source_adapter(db, source)
        except Exception as exc:  # 账号配置异常转成可读的运行期错误
            raise MonitorOrganizeError(f"取网盘适配器失败：{exc}")
    if adapter is None:
        if scanner.is_local_source(source):
            raise MonitorOrganizeError(f"本地目录源初始化失败：{source.dir_path}")
        raise MonitorOrganizeError(f"取不到网盘账号适配器：{source.account_name}（适配器登录失败，稍后重试）")

    is_local = scanner.is_local_source(source)
    if is_local:
        if not os.path.isdir(str(source.dir_path or "").strip()):
            raise MonitorOrganizeError(f"本地监控目录不存在或不可访问：{source.dir_path}")
        root_fid = str(source.dir_path or "").strip()
    else:
        root_fid = scanner.extract_dir_fid(adapter, source.dir_path)
        if not root_fid:
            raise MonitorOrganizeError(f"监控目录不存在或无权访问：{source.dir_path}")

    classify.upgrade_legacy_defaults(db)
    rules_by_type = classify.load_rules(db)
    templates = naming.resolve_templates(
        db,
        movie_dir_template=task.movie_dir_template,
        tv_dir_template=task.tv_dir_template,
        season_folder_template=task.season_folder_template,
        movie_file_template=task.movie_rename_template,
        tv_file_template=task.tv_rename_template,
    )
    identify_rules = naming.normalize_identify_rules(task.words_replace)
    fallback_title = (task.name or source.name or "").strip()
    target_root = (task.target_root or "").strip() or source.dir_path

    action_type = str(getattr(task, "action_type", "move") or "move").strip().lower()
    if action_type not in ("move", "rename"):
        action_type = "move"
    layout = naming.normalize_dir_layout(getattr(task, "dir_layout", "auto"))
    apply_root = str(source.dir_path or "").strip() if action_type == "rename" else target_root
    period_tag = True if getattr(task, "period_tag", True) is None else bool(task.period_tag)
    root_leaf = os.path.basename(str(source.dir_path or "").rstrip("/\\"))
    root_title = identify.work_title_from_parent(root_leaf)

    overrides_by_fid = _load_locked_overrides(db, task.id)
    variety_episode_mode = system_settings.get_variety_episode_mode(db)
    task_mode = str(getattr(task, "variety_episode_mode", "") or "").strip()
    mode_log: str | None = None
    if task_mode:
        if task_mode in episode_seq.VARIETY_EPISODE_MODES:
            variety_episode_mode = task_mode
            mode_log = f"综艺集号策略：{task_mode}（任务级覆盖）"
        else:
            mode_log = f"综艺集号策略：任务配置 {task_mode!r} 非法，已回落全局 {variety_episode_mode}"

    from app.services.magic_regex import get_enabled_magic_regex_map

    magic_regex_map = get_enabled_magic_regex_map(db)
    variety_extra_policy, variety_extra_keywords = system_settings.resolve_task_variety_extra_config(db, task.id)
    task_filter_ov = system_settings.get_task_filter_overrides(db, task.id)
    task_exclude_keywords = tuple(task_filter_ov.get("exclude_keywords") or ())
    task_tmdb_season_skip_unmatched = bool(task_filter_ov.get("tmdb_season_skip_unmatched", False))
    adv_naming = system_settings.get_naming_center_advanced_config(db)
    plan_config = planner.OrganizePlanConfig(
        source_dir_path=str(source.dir_path or ""),
        root_leaf=root_leaf,
        root_title=root_title,
        fallback_title=fallback_title,
        apply_root=apply_root,
        action_type=action_type,
        layout=layout,
        period_tag=period_tag,
        task_media_type=str(task.media_type or ""),
        use_tmdb=bool(task.use_tmdb),
        ai_enabled=bool(task.ai_enabled),
        variety_episode_mode=variety_episode_mode,
        variety_extra_policy=variety_extra_policy,
        variety_extra_keywords=tuple(variety_extra_keywords or ()),
        rules_by_type=rules_by_type,
        templates=templates,
        identify_rules=identify_rules,
        magic_regex_map=magic_regex_map,
        is_local_source=is_local,
        tv_special_policy=str(adv_naming.get("tv_special_policy") or "season00"),
        allow_hdr_variants_coexist=bool(adv_naming.get("allow_hdr_variants_coexist", False)),
        restore_disguised_iso=bool(adv_naming.get("restore_disguised_iso", False)),
        exclude_keywords=task_exclude_keywords,
        tmdb_season_skip_unmatched=task_tmdb_season_skip_unmatched,
    )
    if mode_log:
        log.append(mode_log)
    if variety_extra_policy != episode_seq.VARIETY_EXTRA_POLICY_SAME_SEASON:
        kw_note = f"（自定义词：{','.join(variety_extra_keywords)}）" if variety_extra_keywords else ""
        log.append(f"综艺加更/衍生版策略：{variety_extra_policy}{kw_note}")
    if task_exclude_keywords:
        log.append(f"任务排除关键词：{', '.join(task_exclude_keywords)}")
    if task_tmdb_season_skip_unmatched and variety_episode_mode == episode_seq.VARIETY_EPISODE_MODE_TMDB_SEASON:
        log.append("TMDB 全季模式：已开启「未匹配到剧集时跳过」")

    return OrganizeRunContext(
        task=task,
        source=source,
        run_mode=run_mode,
        dry_run=run_mode != "apply",
        is_local=is_local,
        adapter=adapter,
        root_fid=root_fid,
        plan_config=plan_config,
        overrides_by_fid=overrides_by_fid,
        dir_cache={},
    )


def _collect_settled_todo(
    db: Session,
    ctx: OrganizeRunContext,
    outcome: Any,
    *,
    stats: dict[str, Any],
    log: list[str],
) -> list[MonitorFileRecord]:
    """合并增量与未落盘存量记录，并按 settle_scans 与 max_works_per_run 过滤。"""
    todo = list(outcome.todo)
    todo_ids = {id(record) for record in todo}
    for record in outcome.seen:
        if id(record) in todo_ids or (record.status or "") == "applied":
            continue
        todo.append(record)
    todo.sort(key=lambda record: record.rel_path or "")

    source = ctx.source
    source_type_norm = str(getattr(source, "source_type", "account") or "account").strip().lower()
    required_settle = int(getattr(source, "settle_scans", 0) or 0)
    if source_type_norm == "offline" and required_settle <= 0:
        required_settle = 2
    if required_settle > 0 and todo:
        settled_todo: list[MonitorFileRecord] = []
        waiting_cnt = 0
        for rec in todo:
            if int(getattr(rec, "stable_scans", 0) or 0) >= required_settle:
                settled_todo.append(rec)
            else:
                waiting_cnt += 1
        stats["waiting_settle"] = waiting_cnt
        if waiting_cnt > 0:
            log.append(f"等待停稳：{waiting_cnt} 个文件尚未连续稳定 {required_settle} 次（已跳过本轮计划）")
            if source_type_norm == "offline":
                try:
                    operation_logs.write_operation_log(
                        db,
                        module="offline",
                        action="wait_settle",
                        status="skipped",
                        trigger="scan",
                        target_type="monitor_source",
                        target_id=str(source.id),
                        target_name=source.name,
                        summary=f"离线目录停稳等待：{waiting_cnt} 个文件未达 {required_settle} 次稳定阈值",
                        detail={"waiting_settle": waiting_cnt, "required_settle": required_settle},
                    )
                except Exception as exc:
                    logger.debug("commit settled organize record failed: %s", exc)
        todo = settled_todo
    if ctx.task.max_works_per_run and len(todo) > ctx.task.max_works_per_run:
        log.append(f"单次上限 {ctx.task.max_works_per_run} 个文件，本次处理前 {ctx.task.max_works_per_run} 个")
        todo = todo[: ctx.task.max_works_per_run]
    return todo


def _dedupe_same_target_paths(
    db: Session,
    items: list[MonitorOrganizePlanItem],
    *,
    meta: dict[int, tuple[int, str]],
    stats: dict[str, Any],
) -> None:
    """同名不同 fid 算出相同目标路径时，按体积大 → 更新时间新择优保留，其余标跳过。"""
    best_by_target: dict[str, MonitorOrganizePlanItem] = {}
    for item in items:
        if item.status != "planned":
            continue
        target_key = applier.norm_join(item.target_dir or "", item.target_name or "")
        current = best_by_target.get(target_key)
        if current is None:
            best_by_target[target_key] = item
            continue
        if meta.get(id(item), (0, "")) > meta.get(id(current), (0, "")):
            loser, winner = current, item
            best_by_target[target_key] = item
        else:
            loser, winner = item, current
        winner_size = meta.get(id(winner), (0, ""))[0]
        loser.status = "skipped"
        loser.action = "none"
        loser.reason = ((loser.reason + "；") if loser.reason else "") + (
            f"目标同名，按 fid 去重保留体积更大的 fid={winner.fid}（{winner_size} 字节）"
        )
        loser_record = db.get(MonitorFileRecord, loser.file_record_id) if loser.file_record_id else None
        if loser_record is not None:
            loser_record.status = "skipped"
        stats["skipped"] += 1
        stats["planned"] -= 1


def _materialize_decisions(
    db: Session,
    *,
    run: MonitorOrganizeRun,
    decisions: list[planner.PlannedFileDecision],
    stats: dict[str, Any],
) -> tuple[list[MonitorOrganizePlanItem], dict[tuple[str, str], list[MonitorOrganizePlanItem]], dict[int, tuple[int, str]], dict[int, int]]:
    """将纯内存 `PlannedFileDecision` 批量物化为 ORM 计划项并回写文件状态。"""
    items: list[MonitorOrganizePlanItem] = []
    groups: dict[tuple[str, str], list[MonitorOrganizePlanItem]] = {}
    meta: dict[int, tuple[int, str]] = {}
    resolution_ranks: dict[int, int] = {}
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)

    for dec in decisions:
        record = dec.record
        if dec.is_manual_skip:
            item = MonitorOrganizePlanItem(
                run_id=run.id,
                file_record_id=dec.file_record_id,
                fid=dec.fid,
                origin_name=dec.origin_name,
                origin_path=dec.origin_path,
                action="skip",
                status="skipped",
                media_type=dec.media_type,
                title=dec.title,
                year=dec.year,
                season=dec.season,
                episode=dec.episode,
                tmdb_id=dec.tmdb_id,
                category=dec.category,
                identify_stage=dec.identify_stage,
                is_override=True,
                reason=dec.reason,
            )
            db.add(item)
            items.append(item)
            stats["skipped"] += 1
            stats["overrides"] += 1
            if record is not None:
                record.status = "skipped"
                record.processed_at = now_naive
            continue

        item = MonitorOrganizePlanItem(
            run_id=run.id,
            file_record_id=dec.file_record_id,
            fid=dec.fid,
            origin_name=dec.origin_name,
            origin_path=dec.origin_path,
            action=dec.action,
            status=dec.status,
            media_type=dec.media_type,
            title=dec.title,
            year=dec.year,
            season=dec.season,
            episode=dec.episode,
            tmdb_id=dec.tmdb_id,
            category=dec.category or None,
            target_dir=dec.target_dir,
            target_name=dec.target_name,
            identify_stage=dec.identify_stage,
            is_override=dec.is_override,
            reason=dec.reason,
        )
        db.add(item)
        items.append(item)
        meta[id(item)] = (dec.size, dec.updated_at_raw)
        resolution_ranks[id(item)] = dec.resolution_rank
        groups.setdefault(dec.group_key, []).append(item)

        if dec.is_override:
            stats["overrides"] += 1
        if dec.is_variety_extra_excluded:
            stats["skipped"] += 1
        elif dec.needs_confirm:
            stats["needs_confirm"] += 1
        else:
            stats["planned"] += 1

        if record is not None:
            if dec.is_variety_extra_excluded:
                record.status = "skipped"
            elif dec.needs_confirm:
                record.status = "needs_confirm"
            else:
                record.status = "planned"
            record.identified_json = dec.identified_json
            record.plan_json = _json_dumps(dec.plan_json_dict)
            record.dest_path = dec.dest_path
            record.processed_at = now_naive

    return items, groups, meta, resolution_ranks


def _can_use_parallel_identify(db: Session) -> bool:
    """仅非 :memory: 且非 StaticPool 时允许开启识别阶段受控并发，防止跨线程共享内存库连接。"""
    try:
        bind = db.get_bind()
    except Exception as exc:
        logger.debug("monitor_organize check bind failed: %s", exc)
        return False
    if bind is None:
        return False
    engine = getattr(bind, "engine", bind)
    if bind is not engine or not hasattr(bind, "pool"):
        return False
    pool = getattr(engine, "pool", None)
    if isinstance(pool, StaticPool):
        return False
    url = getattr(engine, "url", None)
    url_str = str(url or "").lower()
    db_name = str(getattr(url, "database", "") or "").strip().lower()
    if not db_name or db_name == ":memory:" or ":memory:" in url_str or "mode=memory" in url_str:
        return False
    return True


def _flush_run_progress(
    db: Session,
    run: MonitorOrganizeRun,
    stats: dict[str, Any],
    log: list[str],
    *,
    phase: str,
    label: str,
    done: int = 0,
    total: int = 0,
    current_file: str = "",
    progress_state: dict[str, float] | None = None,
    force: bool = False,
    commit: bool = True,
    min_interval: float = 1.2,
) -> bool:
    """在主调度线程短事务内节流落库实时进度到 run.stats_json / run.message / run.log_text。"""
    now_mono = time.monotonic()
    last_mono = float((progress_state or {}).get("last_flush", 0.0))
    if not force and last_mono > 0.0 and (now_mono - last_mono) < min_interval:
        return False
    done_i = max(0, int(done))
    total_i = max(0, int(total))
    file_short = str(current_file or "").strip()[:120]
    stats["progress_phase"] = str(phase or "")
    stats["progress_label"] = str(label or "")
    stats["progress_done"] = done_i
    stats["progress_total"] = total_i
    stats["progress_file"] = file_short
    run.stats_json = _json_dumps(stats)
    run.log_text = "\n".join(log)[:200000]
    if phase != "done":
        if total_i > 0:
            file_part = f" · {file_short[:50]}" if file_short else ""
            run.message = f"{label} ({done_i}/{total_i}{file_part})"
        else:
            run.message = label
    if commit:
        if force:
            db.commit()
        else:
            try:
                db.commit()
            except Exception as exc:
                logger.debug("monitor_organize throttled progress commit skipped: %s", exc)
                try:
                    db.rollback()
                except Exception as rb_exc:
                    logger.debug("monitor_organize throttled progress rollback failed: %s", rb_exc)
                return False
    if progress_state is not None:
        progress_state["last_flush"] = now_mono
    return True


def _run_scan_and_plan_stage(
    db: Session,
    ctx: OrganizeRunContext,
    *,
    run: MonitorOrganizeRun,
    stop_event: threading.Event | None,
    stats: dict[str, Any],
    log: list[str],
    trigger: str = "manual",
    dirty_rel_dirs: set[str] | None = None,
    progress_state: dict[str, float] | None = None,
) -> tuple[list[MonitorOrganizePlanItem], bool]:
    """Stage 2：网盘扫描 → 纯规划器 `planner.scan_and_plan` → 批量落库与洗版/质量预检。"""
    _flush_run_progress(
        db,
        run,
        stats,
        log,
        phase="scan",
        label="正在扫描目录",
        done=0,
        total=0,
        progress_state=progress_state,
        force=True,
    )
    outcome = scanner.scan_source(
        db,
        ctx.source,
        ctx.adapter,
        root_fid=ctx.root_fid,
        trigger=trigger,
        dirty_rel_dirs=dirty_rel_dirs,
    )
    stats["scanned_files"] = outcome.scanned_files
    stats["new_files"] = len(outcome.new_files)
    stats["changed_files"] = len(outcome.changed_files)
    stats["dirs_scanned"] = outcome.dirs_scanned
    stats["strategy_used"] = outcome.strategy_used
    stats["strategy_detail"] = outcome.strategy_detail
    stats["pruned_dirs"] = outcome.pruned_dirs
    stats["fast_skipped"] = bool(outcome.fast_skipped)
    stats["errors"].extend(outcome.errors)
    strat_suffix = f"｜策略：{outcome.strategy_detail or outcome.strategy_used}" if outcome.strategy_used else ""
    log.append(
        f"处理批次 #1: {ctx.source.dir_path} 发现 {outcome.scanned_files} 个媒体文件"
        f"（累计扫描 {outcome.dirs_scanned} 目录 / 剪枝跳过 {outcome.pruned_dirs} 目录{strat_suffix}）"
    )
    log.append(f"新增 {len(outcome.new_files)} 个、变化 {len(outcome.changed_files)} 个、未变 {outcome.unchanged} 个")

    todo = _collect_settled_todo(db, ctx, outcome, stats=stats, log=log)
    cfg = ctx.plan_config
    log.append(f"整理方式：{'原地改名（不改目录结构）' if cfg.action_type == 'rename' else '移动+改名'}｜目录布局：{cfg.layout}")
    if ctx.overrides_by_fid:
        log.append(f"已加载 {len(ctx.overrides_by_fid)} 条人工锁定覆盖")

    from app.services.monitor_organize import ai_provider as _ai_prov
    from app.services.monitor_organize.identify_words import get_global_identify_words

    # 一次性预加载全局识别词，消除百文件重复查表
    global_words = get_global_identify_words(db)
    # v2.41.3 / v2.60.4: 扫描落库与识别初始进度立即提交释放 SQLite 写锁，避免 TMDB/AI 识别网络 I/O 期间长持锁
    _flush_run_progress(
        db,
        run,
        stats,
        log,
        phase="identify",
        label="正在识别并生成计划",
        done=0,
        total=len(todo),
        progress_state=progress_state,
        force=True,
    )

    _ai_prov.reset_ai_circuit_breaker()
    use_parallel = len(todo) >= 4 and bool(ctx.task.use_tmdb) and _can_use_parallel_identify(db)
    max_workers = 3 if use_parallel else 1

    override_details_cache: dict[tuple[str, int], dict[str, Any] | None] = {}
    override_details_lock = threading.Lock()

    if use_parallel:
        worker_bind = db.get_bind()
        worker_session_factory = sessionmaker(bind=worker_bind, expire_on_commit=False)

        def _identify_for_worker(**kw: Any) -> Any:
            with worker_session_factory() as wdb:
                try:
                    res = identify.identify_file(wdb, global_words=global_words, **kw)
                    try:
                        wdb.commit()
                    except Exception as commit_exc:
                        logger.debug("monitor_organize parallel identify commit skipped: %s", commit_exc)
                        try:
                            wdb.rollback()
                        except Exception as rb_exc:
                            logger.debug("monitor_organize parallel identify rollback failed: %s", rb_exc)
                    return res
                except Exception:
                    try:
                        wdb.rollback()
                    except Exception as rb_exc:
                        logger.debug("monitor_organize parallel identify error rollback failed: %s", rb_exc)
                    raise

        def _fetch_override_for_worker(
            *, media_type: str | None = None, tmdb_id: int | None = None
        ) -> dict[str, Any] | None:
            if not tmdb_id or media_type not in ("movie", "tv"):
                return None
            cache_key = (str(media_type), int(tmdb_id))
            with override_details_lock:
                if cache_key in override_details_cache:
                    return override_details_cache[cache_key]
            with worker_session_factory() as wdb:
                try:
                    details = _fetch_override_tmdb_details(wdb, media_type=media_type, tmdb_id=tmdb_id)
                    try:
                        wdb.commit()
                    except Exception as commit_exc:
                        logger.debug("monitor_organize parallel override details commit skipped: %s", commit_exc)
                        try:
                            wdb.rollback()
                        except Exception as rb_exc:
                            logger.debug("monitor_organize parallel override details rollback failed: %s", rb_exc)
                except Exception as exc:
                    logger.debug("monitor_organize parallel override details failed: %s", exc)
                    try:
                        wdb.rollback()
                    except Exception as rb_exc:
                        logger.debug("monitor_organize parallel override details error rollback failed: %s", rb_exc)
                    details = None
            with override_details_lock:
                override_details_cache[cache_key] = details
            return details

        eff_identify_fn = _identify_for_worker
        eff_fetch_override = _fetch_override_for_worker
    else:
        def _identify_serial(**kw: Any) -> Any:
            return identify.identify_file(db, global_words=global_words, **kw)

        def _fetch_override_serial(
            *, media_type: str | None = None, tmdb_id: int | None = None
        ) -> dict[str, Any] | None:
            if not tmdb_id or media_type not in ("movie", "tv"):
                return None
            cache_key = (str(media_type), int(tmdb_id))
            if cache_key in override_details_cache:
                return override_details_cache[cache_key]
            details = _fetch_override_tmdb_details(db, media_type=media_type, tmdb_id=tmdb_id)
            override_details_cache[cache_key] = details
            return details

        eff_identify_fn = _identify_serial
        eff_fetch_override = _fetch_override_serial

    def _on_identify_progress(done_cnt: int, total_cnt: int, fname: str) -> None:
        _flush_run_progress(
            db,
            run,
            stats,
            log,
            phase="identify",
            label="正在识别并生成计划",
            done=done_cnt,
            total=total_cnt,
            current_file=fname,
            progress_state=progress_state,
            force=False,
        )

    plan_res = planner.scan_and_plan(
        todo,
        config=cfg,
        overrides_by_fid=ctx.overrides_by_fid,
        identify_fn=eff_identify_fn,
        fetch_override_details=eff_fetch_override,
        should_stop=lambda: (stop_event is not None and stop_event.is_set()) or is_stop_requested(run.id, db=db),
        on_progress=_on_identify_progress,
        max_workers=max_workers,
    )
    log.extend(plan_res.logs)

    items, groups, meta, resolution_ranks = _materialize_decisions(
        db,
        run=run,
        decisions=plan_res.decisions,
        stats=stats,
    )
    _apply_dedupe_policy(db, ctx.task, items, meta=meta, resolution_ranks=resolution_ranks, stats=stats, log=log)
    _dedupe_same_target_paths(db, items, meta=meta, stats=stats)

    qc = _compute_quality_flags(items, use_tmdb=bool(ctx.task.use_tmdb))
    stats["unmatched"] = qc["unmatched"]
    stats["tmdb_unmatched"] = qc["unmatched"]
    stats["unmatched_label"] = "TMDB 未匹配"
    stats["ambiguous"] = qc["ambiguous"]
    stats["mismatch"] = qc["mismatch"]
    for warning_line in qc["warnings"]:
        log.append(f"[预检查] {warning_line}")
    # v2.41.3 / v2.60.4: 计划项全部落库并刷新识别终态计数后立即提交，彻底释放 SQLite 写锁
    _flush_run_progress(
        db,
        run,
        stats,
        log,
        phase="identify",
        label="正在识别并生成计划",
        done=len(plan_res.decisions),
        total=len(todo),
        current_file="",
        progress_state=progress_state,
        force=True,
        commit=True,
    )

    movie_groups = sum(1 for kind, _ in groups if kind == "movie")
    tv_groups = sum(1 for kind, _ in groups if kind == "tv")
    stats["movies"] = movie_groups
    stats["tv"] = tv_groups
    stats["works"] = len(groups)
    log.append(f"分组为 {len(groups)} 个作品（电影 {movie_groups} / 剧集 {tv_groups}）")
    for (kind, dir_key), members in groups.items():
        label = "电影" if kind == "movie" else ("剧集" if kind == "tv" else "未识别")
        title_text = next((str(member.title) for member in members if member.title), "")
        dir_text = "" if dir_key.startswith("#") else dir_key
        log.append(f'组: {label}|目录="{dir_text}"|标题="{title_text}"|{len(members)}个文件')
    if stats["needs_confirm"]:
        log.append(f"待确认 {stats['needs_confirm']} 个文件（识别不出来或整季合集）")
    log.append("生成完成")
    return items, plan_res.stopped


def _record_item_apply_outcome(
    db: Session,
    ctx: OrganizeRunContext,
    *,
    item: MonitorOrganizePlanItem,
    result: Any,
    target_record: MonitorFileRecord | None,
    src_size: int | None,
    target_key: str,
    claimed: dict[str, MonitorOrganizePlanItem],
    moved_source_dirs: list[str],
    move_sidecars: bool,
    sidecar_exts: Any,
    source_entries_cache: dict[str, list[dict[str, Any]]],
    effective_redundant_root: str | None,
    stats: dict[str, Any],
) -> bool:
    """回写单项执行结果到计划项与文件记录，返回本项是否算作失败（供连续失败熔断计数）。"""
    apply_root = ctx.plan_config.apply_root
    action_type = ctx.plan_config.action_type
    item.status = result.status
    if result.status == "applied":
        claimed[target_key] = item
    if result.dest_path:
        norm_root = apply_root.replace("\\", "/").rstrip("/")
        norm_dest = result.dest_path.replace("\\", "/")
        relative = norm_dest[len(norm_root):].lstrip("/") if norm_dest.startswith(norm_root) else ""
        item.target_dir = os.path.dirname(relative) or item.target_dir

    failed_this = False
    if result.status == "unsupported":
        item.error = result.error or result.message or "该网盘不支持移动，请改用转存直落"
        if result.message:
            item.reason = (item.reason + "；" if item.reason else "") + result.message
        stats["unsupported"] = int(stats.get("unsupported", 0)) + 1
        stats["failed"] += 1
        failed_this = True
    elif result.error:
        item.error = result.error
        stats["failed"] += 1
        failed_this = True
    elif result.status == "applied":
        stats["applied"] += 1
        if result.old_redundant_path:
            stats["redundant_moved"] = int(stats.get("redundant_moved", 0)) + 1
            if result.message:
                item.reason = (item.reason + "；" if item.reason else "") + result.message
            try:
                operation_logs.write_operation_log(
                    db,
                    module="organize_redundant",
                    action="move",
                    status="success",
                    trigger="apply",
                    target_type="file",
                    target_id=str(result.old_redundant_fid or item.fid),
                    target_name=result.old_origin_name or item.target_name or item.origin_name,
                    summary=f"智能洗版旧版移入冗余区：{result.dest_path} → {result.old_redundant_path}",
                    detail={
                        "task_id": int(ctx.task.id),
                        "source_id": int(ctx.source.id),
                        "account_name": ctx.source.account_name,
                        "origin_name": result.old_origin_name or os.path.basename(result.dest_path or ""),
                        "src_path": result.dest_path or "",
                        "src_fid": str(result.old_redundant_fid or ""),
                        "dst_fid": str(result.old_redundant_fid or ""),
                        "dst_path": result.old_redundant_path,
                        "redundant_root": effective_redundant_root or "/冗余",
                        "size": int(result.old_size or 0),
                    },
                )
            except Exception:
                logger.warning("写入智能洗版旧版冗余台账失败", exc_info=True)
        if move_sidecars and item.origin_path:
            src_dir = os.path.dirname(item.origin_path.replace("\\", "/"))
            sc_conflict = "replace" if (ctx.task.conflict_policy or "") == "upgrade" else (ctx.task.conflict_policy or "skip")
            sc_outcomes = applier.move_companion_sidecars(
                ctx.adapter,
                source_dir=src_dir,
                video_origin_name=item.origin_name,
                video_target_name=os.path.basename(result.dest_path) if result.dest_path else (item.target_name or item.origin_name),
                rel_dir=item.target_dir or "",
                target_root=apply_root,
                conflict_policy=sc_conflict,
                no_new_dirs=bool(ctx.task.no_new_dirs),
                dir_cache=ctx.dir_cache,
                in_place=action_type == "rename",
                exts=sidecar_exts,
                source_entries_cache=source_entries_cache,
            )
            moved_sc = sum(1 for sc in sc_outcomes if sc.status == "applied")
            if moved_sc:
                stats["sidecars_moved"] += moved_sc
        if item.action != "rename" and item.origin_path:
            moved_source_dirs.append(os.path.dirname(item.origin_path.replace("\\", "/")))
    elif result.status == "redundant":
        stats["redundant_moved"] = int(stats.get("redundant_moved", 0)) + 1
        if result.message:
            item.reason = (item.reason + "；" if item.reason else "") + result.message
        if item.origin_path:
            moved_source_dirs.append(os.path.dirname(item.origin_path.replace("\\", "/")))
        try:
            operation_logs.write_operation_log(
                db,
                module="organize_redundant",
                action="move",
                status="success",
                trigger="apply",
                target_type="file",
                target_id=str(item.fid),
                target_name=item.origin_name,
                summary=f"重复视频移入冗余区：{item.origin_name} → {result.dest_path}",
                detail={
                    "task_id": int(ctx.task.id),
                    "source_id": int(ctx.source.id),
                    "account_name": ctx.source.account_name,
                    "origin_name": item.origin_name,
                    "src_path": item.origin_path or "",
                    "src_fid": str(item.fid),
                    "dst_fid": str(result.dest_fid or item.fid),
                    "dst_path": result.dest_path or "",
                    "redundant_root": effective_redundant_root or "/冗余",
                    "size": int(src_size or 0),
                },
            )
        except Exception:
            logger.warning("写入冗余区台账失败", exc_info=True)
    elif result.status == "needs_confirm":
        stats["needs_confirm"] += 1
        if result.message:
            item.reason = (item.reason + "；" if item.reason else "") + result.message
    else:
        stats["skipped"] += 1
        if result.message:
            item.reason = (item.reason + "；" if item.reason else "") + result.message

    if target_record is not None:
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        if item.status == "applied":
            target_record.status = "applied"
            target_record.dest_path = result.dest_path
            target_record.processed_at = now_naive
        elif item.status == "redundant":
            target_record.status = "skipped"
            target_record.dest_path = result.dest_path
            target_record.processed_at = now_naive
        elif item.status == "needs_confirm":
            target_record.status = "needs_confirm"
        elif item.status in ("failed", "unsupported"):
            target_record.status = "failed"
            target_record.last_error = result.error or result.message
    return failed_this


def _resolve_source_drive_account_meta(db: Session, source: Any, *, is_local: bool) -> tuple[int, str, str]:
    """P1-3 (B-04): 通过 MonitorSource.account_name 查真实 DriveAccount.id 与 drive_type，根治 account_id=0 / drive_type='' 空转。"""
    if is_local:
        return 0, "local", "local"
    acc_name = str(getattr(source, "account_name", "") or "").strip()
    acc_id = int(getattr(source, "account_id", 0) or 0)
    drive_type = str(getattr(source, "drive_type", "") or "").strip().lower()
    if acc_name and (acc_id <= 0 or not drive_type):
        try:
            row = db.scalars(select(DriveAccount).where(DriveAccount.name == acc_name)).first()
            if row is not None:
                acc_id = int(row.id)
                drive_type = str(getattr(row, "drive_type", "") or "").strip().lower()
        except Exception as exc:
            logger.debug("resolve monitor source drive account meta failed name=%s err=%s", acc_name, exc)
    return acc_id, acc_name, drive_type


def execute_plan(
    db: Session,
    ctx: OrganizeRunContext,
    *,
    run: MonitorOrganizeRun,
    items: list[MonitorOrganizePlanItem],
    stop_event: threading.Event | None,
    stats: dict[str, Any],
    log: list[str],
    progress_state: dict[str, float] | None = None,
) -> bool:
    """Stage 3：逐项执行网盘改名/移动，每项执行完毕立即 db.commit() 释放 SQLite 写锁，严禁持锁做网络 I/O 或 sleep。"""
    from app.services.monitor_organize import redundant as redundant_service, wash_rules as wash_rules_service

    apply_root = ctx.plan_config.apply_root
    action_type = ctx.plan_config.action_type
    claimed: dict[str, MonitorOrganizePlanItem] = {}
    moved_source_dirs: list[str] = []
    move_sidecars = bool(getattr(ctx.task, "move_sidecars", False))
    sidecar_exts = applier.normalize_sidecar_exts(getattr(ctx.task, "sidecar_exts", None))
    source_entries_cache: dict[str, list[dict[str, Any]]] = {}
    _acc_id_meta, _acc_name_meta, drive_type = _resolve_source_drive_account_meta(
        db, ctx.source, is_local=bool(ctx.is_local)
    )
    redundant_cfg = redundant_service.parse_redundant_config(ctx.task)
    task_wash_rules = wash_rules_service.parse_task_wash_rules(ctx.task)
    eff_conflict_policy = str(ctx.task.conflict_policy or "skip").strip().lower()
    source_root_str = str(getattr(ctx.source, "dir_path", "") or "")
    effective_redundant_root: str | None = None
    redundant_block_reason = ""
    if eff_conflict_policy in ("redundant", "upgrade"):
        try:
            effective_redundant_root = redundant_service.resolve_effective_redundant_root(
                db,
                _acc_id_meta,
                redundant_cfg.get("root"),
                apply_root,
                source_root=source_root_str,
                local=bool(ctx.is_local),
                validate=True,
            )
        except ValueError as exc:
            redundant_block_reason = f"安全拦截：冗余区路径运行期复核失败，已阻断移入防自循环（{exc}）"
            log.append(redundant_block_reason)
            logger.warning("monitor_organize run_id=%s task_id=%s %s", run.id, ctx.task.id, redundant_block_reason)
            effective_redundant_root = None
    pace_range = (
        None
        if ctx.is_local
        else {
            "115": (0.35, 0.60),
            "quark": (0.20, 0.35),
            "uc": (0.20, 0.35),
            "cloud189": (0.12, 0.25),
            "aliyun": (0.12, 0.25),
        }.get(drive_type, (0.12, 0.25))
    )

    planned_total = sum(1 for it in items if it.status == "planned")
    consecutive_failures = 0
    circuit_limit = 10
    ops_done = 0
    stopped = False

    _flush_run_progress(
        db,
        run,
        stats,
        log,
        phase="apply",
        label="正在执行整理落盘",
        done=0,
        total=planned_total,
        progress_state=progress_state,
        force=True,
    )

    with task_heartbeat.start_task(
        f"monitor_organize:{run.id}",
        kind="monitor_organize",
        module="monitor_organize",
        action="apply",
        name=str(ctx.task.name or f"整理任务 #{ctx.task.id}"),
        stage="apply",
        progress=f"准备执行 {planned_total} 项",
        stoppable=True,
        stop_target=f"monitor_organize:{ctx.task.id}",
    ) as hb:
        for item in items:
            if (stop_event is not None and stop_event.is_set()) or is_stop_requested(run.id, db=db):
                stopped = True
                log.append("收到停止请求，已中止剩余执行")
                break
            if item.status != "planned":
                continue
            if consecutive_failures >= circuit_limit:
                log.append(f"连续失败达 {circuit_limit} 次，触发监控整理风控熔断，已自动中止剩余项以保护网盘账号")
                break
            if ops_done > 0 and pace_range is not None and drive_type != "local" and os.getenv("XXM_TESTING") != "1":
                pace_s = random.uniform(*pace_range)
                if stop_event is not None:
                    if stop_event.wait(pace_s):
                        stopped = True
                        log.append("收到停止请求，已中止剩余执行")
                        break
                else:
                    time.sleep(pace_s)

            target_key = applier.norm_join(item.target_dir or "", item.target_name or "")
            force_redundant = item.action == "redundant"
            if force_redundant and not effective_redundant_root and redundant_block_reason:
                item.status = "skipped"
                item.reason = redundant_block_reason
                stats["skipped"] += 1
                db.commit()
                continue
            if target_key in claimed and not force_redundant:
                if eff_conflict_policy in ("redundant", "upgrade") and effective_redundant_root:
                    force_redundant = True
                elif eff_conflict_policy in ("redundant", "upgrade") and not effective_redundant_root and redundant_block_reason:
                    item.status = "skipped"
                    item.reason = redundant_block_reason
                    stats["skipped"] += 1
                    db.commit()
                    continue
                else:
                    item.status = "skipped"
                    item.reason = (
                        (item.reason + "；" if item.reason else "")
                        + f"另一项 fid={claimed[target_key].fid} 也将生成同名文件，按 fid 去重跳过"
                    )
                    stats["skipped"] += 1
                    db.commit()
                    continue

            target_record = db.get(MonitorFileRecord, item.file_record_id) if item.file_record_id else None
            src_size = int(getattr(target_record, "size", 0) or 0) if target_record is not None else None
            existing_origin_name: str | None = None
            if eff_conflict_policy == "upgrade":
                expected_dest = applier.norm_join(
                    applier.norm_join(apply_root, item.target_dir or "") if item.target_dir else applier.norm_join(apply_root),
                    item.target_name or item.origin_name,
                )
                prev_rec = db.scalars(
                    select(MonitorFileRecord)
                    .where(
                        MonitorFileRecord.source_id == ctx.task.source_id,
                        MonitorFileRecord.dest_path == expected_dest,
                        MonitorFileRecord.status == "applied",
                    )
                    .order_by(MonitorFileRecord.id.desc())
                    .limit(1)
                ).first()
                if prev_rec is not None and str(prev_rec.name or "").strip():
                    existing_origin_name = str(prev_rec.name).strip()
            result = applier.execute_item(
                ctx.adapter,
                fid=item.fid,
                origin_name=item.origin_name,
                target_name=item.target_name or item.origin_name,
                rel_dir=item.target_dir or "",
                target_root=apply_root,
                conflict_policy=eff_conflict_policy or "skip",
                dry_run=False,
                no_new_dirs=bool(ctx.task.no_new_dirs),
                dir_cache=ctx.dir_cache,
                in_place=action_type == "rename",
                source_size=src_size,
                redundant_root=effective_redundant_root,
                redundant_layout=str(redundant_cfg.get("layout") or "month"),
                redundant_task_name=ctx.task.name,
                dedupe_by=list(redundant_cfg.get("dedupe_by") or ["target_name", "size"]),
                force_redundant=force_redundant,
                wash_rules=task_wash_rules,
                existing_origin_name=existing_origin_name,
                source_root=source_root_str,
            )
            ops_done += 1
            failed_this = _record_item_apply_outcome(
                db,
                ctx,
                item=item,
                result=result,
                target_record=target_record,
                src_size=src_size,
                target_key=target_key,
                claimed=claimed,
                moved_source_dirs=moved_source_dirs,
                move_sidecars=move_sidecars,
                sidecar_exts=sidecar_exts,
                source_entries_cache=source_entries_cache,
                effective_redundant_root=effective_redundant_root,
                stats=stats,
            )
            consecutive_failures = (consecutive_failures + 1) if failed_this else 0
            hb.beat("apply", progress=f"已处理 {ops_done}/{planned_total}: {item.origin_name[:40]}", done=ops_done, total=planned_total)
            # v2.41.3 / v2.60.4: 逐项短事务同步更新实时进度并提交，释放 SQLite 全局写锁
            _flush_run_progress(
                db,
                run,
                stats,
                log,
                phase="apply",
                label="正在执行整理落盘",
                done=ops_done,
                total=planned_total,
                current_file=str(item.origin_name or ""),
                progress_state=progress_state,
                force=True,
                commit=True,
            )

    sidecar_msg = f" / 伴随字幕 {stats['sidecars_moved']}" if stats["sidecars_moved"] else ""
    redundant_msg = f" / 移入冗余区 {stats['redundant_moved']}" if stats.get("redundant_moved") else ""
    log.append(f"执行完成：成功 {stats['applied']} / 跳过 {stats['skipped']} / 失败 {stats['failed']}{sidecar_msg}{redundant_msg}")
    if not stopped and getattr(ctx.task, "clean_empty_dirs", False) and moved_source_dirs:
        _clean_moved_empty_dirs(ctx, moved_source_dirs=moved_source_dirs, stats=stats, log=log)
    return stopped


def _clean_moved_empty_dirs(
    ctx: OrganizeRunContext,
    *,
    moved_source_dirs: list[str],
    stats: dict[str, Any],
    log: list[str],
) -> None:
    try:
        cleaned = applier.clean_empty_dirs(
            ctx.adapter,
            source_root=str(ctx.source.dir_path or "").strip(),
            dir_paths=moved_source_dirs,
            local=ctx.is_local,
        )
    except Exception as exc:
        logger.warning("清理空目录异常 task=%s: %s", ctx.task.id, exc)
        log.append(f"清理空目录失败：{exc}")
        cleaned = []
    stats["cleaned_dirs"] = len(cleaned)
    if cleaned:
        log.append(f"清理被搬空的源目录 {len(cleaned)} 个（如 {cleaned[0]}）")


def run_post_actions_stage(
    db: Session,
    ctx: OrganizeRunContext,
    *,
    run: MonitorOrganizeRun,
    items: list[MonitorOrganizePlanItem],
    stats: dict[str, Any],
    log: list[str],
    skip_post_actions: bool,
) -> None:
    """Stage 4：STRM / NFO / 刷库 / 通知独立收口，保留 skip_post_actions 语义与 R2-21 先提交再执行保护。"""
    if skip_post_actions:
        stats["post_actions"] = {"skipped": "workflow_takeover"}
        log.append("工作流已接管后置动作，本次跳过整理任务自带 STRM / NFO / 刷库 / 通知")
        return

    task = ctx.task
    post_actions = parse_post_actions(task) if callable(parse_post_actions) else []
    if stats["applied"]:
        if "refresh" in post_actions and _load_refresh_config(task).get("plugin"):
            log.append("后处理链已启用 refresh，跳过旧版 refresh_config 钩子以避免重复刷库")
        else:
            _run_refresh_hook(db, task, log)

    if run_post_actions is None:
        return

    try:
        # R2-21: 先把 apply 阶段的写入落库并释放 SQLite 写锁，避免后处理另开连接撞锁超时
        run.stats_json = _json_dumps(stats)
        run.log_text = "\n".join(log)[:200000]
        if log:
            run.message = "；".join(log[-3:])
        db.commit()
        summary = run_post_actions(db, task=task, run=run, items=items, log=log)
        if isinstance(summary, dict) and summary:
            stats["post_actions"] = summary
            parts: list[str] = []
            if isinstance(summary.get("strm"), dict):
                s_res = summary["strm"]
                parts.append(
                    f"STRM 跳过({s_res.get('skipped')})"
                    if s_res.get("skipped")
                    else f"STRM {s_res.get('files', 0)}"
                )
            if isinstance(summary.get("nfo"), dict):
                n_res = summary["nfo"]
                parts.append(f"NFO 写入 {n_res.get('written', 0)}/跳过 {n_res.get('skipped', 0)}")
            if isinstance(summary.get("refresh"), dict):
                r_res = summary["refresh"]
                parts.append(f"刷库 成功 {r_res.get('success', 0)}/失败 {r_res.get('failed', 0)}")
            if isinstance(summary.get("notify"), dict):
                parts.append(f"通知 {summary['notify'].get('sent', 0)}")
            errs = summary.get("errors") or []
            err_suffix = f"（异常 {len(errs)}）" if errs else ""
            if parts:
                log.append(f"后处理汇总：{' / '.join(parts)}{err_suffix}")
        elif summary:
            log.append(f"后处理汇总：{summary}")
    except Exception as exc:  # 后处理失败只记日志，不影响本次 run 的落库结果
        logger.warning("后处理失败 task=%s: %s", task.id, exc)
        log.append(f"后处理失败：{exc}")


def run_task(
    db: Session,
    task: MonitorOrganizeTask,
    *,
    mode: str | None = None,
    trigger: str = "manual",
    adapter: Any = None,
    log_limit: int = 4000,
    run: MonitorOrganizeRun | None = None,
    lock_held: bool = False,
    skip_post_actions: bool = False,
    dirty_rel_dirs: set[str] | None = None,
) -> MonitorOrganizeRun:
    """执行一次整理：4 阶段流水线（load_context → scan_and_plan → execute_plan → post_actions）。

    传 `run` 时复用它（API 先建一条 running 记录、再由后台线程执行，见 start_run_async）。
    """
    source = db.get(MonitorSource, task.source_id) if task.source_id else None
    if source is None:
        raise MonitorOrganizeError("整理任务没有关联有效的监控源")

    run_mode = (mode or (run.mode if run is not None else None) or task.mode or "dry_run").strip()
    if run_mode not in ("dry_run", "apply"):
        raise MonitorOrganizeError(f"不支持的模式：{run_mode}")

    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    if run is None:
        run = MonitorOrganizeRun(
            task_id=task.id,
            source_id=source.id,
            mode=run_mode,
            status="running",
            trigger=trigger,
            stats_json="{}",
            log_text="",
            started_at=now_naive,
        )
        db.add(run)
        db.flush()
    else:
        run.mode = run_mode
        run.status = "running"
        run.started_at = run.started_at or now_naive
        run.finished_at = None
        run.stats_json = "{}"
        run.log_text = ""
        run.message = None

    run_id = int(run.id)
    task_id = int(task.id)
    source_id = int(source.id)
    task_name_snapshot = str(task.name or "")
    source_account_snapshot = str(getattr(source, "account_name", "") or "")

    log: list[str] = []
    stats = _init_run_stats()
    progress_state: dict[str, float] = {"last_flush": 0.0}
    stop_event = acquire_task_lock(task_id, run_id, db=db) if not lock_held else _STOP_EVENTS.get(run_id)
    # v2.41.3: 提交 run 创建与任务锁行，避免 load_context/网盘登录/扫描期间持有 SQLite 写锁
    db.commit()
    stopped = False

    def _reload_entities_after_rollback() -> tuple[MonitorOrganizeRun, MonitorOrganizeTask | None, MonitorSource | None]:
        """m6: 异常分支先回滚脏事务，再重新加载 ORM 实例，防止 PendingRollbackError 导致 run 卡死在 running。"""
        try:
            db.rollback()
        except Exception as rb_exc:
            logger.debug("run_task rollback failed task=%s run=%s: %s", task_id, run_id, rb_exc)
        reloaded_run = db.get(MonitorOrganizeRun, run_id)
        reloaded_task = db.get(MonitorOrganizeTask, task_id)
        reloaded_source = db.get(MonitorSource, source_id)
        if reloaded_run is None:
            reloaded_run = run
        return reloaded_run, reloaded_task, reloaded_source

    from app.services import task_heartbeat
    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key

    try:
        with task_heartbeat.start_task(
            f"monitor_organize:{task_id}:run:{run_id}",
            kind="monitor_organize",
            module="monitor_organize",
            action=run_mode,
            name=f"监控整理：{task_name_snapshot or f'任务#{task_id}'}",
            stage="load_context",
            progress="初始化上下文与登录网盘",
            stop_target=f"monitor_organize:{task_id}",
            timeout_seconds=1800.0,
        ) as hb:
            ctx = load_context(db, task, source=source, run_mode=run_mode, adapter=adapter, log=log)
            hb.beat(stage="scan_and_plan", progress="扫描目录并生成识别整理计划")
            renew_task_lock(task_id, run_id, db=db)
            items, stopped = _run_scan_and_plan_stage(
                db,
                ctx,
                run=run,
                stop_event=stop_event,
                stats=stats,
                log=log,
                trigger=trigger,
                dirty_rel_dirs=dirty_rel_dirs,
                progress_state=progress_state,
            )

            if stopped:
                log.append("已在执行前收到停止信号，跳过后续落盘")
            elif ctx.dry_run:
                log.append("[dry-run] 只生成计划表，未对网盘做任何写操作")
            else:
                hb.beat(stage="execute_plan", progress=f"执行整理落盘（共 {len(items)} 项）")
                renew_task_lock(task_id, run_id, db=db)
                write_key = normalize_account_key(
                    getattr(ctx.source, "account_name", None),
                    is_local=bool(ctx.is_local),
                )
                write_paths = [
                    str(getattr(ctx.source, "dir_path", "") or "/"),
                    str(getattr(ctx.task, "target_root", "") or "/"),
                ]
                with acquire_account_write(
                    write_key,
                    paths=write_paths,
                    owner=f"monitor:{task_name_snapshot or task_id}",
                    wait_seconds=180.0,
                ):
                    try:
                        stopped = execute_plan(
                            db,
                            ctx,
                            run=run,
                            items=items,
                            stop_event=stop_event,
                            stats=stats,
                            log=log,
                            progress_state=progress_state,
                        )
                    finally:
                        if not ctx.is_local and int(stats.get("applied") or 0) > 0:
                            from app.services.cache_freshness_coordinator import notify_mutation

                            acc_id_val, acc_name_val, acc_drive_val = _resolve_source_drive_account_meta(
                                db, ctx.source, is_local=False
                            )
                            if acc_id_val > 0 or acc_name_val:
                                notify_mutation(
                                    {"id": acc_id_val, "name": acc_name_val, "drive_type": acc_drive_val},
                                    write_paths,
                                    write_through_done=False,
                                    invalidate_adapter_cache=True,
                                    source=f"monitor_organize:{task_id}",
                                )
                if not stopped:
                    hb.beat(stage="post_actions", progress="执行后处理（STRM / NFO / 媒体库刷新 / 通知）")
                    renew_task_lock(task_id, run_id, db=db)
                    _flush_run_progress(
                        db,
                        run,
                        stats,
                        log,
                        phase="post_actions",
                        label="正在执行后处理",
                        done=0,
                        total=0,
                        progress_state=progress_state,
                        force=True,
                    )
                    run_post_actions_stage(
                        db,
                        ctx,
                        run=run,
                        items=items,
                        stats=stats,
                        log=log,
                        skip_post_actions=skip_post_actions,
                    )

        if stopped:
            run.status = "stopped"
            run.message = "已按请求停止"
        else:
            run.status = "success" if not stats["failed"] else ("partial" if stats["applied"] or stats["planned"] else "failed")
            run.message = "；".join(log[-3:])
        done_at = datetime.now(timezone.utc).replace(tzinfo=None)
        task.last_run_at = done_at
        task.last_error = None
        source.last_scan_at = done_at
        source.last_scan_summary = (
            f"扫描 {stats['scanned_files']} 文件 / 新增 {stats['new_files']} / 计划 {stats['planned']} / 待确认 {stats['needs_confirm']}"
        )
        source.last_error = None
    except MonitorOrganizeError as exc:
        run, reloaded_task, reloaded_source = _reload_entities_after_rollback()
        run.status = "failed"
        run.message = str(exc)
        log.append(f"失败：{exc}")
        if reloaded_task is not None:
            reloaded_task.last_error = str(exc)
            task = reloaded_task
        if reloaded_source is not None:
            reloaded_source.last_error = str(exc)
            source = reloaded_source
    except Exception as exc:  # 兜底：任何异常都要落库，别让 run 卡在 running
        logger.exception("监控整理运行失败 task=%s", task_id)
        run, reloaded_task, reloaded_source = _reload_entities_after_rollback()
        run.status = "failed"
        run.message = f"运行异常：{exc}"
        log.append(f"运行异常：{exc}")
        if reloaded_task is not None:
            reloaded_task.last_error = str(exc)
            task = reloaded_task
        if reloaded_source is not None:
            reloaded_source.last_error = str(exc)
            source = reloaded_source
    finally:
        if not lock_held:
            release_task_lock(task_id, run_id, db=db)

    run.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
    stats["progress_phase"] = "done"
    stats["progress_label"] = (
        "已完成"
        if run.status == "success"
        else ("已停止" if run.status == "stopped" else ("部分完成" if run.status == "partial" else "执行失败"))
    )
    stats["progress_file"] = ""
    run.log_text = "\n".join(log)[:200000] if log_limit > 200000 else "\n".join(log)[:200000]
    run.stats_json = _json_dumps(stats)
    # v2.41.3: 结束状态与锁释放立即提交，避免失败通知发外部 HTTP 时持有写锁
    db.commit()

    if str(run.status or "") == "failed":
        try:
            from app.services.notifications.sender import send_runtime_async

            send_runtime_async(
                f"媒体整理失败：{task_name_snapshot}",
                str(run.message or "监控整理执行失败"),
                event_key="organize_failed",
                ctx={
                    "task_name": task_name_snapshot,
                    "status": "failed",
                    "reason": str(run.message or "监控整理执行失败"),
                    "account": source_account_snapshot,
                    "count": int(stats.get("failed") or 0),
                },
                bind=db.get_bind(),
                job_name=f"整理失败通知:{task_id}",
            )
        except Exception:
            logger.debug("发送 organize_failed 通知失败 task=%s", task_id, exc_info=True)
    return run


def create_run(db: Session, task: MonitorOrganizeTask, *, mode: str, trigger: str = "manual") -> MonitorOrganizeRun:
    """先落一条 running 的运行记录，再交给后台线程执行（API 立刻返回 run_id）。"""
    run = MonitorOrganizeRun(
        task_id=task.id,
        source_id=task.source_id,
        mode=mode,
        status="running",
        trigger=trigger,
        stats_json="{}",
        log_text="",
        started_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(run)
    db.flush()
    return run


def _run_in_thread(run_id: int, task_id: int) -> None:
    """后台线程入口：自己开 Session（请求的 Session 已随响应关闭）。"""
    db = SessionLocal()
    try:
        run = db.get(MonitorOrganizeRun, run_id)
        task = db.get(MonitorOrganizeTask, task_id)
        if run is None or task is None:
            logger.warning("后台整理任务缺少记录 run=%s task=%s", run_id, task_id)
            return
        run_task(db, task, mode=run.mode, run=run, lock_held=True)
        db.commit()
    except Exception:  # 兜底：线程内异常不能静默
        logger.exception("后台整理任务异常 run=%s task=%s", run_id, task_id)
        try:
            db.rollback()
        except Exception as rb_exc:
            logger.debug("rollback after organize thread error failed: %s", rb_exc)
        try:
            run = db.get(MonitorOrganizeRun, run_id)
            if run is not None:
                run.status = "failed"
                run.message = "后台执行异常，详见服务日志"
                run.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
                db.commit()
        except Exception:
            logger.exception("回写失败状态也失败了 run=%s", run_id)
    finally:
        release_task_lock(task_id, run_id)
        db.close()


_ORGANIZE_EXECUTOR_LOCK = threading.Lock()
_ORGANIZE_EXECUTOR: ThreadPoolExecutor | None = ThreadPoolExecutor(max_workers=2, thread_name_prefix="monitor-organize")


def _get_organize_executor() -> ThreadPoolExecutor:
    global _ORGANIZE_EXECUTOR
    with _ORGANIZE_EXECUTOR_LOCK:
        if _ORGANIZE_EXECUTOR is None:
            _ORGANIZE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="monitor-organize")
        return _ORGANIZE_EXECUTOR


def shutdown_organize_executor(wait: bool = False) -> None:
    """P1-3 (M-16): 优雅停机钩子——锁内置 None 后锁外关闭监控整理线程池。"""
    global _ORGANIZE_EXECUTOR
    with _ORGANIZE_EXECUTOR_LOCK:
        ex = _ORGANIZE_EXECUTOR
        _ORGANIZE_EXECUTOR = None
    if ex is not None:
        try:
            ex.shutdown(wait=wait, cancel_futures=True)
        except Exception as exc:
            logger.debug("shutdown monitor_organize executor ignored: %s", exc)


def start_run_async(run_id: int, task_id: int) -> None:
    """使用有界线程池执行整理（max_workers=2，防止多任务并发叠加压爆同一网盘账号）。"""
    acquire_task_lock(task_id, run_id)
    try:
        _get_organize_executor().submit(_run_in_thread, run_id, task_id)
    except Exception:
        release_task_lock(task_id, run_id)
        raise


__all__ = [
    "MonitorOrganizeError",
    "REFRESH_PLUGINS",
    "acquire_task_lock",
    "apply_item_override",
    "build_run_board",
    "create_run",
    "get_active_run_id",
    "get_source_adapter",
    "is_stop_requested",
    "is_task_running",
    "recover_running_monitor_organize_runs_on_startup",
    "release_all_monitor_organize_locks_on_startup",
    "release_task_lock",
    "request_stop",
    "run_task",
    "start_run_async",
]
