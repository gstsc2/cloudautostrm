"""v2.46.0: 插件 6 大业务场景分类 + organize（整理入库后置）/ schedule（独立定时）统一调度与执行引擎。

设计要点：
- 零数据库迁移：沿用现有 `plugin_definitions` / `plugin_configs` 持久化表与 `<APP_DATA_DIR>/custom_plugins/cas/`；
- 表现层 6 大业务分类与底层 4 种触发引擎（`cas` / `sync` / `organize` / `schedule`）完全解耦；
- 全部自定义插件执行强制经过 `custom_plugins` 5 层 AST 复检 + 30s 硬超时 + 滑动窗口频控 + 连续 5 次自动熔断；
- 严禁在持有数据库长事务期间执行插件网络 I/O（读完配置立即释放/短会话）。
"""

from __future__ import annotations

import ast
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.core.errors import bad_request, not_found
from app.db.session import SessionLocal
from app.models.plugin_definition import PluginDefinition
from app.services.custom_plugins import (
    CUSTOM_SOURCE_TYPE,
    _append_exec_history,
    get_custom_plugin_timeout_sec,
    get_custom_plugins_dir,
    is_custom_plugin_strict_ast_enabled,
    load_custom_plugin_module,
    resolve_plugin_class,
    run_custom_plugin_safely,
    scan_ast_security,
)

logger = logging.getLogger(__name__)

# 6 大业务场景分类（全站统一标签）
PLUGIN_CATEGORIES: tuple[str, ...] = (
    "整理与清洗",
    "通知与播报",
    "媒体库与挂载",
    "账本与记录",
    "定时与签到",
    "联动与工具",
)

# 4 种底层触发时机
PLUGIN_TRIGGERS: tuple[str, ...] = ("cas", "sync", "organize", "schedule")

_CATEGORY_ALIASES: dict[str, str] = {
    "消息通知": "通知与播报",
    "通知推送": "通知与播报",
    "通知与交互": "通知与播报",
    "联动扩展": "联动与工具",
    "社区扩展": "联动与工具",
    "数据记录": "账本与记录",
    "定时任务": "定时与签到",
    "签到": "定时与签到",
    "整理": "整理与清洗",
    "清洗": "整理与清洗",
    "媒体库": "媒体库与挂载",
}

_BUILTIN_CATEGORY_HINTS: dict[str, str] = {
    "auto_unarchive": "整理与清洗",
    "openlist": "媒体库与挂载",
    "emby": "媒体库与挂载",
    "plex": "媒体库与挂载",
}


def normalize_plugin_trigger(raw: Any, *, default: str = "cas") -> str:
    val = str(raw or "").strip().lower()
    if val in PLUGIN_TRIGGERS:
        return val
    return default if default in PLUGIN_TRIGGERS else "cas"


def infer_plugin_category(
    plugin_key: str,
    *,
    trigger_type: str = "cas",
    declared_category: Any = None,
) -> str:
    raw = str(declared_category or "").strip()
    if raw in PLUGIN_CATEGORIES:
        return raw
    if raw in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[raw]
    key_l = str(plugin_key or "").strip().lower()
    if key_l in _BUILTIN_CATEGORY_HINTS:
        return _BUILTIN_CATEGORY_HINTS[key_l]
    if any(tok in key_l for tok in ("notify", "webhook", "dingtalk", "feishu", "wecom", "bark", "discord", "gotify", "ntfy", "homeassistant")):
        return "通知与播报"
    if any(tok in key_l for tok in ("notion", "airtable", "trakt", "douban", "sheet", "ledger", "record")):
        return "账本与记录"
    if any(tok in key_l for tok in ("checkin", "signin", "sign_in", "cron", "daily", "schedule")):
        return "定时与签到"
    if any(tok in key_l for tok in ("unarchive", "clean", "filter", "rename", "sub", "organize")):
        return "整理与清洗"
    if any(tok in key_l for tok in ("emby", "plex", "jellyfin", "kodi", "fnv", "openlist", "alist")):
        return "媒体库与挂载"
    if trigger_type == "schedule":
        return "定时与签到"
    if trigger_type == "organize":
        return "整理与清洗"
    return "联动与工具"


