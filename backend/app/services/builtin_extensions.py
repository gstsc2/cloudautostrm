"""v3.1.0 (UX31-INV-5): 官方内建低频扩展模块状态推导、持久化与调度器热同步。"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_secret, is_encrypted
from app.core.errors import bad_request
from app.core.permissions import SYNC_READ, SYNC_WRITE, TASK_READ, TASK_WRITE
from app.db.config_store import read_config_raw, write_config_raw
from app.models.edge_gateway_node import EdgeGatewayNode
from app.models.hdhive_account import HDHiveAccount
from app.models.resource_search_source import ResourceSearchSource
from app.services import pro_engine_bridge
from app.services.openlist_settings import get_openlist_setting_readonly

logger = logging.getLogger(__name__)

BUILTIN_EXTENSIONS_CONFIG_KEY = "builtin_extensions_config"

BUILTIN_MODULE_SPECS: tuple[dict[str, Any], ...] = (
    {
        "module_key": "pt_qb",
        "pro_required": True,
        "name": "PT 下载与保种",
        "badge_label": "内测插件",
        "description": "RSS 与 Torznab 搜种、追剧订阅、qBittorrent 下载和硬链接入库。",
        "category": "下载与整理",
        "read_permissions": (TASK_READ,),
        "write_permissions": (TASK_WRITE,),
        "action_label": "管理下载",
        "modal_width": "max-w-5xl",
    },
    {
        "module_key": "music_strm",
        "name": "音乐流 STRM",
        "badge_label": "内测插件",
        "description": "为网盘无损/高码率音乐独立生成 .strm 并同步歌词与封面，隔离影视主库、默认关闭零负载。",
        "category": "音乐与播放",
        "read_permissions": (TASK_READ, SYNC_READ),
        "write_permissions": (TASK_WRITE, SYNC_WRITE),
        "action_label": "配置音乐库",
        "modal_width": "max-w-4xl",
        "pro_required": True,
    },
    {
        "module_key": "edge_gateway",
        "pro_required": True,
        "name": "外部 302 边缘网关",
        "description": "配对与管理外部 strmedge 边缘节点，提供 HMAC 签发解析、心跳监测与失效 Webhook 推送。",
        "category": "播放与加速",
        "read_permissions": (TASK_READ,),
        "write_permissions": (TASK_WRITE,),
        "action_label": "管理节点",
        "modal_width": "max-w-4xl",
    },
    {
        "module_key": "site_checkin",
        "name": "站点每日自动签到",
        "description": "集中管理聚影、RE0 与 HDHive 多账号每日自动签到开关、签到日志与手动立即执行。",
        "category": "搜源与账号",
        "read_permissions": (TASK_READ,),
        "write_permissions": (TASK_WRITE,),
        "action_label": "配置签到",
        "modal_width": "max-w-3xl",
    },
    {
        "module_key": "library_health",
        "name": "媒体库健康巡检与周报",
        "description": "只读体检重复文件、低码率、无字幕、无封面与命名规范，支持一键补齐 MediaInfo、导出明细与周一自动周报。",
        "category": "媒体库治理",
        "read_permissions": (TASK_READ,),
        "write_permissions": (TASK_WRITE,),
        "action_label": "打开巡检",
        "modal_width": "max-w-5xl",
    },
    {
        "module_key": "openlist_bridge",
        "name": "OpenList 跨盘同步连接",
        "description": "配置 OpenList 地址与令牌，用于跨盘同步、本地互传与播放回退。",
        "category": "跨盘与挂载",
        "read_permissions": (SYNC_READ, TASK_READ),
        "write_permissions": (SYNC_WRITE, TASK_WRITE),
        "action_label": "配置连接",
        "modal_width": "max-w-2xl",
    },
    {
        "module_key": "openlist_drive",
        "name": "OpenList 海外与边缘网盘（Pro）",
        "pro_required": True,
        "description": "通过外部服务挂载海外网盘与边缘存储，支持子目录白名单、直连和代理播放。",
        "category": "跨盘与挂载",
        "read_permissions": (SYNC_READ, TASK_READ),
        "write_permissions": (SYNC_WRITE, TASK_WRITE),
        "action_label": "管理说明",
        "modal_width": "max-w-2xl",
    },
)

BUILTIN_MODULE_MAP: dict[str, dict[str, Any]] = {m["module_key"]: m for m in BUILTIN_MODULE_SPECS}
BUILTIN_MODULE_KEYS: frozenset[str] = frozenset(BUILTIN_MODULE_MAP.keys())


def _safe_decode_json_dict(raw: str | None) -> dict[str, Any]:
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        if is_encrypted(text):
            text = decrypt_secret(text)
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else {}
    except Exception as exc:
        logger.debug("builtin_extensions decode config_json skipped: %s", exc)
        return {}


def infer_builtin_module_enabled(db: Session, module_key: str) -> bool:
    """纯只读推导单个官方内建模块的存量默认启用状态（零 DB 写操作）。"""
    if module_key == "music_strm":
        return False
    if module_key == "edge_gateway":
        return int(db.scalar(select(func.count(EdgeGatewayNode.id))) or 0) > 0
    if module_key == "site_checkin":
        hit = db.execute(
            select(HDHiveAccount.id)
            .where(HDHiveAccount.enabled.is_(True), HDHiveAccount.checkin_enabled.is_(True))
            .limit(1)
        ).first()
        if hit is not None:
            return True
        rows = db.scalars(
            select(ResourceSearchSource).where(
                ResourceSearchSource.key.in_(("juying", "re0")),
                ResourceSearchSource.enabled.is_(True),
            )
        ).all()
        for row in rows:
            cfg = _safe_decode_json_dict(row.config_json)
            if str(cfg.get("token") or "").strip() and cfg.get("checkin_enabled", True) is True:
                return True
        return False
    if module_key == "library_health":
        return str(os.getenv("ENABLE_LIBRARY_HEALTH_PLUGIN") or "0").strip() == "1"
    if module_key == "openlist_bridge":
        item = get_openlist_setting_readonly(db)
        return bool(item is not None and str(item.url or "").strip())
    if module_key == "openlist_drive":
        from app.services.openlist_drive_plugin import infer_openlist_drive_module_enabled

        return infer_openlist_drive_module_enabled(db)
    return False


def load_explicit_builtin_extensions_config(db: Session) -> dict[str, dict[str, bool]]:
    """纯只读读取 SystemConfig('builtin_extensions_config') 中显式持久化的开关。"""
    raw = read_config_raw(db, BUILTIN_EXTENSIONS_CONFIG_KEY)
    if not isinstance(raw, dict):
        return {}
    return {
        k: {"enabled": v["enabled"]}
        for k, v in raw.items()
        if k in BUILTIN_MODULE_KEYS and isinstance(v, dict) and isinstance(v.get("enabled"), bool)
    }


def validate_builtin_extensions_config_payload(raw: Any) -> dict[str, dict[str, bool]]:
    """声明式配置导入强校验：顶层必须为 dict，且全部布尔键严格 isinstance(v, bool)。"""
    if not isinstance(raw, dict):
        raise ValueError("system_configs.builtin_extensions_config 必须为 JSON 对象")
    out: dict[str, dict[str, bool]] = {}
    for key, val in raw.items():
        if key not in BUILTIN_MODULE_KEYS:
            raise ValueError(f"system_configs.builtin_extensions_config 包含未知扩展键：{key}")
        if not isinstance(val, dict):
            raise ValueError(f"system_configs.builtin_extensions_config.{key} 必须为 JSON 对象")
        unknown_fields = set(val.keys()) - {"enabled"}
        if unknown_fields:
            raise ValueError(f"system_configs.builtin_extensions_config.{key} 包含不支持的字段：{sorted(unknown_fields)}")
        if "enabled" not in val or not isinstance(val["enabled"], bool):
            raise ValueError(f"system_configs.builtin_extensions_config.{key}.enabled 必须是布尔值 (true/false)")
        out[key] = {"enabled": val["enabled"]}
    return out


def is_builtin_module_enabled(db: Session, module_key: str) -> bool:
    """判断指定官方内建扩展当前是否启用（显式配置优先，否则纯只读存量推导）。"""
    if module_key not in BUILTIN_MODULE_KEYS:
        return False
    explicit = load_explicit_builtin_extensions_config(db)
    if module_key in explicit:
        return bool(explicit[module_key]["enabled"])
    return infer_builtin_module_enabled(db, module_key)


def _is_module_licensed(module_key: str, spec: dict[str, Any]) -> bool:
    if not spec.get("pro_required"):
        return True
    if module_key == "openlist_drive":
        return bool(pro_engine_bridge.enabled("openlist"))
    return bool(pro_engine_bridge.is_pro_active())


def list_builtin_extension_modules(db: Session, *, permissions: set[str]) -> list[dict[str, Any]]:
    """纯只读列出调用者有权限查看的官方内建扩展模块状态（零写锁）。"""
    from app.services.openlist_drive_plugin import is_openlist_drive_feature_enabled

    explicit = load_explicit_builtin_extensions_config(db)
    openlist_feature_on = is_openlist_drive_feature_enabled()
    items: list[dict[str, Any]] = []
    for spec in BUILTIN_MODULE_SPECS:
        if not any(p in permissions for p in spec["read_permissions"]):
            continue
        key = spec["module_key"]
        inferred = infer_builtin_module_enabled(db, key)
        if key == "openlist_drive" and not openlist_feature_on and not inferred:
            continue
        has_explicit = key in explicit
        items.append({
            "module_key": key,
            "name": spec["name"],
            "badge_label": spec.get("badge_label"),
            "description": spec["description"],
            "category": spec["category"],
            "enabled": bool(explicit[key]["enabled"] if has_explicit else inferred),
            "pro_required": bool(spec.get("pro_required")),
            "licensed": _is_module_licensed(key, spec),
            "explicit": has_explicit,
            "inferred_enabled": bool(inferred),
            "can_write": any(p in permissions for p in spec["write_permissions"]),
            "action_label": spec["action_label"],
            "modal_width": spec["modal_width"],
        })
    return items


def set_builtin_extension_enabled(db: Session, *, module_key: str, enabled: bool) -> dict[str, Any]:
    """持久化单个官方内建扩展启用状态（调用方负责 commit 后触发调度器热同步）。"""
    if module_key not in BUILTIN_MODULE_KEYS:
        raise bad_request("VALIDATION_ERROR", f"未知的官方内建扩展模块：{module_key}")
    if not isinstance(enabled, bool):
        raise bad_request("VALIDATION_ERROR", "enabled 必须为布尔值")
    current = load_explicit_builtin_extensions_config(db)
    current[module_key] = {"enabled": enabled}
    write_config_raw(db, BUILTIN_EXTENSIONS_CONFIG_KEY, current, commit=False)
    return {"module_key": module_key, "name": BUILTIN_MODULE_MAP[module_key]["name"], "enabled": enabled, "explicit": True}


def apply_builtin_extension_schedules(scheduler_manager: Any, *, library_health_enabled: bool | None = None) -> None:
    """根据官方内建扩展开关热同步 APScheduler 任务（library_health_weekly 实时增删，无需重启）。"""
    scheduler = getattr(scheduler_manager, "scheduler", None)
    if scheduler is None:
        return
    sync_pt_qb_schedules(scheduler_manager)
    sync_music_strm_schedules(scheduler_manager)
    enabled = library_health_enabled
    if enabled is None:
        from app.db.session import SessionLocal

        with SessionLocal() as db:
            enabled = is_builtin_module_enabled(db, "library_health")
    if enabled:
        from apscheduler.triggers.cron import CronTrigger
        from app.extensions.runtime.task_scheduler import run_library_health_weekly

        scheduler.add_job(
            run_library_health_weekly,
            trigger=CronTrigger(day_of_week="mon", hour="8", minute="7", timezone="Asia/Shanghai"),
            id="library_health_weekly",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=600,
            jitter=25,
        )
    else:
        try:
            if scheduler.get_job("library_health_weekly") is not None:
                scheduler.remove_job("library_health_weekly")
        except Exception as exc:
            logger.debug("remove library_health_weekly job skipped: %s", exc)


def sync_music_strm_schedules(scheduler_manager: Any) -> None:
    from app.db.session import session_scope

    scheduler = getattr(scheduler_manager, "scheduler", None)
    with session_scope(auto_commit=False) as db:
        enabled = pro_engine_bridge.is_pro_active() and is_builtin_module_enabled(db, "music_strm")
        raw = read_config_raw(db, "music_strm_plugin_config") if enabled else None
    if not enabled:
        from app.services.background_jobs import background_job_manager

        for job in background_job_manager.list_jobs("music_strm", limit=1):
            if not job["finished"]:
                background_job_manager.cancel("music_strm", job["job_id"])
    if scheduler is None:
        return
    job_id = "music_strm_sync"
    hours = raw.get("interval_hours") if isinstance(raw, dict) else None
    if scheduler.get_job(job_id) is not None:
        scheduler.remove_job(job_id)
    if type(hours) is not int or hours not in (1, 6, 12, 24):
        return
    from app.services.music_strm.jobs import scheduled_sync

    scheduler.add_job(
        scheduled_sync, trigger="interval", hours=hours, id=job_id, replace_existing=True,
        max_instances=1, coalesce=True, misfire_grace_time=600,
    )


def _run_scheduled_pt_qb(operation: Callable[[], Any]) -> None:
    # 授权可能在两次调度同步之间到期，已排队的任务应安静跳过。
    if pro_engine_bridge.is_pro_active():
        operation()


def sync_pt_qb_schedules(scheduler_manager: Any) -> None:
    from apscheduler.triggers.interval import IntervalTrigger
    from app.db.session import session_scope
    from app.services.pt_qb import orchestrator
    from app.services.pt_qb.qb_client import clear_session

    scheduler = getattr(scheduler_manager, "scheduler", None)
    clear_session()
    if scheduler is None:
        return
    with session_scope(auto_commit=False) as db:
        enabled = pro_engine_bridge.is_pro_active() and is_builtin_module_enabled(db, "pt_qb")
        raw = read_config_raw(db, "pt_qb_plugin_config") if enabled else None
    qb = (raw or {}).get("qb", {})
    for job_id in ("pt_qb_rss_poll", "pt_qb_lifecycle_watch"):
        if scheduler.get_job(job_id) is not None:
            scheduler.remove_job(job_id)
    if not qb.get("url"):
        orchestrator._active.clear()
        return
    orchestrator._active.set()
    scheduler.add_job(
        _run_scheduled_pt_qb, args=(orchestrator.pt_qb_rss_poll,), id="pt_qb_rss_poll",
        trigger=IntervalTrigger(minutes=qb.get("rss_poll_interval_min", 15), jitter=25),
        max_instances=1, coalesce=True, replace_existing=True,
    )
    scheduler.add_job(
        _run_scheduled_pt_qb, args=(orchestrator.pt_qb_lifecycle_watch,), id="pt_qb_lifecycle_watch",
        trigger=IntervalTrigger(minutes=2, jitter=10),
        max_instances=1, coalesce=True, replace_existing=True,
    )
