"""AI Agent 工具组 1：媒体库整理、识别、库内重整、综艺重编、跨盘搬运与安全软删除（9 个工具）。"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services.ai_agent.tool_groups.common import AgentToolSpec

logger = logging.getLogger(__name__)


def _tool_list_monitor_organize(db: Session, _current: CurrentUser, _args: dict[str, Any]) -> dict[str, Any]:
    from app.models.system_config import SystemConfig
    from app.services.monitor_organize.episode_seq import normalize_variety_mode

    sources = db.execute(select(MonitorSource).order_by(MonitorSource.id.asc())).scalars().all()
    tasks = db.execute(select(MonitorOrganizeTask).order_by(MonitorOrganizeTask.id.asc())).scalars().all()
    cfg_row = db.execute(select(SystemConfig).where(SystemConfig.config_key == "monitor_organize")).scalars().first()
    raw_mode = None
    if cfg_row is not None and cfg_row.config_json:
        try:
            raw_mode = (json.loads(cfg_row.config_json) or {}).get("variety_episode_mode")
        except Exception as exc:
            logger.debug("parse monitor_organize config_json failed: %s", exc)
    mode = normalize_variety_mode(raw_mode)
    return {
        "global_variety_episode_mode": mode,
        "sources": [
            {
                "id": int(s.id),
                "name": str(s.name),
                "source_type": str(s.source_type),
                "account_name": s.account_name,
                "dir_path": s.dir_path,
                "enabled": bool(s.enabled),
                "last_scan_summary": s.last_scan_summary,
                "last_error": s.last_error,
            }
            for s in sources
        ],
        "tasks": [
            {
                "id": int(t.id),
                "name": str(t.name),
                "source_id": int(t.source_id),
                "target_root": t.target_root,
                "mode": t.mode,
                "action_type": t.action_type,
                "media_type": t.media_type,
                "variety_episode_mode": getattr(t, "variety_episode_mode", None),
                "enabled": bool(t.enabled),
                "last_error": getattr(t, "last_error", None),
            }
            for t in tasks
        ],
    }

def _tool_identify_media_filename(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from dataclasses import asdict, is_dataclass
    from app.services.monitor_organize.identify import identify_file

    file_name = str(args.get("file_name") or "").strip()
    parent_rel = str(args.get("parent_rel") or "").strip()
    media_type_hint = str(args.get("media_type") or "auto").strip() or "auto"
    if not file_name:
        return {"ok": False, "error": "file_name 不能为空"}
    res = identify_file(
        db,
        file_name=file_name,
        parent_dir=parent_rel,
        media_type_hint=media_type_hint,
        use_tmdb=bool(args.get("use_tmdb", True)),
        ai_enabled=bool(args.get("use_ai", True)),
    )
    payload = asdict(res) if is_dataclass(res) else res
    return {"ok": True, "result": payload}

def _tool_run_monitor_organize_task(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.monitor_organize import runner as mo_runner

    task_id = int(args.get("task_id") or 0)
    dry_run = bool(args.get("dry_run", True))
    task = db.get(MonitorOrganizeTask, task_id)
    if task is None:
        return {"ok": False, "error": f"整理任务 #{task_id} 不存在"}
    db.commit()
    run_mode = "dry_run" if dry_run else "apply"
    run = mo_runner.run_task(db, task, mode=run_mode, trigger="ai_agent")
    return {
        "ok": True,
        "run_id": int(getattr(run, "id", 0) or 0),
        "task_id": task_id,
        "task_name": str(task.name),
        "mode": run_mode,
        "status": str(getattr(run, "status", "") or ""),
        "summary": str(getattr(run, "summary", "") or ""),
        "planned_count": int(getattr(run, "planned_count", 0) or 0),
        "applied_count": int(getattr(run, "applied_count", 0) or 0),
        "needs_confirm_count": int(getattr(run, "needs_confirm_count", 0) or 0),
        "error_message": getattr(run, "error_message", None),
    }

def _tool_preview_library_repair(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import library_repair

    res = library_repair.preview_library_repair(
        db,
        root=str(args.get("root") or "/媒体库"),
        scope=str(args.get("scope") or "").strip() or None,
        media_type=str(args.get("media_type") or "auto"),
        account_name=str(args.get("account_name") or "").strip() or None,
        max_items=max(1, min(500, int(args.get("max_items") or 100))),
        use_tmdb=bool(args.get("use_tmdb", True)),
        ai_enabled=bool(args.get("ai_enabled", True)),
        include_variety=bool(args.get("include_variety", False)),
        variety_mode=str(args.get("variety_mode") or "").strip() or None,
        variety_extra_policy=str(args.get("variety_extra_policy") or "").strip() or None,
        ignore_path_prior=bool(args.get("ignore_path_prior", False)),
        do_rename=bool(args.get("do_rename", True)),
        do_move=bool(args.get("do_move", True)),
        target_dir=str(args.get("target_dir") or "").strip() or None,
        do_scrape=bool(args.get("do_scrape", False)),
        scrape_overwrite=bool(args.get("scrape_overwrite", True)),
    )
    db.commit()
    items = list(res.get("items") or [])
    planned = [it for it in items if str(it.get("action") or "") not in ("", "skip", "unchanged", "noop")]
    return {
        "ok": True,
        "plan_id": res.get("plan_id"),
        "root": res.get("root"),
        "account_name": res.get("account_name"),
        "options": {
            "do_rename": res.get("do_rename"),
            "do_move": res.get("do_move"),
            "target_dir": res.get("target_dir"),
            "do_scrape": res.get("do_scrape"),
            "scrape_overwrite": res.get("scrape_overwrite"),
        },
        "summary": res.get("summary") or {
            "total": len(items),
            "planned": len(planned),
        },
        "sample_planned": [
            {
                "src": it.get("src_path") or it.get("source_path"),
                "dst": it.get("dst_path") or it.get("target_path"),
                "action": it.get("action"),
                "status": it.get("status"),
                "reason": it.get("reason"),
            }
            for it in planned[:20]
        ],
    }

def _tool_apply_library_repair(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import library_repair

    plan_id = args.get("plan_id")
    if not plan_id:
        return {"ok": False, "error": "请先调用 preview_library_repair 获取 plan_id 后再执行应用"}
    res = library_repair.apply_library_repair(
        db,
        plan_id=int(plan_id),
        root=str(args.get("root") or "/媒体库"),
        account_name=str(args.get("account_name") or "").strip() or None,
        target_dir=str(args.get("target_dir") or "").strip() or None,
        dry_run=False,
        cleanup_empty_dirs=bool(args.get("cleanup_empty_dirs", False)),
        refresh_strm=bool(args.get("refresh_strm", True)),
        refresh_emby=bool(args.get("refresh_emby", False)),
        do_scrape=(bool(args["do_scrape"]) if "do_scrape" in args and args["do_scrape"] is not None else None),
        scrape_overwrite=(
            bool(args["scrape_overwrite"])
            if "scrape_overwrite" in args and args["scrape_overwrite"] is not None
            else None
        ),
        download_images=bool(args.get("download_images", True)),
    )
    return {"ok": bool(res.get("ok")), "status": res.get("status"), "result": res}

def _tool_renumber_variety_library(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.monitor_organize.renumber import renumber_variety

    strategy = str(args.get("strategy") or "slot").strip().lower()
    if strategy not in ("slot", "sequential", "date_seq"):
        strategy = "slot"
    extra_policy = str(args.get("extra_policy") or "same_season").strip().lower()
    if extra_policy not in ("same_season", "season00", "exclude"):
        extra_policy = "same_season"
    extra_keywords = args.get("extra_keywords")
    if isinstance(extra_keywords, str):
        extra_keywords = [seg.strip() for seg in extra_keywords.replace("，", ",").split(",") if seg.strip()]
    elif not isinstance(extra_keywords, list):
        extra_keywords = None
    season_ov = args.get("season_override")
    res = renumber_variety(
        db,
        root=str(args.get("root") or "/媒体库"),
        account_name=str(args.get("account_name") or "").strip(),
        dry_run=bool(args.get("dry_run", True)),
        strategy=strategy,
        extra_policy=extra_policy,
        extra_keywords=extra_keywords,
        title_override=str(args.get("title_override") or "").strip(),
        season_override=(int(season_ov) if season_ov is not None and str(season_ov).strip() != "" else None),
    )
    return {"ok": bool(res.get("ok")), "status": res.get("status"), "result": res}

def _tool_list_migrate_jobs(db: Session, _current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import library_migrate

    limit = max(1, min(30, int(args.get("limit") or 10)))
    return {"ok": True, "jobs": library_migrate.list_jobs(db, limit=limit)}

def _tool_migrate_library_work(db: Session, current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services import library_migrate

    work_path = str(args.get("work_path") or "").strip()
    if not work_path:
        return {"ok": False, "error": "work_path 不能为空"}
    res = library_migrate.submit(
        db,
        work_path=work_path,
        src_account_name=str(args.get("src_account_name") or "").strip(),
        dst_account_name=str(args.get("dst_account_name") or "").strip(),
        dst_path=str(args.get("dst_path") or "").strip(),
        switch_strm=bool(args.get("switch_strm", True)),
        delete_src=bool(args.get("delete_src", False)),
        conflict_policy=str(args.get("conflict_policy") or "skip"),
        transfer_backend=str(args.get("transfer_backend") or "native"),
        dry_run=bool(args.get("dry_run", True)),
        actor=f"ai_agent:{getattr(current.user, 'username', '')}",
    )
    return {"ok": bool(res.get("ok")), "status": res.get("status"), "result": res}

def _tool_delete_library_media(db: Session, current: CurrentUser, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.library_delete import delete_work

    work_path = str(args.get("work_path") or "").strip()
    if not work_path:
        return {"ok": False, "error": "work_path 不能为空"}
    res = delete_work(
        db,
        work_path=work_path,
        account_name=str(args.get("account_name") or "").strip(),
        dry_run=bool(args.get("dry_run", True)),
        permanent=bool(args.get("permanent", False)),
        deleted_by=f"ai_agent:{getattr(current.user, 'username', '')}",
        trigger="ai_agent",
    )
    return {"ok": bool(res.get("ok")), "status": res.get("status"), "result": res}


def build_tool_specs() -> list[AgentToolSpec]:
    return [
                AgentToolSpec(
                    name="list_monitor_organize",
                    category="organize",
                    category_label="整理与刮削",
                    label="查看监控源与整理任务",
                    description="列出所有监控源、整理任务配置以及当前综艺集号策略（只读）。",
                    default_risk="read",
                    required_permission=TASK_READ,
                    parameters={"type": "object", "properties": {}},
                    handler=_tool_list_monitor_organize,
                ),
                AgentToolSpec(
                    name="identify_media_filename",
                    category="organize",
                    category_label="整理与刮削",
                    label="测试媒体文件名识别",
                    description="用规则 + TMDB + AI 识别单条视频文件名，返回作品名、季/集号与规范命名建议（只读）。",
                    default_risk="read",
                    required_permission=TASK_READ,
                    parameters={
                        "type": "object",
                        "properties": {
                            "file_name": {"type": "string", "description": "视频文件名，例如 后会友期.20260501.上.mp4"},
                            "parent_rel": {"type": "string", "description": "可选父目录相对路径"},
                            "media_type": {"type": "string", "enum": ["tv", "movie"], "description": "可选媒体类型提示"},
                        },
                        "required": ["file_name"],
                    },
                    handler=_tool_identify_media_filename,
                ),
                AgentToolSpec(
                    name="run_monitor_organize_task",
                    category="organize",
                    category_label="整理与刮削",
                    label="执行监控整理（识别/重命名/归档）",
                    description="运行指定监控整理任务。dry_run=true 为只读预览（plan），dry_run=false 为真实重命名与移动归档（apply）。",
                    default_risk="medium",
                    required_permission=TASK_RUN,
                    parameters={
                        "type": "object",
                        "properties": {
                            "task_id": {"type": "integer", "description": "监控整理任务 ID"},
                            "dry_run": {"type": "boolean", "description": "true=仅预览计划（只读），false=真实应用整理", "default": True},
                        },
                        "required": ["task_id"],
                    },
                    handler=_tool_run_monitor_organize_task,
                    risk_resolver=lambda a: "read" if bool(a.get("dry_run", True)) else "medium",
                    summary_builder=lambda a: (
                        f"应用监控整理任务 #{a.get('task_id')}",
                        f"将对监控整理任务 #{a.get('task_id')} 执行真实重命名与移动归档（mode=apply）。",
                    ),
                ),
                AgentToolSpec(
                    name="preview_library_repair",
                    category="organize",
                    category_label="整理与刮削",
                    label="预览库内重命名与重整计划",
                    description="扫描指定网盘媒体库目录，按可选开关组合生成重命名/移动位置（可指定 target_dir）/定向重刮削预览计划（只读，返回 plan_id）。建议在 apply_library_repair 前先调用。",
                    default_risk="read",
                    required_permission=TASK_READ,
                    parameters={
                        "type": "object",
                        "properties": {
                            "root": {"type": "string", "default": "/媒体库", "description": "媒体库根目录"},
                            "scope": {"type": "string", "description": "可选子目录范围，如 /媒体库/电视剧/韩剧"},
                            "account_name": {"type": "string", "description": "网盘账号名，如 夸克 / 电信网盘"},
                            "include_variety": {"type": "boolean", "default": False, "description": "是否包含综艺目录（开启并同时 do_rename=true 时支持按发布时间顺序或槽位独立重命名，不折叠上下/加更）"},
                            "variety_mode": {
                                "type": "string",
                                "enum": ["auto", "date_seq", "slot", "keep_name"],
                                "default": "auto",
                                "description": "综艺改名模式：date_seq=按发布时间与期号顺序独立编集（SxxE01..E0N 保留日期/期号/分段/加更标签，推荐），slot=Emby 槽位编号，keep_name=仅移目录保留原文件名",
                            },
                            "variety_extra_policy": {
                                "type": "string",
                                "enum": ["same_season", "season00", "exclude"],
                                "description": "综艺先导片/加更/还有加更/超前彩蛋去向：same_season=同季顺序保留，season00=单独归入 Season 00，exclude=跳过不改名",
                            },
                            "do_rename": {"type": "boolean", "default": True, "description": "是否执行规范重命名"},
                            "do_move": {"type": "boolean", "default": True, "description": "是否执行移动位置"},
                            "target_dir": {"type": "string", "description": "可选自定义移动目标目录（开启 do_rename 且为剧集/综艺时会自动补全 Season XX 子目录）"},
                            "do_scrape": {"type": "boolean", "default": False, "description": "是否在执行阶段对该目录触发定向重刮削（NFO+海报）"},
                            "scrape_overwrite": {"type": "boolean", "default": True, "description": "定向重刮削时是否覆盖已有 NFO/海报"},
                            "max_items": {"type": "integer", "default": 100, "description": "最大扫描文件数"},
                        },
                    },
                    handler=_tool_preview_library_repair,
                ),
                AgentToolSpec(
                    name="apply_library_repair",
                    category="organize",
                    category_label="整理与刮削",
                    label="执行库内重命名与重整",
                    description="按 preview_library_repair 返回的 plan_id 执行网盘文件重命名/移动位置，并可选重建 STRM、定向重刮削（NFO+海报）与刷新 Emby/媒体库。",
                    default_risk="medium",
                    required_permission=TASK_WRITE,
                    parameters={
                        "type": "object",
                        "properties": {
                            "plan_id": {"type": "integer", "description": "preview_library_repair 返回的计划 ID"},
                            "root": {"type": "string", "default": "/媒体库"},
                            "account_name": {"type": "string", "description": "网盘账号名"},
                            "target_dir": {"type": "string", "description": "可选自定义移动目标目录（默认继承预览批次设置）"},
                            "cleanup_empty_dirs": {"type": "boolean", "default": False},
                            "refresh_strm": {"type": "boolean", "default": True},
                            "do_scrape": {"type": "boolean", "description": "是否定向重刮削受影响视频（默认继承预览批次设置）"},
                            "scrape_overwrite": {"type": "boolean", "description": "重刮削是否覆盖已有 NFO/海报"},
                            "download_images": {"type": "boolean", "default": True},
                            "refresh_emby": {"type": "boolean", "default": False},
                        },
                        "required": ["plan_id"],
                    },
                    handler=_tool_apply_library_repair,
                    summary_builder=lambda a: (
                        f"应用库内重整与定向重刮削（plan #{a.get('plan_id')}）",
                        f"将按预览批次 #{a.get('plan_id')} 对 {a.get('account_name') or '默认账号'} 的 {a.get('root') or '/媒体库'} 执行重命名/移动/定向重刮削。",
                    ),
                ),
                AgentToolSpec(
                    name="renumber_variety_library",
                    category="organize",
                    category_label="整理与刮削",
                    label="综艺存量库一键重编号",
                    description="按综艺发布时间/期号/版本对存量综艺重新编号（原生支持已有 SxxExx 或未带 SxxExx 的原始日期/期号散文件；支持 date_seq=按发布时间顺序独立编集、slot=Emby 槽位编号、sequential=历史连续重编），并支持 extra_policy 把加更/先导片/彩蛋归入 Season 00 或排除跳过。dry_run=true 为只读预览，dry_run=false 为真实网盘改名/移动。",
                    default_risk="medium",
                    required_permission=TASK_WRITE,
                    parameters={
                        "type": "object",
                        "properties": {
                            "root": {"type": "string", "default": "/媒体库", "description": "待重编号目录"},
                            "account_name": {"type": "string", "description": "可选网盘账号名"},
                            "strategy": {"type": "string", "enum": ["date_seq", "slot", "sequential"], "default": "slot", "description": "重编策略：date_seq=按发布时间顺序独立编集（兼容原始日期/期号散文件），slot=Emby 槽位编号，sequential=连续编号"},
                            "extra_policy": {
                                "type": "string",
                                "enum": ["same_season", "season00", "exclude"],
                                "default": "same_season",
                                "description": "加更/还有加更/先导片/超前彩蛋处理策略：same_season=同季保留，season00=归入 Season 00 特别篇，exclude=排除跳过不改名",
                            },
                            "extra_keywords": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "可选自定义加更/衍生版识别关键词（追加到内置词表）",
                            },
                            "title_override": {"type": "string", "description": "可选指定作品名（用于无 SxxExx 的原始综艺散文件，留空自动从目录名提取）"},
                            "season_override": {"type": "integer", "description": "可选指定季号（如 4 表示 S04；用于根目录不含 Season XX 的原始散文件）"},
                            "dry_run": {"type": "boolean", "default": True, "description": "true=只读预览，false=真实重命名/移动"},
                        },
                    },
                    handler=_tool_renumber_variety_library,
                    risk_resolver=lambda a: "read" if bool(a.get("dry_run", True)) else "medium",
                    summary_builder=lambda a: (
                        f"执行综艺库重编号：{a.get('root') or '/媒体库'}",
                        f"将对账号 {a.get('account_name') or '默认账号'} 目录 {a.get('root') or '/媒体库'} 按 strategy={a.get('strategy') or 'slot'} / extra_policy={a.get('extra_policy') or 'same_season'} 执行真实重编号。",
                    ),
                ),
                AgentToolSpec(
                    name="list_migrate_jobs",
                    category="strm_playback",
                    category_label="STRM 与 302 播放",
                    label="查看跨盘搬运任务",
                    description="查询最近跨盘搬运（如夸克→天翼）的任务列表、进度、字节数与报错（只读）。",
                    default_risk="read",
                    required_permission=TASK_READ,
                    parameters={
                        "type": "object",
                        "properties": {
                            "limit": {"type": "integer", "default": 10},
                        },
                    },
                    handler=_tool_list_migrate_jobs,
                ),
                AgentToolSpec(
                    name="migrate_library_work",
                    category="strm_playback",
                    category_label="STRM 与 302 播放",
                    label="跨盘搬运作品（如夸克→天翼）",
                    description="将已入库作品跨网盘流式搬运（默认 native 自研直传天翼并自动切 /dl2/189/）。dry_run=true 为只读预检，dry_run=false 为正式搬运；若 delete_src=true 视为高危必须确认。",
                    default_risk="medium",
                    required_permission=TASK_WRITE,
                    parameters={
                        "type": "object",
                        "properties": {
                            "work_path": {"type": "string", "description": "作品目录路径，如 /媒体库/电视剧/韩剧/冬季 (2026)"},
                            "src_account_name": {"type": "string", "description": "源账号名，如 夸克"},
                            "dst_account_name": {"type": "string", "description": "目标账号名，如 电信网盘"},
                            "conflict_policy": {"type": "string", "enum": ["skip", "overwrite"], "default": "skip"},
                            "switch_strm": {"type": "boolean", "default": True},
                            "delete_src": {"type": "boolean", "default": False, "description": "搬完后是否软删源盘（默认 false）"},
                            "dry_run": {"type": "boolean", "default": True, "description": "true=只读预检，false=正式提交搬运"},
                        },
                        "required": ["work_path", "src_account_name", "dst_account_name"],
                    },
                    handler=_tool_migrate_library_work,
                    risk_resolver=lambda a: (
                        "read"
                        if bool(a.get("dry_run", True))
                        else ("high" if bool(a.get("delete_src", False)) else "medium")
                    ),
                    summary_builder=lambda a: (
                        f"跨盘搬运：{a.get('work_path')}",
                        f"从「{a.get('src_account_name')}」搬运至「{a.get('dst_account_name')}」（冲突策略={a.get('conflict_policy') or 'skip'}，删除源盘={bool(a.get('delete_src', False))}）。",
                    ),
                ),
                AgentToolSpec(
                    name="delete_library_media",
                    category="system_drive",
                    category_label="系统与网盘运维",
                    label="安全删除媒体库作品或单集",
                    description="五层联动删除（网盘软删/回收站 → 刷缓存 → STRM prune → sidecar 清理 → Emby 刷新）。dry_run=true 为只读预览；dry_run=false 为高危操作，系统强制要求人工点确认！",
                    default_risk="high",
                    required_permission=TASK_WRITE,
                    parameters={
                        "type": "object",
                        "properties": {
                            "work_path": {"type": "string", "description": "作品目录路径（至少2级）或单集视频文件路径（至少3级）"},
                            "account_name": {"type": "string", "description": "网盘账号名"},
                            "dry_run": {"type": "boolean", "default": True, "description": "强烈建议先设为 true 预览影响范围"},
                            "permanent": {"type": "boolean", "default": False, "description": "是否永久真删（默认 false 走回收站/软删隔离区）"},
                        },
                        "required": ["work_path"],
                    },
                    handler=_tool_delete_library_media,
                    risk_resolver=lambda a: "read" if bool(a.get("dry_run", True)) else "high",
                    summary_builder=lambda a: (
                        f"{'永久删除' if a.get('permanent') else '安全删除'}：{a.get('work_path')}",
                        f"将对账号「{a.get('account_name') or '默认账号'}」路径 `{a.get('work_path')}` 执行五层联动删除（permanent={bool(a.get('permanent', False))}）。请核对无误后再批准！",
                    ),
                ),
    ]
