"""运行器：串联 扫描 → 识别 → 分类 → 命名 → 执行 → 刷库，并落库运行记录与计划明细。

日志分段刻意对齐现网 `/api/media-organize` 的口径（验证 TMDB → 扫描 → 分组 → 命名 → 完成），
方便前端直接沿用现网的进度展示。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import logging
import os
import random
import re
import threading
import time
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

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
from app.services import system_settings
from app.services.monitor_organize import applier, classify, episode_seq, identify, local_adapter, naming, scanner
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
    if db is not None:
        try:
            row = db.scalars(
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

# 分辨率优先级：洗版择优按 2160p > 1080p > 720p > 其它
_RESOLUTION_RANKS = {"2160p": 4, "1080p": 3, "720p": 2}
_RESOLUTION_ALIASES = {"4k": "2160p", "uhd": "2160p", "8k": "4320p"}
_RE_RESOLUTION = re.compile(r"(?<![A-Za-z0-9])(2160p|1080p|720p|480p|4k|uhd|8k)(?![A-Za-z0-9])", re.I)


class MonitorOrganizeError(Exception):
    """运行期可预期的错误（会写进 run.message，由 API 转成 400）。"""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


def _json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError) as exc:
        logger.debug("coerce int failed for %r: %s", value, exc)
        return None


def _ext_of(name: str) -> str:
    return os.path.splitext(str(name or ""))[1].lower()


def _resolution_rank(value: Any) -> int:
    """把屏幕尺寸（`state["screen_size"]` 或文件名）折算成优先级数值。"""
    text = str(value or "").strip().lower()
    if not text:
        return 0
    tokens = _RE_RESOLUTION.findall(text) or [text]
    for token in tokens:
        normalized = _RESOLUTION_ALIASES.get(token.lower(), token.lower())
        if normalized in _RESOLUTION_RANKS:
            return _RESOLUTION_RANKS[normalized]
    return 0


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


def _decide_media_type(state: dict[str, Any], hint: str) -> str | None:
    media_type = state.get("media_type") or (hint if hint in ("movie", "tv") else None)
    return media_type if media_type in ("movie", "tv") else None


def _need_confirm(state: dict[str, Any], media_type: str | None) -> tuple[bool, str]:
    """判断是否必须人工确认。"""
    if not state.get("title"):
        return True, "识别不出标题"
    if not media_type:
        return True, "识别不出媒体类型"
    if state.get("is_pack"):
        return True, "整季合集，需人工确认"
    if media_type == "tv" and state.get("season") is None:
        return True, "缺少季信息"
    if media_type == "tv" and state.get("episode") is None:
        # 综艺期数与整季包都可能没有规范集号，兜底要求确认
        return True, "缺少集信息"
    return False, ""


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
    """洗版择优（dedupe_policy=keep_best）：同作品同季同集只留最优一个进 apply。

    排序依据 (分辨率 2160p>1080p>720p>其它, 体积, updated_at)，全部降序取第一；
    其余计划项标 `status=skipped` / `action=none`，reason 写明被谁淘汰。
    """
    policy = str(getattr(task, "dedupe_policy", "off") or "off").strip().lower()
    if policy != "keep_best":
        stats["deduped"] = 0
        return 0

    buckets: dict[tuple[Any, ...], list[MonitorOrganizePlanItem]] = {}
    for item in items:
        if item.status != "planned":
            continue
        key = _dedupe_bucket_key(item)
        if key is None:
            continue
        buckets.setdefault(key, []).append(item)

    eliminated = 0
    move_losers_to_redundant = False
    if str(getattr(task, "conflict_policy", "") or "").strip().lower() == "redundant":
        from app.services.monitor_organize.redundant import parse_redundant_config

        rcfg = parse_redundant_config(task)
        move_losers_to_redundant = bool(rcfg.get("redundant_on_dedupe", False))

    for members in buckets.values():
        if len(members) < 2:
            continue
        ordered = sorted(
            members,
            key=lambda entry: (
                resolution_ranks.get(id(entry), 0),
                meta.get(id(entry), (0, ""))[0],
                meta.get(id(entry), (0, ""))[1],
            ),
            reverse=True,
        )
        winner = ordered[0]
        for loser in ordered[1:]:
            if move_losers_to_redundant:
                loser.action = "redundant"
                loser.reason = ((loser.reason + "；") if loser.reason else "") + (
                    f"洗版淘汰→移入冗余区（保留 {winner.origin_name}）"
                )
            else:
                loser.status = "skipped"
                loser.action = "none"
                loser.reason = ((loser.reason + "；") if loser.reason else "") + (
                    f"洗版淘汰（保留 {winner.origin_name}）"
                )
                loser_record = db.get(MonitorFileRecord, loser.file_record_id) if loser.file_record_id else None
                if loser_record is not None:
                    loser_record.status = "skipped"
                stats["skipped"] += 1
                stats["planned"] -= 1
            eliminated += 1

    stats["deduped"] = eliminated
    if eliminated:
        log.append(f"洗版择优：淘汰 {eliminated} 个低优先级版本（保留分辨率/体积更优的一份）")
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
    details = _fetch_override_tmdb_details(db, media_type=eff_media_type, tmdb_id=override.tmdb_id)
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

        templates = naming.resolve_templates(
            db,
            movie_dir_template=task.movie_dir_template,
            tv_dir_template=task.tv_dir_template,
            season_folder_template=task.season_folder_template,
            movie_file_template=task.movie_rename_template,
            tv_file_template=task.tv_rename_template,
        )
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


def _normalize_prepared_groups(prepared: list[dict], *, log: list[str] | None = None) -> None:
    """R2-27 + R2-29: 同作品/同目录组级标题、年份与 TMDB ID 归一。

    防止 AI 兜底逐文件独立返回不同标题（如「夜曲 (Nocturne)」vs「Nocturne」vs「5 1」）
    导致同一部剧的同一季被拆成多个目录；同时把组内已命中的 TMDB ID/分类回填给同组未命中成员。
    """
    clusters: dict[tuple[str, str], list[dict]] = {}
    for entry in prepared:
        ov = entry.get("override")
        if ov is not None and (ov.skip or ov.title):
            continue
        state = entry.get("state") or {}
        media_type = str(entry.get("media_type") or state.get("media_type") or "").strip().lower()
        if media_type not in ("tv", "movie"):
            continue
        record = entry.get("record")
        parent_rel = str(getattr(record, "parent_rel", "") or "").strip().replace("\\", "/")
        parent_leaf = parent_rel.rsplit("/", 1)[-1] if parent_rel else ""
        parent_is_structural = (not parent_leaf) or identify.is_structural_or_library_dir(parent_leaf)
        parent_work = str(entry.get("parent_work_title") or "").strip()
        if parent_work:
            ckey = f"work:{identify._normalize_for_compare(parent_work)}"
        elif parent_rel and not parent_is_structural and media_type == "tv":
            ckey = f"dir:{parent_rel.lower()}"
        elif state.get("tmdb_id"):
            ckey = f"tmdb:{state.get('tmdb_id')}"
        else:
            norm_t = identify._normalize_for_compare(str(state.get("title") or ""))
            if not norm_t:
                continue
            ckey = f"title:{norm_t}"
        clusters.setdefault((media_type, ckey), []).append(entry)

    # 补充合并：同为根目录散落文件时，若一个标题完整包含另一个标题（如「夜曲 (Nocturne)」包含「Nocturne」），归为一组
    for (_mt, _ckey), members in clusters.items():
        if len(members) < 2:
            continue

        def _anchor_rank(e: dict) -> tuple:
            st = e.get("state") or {}
            title = str(st.get("title") or "").strip()
            valid_title = bool(title) and not identify._is_residue_title(title)
            has_tmdb = 1 if st.get("tmdb_id") else 0
            stage = str(st.get("stage") or "")
            stage_score = 3 if stage == "tmdb" else (2 if stage == "ai" else (1 if stage == "rule" else 0))
            conf = float(st.get("confidence") or 0.0)
            has_cjk = 1 if any("\u4e00" <= ch <= "\u9fff" for ch in title) else 0
            has_year = 1 if st.get("year") else 0
            return (1 if valid_title else 0, has_tmdb, stage_score, round(conf, 3), has_cjk, has_year, len(title))

        anchor = max(members, key=_anchor_rank)
        a_state = anchor.get("state") or {}
        a_title = str(a_state.get("title") or "").strip()
        if not a_title or identify._is_residue_title(a_title):
            continue
        a_year = a_state.get("year")
        a_tmdb_id = a_state.get("tmdb_id")
        a_cat = anchor.get("category")
        a_cat_dir = anchor.get("category_dir")
        unified_count = 0

        for member in members:
            m_state = member.get("state") or {}
            m_title = str(m_state.get("title") or "").strip()
            changed = False
            if m_title != a_title:
                m_state["title"] = a_title
                changed = True
            if a_year and not m_state.get("year"):
                m_state["year"] = a_year
                changed = True
            if a_tmdb_id and not m_state.get("tmdb_id"):
                m_state["tmdb_id"] = a_tmdb_id
                changed = True
            if a_cat and a_cat != "未分类" and (not member.get("category") or member.get("category") == "未分类"):
                member["category"] = a_cat
                member["category_dir"] = a_cat_dir or a_cat
                changed = True
            # 若成员仅因标题残渣或单条 AI 偶发失败被标待确认，且同组锚点高置信命中且本条有显式集号，清除误报
            if changed and m_state.get("needs_confirm") and not a_state.get("needs_confirm"):
                if member.get("media_type") == "tv" and m_state.get("has_explicit_episode"):
                    m_state["needs_confirm"] = False
            if changed:
                unified_count += 1
                m_state["reason"] = (
                    (str(m_state.get("reason") or "") + "；" if m_state.get("reason") else "")
                    + f"组级归一→{a_title}"
                )
            member["work_key"] = f"{member.get('media_type') or 'unknown'}|{a_title}"

        if unified_count and log is not None:
            log.append(f"组级归一：将 {unified_count}/{len(members)} 个同组文件标题统一为「{a_title}」")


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
) -> MonitorOrganizeRun:
    """执行一次整理：扫描 → 识别 → 分类 → 命名 →（dry-run 则只出计划）。

    传 `run` 时复用它（API 先建一条 running 记录、再由后台线程执行，见 start_run_async）。
    """
    source = db.get(MonitorSource, task.source_id) if task.source_id else None
    if source is None:
        raise MonitorOrganizeError("整理任务没有关联有效的监控源")

    run_mode = (mode or (run.mode if run is not None else None) or task.mode or "dry_run").strip()
    if run_mode not in ("dry_run", "apply"):
        raise MonitorOrganizeError(f"不支持的模式：{run_mode}")
    dry_run = run_mode != "apply"

    if run is None:
        run = MonitorOrganizeRun(
            task_id=task.id,
            source_id=source.id,
            mode=run_mode,
            status="running",
            trigger=trigger,
            stats_json="{}",
            log_text="",
            started_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(run)
        db.flush()
    else:
        # 复用 API 预建的 run：进入执行态
        run.mode = run_mode
        run.status = "running"
        run.started_at = run.started_at or datetime.now(timezone.utc).replace(tzinfo=None)
        run.finished_at = None
        run.stats_json = "{}"
        run.log_text = ""
        run.message = None

    log: list[str] = []
    stats: dict[str, Any] = {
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
        "errors": [],
    }

    stop_event = acquire_task_lock(task.id, run.id, db=db) if not lock_held else _STOP_EVENTS.get(run.id)
    stopped = False

    try:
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

        outcome = scanner.scan_source(db, source, adapter, root_fid=root_fid)
        stats["scanned_files"] = outcome.scanned_files
        stats["new_files"] = len(outcome.new_files)
        stats["changed_files"] = len(outcome.changed_files)
        stats["dirs_scanned"] = outcome.dirs_scanned
        stats["errors"].extend(outcome.errors)
        log.append(
            f"处理批次 #1: {source.dir_path} 发现 {outcome.scanned_files} 个媒体文件"
            f"（累计扫描 {outcome.dirs_scanned} 目录 / {outcome.scanned_files} 文件）"
        )
        log.append(f"新增 {len(outcome.new_files)} 个、变化 {len(outcome.changed_files)} 个、未变 {outcome.unchanged} 个")

        # 计划表要覆盖「当前还在源目录里的全部未落盘文件」，不能只看增量：
        # 上次留成 needs_confirm/skipped 的文件，这次还得重新给出结论（否则计划会丢项）
        todo = list(outcome.todo)
        todo_ids = {id(record) for record in todo}
        for record in outcome.seen:
            if id(record) in todo_ids or (record.status or "") == "applied":
                continue
            todo.append(record)
        todo.sort(key=lambda record: record.rel_path or "")
        # F-061: 离线磁力目录/配置了 settle_scans 的监控源，仅让连续指纹稳定 >= settle_scans 的文件进计划
        source_type_norm = str(getattr(source, "source_type", "account") or "account").strip().lower()
        required_settle = int(getattr(source, "settle_scans", 0) or 0)
        if source_type_norm == "offline" and required_settle <= 0:
            required_settle = 2
        stats.setdefault("waiting_settle", 0)
        stats.setdefault("redundant_moved", 0)
        stats.setdefault("redundant_failed", 0)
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
                        from app.services import operation_logs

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
        if task.max_works_per_run and len(todo) > task.max_works_per_run:
            log.append(f"单次上限 {task.max_works_per_run} 个文件，本次处理前 {task.max_works_per_run} 个")
            todo = todo[: task.max_works_per_run]

        # 旧版单段默认规则先升级成多段目标（电影/外语电影、电视剧/综艺），用户改过的不动
        classify.upgrade_legacy_defaults(db)
        rules_by_type = classify.load_rules(db)  # {media_type: [CategoryRule, ...]}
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

        # action_type=rename 是「原地改名」：不套分类规则、不用 target_root，目标目录恒为源文件所在目录
        action_type = str(getattr(task, "action_type", "move") or "move").strip().lower()
        if action_type not in ("move", "rename"):
            action_type = "move"
        # 目录布局：auto（默认）/ flat / source / keep_category，非法值回落 auto
        layout = naming.normalize_dir_layout(getattr(task, "dir_layout", "auto"))
        apply_root = str(source.dir_path or "").strip() if action_type == "rename" else target_root
        log.append(f"整理方式：{'原地改名（不改目录结构）' if action_type == 'rename' else '移动+改名'}｜目录布局：{layout}")
        dir_cache: dict[str, str] = {}

        db.flush()  # 保证扫描器新插入的记录拿到主键，计划明细要引用 file_record_id
        items: list[MonitorOrganizePlanItem] = []
        groups: dict[tuple[str, str], list[MonitorOrganizePlanItem]] = {}
        meta: dict[int, tuple[int, str]] = {}  # 计划项 → (体积, 更新时间)，同名择优要按它比大小
        resolution_ranks: dict[int, int] = {}  # 计划项 → 分辨率优先级，洗版择优用
        # 任务级开关：是否在文件名里输出「第N期」这段标签
        period_tag = True if getattr(task, "period_tag", True) is None else bool(task.period_tag)

        # 仅取 scan_root 最末级目录名作为「无标题散落文件」的兜底作品名，避免向上漂移到 /app/data/_selftest 等路径
        root_leaf = os.path.basename(str(source.dir_path or "").rstrip("/\\"))
        root_title = identify.work_title_from_parent(root_leaf)

        # 加载该任务已锁定的人工覆盖（重新 plan 不被抹掉）
        overrides_by_fid = _load_locked_overrides(db, task.id)
        if overrides_by_fid:
            log.append(f"已加载 {len(overrides_by_fid)} 条人工锁定覆盖")

        # 第一遍：先识别 + 分类，把「作品组」和「期」确定下来（集号要整组一起分配才稳定）
        # F-149：本次运行的综艺集号策略（任务级 > DB 配置 > 环境变量 > 默认 per_period）
        variety_episode_mode = system_settings.get_variety_episode_mode(db)
        _task_mode = str(getattr(task, "variety_episode_mode", "") or "").strip()
        if _task_mode:
            if _task_mode in episode_seq.VARIETY_EPISODE_MODES:
                variety_episode_mode = _task_mode
                log.append(f"综艺集号策略：{_task_mode}（任务级覆盖）")
            else:
                log.append(f"综艺集号策略：任务配置 {_task_mode!r} 非法，已回落全局 {variety_episode_mode}")
        variety_extra_policy, variety_extra_keywords = system_settings.resolve_task_variety_extra_config(db, task.id)
        if variety_extra_policy != episode_seq.VARIETY_EXTRA_POLICY_SAME_SEASON:
            log.append(f"综艺加更/衍生版策略：{variety_extra_policy}" + (f"（自定义词：{','.join(variety_extra_keywords)}）" if variety_extra_keywords else ""))
        prepared: list[dict] = []
        for record in todo:
            if (stop_event is not None and stop_event.is_set()) or is_stop_requested(run.id, db=db):
                stopped = True
                log.append("收到停止请求，已中止识别阶段")
                break
            locked_ov = overrides_by_fid.get(str(record.fid))
            if locked_ov is not None and locked_ov.skip:
                prepared.append(
                    {
                        "record": record,
                        "payload": None,
                        "state": {"stage": "manual", "title": locked_ov.title or record.name, "reason": "人工跳过"},
                        "media_type": locked_ov.media_type,
                        "rule_reason": "人工覆盖",
                        "category": locked_ov.category or "未分类",
                        "category_dir": locked_ov.category or "未分类",
                        "work_key": f"skip|{record.fid}",
                        "episode_key": "",
                        "sort": (0, 0, record.name),
                        "seq": None,
                        "key": None,
                        "override": locked_ov,
                    }
                )
                continue

            # 仅当文件位于 scan_root 内的「真实作品子目录」时才把目录名作为强作品名；
            # 散落文件（直接位于 scan_root 或 电影/电视剧/综艺 等分类目录下）先取文件名去噪标题，取不到才回落到 root_title / 任务名
            parent_work_title = identify.work_title_from_parent(record.parent_rel or "", extra_skip=(root_leaf,) if root_leaf else ())
            effective_fallback = root_title or fallback_title
            payload = identify.identify_file(
                db,
                file_name=record.name,
                parent_dir=record.parent_rel or "",
                fallback_title=effective_fallback,
                directory_title=parent_work_title,
                path_hint=source.dir_path,
                media_type_hint=(locked_ov.media_type if (locked_ov and locked_ov.media_type in ("movie", "tv")) else task.media_type),
                use_tmdb=bool(task.use_tmdb),
                ai_enabled=bool(task.ai_enabled),
            )
            state = payload.to_payload()
            media_type = _decide_media_type(state, task.media_type)
            details = payload.details

            # 应用人工锁定覆盖（字段非空时优先于自动识别）
            if locked_ov is not None:
                if locked_ov.media_type in ("movie", "tv"):
                    media_type = locked_ov.media_type
                    state["media_type"] = media_type
                if locked_ov.title:
                    state["title"] = locked_ov.title
                if locked_ov.year is not None:
                    state["year"] = locked_ov.year
                if locked_ov.season is not None:
                    state["season"] = locked_ov.season
                if locked_ov.episode is not None:
                    state["episode"] = locked_ov.episode
                if locked_ov.tmdb_id is not None:
                    state["tmdb_id"] = locked_ov.tmdb_id
                    ov_details = _fetch_override_tmdb_details(db, media_type=media_type, tmdb_id=locked_ov.tmdb_id)
                    if ov_details:
                        details = ov_details
                state["stage"] = "manual"
                state["is_pack"] = False
                state["reason"] = f"人工校对锁定（{locked_ov.note}）" if locked_ov.note else "人工校对锁定"

            # 路径强先验（一）：/综艺/、/电视剧/、/电影/ 这类目录直接定类型（未人工覆盖时生效）
            if locked_ov is None or not locked_ov.media_type:
                path_type = identify.media_type_from_path(source.dir_path, record.parent_rel or "")
                if path_type and media_type != path_type:
                    media_type = path_type
            rules = rules_by_type.get(media_type or "", [])
            rule = None
            rule_reason = ""
            if locked_ov is not None and locked_ov.category:
                rule = classify.find_rule_by_name(rules, locked_ov.category)
                rule_reason = "人工分类"
            if rule is None:
                # 路径强先验（二）：父路径里出现分类目录名（综艺/韩剧/国漫…）就按它分类，覆盖元数据
                segments = classify.path_segments(source.dir_path, record.parent_rel or "")
                rule = classify.match_rule_by_path(rules, segments)
                rule_reason = "路径先验" if rule is not None else ""
            if rule is None:
                rule, rule_reason = classify.match_rule(rules, details)
            # 没有 TMDB 元数据时（未配置 key / 查不到），综艺期数是强信号，直接兜到「综艺」
            if locked_ov is None and payload.is_variety and (rule is None or not (rule.match_json or "").strip("{} ")):
                variety_rule = classify.find_rule_by_name(rules, "综艺")
                if variety_rule is not None:
                    rule, rule_reason = variety_rule, "综艺期数兜底"
            category = (locked_ov.category if (locked_ov and locked_ov.category and rule is None) else (rule.name if rule else "未分类"))
            # 规则里的 target 才是落盘用的目录名（可能是多级，如「电视剧/综艺」）
            category_dir = (rule.target or "").strip("/") if rule else category

            # 已落库的稳定集号（读过就沿用，绝不重算）
            existing_seq, existing_key = episode_seq.read_persisted(record.identified_json)
            work_key = f"{media_type or 'unknown'}|{str(state.get('title') or parent_work_title or root_title or '')}"
            prepared.append(
                {
                    "record": record,
                    "payload": payload,
                    "state": state,
                    "media_type": media_type,
                    "rule_reason": rule_reason,
                    "category": category,
                    "category_dir": category_dir,
                    "parent_work_title": parent_work_title,
                    "work_key": work_key,
                    "episode_key": episode_seq.build_episode_key(state, mode=variety_episode_mode),
                    "sort": episode_seq.build_sort_key(state, file_name=record.name),
                    "seq": existing_seq,
                    "key": existing_key,
                    "override": locked_ov,
                }
            )

        # R2-27 + R2-29: 同作品/同目录组级归一（防止 AI 逐文件标题不一致或偶发失败把同一季拆成多个目录）
        _normalize_prepared_groups(prepared, log=log)

        # 稳定集号：已落库的沿用；全新的一期取组内最大集号 +1（不重排已有文件）
        seq_map = episode_seq.assign_sequences(
            [
                {
                    "file_record_id": entry["record"].id,
                    "work_key": entry["work_key"],
                    "episode_key": entry["episode_key"],
                    "sort": entry["sort"],
                    "seq": entry["seq"],
                    "key": entry["key"],
                }
                for entry in prepared
            ]
        )

        # 第二遍：生成计划项并写回记录
        # slot 模式同作品同季撞槽表（预载已持久化槽位，保证增量入库老文件集号零漂移）
        used_slots: dict[tuple[str, int], set[int]] = {}
        if variety_episode_mode == episode_seq.VARIETY_EPISODE_MODE_SLOT:
            for e0 in prepared:
                if e0.get("media_type") != "tv":
                    continue
                persisted_s = _to_int(e0.get("seq"))
                if persisted_s is not None and e0.get("key") and e0.get("key") == e0.get("episode_key"):
                    sn0 = _to_int((e0.get("state") or {}).get("season")) or 1
                    used_slots.setdefault((str(e0.get("work_key") or ""), sn0), set()).add(persisted_s)

        for entry in prepared:
            record = entry["record"]
            payload = entry["payload"]
            state = entry["state"]
            media_type = entry["media_type"]
            rule_reason = entry["rule_reason"]
            category = entry["category"]
            category_dir = entry["category_dir"]
            locked_ov = entry.get("override")

            if locked_ov is not None and locked_ov.skip:
                item = MonitorOrganizePlanItem(
                    run_id=run.id,
                    file_record_id=record.id,
                    fid=record.fid,
                    origin_name=record.name,
                    origin_path=applier.norm_join(source.dir_path, record.rel_path),
                    action="skip",
                    status="skipped",
                    media_type=locked_ov.media_type or "",
                    title=(locked_ov.title or record.name)[:500],
                    year=locked_ov.year,
                    season=locked_ov.season,
                    episode=locked_ov.episode,
                    tmdb_id=locked_ov.tmdb_id,
                    category=category,
                    identify_stage="manual",
                    is_override=True,
                    reason=f"人工已跳过（{locked_ov.note}）" if locked_ov.note else "人工已跳过/移出计划",
                )
                db.add(item)
                items.append(item)
                stats["skipped"] += 1
                stats["overrides"] += 1
                record.status = "skipped"
                record.processed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                continue

            ep_seq, ep_key = seq_map.get(record.id, (None, entry["episode_key"]))
            season_value = _to_int(state.get("season"))
            episode_value = _to_int(state.get("episode"))
            period_no = _to_int(state.get("period_no"))
            date_period = _to_int(state.get("date_period"))
            part_value = str(state.get("part") or "").strip()
            version_tag_value = str(state.get("version_tag") or "").strip()
            has_explicit_episode = bool(state.get("has_explicit_episode"))
            is_slot_episode = False
            # v2.38.4 (Issue #4): 综艺加更/衍生版策略（exclude 排除不入库 / season00 独立归入 Season 00 特别篇）
            variety_extra_excluded_reason = ""
            if media_type == "tv" and not state.get("is_pack") and locked_ov is None:
                is_variety_candidate = (
                    episode_seq.has_variety_slot_signal(state)
                    or "综艺" in str(category or "")
                    or "综艺" in str(category_dir or "")
                )
                if is_variety_candidate and variety_extra_policy != episode_seq.VARIETY_EXTRA_POLICY_SAME_SEASON:
                    is_extra_hit, matched_extra_kw = episode_seq.is_variety_extra_file(
                        record.name,
                        version_tag=version_tag_value,
                        extra_keywords=variety_extra_keywords,
                    )
                    if is_extra_hit:
                        if variety_extra_policy == episode_seq.VARIETY_EXTRA_POLICY_EXCLUDE:
                            variety_extra_excluded_reason = f"综艺加更/衍生版按策略排除不入库（命中：{matched_extra_kw}）"
                        elif variety_extra_policy == episode_seq.VARIETY_EXTRA_POLICY_SEASON00:
                            state["original_season"] = season_value if (season_value is not None and season_value > 0) else 1
                            state["variety_extra_special"] = True
                            season_value = 0
                            state["season"] = 0

            # 集号口径：
            # 1. 人工覆盖了 episode → 优先尊重人工值；
            # 2. slot 模式且命中综艺特征 → 按「期号×100 + 档位偏移」计算 Emby 稳定槽位（同季撞槽顺延 +1），普通剧集零影响；
            # 3. per_file 模式且命中综艺特征且 ep_seq 已分配 → 使用每文件独立顺延集号 ep_seq（修复旧版被 period_no 覆盖的 Bug）；
            # 4. per_period / 普通剧集 → 保留显式集号/期号，完全无显式集号时回落到组内稳定连续序号 ep_seq。
            if media_type == "tv" and not state.get("is_pack"):
                if locked_ov is None or locked_ov.episode is None:
                    has_variety_sig = episode_seq.has_variety_slot_signal(state)
                    if variety_episode_mode == episode_seq.VARIETY_EPISODE_MODE_SLOT and has_variety_sig:
                        slot_sn = season_value if season_value is not None else 1
                        slot_bucket = used_slots.setdefault((str(entry.get("work_key") or ""), slot_sn), set())
                        persisted_slot = (
                            _to_int(entry.get("seq"))
                            if (entry.get("key") and entry.get("key") == entry.get("episode_key"))
                            else None
                        )
                        if persisted_slot is not None:
                            slot_val = persisted_slot
                        else:
                            slot_val = episode_seq.compute_variety_slot_episode(
                                period_no=period_no,
                                date_period=date_period,
                                part=part_value,
                                version_tag=version_tag_value,
                            )
                            if slot_val is not None:
                                while slot_val in slot_bucket:
                                    slot_val += 1
                        if slot_val is not None:
                            slot_bucket.add(slot_val)
                            episode_value = slot_val
                            ep_seq = slot_val
                            is_slot_episode = True
                            state["episode"] = slot_val
                    elif variety_episode_mode == episode_seq.VARIETY_EPISODE_MODE_PER_FILE and has_variety_sig and ep_seq is not None:
                        episode_value = ep_seq
                        state["episode"] = ep_seq
                    elif has_explicit_episode:
                        if period_no:
                            episode_value = period_no
                        elif episode_value is None and date_period:
                            episode_value = date_period
                    else:
                        if period_no:
                            episode_value = period_no
                        elif ep_seq is not None:
                            episode_value = ep_seq
                if episode_value is not None and season_value is None:
                    season_value = 1
                    state["season"] = 1

            # 后缀固定顺序：第N期 → 版本词 → 上/下，避免同期多版本撞名（第 0 期先导片不拼「第0期」）
            tags: list[str] = []
            if period_tag and period_no is not None and period_no > 0:
                tags.append(f"第{period_no}期")
            if payload is not None:
                tags.extend(identify.suffix_tags(payload))

            plan = None
            if state.get("title") and media_type:
                plan = naming.build_name_plan(
                    media_type=media_type,
                    title=str(state["title"]),
                    year=_to_int(state.get("year")),
                    season=season_value,
                    episode=episode_value,
                    ext=_ext_of(record.name),
                    category=category_dir,
                    tmdb_id=state.get("tmdb_id"),
                    templates=templates,
                    identify_rules=identify_rules,
                    suffix_tags=tags,
                    period_no=period_no,
                    part=part_value,
                    variant=version_tag_value,
                    slot_episode=is_slot_episode,
                )

            if locked_ov is not None:
                needs_confirm = (
                    not state.get("title")
                    or media_type not in ("movie", "tv")
                    or (media_type == "tv" and (season_value is None or episode_value is None))
                )
                confirm_reason = "人工覆盖信息不完整" if needs_confirm else ""
            else:
                needs_confirm, confirm_reason = _need_confirm(state, media_type)
            if plan is None:
                needs_confirm = True
                confirm_reason = confirm_reason or "无法生成目标路径"

            reason = "；".join(
                text for text in (state.get("reason") or "", rule_reason, confirm_reason) if text
            )
            common: dict = dict(
                run_id=run.id,
                file_record_id=record.id,
                fid=record.fid,
                origin_name=record.name,
                origin_path=applier.norm_join(source.dir_path, record.rel_path),
                media_type=media_type or "",
                title=str(state.get("title") or "")[:500],
                year=_to_int(state.get("year")),
                season=season_value,
                episode=episode_value,
                tmdb_id=_to_int(state.get("tmdb_id")),
                identify_stage=str(state.get("stage") or "")[:16],
                is_override=locked_ov is not None,
            )
            if locked_ov is not None:
                stats["overrides"] += 1
            if variety_extra_excluded_reason:
                item = MonitorOrganizePlanItem(
                    **common,
                    action="none",
                    status="skipped",
                    category=category,
                    reason=variety_extra_excluded_reason,
                )
            elif plan is not None:
                # rename：目标目录 = 源文件所属目录（仍用「相对监控根」表示，执行时以源目录为基准）；
                # 其它布局由 naming.derive_dir_parts 按 auto/flat/source/keep_category 推导
                if action_type == "rename":
                    rel_dir = (record.parent_rel or "").strip("/")
                else:
                    rel_dir = "/".join(
                        naming.derive_dir_parts(
                            layout=layout,
                            category=category_dir,
                            folder_name=plan.folder_name,
                            season_folder=plan.season_folder,
                            source_parent_rel=record.parent_rel or "",
                        )
                    )
                item = MonitorOrganizePlanItem(
                    **common,
                    action="none" if needs_confirm else action_type,
                    status="needs_confirm" if needs_confirm else "planned",
                    category=category,
                    target_dir=rel_dir,
                    target_name=plan.file_name,
                    reason=reason,
                )
            else:
                item = MonitorOrganizePlanItem(
                    **common,
                    action="none",
                    status="needs_confirm",
                    reason=reason or "未识别",
                )
            db.add(item)
            items.append(item)
            meta[id(item)] = (int(record.size or 0), str(record.updated_at_raw or ""))
            resolution_ranks[id(item)] = _resolution_rank(state.get("screen_size") or record.name)

            group_label = (record.parent_rel or "").strip() if entry.get("parent_work_title") else f"#{state.get('title') or record.name}"
            group_key = (media_type or "unknown", group_label)
            groups.setdefault(group_key, []).append(item)

            if needs_confirm:
                stats["needs_confirm"] += 1
            else:
                stats["planned"] += 1

            # identified_json 里合并写 episode_seq / episode_key，其它字段（tmdb_id/title/season）保持不动
            identified_json = _json_dumps(state)
            if ep_seq is not None:
                identified_json = episode_seq.merge_persisted(identified_json, seq=ep_seq, key=ep_key)
            if record is not None:
                # 识别不出来的文件也必须留下状态，别让下次扫描把它静默丢掉
                record.status = "needs_confirm" if needs_confirm else "planned"
                record.identified_json = identified_json
                record.plan_json = _json_dumps(
                    {
                        "category": category,
                        "target_dir": item.target_dir,
                        "target_name": item.target_name,
                        "action": item.action,
                        "needs_confirm": needs_confirm,
                    }
                )
                record.dest_path = applier.norm_join(apply_root, item.target_dir, item.target_name) if plan else None
                record.processed_at = datetime.now(timezone.utc).replace(tzinfo=None)


        # 洗版择优：同作品同季同集的多个版本只留最优一个进 apply（dedupe_policy=keep_best）
        _apply_dedupe_policy(
            db,
            task,
            items,
            meta=meta,
            resolution_ranks=resolution_ranks,
            stats=stats,
            log=log,
        )

        # 同名不同 fid（夸克残留/秒传副本）会算出同一个目标路径：按体积大 → 更新时间新择优，其余标跳过
        best_by_target: dict[str, MonitorOrganizePlanItem] = {}
        for item in items:
            if item.status != "planned":
                continue
            target_key = applier.norm_join(item.target_dir or "", item.target_name or "")
            current = best_by_target.get(target_key)
            if current is None:
                best_by_target[target_key] = item
                continue
            current_meta = meta.get(id(current), (0, ""))
            item_meta = meta.get(id(item), (0, ""))
            if item_meta > current_meta:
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

        # 质量预检查标记（unmatched / ambiguous / mismatch）
        qc = _compute_quality_flags(items, use_tmdb=bool(task.use_tmdb))
        stats["unmatched"] = qc["unmatched"]
        stats["tmdb_unmatched"] = qc["unmatched"]
        stats["unmatched_label"] = "TMDB 未匹配"
        stats["ambiguous"] = qc["ambiguous"]
        stats["mismatch"] = qc["mismatch"]
        for warning_line in qc["warnings"]:
            log.append(f"[预检查] {warning_line}")

        db.flush()

        # 统计按「作品」计：日志里有几个组，stats 就要对得上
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

        # 执行阶段
        if stopped:
            log.append("已在执行前收到停止信号，跳过后续落盘")
        elif dry_run:
            log.append("[dry-run] 只生成计划表，未对网盘做任何写操作")
        else:
            # 同名不同 fid（夸克残留/秒传副本）会算出同一个目标路径：只让第一项落盘，其余标跳过
            claimed: dict[str, MonitorOrganizePlanItem] = {}
            # 本次真正被「移动」走的源目录：clean_empty_dirs 只清这些路径，绝不递归删别人目录
            moved_source_dirs: list[str] = []
            move_sidecars = bool(getattr(task, "move_sidecars", False))
            sidecar_exts = applier.normalize_sidecar_exts(getattr(task, "sidecar_exts", None))
            source_entries_cache: dict[str, list[dict[str, Any]]] = {}
            from app.services.monitor_organize import redundant as redundant_service

            redundant_cfg = redundant_service.parse_redundant_config(task)
            effective_redundant_root = (
                str(redundant_cfg.get("root") or applier.default_redundant_root(apply_root))
                if (task.conflict_policy or "skip") == "redundant"
                else None
            )

            # v2.37.1: 批量执行分盘写节流 + 连续失败熔断，防止大批量监控整理触发上游 429/风控
            _apply_drive_type = str(getattr(source, "drive_type", "") or "").strip().lower()
            _apply_pace_range = {
                "115": (0.35, 0.60),
                "quark": (0.20, 0.35),
                "uc": (0.20, 0.35),
                "cloud189": (0.12, 0.25),
                "aliyun": (0.12, 0.25),
            }.get(_apply_drive_type, (0.12, 0.25))
            _consecutive_apply_failures = 0
            _apply_circuit_limit = 10
            _apply_ops_done = 0

            for item in items:
                if (stop_event is not None and stop_event.is_set()) or is_stop_requested(run.id, db=db):
                    stopped = True
                    log.append("收到停止请求，已中止剩余执行")
                    break
                if item.status != "planned":
                    continue
                if _consecutive_apply_failures >= _apply_circuit_limit:
                    log.append(
                        f"连续失败达 {_apply_circuit_limit} 次，触发监控整理风控熔断，已自动中止剩余项以保护网盘账号"
                    )
                    break
                if _apply_ops_done > 0 and _apply_drive_type != "local" and os.getenv("XXM_TESTING") != "1":
                    pace_s = random.uniform(*_apply_pace_range)
                    if stop_event is not None:
                        if stop_event.wait(pace_s):
                            stopped = True
                            log.append("收到停止请求，已中止剩余执行")
                            break
                    else:
                        time.sleep(pace_s)
                target_key = applier.norm_join(item.target_dir or "", item.target_name or "")
                force_redundant = item.action == "redundant"
                if target_key in claimed and not force_redundant:
                    if (task.conflict_policy or "skip") == "redundant" and effective_redundant_root:
                        force_redundant = True
                    else:
                        item.status = "skipped"
                        item.reason = (
                            (item.reason + "；" if item.reason else "")
                            + f"另一项 fid={claimed[target_key].fid} 也将生成同名文件，按 fid 去重跳过"
                        )
                        stats["skipped"] += 1
                        continue
                target_record = db.get(MonitorFileRecord, item.file_record_id) if item.file_record_id else None
                src_size = int(getattr(target_record, "size", 0) or 0) if target_record is not None else None
                result = applier.execute_item(
                    adapter,
                    fid=item.fid,
                    origin_name=item.origin_name,
                    target_name=item.target_name or item.origin_name,
                    rel_dir=item.target_dir or "",
                    target_root=apply_root,
                    conflict_policy=task.conflict_policy or "skip",
                    dry_run=False,
                    no_new_dirs=bool(task.no_new_dirs),
                    dir_cache=dir_cache,
                    in_place=action_type == "rename",
                    source_size=src_size,
                    redundant_root=effective_redundant_root,
                    redundant_layout=str(redundant_cfg.get("layout") or "month"),
                    redundant_task_name=task.name,
                    dedupe_by=list(redundant_cfg.get("dedupe_by") or ["target_name", "size"]),
                    force_redundant=force_redundant,
                )
                _apply_ops_done += 1
                item.status = result.status
                if result.status == "applied":
                    claimed[target_key] = item
                if result.dest_path:
                    norm_root = apply_root.replace("\\", "/").rstrip("/")
                    norm_dest = result.dest_path.replace("\\", "/")
                    relative = norm_dest[len(norm_root):].lstrip("/") if norm_dest.startswith(norm_root) else ""
                    item.target_dir = os.path.dirname(relative) or item.target_dir
                if result.status == "unsupported":
                    item.error = result.error or result.message or "该网盘不支持移动，请改用转存直落"
                    if result.message:
                        item.reason = (item.reason + "；" if item.reason else "") + result.message
                    stats["unsupported"] = int(stats.get("unsupported", 0)) + 1
                    stats["failed"] += 1
                    _consecutive_apply_failures += 1
                elif result.error:
                    item.error = result.error
                    stats["failed"] += 1
                    _consecutive_apply_failures += 1
                elif result.status == "applied":
                    _consecutive_apply_failures = 0
                    stats["applied"] += 1
                    # 联动搬移/改名同目录的伴随字幕文件
                    if move_sidecars and item.origin_path:
                        src_dir = os.path.dirname(item.origin_path.replace("\\", "/"))
                        sc_outcomes = applier.move_companion_sidecars(
                            adapter,
                            source_dir=src_dir,
                            video_origin_name=item.origin_name,
                            video_target_name=os.path.basename(result.dest_path) if result.dest_path else (item.target_name or item.origin_name),
                            rel_dir=item.target_dir or "",
                            target_root=apply_root,
                            conflict_policy=task.conflict_policy or "skip",
                            no_new_dirs=bool(task.no_new_dirs),
                            dir_cache=dir_cache,
                            in_place=action_type == "rename",
                            exts=sidecar_exts,
                            source_entries_cache=source_entries_cache,
                        )
                        moved_sc = sum(1 for sc in sc_outcomes if sc.status == "applied")
                        if moved_sc:
                            stats["sidecars_moved"] += moved_sc
                    # rename 是原地改名，源目录没被搬空，不进清理清单
                    if item.action != "rename" and item.origin_path:
                        moved_source_dirs.append(os.path.dirname(item.origin_path.replace("\\", "/")))
                elif result.status == "redundant":
                    stats["redundant_moved"] = int(stats.get("redundant_moved", 0)) + 1
                    if result.message:
                        item.reason = (item.reason + "；" if item.reason else "") + result.message
                    if item.origin_path:
                        moved_source_dirs.append(os.path.dirname(item.origin_path.replace("\\", "/")))
                    try:
                        from app.services import operation_logs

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
                                "task_id": int(task.id),
                                "source_id": int(source.id),
                                "account_name": source.account_name,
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
                    if item.status == "applied":
                        target_record.status = "applied"
                        target_record.dest_path = result.dest_path
                        target_record.processed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    elif item.status == "redundant":
                        target_record.status = "skipped"
                        target_record.dest_path = result.dest_path
                        target_record.processed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    elif item.status == "needs_confirm":
                        target_record.status = "needs_confirm"
                    elif item.status in ("failed", "unsupported"):
                        target_record.status = "failed"
                        target_record.last_error = result.error or result.message
            sidecar_msg = f" / 伴随字幕 {stats['sidecars_moved']}" if stats["sidecars_moved"] else ""
            redundant_msg = f" / 移入冗余区 {stats['redundant_moved']}" if stats.get("redundant_moved") else ""
            log.append(f"执行完成：成功 {stats['applied']} / 跳过 {stats['skipped']} / 失败 {stats['failed']}{sidecar_msg}{redundant_msg}")

            # 清理被搬空的源目录（可选）：自底向上，遇到非空立即停；失败只记日志
            if not stopped and getattr(task, "clean_empty_dirs", False) and moved_source_dirs:
                try:
                    cleaned = applier.clean_empty_dirs(
                        adapter,
                        source_root=str(source.dir_path or "").strip(),
                        dir_paths=moved_source_dirs,
                        local=is_local,
                    )
                except Exception as exc:  # 清理失败不能影响 run 结果
                    logger.warning("清理空目录异常 task=%s: %s", task.id, exc)
                    log.append(f"清理空目录失败：{exc}")
                    cleaned = []
                stats["cleaned_dirs"] = len(cleaned)
                if cleaned:
                    log.append(f"清理被搬空的源目录 {len(cleaned)} 个（如 {cleaned[0]}）")

            if not stopped:
                if skip_post_actions:
                    stats["post_actions"] = {"skipped": "workflow_takeover"}
                    log.append("工作流已接管后置动作，本次跳过整理任务自带 STRM / NFO / 刷库 / 通知")
                else:
                    post_actions = parse_post_actions(task) if callable(parse_post_actions) else []
                    if stats["applied"]:
                        if "refresh" in post_actions and _load_refresh_config(task).get("plugin"):
                            log.append("后处理链已启用 refresh，跳过旧版 refresh_config 钩子以避免重复刷库")
                        else:
                            _run_refresh_hook(db, task, log)

                    # 后处理（STRM/NFO/刷库/通知）：模块由并行改动提供，未就绪时静默跳过
                    if run_post_actions is not None:
                        try:
                            # R2-21: 先把 apply 阶段的写入落库并释放 SQLite 写锁，
                            # 避免后处理（尤其 STRM 的 lsdir 定向刷新）通过 SessionLocal() 另开连接写库时撞锁超时。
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
                        except Exception as e:  # 后处理失败只记日志，不影响本次 run 的落库结果
                            logger.warning("后处理失败 task=%s: %s", task.id, e)
                            log.append(f"后处理失败：{e}")

        if stopped:
            run.status = "stopped"
            run.message = "已按请求停止"
        else:
            run.status = "success" if not stats["failed"] else ("partial" if stats["applied"] or stats["planned"] else "failed")
            run.message = "；".join(log[-3:])
        task.last_run_at = datetime.now(timezone.utc).replace(tzinfo=None)
        task.last_error = None
        source.last_scan_at = datetime.now(timezone.utc).replace(tzinfo=None)
        source.last_scan_summary = (
            f"扫描 {stats['scanned_files']} 文件 / 新增 {stats['new_files']} / 计划 {stats['planned']} / 待确认 {stats['needs_confirm']}"
        )
        source.last_error = None
    except MonitorOrganizeError as exc:
        run.status = "failed"
        run.message = str(exc)
        log.append(f"失败：{exc}")
        task.last_error = str(exc)
        source.last_error = str(exc)
    except Exception as exc:  # 兜底：任何异常都要落库，别让 run 卡在 running
        logger.exception("监控整理运行失败 task=%s", task.id)
        run.status = "failed"
        run.message = f"运行异常：{exc}"
        log.append(f"运行异常：{exc}")
        task.last_error = str(exc)
        source.last_error = str(exc)
    finally:
        if not lock_held:
            release_task_lock(task.id, run.id, db=db)

    run.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
    run.log_text = "\n".join(log)[: 200000] if log_limit > 200000 else "\n".join(log)[:200000]
    run.stats_json = _json_dumps(stats)
    db.flush()
    # F-042: 监控整理异常失败时触发 organize_failed 模板通知（即使未走到 post_actions 阶段也能通知）
    if str(run.status or "") == "failed":
        try:
            from app.services.notifications.sender import send_runtime as _send_runtime_notify

            _send_runtime_notify(
                db,
                f"媒体整理失败：{task.name}",
                str(run.message or "监控整理执行失败"),
                event_key="organize_failed",
                ctx={
                    "task_name": str(task.name or ""),
                    "status": "failed",
                    "reason": str(run.message or "监控整理执行失败"),
                    "account": str(getattr(source, "account_name", "") or ""),
                    "count": int(stats.get("failed") or 0),
                },
            )
        except Exception:
            logger.debug("发送 organize_failed 通知失败 task=%s", task.id, exc_info=True)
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


_ORGANIZE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="monitor-organize")


def start_run_async(run_id: int, task_id: int) -> None:
    """使用有界线程池执行整理（max_workers=2，防止多任务并发叠加压爆同一网盘账号）。"""
    acquire_task_lock(task_id, run_id)
    try:
        _ORGANIZE_EXECUTOR.submit(_run_in_thread, run_id, task_id)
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