def extract_plugin_class_metadata(
    plugin_class: type | None,
    *,
    plugin_key: str,
    default_trigger: str = "cas",
) -> tuple[str, str, str | None]:
    """返回 (trigger_type, category, default_cron)。"""
    raw_trigger = getattr(plugin_class, "plugin_trigger", None) if plugin_class is not None else None
    trigger_type = normalize_plugin_trigger(raw_trigger, default=default_trigger)
    raw_category = getattr(plugin_class, "plugin_category", None) if plugin_class is not None else None
    category = infer_plugin_category(plugin_key, trigger_type=trigger_type, declared_category=raw_category)
    raw_cron = getattr(plugin_class, "default_cron", None) if plugin_class is not None else None
    if not raw_cron and plugin_class is not None:
        dc = getattr(plugin_class, "default_config", None)
        if isinstance(dc, dict) and dc.get("cron"):
            raw_cron = dc.get("cron")
    default_cron = str(raw_cron).strip() if raw_cron else None
    if trigger_type == "schedule" and not default_cron:
        default_cron = "0 8 * * *"
    return trigger_type, category, default_cron


def validate_cron_expression(expr: str) -> str:
    cleaned = " ".join(str(expr or "").strip().split())
    parts = cleaned.split(" ")
    if len(parts) != 5:
        raise bad_request("PLUGIN_CRON_INVALID", "定时表达式必须是标准 5 段 crontab（分 时 日 月 周），例如 30 8 * * *")
    try:
        CronTrigger.from_crontab(cleaned, timezone="Asia/Shanghai")
    except Exception as exc:
        raise bad_request("PLUGIN_CRON_INVALID", f"无效的 crontab 表达式（{cleaned}）：{exc}") from exc
    return cleaned


def resolve_effective_cron(raw_cfg: dict[str, Any] | None, default_cron: str | None) -> str | None:
    cfg_cron = str((raw_cfg or {}).get("cron") or "").strip()
    if cfg_cron:
        return cfg_cron
    if default_cron:
        return str(default_cron).strip()
    return None


def _load_verified_custom_plugin_class(module_name: str) -> tuple[type, str]:
    plugin_path = get_custom_plugins_dir("cas", create=False) / f"{module_name}.py"
    if not plugin_path.exists():
        raise FileNotFoundError(f"自定义插件文件不存在：{plugin_path.name}")
    raw_text = plugin_path.read_text(encoding="utf-8")
    tree = ast.parse(raw_text, filename=plugin_path.name)
    if is_custom_plugin_strict_ast_enabled():
        violations = scan_ast_security(tree)
        if violations:
            raise ValueError(f"AST 安全复检未通过：{'；'.join(violations[:3])}")
    mod = load_custom_plugin_module("cas", module_name, plugin_path, force_reload=False)
    cls = resolve_plugin_class(mod, module_name)
    if cls is None:
        raise ImportError(f"插件模块 {module_name} 缺少主类定义")
    return cls, plugin_path.name


def _snapshot_enabled_plugins_by_trigger(
    target_trigger: str,
    *,
    db: Session | None = None,
) -> list[dict[str, Any]]:
    """短会话快照全部已启用且匹配目标触发类型的自定义插件，读完即关连接。"""
    snapshots: list[dict[str, Any]] = []
    if db is not None:
        rows = (
            db.execute(
                select(PluginDefinition)
                .options(selectinload(PluginDefinition.config))
                .where(
                    PluginDefinition.installed.is_(True),
                    PluginDefinition.source_type == CUSTOM_SOURCE_TYPE,
                )
                .order_by(PluginDefinition.plugin_key.asc())
            )
            .scalars()
            .all()
        )
    else:
        with SessionLocal() as own_db:
            rows = (
                own_db.execute(
                    select(PluginDefinition)
                    .options(selectinload(PluginDefinition.config))
                    .where(
                        PluginDefinition.installed.is_(True),
                        PluginDefinition.source_type == CUSTOM_SOURCE_TYPE,
                    )
                    .order_by(PluginDefinition.plugin_key.asc())
                )
                .scalars()
                .all()
            )
    for row in rows:
        cfg = row.config
        if cfg is None or not cfg.enabled:
            continue
        try:
            raw_cfg = json.loads(cfg.config_json) if cfg.config_json else {}
            if not isinstance(raw_cfg, dict):
                raw_cfg = {}
        except Exception as exc:
            logger.debug("parse plugin config failed key=%s: %s", row.plugin_key, exc)
            raw_cfg = {}
        snapshots.append(
            {
                "plugin_key": row.plugin_key,
                "module_name": row.module_name,
                "priority": int(cfg.priority or 100),
                "config": raw_cfg,
            }
        )
    matched: list[dict[str, Any]] = []
    for snap in sorted(snapshots, key=lambda x: (x["priority"], x["plugin_key"])):
        try:
            cls, _ = _load_verified_custom_plugin_class(snap["module_name"])
            trig, cat, default_cron = extract_plugin_class_metadata(cls, plugin_key=snap["plugin_key"])
            if trig != target_trigger:
                continue
            snap["plugin_class"] = cls
            snap["category"] = cat
            snap["cron"] = resolve_effective_cron(snap["config"], default_cron)
            matched.append(snap)
        except Exception as exc:
            logger.warning("加载 %s 插件 %s 失败: %s", target_trigger, snap["plugin_key"], exc)
    return matched


