"""AI Agent 工具组 4：网盘浏览、账号运维与日志、目录缓存刷新、系统概览与全量自检（7 个工具）。"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.core.permissions import DRIVE_ACCOUNT_READ, DRIVE_ACCOUNT_WRITE, TASK_READ, TASK_RUN
from app.db.session import SessionLocal
from app.models.drive_account import DriveAccount
from app.services.ai_agent.tool_groups.common import AgentToolSpec

logger = logging.getLogger(__name__)


def _tool_refresh_drive_lsdir_cache(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.drive_account_lsdir_scan import (
        refresh_drive_account_lsdir_paths,
        trigger_drive_account_lsdir_scan,
    )

    account_name = str(args.get("account_name") or "").strip()
    account_id = args.get("account_id")
    row = None
    if account_id:
        row = db.get(DriveAccount, int(account_id))
    elif account_name:
        row = db.execute(select(DriveAccount).where(DriveAccount.name == account_name).limit(1)).scalars().first()
    if row is None:
        return {"ok": False, "error": f"未找到网盘账号（id={account_id}, name={account_name}）"}
    savepath = str(args.get("savepath") or "").strip()
    db.commit()
    if savepath:
        stats = refresh_drive_account_lsdir_paths(
            int(row.id),
            savepath=savepath,
            relative_dir_paths=[],
            source="ai_agent",
            recursive_savepath=True,
            wait_if_busy=True,
            max_wait_seconds=60.0,
            trigger_strm=bool(args.get("trigger_strm", True)),
        )
        return {
            "ok": True,
            "account": row.name,
            "savepath": savepath,
            "scanned_dirs": int(getattr(stats, "scanned_dirs", 0) or 0),
            "scanned_files": int(getattr(stats, "scanned_files", 0) or 0),
        }
    queued = trigger_drive_account_lsdir_scan(int(row.id), source="ai_agent")
    return {"ok": True, "account": row.name, "mode": "full_queued", "queued": bool(queued)}

def _account_capacity(account: DriveAccount) -> dict[str, int | float | None]:
    from app.services.drive_accounts import extract_capacity_metrics, resolve_drive_account_profile

    used, total, ratio = extract_capacity_metrics(resolve_drive_account_profile(account))
    return {"used_bytes": used, "total_bytes": total, "usage_ratio": ratio}


def _tool_get_system_overview(db: Session, _current: CurrentUser, _args: dict[str, Any]) -> dict[str, Any]:
    from app.core.version import APP_VERSION
    from app.services import operation_logs

    accounts = db.execute(select(DriveAccount).order_by(DriveAccount.id.asc())).scalars().all()
    running = operation_logs.list_running_operations(db)
    summary = operation_logs.get_operation_logs_summary(db, hours=24)
    return {
        "ok": True,
        "version": APP_VERSION,
        "accounts": [
            {
                "id": int(a.id),
                "name": str(a.name),
                "drive_type": str(a.drive_type),
                "enabled": bool(a.enabled),
                "runtime_status": str(a.runtime_status),
                "last_error": a.last_error,
                **_account_capacity(a),
            }
            for a in accounts
        ],
        "running_operations": running,
        "oplogs_24h": summary,
    }

def _tool_browse_drive_files(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.schemas.task_browse import DriveBrowseIn
    from app.services.drive_browse import browse_drive_directory

    account_name = str(args.get("account_name") or "").strip()
    path = str(args.get("path") or "/").strip() or "/"
    if not account_name:
        rows = db.execute(select(DriveAccount).order_by(DriveAccount.id.asc())).scalars().all()
        return {
            "ok": True,
            "accounts": [
                {"id": int(a.id), "name": a.name, "drive_type": a.drive_type, "runtime_status": a.runtime_status,
                 **_account_capacity(a)}
                for a in rows
            ],
        }
    max_items = max(1, min(100, int(args.get("page_size") or 50)))
    out = browse_drive_directory(
        db,
        DriveBrowseIn(
            account_name=account_name,
            dir_path=path,
            max_items=max_items,
        ),
    )
    base = out.dir_path.rstrip("/")
    return {
        "ok": True,
        "account_name": out.account_name,
        "path": out.dir_path,
        "exists": bool(out.exists),
        "total": len(out.items or []),
        "items": [
            {
                "name": it.name,
                "path": f"{base}/{it.name}" if base else f"/{it.name}",
                "is_dir": bool(it.is_dir),
                "size": it.size,
                "fid": it.fid,
            }
            for it in (out.items or [])[:max_items]
        ],
    }

def _tool_query_operation_logs(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import operation_logs

    status = str(args.get("status") or "").strip() or None
    module = str(args.get("module") or "").strip() or None
    action = str(args.get("action") or "").strip() or None
    target_id = str(args.get("target_id") or "").strip() or None
    q = str(args.get("q") or "").strip() or None
    hours = int(args["hours"]) if args.get("hours") is not None else None
    limit = max(1, min(50, int(args.get("limit") or 15)))
    res = operation_logs.list_operation_logs(
        db,
        status=status,
        module=module,
        action=action,
        target_id=target_id,
        q=q,
        hours=hours,
        page=1,
        page_size=limit,
    )
    rows = list(res.get("items") or []) if isinstance(res, dict) else []
    total = int(res.get("total") or len(rows)) if isinstance(res, dict) else len(rows)
    items_out: list[dict[str, Any]] = []
    for r in rows:
        if isinstance(r, dict):
            items_out.append({
                "id": r.get("id"),
                "module": r.get("module"),
                "action": r.get("action"),
                "target_id": r.get("target_id"),
                "target_name": r.get("target_name"),
                "status": r.get("status"),
                "summary": r.get("summary"),
                "error_message": r.get("error_message"),
                "started_at": r.get("started_at"),
            })
        else:
            items_out.append({
                "id": int(r.id),
                "module": r.module,
                "action": r.action,
                "target_id": getattr(r, "target_id", None),
                "target_name": getattr(r, "target_name", None),
                "status": r.status,
                "summary": r.summary,
                "error_message": getattr(r, "error_message", None),
                "started_at": r.started_at.isoformat() + "Z" if getattr(r, "started_at", None) else None,
            })
    return {
        "ok": True,
        "total": total,
        "items": items_out,
    }

def _resolve_drive_account_for_agent(
    db: Session,
    *,
    account_id: Any = None,
    account_name: str = "",
) -> DriveAccount | None:
    if account_id is not None and str(account_id).strip().isdigit():
        found = db.get(DriveAccount, int(str(account_id).strip()))
        if found is not None:
            return found
    clean_name = str(account_name or "").strip()
    if clean_name:
        exact = db.execute(select(DriveAccount).where(DriveAccount.name == clean_name)).scalars().first()
        if exact is not None:
            return exact
        # 宽松匹配（如用户只说“移动”或“夸克”）
        all_rows = list(db.execute(select(DriveAccount).order_by(DriveAccount.id.asc())).scalars().all())
        low = clean_name.lower()
        for row in all_rows:
            if low in str(row.name or "").lower() or low == str(row.drive_type or "").lower():
                return row
    return None

def _tool_query_drive_account_logs(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import operation_logs

    account_name = str(args.get("account_name") or "").strip()
    account_id = args.get("account_id")
    action = str(args.get("action") or "").strip() or None
    status = str(args.get("status") or "").strip() or None
    hours = int(args["hours"]) if args.get("hours") is not None else None
    limit = max(1, min(50, int(args.get("limit") or 20)))

    target_account: DriveAccount | None = None
    target_id: str | None = None
    q: str | None = None
    if account_id is not None or account_name:
        target_account = _resolve_drive_account_for_agent(db, account_id=account_id, account_name=account_name)
        if target_account is not None:
            target_id = str(target_account.id)
        elif account_name:
            q = account_name
        else:
            return {"ok": False, "error": f"未找到指定的网盘账号（account_id={account_id}）"}

    res = operation_logs.list_operation_logs(
        db,
        module="drive_account",
        action=action,
        status=status,
        target_id=target_id,
        q=q,
        hours=hours,
        page=1,
        page_size=limit,
    )
    rows = list(res.get("items") or []) if isinstance(res, dict) else []
    items_out: list[dict[str, Any]] = []
    for r in rows:
        detail_obj = None
        raw_detail = getattr(r, "detail_json", None)
        if raw_detail:
            try:
                detail_obj = json.loads(raw_detail)
            except Exception as exc:
                logger.debug("parse drive_account log detail failed id=%s err=%s", getattr(r, "id", None), exc)
        items_out.append({
            "id": int(r.id),
            "action": r.action,
            "status": r.status,
            "trigger": r.trigger,
            "account_id": r.target_id,
            "account_name": r.target_name,
            "summary": r.summary,
            "error_message": r.error_message,
            "detail": detail_obj,
            "started_at": r.started_at.isoformat() + "Z" if getattr(r, "started_at", None) else None,
        })

    out: dict[str, Any] = {
        "ok": True,
        "total": int(res.get("total") or len(items_out)),
        "items": items_out,
    }
    if target_account is not None:
        out["account"] = {
            "id": int(target_account.id),
            "name": target_account.name,
            "drive_type": target_account.drive_type,
            "enabled": bool(target_account.enabled),
            "is_default": bool(target_account.is_default),
            "runtime_status": target_account.runtime_status,
            "last_error": target_account.last_error,
            "probe_fail_count": int(target_account.probe_fail_count or 0),
        }
    return out

def _tool_manage_drive_account(db: Session, current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.core.errors import ApiError
    from app.services import audit
    from app.services.drive_account_lsdir_scan import rebuild_drive_account_lsdir_cache_for_current_302_path
    from app.services.drive_accounts import (
        probe_drive_account,
        set_default_drive_account,
        set_drive_account_enabled,
        sign_in_drive_account,
        write_drive_account_log,
    )

    op = str(args.get("operation") or "").strip().lower()
    if op not in {"probe", "sign_in", "enable", "disable", "set_default", "refresh_cache"}:
        return {"ok": False, "error": f"不支持的操作类型：{op}（支持 probe / sign_in / enable / disable / set_default / refresh_cache）"}

    account = _resolve_drive_account_for_agent(
        db,
        account_id=args.get("account_id"),
        account_name=str(args.get("account_name") or "").strip(),
    )
    if account is None:
        return {"ok": False, "error": "未找到匹配的网盘账号，请先调用 browse_drive_files 查看账号名称与 ID"}

    aid = int(account.id)
    aname = str(account.name)
    atype = str(account.drive_type)

    try:
        if op == "probe":
            updated = probe_drive_account(db, aid)
            return {
                "ok": updated.runtime_status == "active",
                "operation": "probe",
                "account_id": aid,
                "account_name": aname,
                "drive_type": atype,
                "runtime_status": updated.runtime_status,
                "enabled": bool(updated.enabled),
                "last_error": updated.last_error,
            }
        if op == "sign_in":
            res = sign_in_drive_account(db, aid, trigger="ai_agent")
            return {
                "ok": bool(res.get("ok", True)),
                "operation": "sign_in",
                "account_id": aid,
                "account_name": aname,
                "drive_type": atype,
                "message": res.get("message"),
                "reward": res.get("reward"),
                "summary": (res.get("raw") or {}).get("summary_message") if isinstance(res.get("raw"), dict) else None,
            }
        if op in {"enable", "disable"}:
            enabled_val = op == "enable"
            set_drive_account_enabled(db, aid, enabled_val)
            audit.write_audit_log(
                db,
                actor_user_id=int(current.user.id),
                action="ai_agent.drive_account.status",
                target_type="drive_account",
                target_id=str(aid),
                success=True,
                detail=f"name={aname} enabled={enabled_val}",
            )
            db.commit()
            return {"ok": True, "operation": op, "account_id": aid, "account_name": aname, "enabled": enabled_val}
        if op == "set_default":
            set_default_drive_account(db, aid)
            audit.write_audit_log(
                db,
                actor_user_id=int(current.user.id),
                action="ai_agent.drive_account.default",
                target_type="drive_account",
                target_id=str(aid),
                success=True,
                detail=f"name={aname} drive_type={atype}",
            )
            db.commit()
            return {"ok": True, "operation": op, "account_id": aid, "account_name": aname, "is_default": True}
        # refresh_cache
        rebuild = rebuild_drive_account_lsdir_cache_for_current_302_path(aid, source="ai_agent", rebuild_dynamic=True)
        queued = bool(rebuild.get("queued") or rebuild.get("static_queued"))
        write_drive_account_log(
            action="refresh_cache",
            status="success" if queued else "skipped",
            account_id=aid,
            account_name=aname,
            drive_type=atype,
            stage="lsdir_cache",
            trigger="ai_agent",
            summary_override=(
                f"[{atype}] {aname} 目录缓存刷新已入队（AI 智能体触发）"
                if queued
                else f"[{atype}] {aname} 目录缓存刷新已跳过：{rebuild.get('reason') or '无需重建'}"
            ),
            extra=rebuild,
        )
        return {"ok": True, "operation": op, "account_id": aid, "account_name": aname, "result": rebuild}
    except ApiError as ae:
        return {"ok": False, "operation": op, "account_id": aid, "account_name": aname, "error_code": ae.code, "error": ae.message}
    except Exception as exc:
        return {"ok": False, "operation": op, "account_id": aid, "account_name": aname, "error": str(exc)[:240]}

def _tool_run_system_selfcheck(_db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.selfcheck import runner as sc_runner

    if bool(args.get("start_new", False)):
        res = sc_runner.start_selfcheck_job()
        return {"ok": True, "started": True, "job": res}
    jobs = sc_runner.list_selfcheck_jobs(limit=5)
    return {"ok": True, "jobs": jobs}


def build_tool_specs() -> list[AgentToolSpec]:
    return [
                AgentToolSpec(
                    name="refresh_drive_lsdir_cache",
                    category="strm_playback",
                    category_label="STRM 与 302 播放",
                    label="刷新网盘目录缓存",
                    description="刷新指定网盘账号的目录缓存（传 savepath 时定向递归刷新该目录，不传则全量排队刷新）。",
                    default_risk="medium",
                    required_permission=DRIVE_ACCOUNT_WRITE,
                    parameters={
                        "type": "object",
                        "properties": {
                            "account_name": {"type": "string", "description": "网盘账号名，如 夸克 / 电信网盘"},
                            "account_id": {"type": "integer", "description": "可选网盘账号 ID"},
                            "savepath": {"type": "string", "description": "可选定向刷新目录路径，如 /媒体库/电视剧/韩剧/冬季 (2026)"},
                            "trigger_strm": {"type": "boolean", "default": True},
                        },
                    },
                    handler=_tool_refresh_drive_lsdir_cache,
                    summary_builder=lambda a: (
                        f"刷新网盘缓存：{a.get('account_name') or a.get('account_id')}",
                        f"将刷新账号 {a.get('account_name') or a.get('account_id')} 的目录缓存（路径：{a.get('savepath') or '全量'}）。",
                    ),
                ),
                AgentToolSpec(
                    name="get_system_overview",
                    category="system_drive",
                    category_label="系统与网盘运维",
                    label="获取系统运行概览",
                    description="查看当前版本、全部网盘账号在线状态、已用和总容量（字节）、使用比例、正在运行的长任务与 24 小时运行日志统计（只读）。",
                    default_risk="read",
                    required_permission=None,
                    parameters={"type": "object", "properties": {}},
                    handler=_tool_get_system_overview,
                ),
                AgentToolSpec(
                    name="browse_drive_files",
                    category="system_drive",
                    category_label="系统与网盘运维",
                    label="浏览网盘账号与目录文件",
                    description="列出网盘账号，或实时浏览指定账号某个目录下的子目录与文件（只读）。",
                    default_risk="read",
                    required_permission=DRIVE_ACCOUNT_READ,
                    parameters={
                        "type": "object",
                        "properties": {
                            "account_name": {"type": "string", "description": "网盘账号名，不传则返回全部账号清单"},
                            "path": {"type": "string", "default": "/", "description": "要浏览的目录路径，如 /媒体库/电视剧"},
                            "page_size": {"type": "integer", "default": 50},
                        },
                    },
                    handler=_tool_browse_drive_files,
                ),
                AgentToolSpec(
                    name="query_operation_logs",
                    category="system_drive",
                    category_label="系统与网盘运维",
                    label="查询运行与异常日志",
                    description="按状态（failed/success/partial）、模块（含 drive_account / monitor_organize / notify / library_repair 等）、动作或关键词检索最近运行日志，用于排查错误根因（只读）。",
                    default_risk="read",
                    required_permission=TASK_READ,
                    parameters={
                        "type": "object",
                        "properties": {
                            "status": {"type": "string", "enum": ["failed", "success", "partial", "running", "skipped"]},
                            "module": {"type": "string", "description": "可选模块名，如 drive_account / monitor_organize / notify / library_repair / workflow"},
                            "action": {"type": "string", "description": "可选动作名，如 sign_in / probe / refresh_cache"},
                            "target_id": {"type": "string", "description": "可选目标对象 ID（如网盘账号 ID）"},
                            "q": {"type": "string", "description": "可选搜索关键词（匹配摘要/目标名/报错）"},
                            "hours": {"type": "integer", "description": "可选时间范围（小时），如 24 / 168"},
                            "limit": {"type": "integer", "default": 15},
                        },
                    },
                    handler=_tool_query_operation_logs,
                ),
                AgentToolSpec(
                    name="query_drive_account_logs",
                    category="system_drive",
                    category_label="系统与网盘运维",
                    label="查询网盘账号日志",
                    description="查看单个或全部网盘账号的专属运行日志（含账号签到、连通探测、目录缓存刷新、配置更新、启停、设默认、自动禁用与 302 冷却记录，全部已脱敏，只读）。",
                    default_risk="read",
                    required_permission=DRIVE_ACCOUNT_READ,
                    parameters={
                        "type": "object",
                        "properties": {
                            "account_name": {"type": "string", "description": "可选网盘账号名（支持模糊或驱动名，如 移动 / 夸克）；留空查全部网盘账号日志"},
                            "account_id": {"type": "integer", "description": "可选网盘账号 ID（精确筛选）"},
                            "action": {
                                "type": "string",
                                "enum": ["sign_in", "probe", "refresh_cache", "create", "update", "rename", "set_status", "set_default", "delete", "auto_disable", "dl2_cooldown"],
                                "description": "可选按动作筛选",
                            },
                            "status": {"type": "string", "enum": ["success", "failed", "skipped"], "description": "可选按结果状态筛选"},
                            "hours": {"type": "integer", "description": "可选近 N 小时，如 24 / 72"},
                            "limit": {"type": "integer", "default": 20, "description": "返回条数（1–50）"},
                        },
                    },
                    handler=_tool_query_drive_account_logs,
                ),
                AgentToolSpec(
                    name="manage_drive_account",
                    category="system_drive",
                    category_label="系统与网盘运维",
                    label="管理与运维网盘账号",
                    description="对指定网盘账号执行运维操作：probe（连通探测）、sign_in（立即签到，仅天翼 189 / 移动 139 / 百度 / 夸克 App 参数支持）、refresh_cache（刷新目录缓存）、enable（启用）、disable（禁用）、set_default（设为默认账号）；所有操作都会自动写入网盘账号日志。",
                    default_risk="high",
                    required_permission=DRIVE_ACCOUNT_WRITE,
                    parameters={
                        "type": "object",
                        "properties": {
                            "operation": {
                                "type": "string",
                                "enum": ["probe", "sign_in", "refresh_cache", "enable", "disable", "set_default"],
                                "description": "操作类型：probe 探测连通、sign_in 签到（仅天翼/移动/百度/夸克 App 参数支持）、refresh_cache 刷目录缓存、enable 启用、disable 禁用、set_default 设为默认",
                            },
                            "account_name": {"type": "string", "description": "网盘账号名（如 移动 / 夸克）"},
                            "account_id": {"type": "integer", "description": "可选网盘账号 ID"},
                        },
                        "required": ["operation"],
                    },
                    handler=_tool_manage_drive_account,
                    risk_resolver=lambda a: (
                        "read"
                        if str(a.get("operation") or "").strip().lower() in {"probe", "sign_in"}
                        else ("medium" if str(a.get("operation") or "").strip().lower() == "refresh_cache" else "high")
                    ),
                    summary_builder=lambda a: (
                        f"网盘账号运维：{a.get('operation')}（{a.get('account_name') or a.get('account_id')}）",
                        f"将对网盘账号「{a.get('account_name') or a.get('account_id')}」执行 `{a.get('operation')}` 操作并记录账号日志。",
                    ),
                ),
                AgentToolSpec(
                    name="run_system_selfcheck",
                    category="system_drive",
                    category_label="系统与网盘运维",
                    label="系统 11 项全量只读自检",
                    description="查看最近一次系统自检结果，或触发新一轮 11 项全量只读自检（start_new=true）。",
                    default_risk="read",
                    required_permission=TASK_READ,
                    parameters={
                        "type": "object",
                        "properties": {
                            "start_new": {"type": "boolean", "default": False, "description": "true=启动新一轮自检，false=查看最近记录"},
                        },
                    },
                    handler=_tool_run_system_selfcheck,
                ),
    ]