def _update_plugin_runtime_state(
    plugin_key: str,
    *,
    runtime_status: str,
    last_error: str | None = None,
    db: Session | None = None,
) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        if db is not None:
            row = (
                db.execute(
                    select(PluginDefinition)
                    .options(selectinload(PluginDefinition.config))
                    .where(PluginDefinition.plugin_key == plugin_key)
                )
                .scalars()
                .first()
            )
            if row is not None and row.config is not None:
                row.config.runtime_status = runtime_status
                row.config.last_error = last_error[:500] if last_error else None
                row.config.last_checked_at = now
                db.flush()
            return
        with SessionLocal() as own_db:
            row = (
                own_db.execute(
                    select(PluginDefinition)
                    .options(selectinload(PluginDefinition.config))
                    .where(PluginDefinition.plugin_key == plugin_key)
                )
                .scalars()
                .first()
            )
            if row is not None and row.config is not None:
                row.config.runtime_status = runtime_status
                row.config.last_error = last_error[:500] if last_error else None
                row.config.last_checked_at = now
                own_db.commit()
    except Exception as exc:
        logger.debug("更新插件运行态失败 key=%s: %s", plugin_key, exc)


def list_scheduled_plugin_jobs(db: Session) -> list[dict[str, Any]]:
    """列出全部已启用的 schedule 独立定时插件（供 APScheduler 与调度日历消费）。"""
    rows = (
        db.execute(
            select(PluginDefinition)
            .options(selectinload(PluginDefinition.config))
            .where(
                PluginDefinition.installed.is_(True),
                PluginDefinition.source_type == CUSTOM_SOURCE_TYPE,
            )
            .order_by(PluginDefinition.plugin_key.asc())
        )
        .scalars()
        .all()
    )
    jobs: list[dict[str, Any]] = []
    for row in rows:
        cfg = row.config
        if cfg is None or not cfg.enabled:
            continue
        try:
            cls, _ = _load_verified_custom_plugin_class(row.module_name)
        except Exception as exc:
            logger.debug("skip schedule inspect key=%s: %s", row.plugin_key, exc)
            continue
        trig, cat, default_cron = extract_plugin_class_metadata(cls, plugin_key=row.plugin_key)
        if trig != "schedule":
            continue
        try:
            raw_cfg = json.loads(cfg.config_json) if cfg.config_json else {}
            if not isinstance(raw_cfg, dict):
                raw_cfg = {}
        except Exception as cfg_exc:
            logger.debug("parse schedule plugin config failed key=%s: %s", row.plugin_key, cfg_exc)
            raw_cfg = {}
        cron_expr = resolve_effective_cron(raw_cfg, default_cron)
        if not cron_expr:
            continue
        jobs.append(
            {
                "plugin_key": row.plugin_key,
                "module_name": row.module_name,
                "category": cat,
                "cron": cron_expr,
                "priority": int(cfg.priority or 100),
            }
        )
    return jobs


def dispatch_organize_plugins(
    payload: dict[str, Any],
    *,
    db: Session | None = None,
) -> dict[str, Any]:
    """整理入库完成后，安全触发全部已启用的 `organize` 插件（不持 DB 写锁，异常隔离）。"""
    matched = _snapshot_enabled_plugins_by_trigger("organize", db=db)
    if not matched:
        return {"ran": 0, "ok": 0, "failed": 0, "results": []}

    timeout_sec = get_custom_plugin_timeout_sec()
    results: list[dict[str, Any]] = []
    ok_cnt = 0
    fail_cnt = 0
    for snap in matched:
        pkey = snap["plugin_key"]
        cls = snap["plugin_class"]
        merged_cfg = dict(getattr(cls, "default_config", None) or {})
        merged_cfg.update(snap["config"])
        started = time.monotonic()
        ok_init, instance = run_custom_plugin_safely(
            pkey,
            "__init__",
            lambda c=cls, kw=merged_cfg: c(**kw),
            timeout_sec=min(10.0, timeout_sec),
        )
        if not ok_init or instance is None:
            fail_cnt += 1
            _update_plugin_runtime_state(pkey, runtime_status="error", last_error="初始化失败或超时", db=db)
            results.append({"plugin_key": pkey, "ok": False, "reason": "init_failed"})
            continue
        if not bool(getattr(instance, "is_active", False)):
            _update_plugin_runtime_state(pkey, runtime_status="inactive", last_error=None, db=db)
            results.append({"plugin_key": pkey, "ok": True, "skipped": "inactive"})
            continue
        hook_fn = getattr(instance, "run", None)
        if not callable(hook_fn):
            results.append({"plugin_key": pkey, "ok": True, "skipped": "no_run_hook"})
            continue
        task_copy = json.loads(json.dumps(payload, ensure_ascii=False, default=str))
        ok_run, _res = run_custom_plugin_safely(
            pkey,
            "organize.run",
            lambda fn=hook_fn, t=task_copy: fn(t),
            timeout_sec=timeout_sec,
        )
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        if ok_run:
            ok_cnt += 1
            _update_plugin_runtime_state(pkey, runtime_status="active", last_error=None, db=db)
            results.append({"plugin_key": pkey, "ok": True, "duration_ms": elapsed_ms})
        else:
            fail_cnt += 1
            _update_plugin_runtime_state(pkey, runtime_status="error", last_error="organize.run 执行异常、超时或熔断", db=db)
            results.append({"plugin_key": pkey, "ok": False, "duration_ms": elapsed_ms})
    return {"ran": len(results), "ok": ok_cnt, "failed": fail_cnt, "results": results}


def run_scheduled_plugin_now(
    plugin_key: str,
    *,
    triggered_by: str = "manual",
    db: Session | None = None,
) -> dict[str, Any]:
    """立即或按计划执行单个 `schedule` 独立定时插件（全程沙箱安全护栏保护）。"""
    # 短会话读配置后立即释放连接
    def _read_row(session: Session):
        return (
            session.execute(
                select(PluginDefinition)
                .options(selectinload(PluginDefinition.config))
                .where(PluginDefinition.plugin_key == plugin_key)
            )
            .scalars()
            .first()
        )

    if db is not None:
        row = _read_row(db)
    else:
        with SessionLocal() as own_db:
            row = _read_row(own_db)
    if row is None or row.config is None:
        raise not_found("PLUGIN_NOT_FOUND", f"未找到插件：{plugin_key}")
    if row.source_type != CUSTOM_SOURCE_TYPE:
        raise bad_request("PLUGIN_NOT_SCHEDULED", "仅支持对独立定时（schedule）自定义插件触发立即运行")
    module_name = row.module_name
    enabled = bool(row.config.enabled)
    try:
        saved_cfg = json.loads(row.config.config_json) if row.config.config_json else {}
        if not isinstance(saved_cfg, dict):
            saved_cfg = {}
    except Exception as cfg_exc:
        logger.debug("parse schedule plugin config failed key=%s: %s", plugin_key, cfg_exc)
        saved_cfg = {}

    if triggered_by == "scheduler" and not enabled:
        return {
            "ok": True,
            "skipped": True,
            "plugin_key": plugin_key,
            "message": "插件已停用，跳过定时执行",
            "duration_ms": 0.0,
        }

    started = time.monotonic()
    try:
        cls, _ = _load_verified_custom_plugin_class(module_name)
    except Exception as exc:
        from app.core.net_safety import mask_secrets, scrub_sensitive_text

        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        msg = f"加载或安全复检失败：{mask_secrets(scrub_sensitive_text(str(exc), max_len=240))}"
        _append_exec_history(plugin_key, hook=f"schedule.{triggered_by}", ok=False, duration_ms=elapsed_ms, message=msg)
        _update_plugin_runtime_state(plugin_key, runtime_status="error", last_error=msg, db=db)
        return {
            "ok": False,
            "plugin_key": plugin_key,
            "triggered_by": triggered_by,
            "duration_ms": elapsed_ms,
            "message": msg,
            "output": None,
        }

    trig, _cat, _dc = extract_plugin_class_metadata(cls, plugin_key=plugin_key)
    if trig != "schedule":
        raise bad_request("PLUGIN_NOT_SCHEDULED", f"插件 {plugin_key} 的触发类型为 {trig}，不是独立定时（schedule）插件")

    merged_cfg = dict(getattr(cls, "default_config", None) or {})
    merged_cfg.update(saved_cfg)
    timeout_sec = get_custom_plugin_timeout_sec()

    ok_init, instance = run_custom_plugin_safely(
        plugin_key,
        "schedule.__init__",
        lambda c=cls, kw=merged_cfg: c(**kw),
        timeout_sec=min(10.0, timeout_sec),
    )
    if not ok_init or instance is None:
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        msg = "插件初始化失败、超时或已触发自动熔断"
        _update_plugin_runtime_state(plugin_key, runtime_status="error", last_error=msg, db=db)
        return {
            "ok": False,
            "plugin_key": plugin_key,
            "triggered_by": triggered_by,
            "duration_ms": elapsed_ms,
            "message": msg,
            "output": None,
        }

    if not bool(getattr(instance, "is_active", False)):
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        msg = "插件当前未激活（is_active=False），请检查必填配置参数"
        _append_exec_history(plugin_key, hook=f"schedule.{triggered_by}", ok=False, duration_ms=elapsed_ms, message=msg)
        _update_plugin_runtime_state(plugin_key, runtime_status="inactive", last_error=msg, db=db)
        return {
            "ok": False,
            "plugin_key": plugin_key,
            "triggered_by": triggered_by,
            "duration_ms": elapsed_ms,
            "message": msg,
            "output": None,
        }

    hook_fn = getattr(instance, "run", None)
    if not callable(hook_fn):
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        msg = "插件缺少 run() 执行入口"
        _update_plugin_runtime_state(plugin_key, runtime_status="error", last_error=msg, db=db)
        return {
            "ok": False,
            "plugin_key": plugin_key,
            "triggered_by": triggered_by,
            "duration_ms": elapsed_ms,
            "message": msg,
            "output": None,
        }

    ctx = {
        "event": "scheduled_run",
        "plugin_key": plugin_key,
        "triggered_by": triggered_by,
        "now": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    ok_run, output = run_custom_plugin_safely(
        plugin_key,
        f"schedule.{triggered_by}",
        lambda fn=hook_fn, c=ctx: fn(c),
        timeout_sec=timeout_sec,
    )
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
    if ok_run:
        from app.core.net_safety import mask_secrets, scrub_sensitive_text

        out_preview = ""
        if output is not None:
            try:
                out_preview = mask_secrets(scrub_sensitive_text(json.dumps(output, ensure_ascii=False, default=str), max_len=300))
            except Exception as dump_exc:
                logger.debug("format scheduled plugin output fallback key=%s: %s", plugin_key, dump_exc)
                out_preview = mask_secrets(scrub_sensitive_text(str(output), max_len=300))
        msg = f"定时插件执行成功（耗时 {elapsed_ms} ms）" + (f"：{out_preview}" if out_preview else "")
        _update_plugin_runtime_state(plugin_key, runtime_status="active", last_error=None, db=db)
        return {
            "ok": True,
            "plugin_key": plugin_key,
            "triggered_by": triggered_by,
            "duration_ms": elapsed_ms,
            "message": msg,
            "output": output if isinstance(output, (dict, list, str, int, float, bool)) or output is None else str(output)[:500],
        }
    msg = "定时插件执行异常、超时或已触发自动熔断（请查看运行日志）"
    _update_plugin_runtime_state(plugin_key, runtime_status="error", last_error=msg, db=db)
    return {
        "ok": False,
        "plugin_key": plugin_key,
        "triggered_by": triggered_by,
        "duration_ms": elapsed_ms,
        "message": msg,
        "output": None,
    }
