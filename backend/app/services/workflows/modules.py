"""工作流可执行模块注册表（9 个步骤模块：含追剧、同步、监控整理、刷缓存、CAS、STRM、NFO 刮削、刷媒体库、通知）。"""

from __future__ import annotations

import logging
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.media_post import ExternalMediaTarget
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.sync_task import SyncTask
from app.models.task import Task

logger = logging.getLogger(__name__)

ModuleHandler = Callable[[Session, dict[str, Any], dict[str, Any]], dict[str, Any]]

WORKFLOW_MODULES_META: list[dict[str, Any]] = [
    {
        "key": "drama_tasks",
        "label": "追剧任务",
        "description": "执行指定或全部启用的追剧转存任务（注意：追剧钩子触发的工作流禁止包含本步骤以防死循环）",
        "category": "transfer",
        "config_hints": [
            {"key": "task_ids", "label": "任务 ID 列表（留空跑全部启用追剧任务）"},
        ],
    },
    {
        "key": "sync_tasks",
        "label": "同步任务",
        "description": "执行指定或全部启用的网盘/本地同步任务",
        "category": "transfer",
        "config_hints": [
            {"key": "sync_task_ids", "label": "同步任务 ID 列表（留空跑全部启用任务）"},
        ],
    },
    {
        "key": "monitor_organize",
        "label": "监控整理",
        "description": "执行云盘/本地监控整理任务（支持仅生成计划 plan 或真实整理 apply，并把变更目录传给后续步骤）",
        "category": "media",
        "config_hints": [
            {"key": "task_ids", "label": "整理任务 ID 列表（留空跑全部启用任务）"},
            {"key": "mode", "label": "执行模式：apply（默认）或 plan"},
            {"key": "skip_post_actions", "label": "工作流接管后置动作（true 时跳过整理任务自带 STRM/NFO/刷库/通知，默认 false）"},
        ],
    },
    {
        "key": "refresh_cache",
        "label": "刷新目录缓存",
        "description": "触发指定或全部启用网盘账号的 lsdir 目录缓存刷新",
        "category": "drive",
        "config_hints": [
            {"key": "account_ids", "label": "网盘账号 ID 列表（留空刷全部启用账号）"},
            {"key": "savepath", "label": "限定刷新目录（默认 /）"},
        ],
    },
    {
        "key": "cas_generate",
        "label": "生成 CAS",
        "description": "调用 dl302 为指定或全部支持账号触发 CAS 任务生成",
        "category": "dl302",
        "config_hints": [
            {"key": "account_ids", "label": "网盘账号 ID 列表（留空处理全部支持账号）"},
        ],
    },
    {
        "key": "strm_generate",
        "label": "生成 STRM",
        "description": "触发 dl302 全量或按目录生成 STRM 文件",
        "category": "dl302",
        "config_hints": [
            {"key": "paths", "label": "限定目录列表（留空继承上游步骤变更目录）"},
        ],
    },
    {
        "key": "strm_scrape",
        "label": "STRM NFO 刮削",
        "description": "扫描 STRM 目录索引并补齐 NFO、演员表及海报/背景图",
        "category": "media",
        "config_hints": [
            {"key": "dir_prefix", "label": "限定子目录（留空全库）"},
            {"key": "mode", "label": "missing_only（仅补缺失，默认）或 overwrite"},
            {"key": "refresh_index_first", "label": "是否先扫盘刷新索引（默认 true）"},
            {"key": "download_images", "label": "是否下载海报/背景图（默认 true）"},
        ],
    },
    {
        "key": "media_refresh",
        "label": "刷新外部媒体库",
        "description": "刷新指定或全部启用的 Emby / Plex / 飞牛影视媒体库实例（自动承接上游变更目录）",
        "category": "media",
        "config_hints": [
            {"key": "target_ids", "label": "媒体库目标 ID 列表（留空刷全部启用目标）"},
            {"key": "paths", "label": "指定刷新路径列表（留空自动使用上游变更目录）"},
        ],
    },
    {
        "key": "notify",
        "label": "发送汇总通知",
        "description": "通过系统通知渠道发送本次工作流的执行摘要",
        "category": "notify",
        "config_hints": [
            {"key": "title", "label": "通知标题（默认：工作流执行通知）"},
        ],
    },
]

VALID_MODULE_KEYS = {item["key"] for item in WORKFLOW_MODULES_META}


def list_workflow_modules() -> list[dict[str, Any]]:
    return [dict(item) for item in WORKFLOW_MODULES_META]


def _int_list(raw: Any) -> list[int]:
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    for item in raw:
        try:
            v = int(item)
            if v > 0:
                out.append(v)
        except (TypeError, ValueError):
            continue
    return out


def _run_drama_tasks(db: Session, cfg: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    from app.extensions.runtime.task_executor import TaskExecutor

    ids = _int_list(cfg.get("task_ids"))
    stmt = select(Task).where(Task.task_type.in_(("drama", "generic")), Task.enabled.is_(True))
    if ids:
        stmt = stmt.where(Task.id.in_(ids))
    tasks = list(db.scalars(stmt.order_by(Task.id.asc())).all())
    if not tasks:
        return {"ok": True, "skipped": True, "message": "没有匹配的启用追剧任务"}

    ok_cnt = fail_cnt = new_file_tasks = 0
    for task in tasks:
        try:
            exe = TaskExecutor(db=None).run_task(task, defer_plugins=False, allow_drama_plugins=True)
            if getattr(exe, "status", "") in ("success", "skipped"):
                ok_cnt += 1
                if bool(getattr(exe, "_has_new_files", False)):
                    new_file_tasks += 1
                    ctx["has_new_files"] = True
            else:
                fail_cnt += 1
        except Exception as exc:
            fail_cnt += 1
            logger.warning("工作流追剧任务执行失败 task_id=%s err=%s", task.id, exc)
    return {
        "ok": fail_cnt == 0,
        "message": f"追剧任务完成：成功 {ok_cnt} / 失败 {fail_cnt}（有新文件 {new_file_tasks}）",
        "detail": {"total": len(tasks), "ok": ok_cnt, "failed": fail_cnt, "new_file_tasks": new_file_tasks},
    }


def _run_sync_tasks(db: Session, cfg: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    from app.extensions.runtime.sync_executor import SyncExecutor

    ids = _int_list(cfg.get("sync_task_ids"))
    stmt = select(SyncTask).where(SyncTask.enabled.is_(True))
    if ids:
        stmt = stmt.where(SyncTask.id.in_(ids))
    tasks = list(db.scalars(stmt.order_by(SyncTask.id.asc())).all())
    if not tasks:
        return {"ok": True, "skipped": True, "message": "没有匹配的启用同步任务"}

    ok_cnt = fail_cnt = 0
    for task in tasks:
        try:
            exe = SyncExecutor(db=None).run_sync_task(task)
            if getattr(exe, "status", "") == "success":
                ok_cnt += 1
            else:
                fail_cnt += 1
        except Exception as exc:
            fail_cnt += 1
            logger.warning("工作流同步任务执行失败 sync_task_id=%s err=%s", task.id, exc)
    return {
        "ok": fail_cnt == 0,
        "message": f"同步任务完成：成功 {ok_cnt} / 失败 {fail_cnt}",
        "detail": {"total": len(tasks), "ok": ok_cnt, "failed": fail_cnt},
    }


def _run_monitor_organize(db: Session, cfg: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    from app.services.monitor_organize import runner as org_runner

    ids = _int_list(cfg.get("task_ids"))
    mode = "dry_run" if str(cfg.get("mode") or "apply").strip().lower() in ("plan", "dry_run") else "apply"
    skip_post_actions = bool(cfg.get("skip_post_actions", False))
    stmt = select(MonitorOrganizeTask).where(MonitorOrganizeTask.enabled.is_(True))
    if ids:
        stmt = stmt.where(MonitorOrganizeTask.id.in_(ids))
    tasks = list(db.scalars(stmt.order_by(MonitorOrganizeTask.id.asc())).all())
    if not tasks:
        return {"ok": True, "skipped": True, "message": "没有匹配的启用监控整理任务"}

    ok_cnt = fail_cnt = 0
    changed_dirs: list[str] = list(ctx.get("changed_dirs") or [])
    organize_targets: list[dict[str, Any]] = list(ctx.get("organize_targets") or [])
    from app.models.monitor_source import MonitorSource

    for task in tasks:
        if org_runner.is_task_running(task.id, db=db):
            continue
        try:
            run = org_runner.run_task(
                db,
                task,
                mode=mode,
                trigger="workflow",
                skip_post_actions=skip_post_actions,
            )
            if run.status in ("success", "partial"):
                ok_cnt += 1
                task_rel_dirs: list[str] = []
                for item in getattr(run, "items", []) or []:
                    td = str(getattr(item, "target_dir", "") or "").strip()
                    if td and td not in changed_dirs:
                        changed_dirs.append(td)
                    if td and td not in task_rel_dirs:
                        task_rel_dirs.append(td.strip("/"))
                src = db.get(MonitorSource, task.source_id) if getattr(task, "source_id", None) else None
                if src is not None and str(getattr(src, "source_type", "account") or "account").lower() != "local":
                    acc_name = str(getattr(src, "account_name", "") or "").strip()
                    act = str(getattr(task, "action_type", None) or getattr(task, "action", None) or "move").strip().lower()
                    sp = (
                        str(getattr(src, "dir_path", "") or "/").strip()
                        if act == "rename"
                        else str(getattr(task, "target_root", "") or getattr(src, "dir_path", "") or "/").strip()
                    ) or "/"
                    if acc_name:
                        organize_targets.append(
                            {"account_name": acc_name, "savepath": sp, "relative_dirs": task_rel_dirs}
                        )
            else:
                fail_cnt += 1
        except Exception as exc:
            fail_cnt += 1
            logger.warning("工作流监控整理失败 task_id=%s err=%s", task.id, exc)
    ctx["changed_dirs"] = changed_dirs
    ctx["organize_targets"] = organize_targets
    return {
        "ok": fail_cnt == 0,
        "message": f"监控整理({mode})完成：成功 {ok_cnt} / 失败 {fail_cnt}" + ("（已跳过任务自带后置动作）" if skip_post_actions else ""),
        "detail": {
            "mode": mode,
            "skip_post_actions": skip_post_actions,
            "total": len(tasks),
            "ok": ok_cnt,
            "failed": fail_cnt,
            "changed_dirs": changed_dirs[:20],
        },
    }


def _run_refresh_cache(db: Session, cfg: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """R2-16 / R2-18 / R2-21: 同步执行定向 lsdir 缓存刷新（允许重扫静态子树），scanned_dirs==0 绝不假成功。"""
    # R2-21: 先提交当前事务，释放 SQLite 写锁，避免 refresh_drive_account_lsdir_paths 另开连接撞锁
    try:
        db.commit()
    except Exception:
        db.rollback()
    from app.services.drive_account_lsdir_scan import (
        extract_dl302_cache_base_path,
        extract_dl302_static_cache_base_path,
        refresh_drive_account_lsdir_paths,
    )

    ids = _int_list(cfg.get("account_ids"))
    raw_savepath = str(cfg.get("savepath") or "").strip()
    stmt = select(DriveAccount).where(DriveAccount.enabled.is_(True))
    if ids:
        stmt = stmt.where(DriveAccount.id.in_(ids))
    accounts = list(db.scalars(stmt.order_by(DriveAccount.id.asc())).all())
    if not accounts:
        return {"ok": True, "skipped": True, "message": "没有启用的网盘账号"}

    org_targets_by_name: dict[str, list[dict[str, Any]]] = {}
    for entry in ctx.get("organize_targets") or []:
        if isinstance(entry, dict) and entry.get("account_name"):
            org_targets_by_name.setdefault(str(entry["account_name"]).strip(), []).append(entry)

    ok_cnt = 0
    total_scanned_dirs = 0
    total_cached_items = 0
    errors: list[str] = []
    busy_accounts: list[tuple[int, str, int]] = []
    waited_busy_notes: list[str] = []
    per_account: list[dict[str, Any]] = []

    import os as _os
    from app.core.settings import get_settings as _get_settings
    from app.services import drive_account_lsdir_refresh_status as _refresh_status
    from app.services.drive_account_lsdir_scan import DriveAccountLsdirScanBusyError

    def _resolve_wait_limit(acc_id: int) -> tuple[float, int, bool]:
        st = _refresh_status.get_status(acc_id) or {}
        pending = max(0, int(st.get("pending_dirs") or 0))
        active = _refresh_status.has_active_refresh(acc_id)
        cfg_val = cfg.get("max_wait_seconds")
        if cfg_val is not None and str(cfg_val).strip() != "":
            try:
                return max(0.1, float(cfg_val)), pending, active
            except (TypeError, ValueError) as exc:
                logger.debug("忽略非法步骤 max_wait_seconds=%r: %s", cfg_val, exc)
        env_raw = _os.getenv("WORKFLOW_LSDIR_WAIT_MAX_SECONDS")
        if env_raw is not None and env_raw.strip() != "":
            try:
                return max(0.1, float(env_raw.strip())), pending, active
            except ValueError as exc:
                logger.debug("忽略非法环境变量 WORKFLOW_LSDIR_WAIT_MAX_SECONDS=%r: %s", env_raw, exc)
        setting_val = getattr(_get_settings(), "workflow_lsdir_wait_max_seconds", None)
        if setting_val is not None:
            return max(0.1, float(setting_val)), pending, active
        # R2-144: 默认对齐 600s 上限；扫描进行中且已知 pending_dirs 时按 max(180, pending_dirs*2) 且上限 600s 动态等待
        if pending > 0:
            return min(600.0, max(180.0, pending * 2.0)), pending, active
        return 600.0, pending, active

    for acc in accounts:
        acc_org_entries = org_targets_by_name.get(str(acc.name or "").strip()) or []
        rel_dirs: list[str] = []
        if raw_savepath and raw_savepath != "/":
            eff_savepath = raw_savepath
        elif acc_org_entries:
            eff_savepath = str(acc_org_entries[0].get("savepath") or "/").strip() or "/"
            for e in acc_org_entries:
                for rd in e.get("relative_dirs") or []:
                    rd_clean = str(rd or "").strip().strip("/")
                    if rd_clean and rd_clean not in rel_dirs:
                        rel_dirs.append(rd_clean)
        else:
            eff_savepath = (
                extract_dl302_cache_base_path(acc)
                or extract_dl302_static_cache_base_path(acc)
                or raw_savepath
                or "/"
            )
        wait_limit, pre_pending, was_active = _resolve_wait_limit(int(acc.id))
        try:
            stats = refresh_drive_account_lsdir_paths(
                int(acc.id),
                savepath=eff_savepath,
                relative_dir_paths=rel_dirs or None,
                source="workflow.refresh_cache",
                recursive_savepath=not bool(rel_dirs),
                allow_static_path_rescan=True,
                wait_if_busy=True,
                max_wait_seconds=wait_limit,
            )
            scanned_dirs = int(getattr(stats, "scanned_dirs", 0) or 0)
            cached_items = int(getattr(stats, "cached_items", 0) or 0)
            total_scanned_dirs += scanned_dirs
            total_cached_items += cached_items
            per_account.append(
                {
                    "account_id": int(acc.id),
                    "account_name": acc.name,
                    "savepath": eff_savepath,
                    "scanned_dirs": scanned_dirs,
                    "cached_items": cached_items,
                }
            )
            if scanned_dirs <= 0:
                errors.append(f"{acc.name}: 扫描目录数为 0（路径={eff_savepath}，请检查网盘目录是否存在或账号凭证/缓存配置）")
            else:
                ok_cnt += 1
                if was_active:
                    waited_busy_notes.append(f"account={int(acc.id)} pending_dirs={pre_pending}")
        except DriveAccountLsdirScanBusyError as busy_exc:
            logger.warning(
                "工作流刷新缓存遇扫描占用，降级 partial 继续后续步骤 account_id=%s pending_dirs=%s waited=%ss",
                acc.id,
                busy_exc.pending_dirs,
                busy_exc.waited,
            )
            busy_accounts.append((int(acc.id), str(acc.name or acc.id), int(busy_exc.pending_dirs)))
            per_account.append(
                {
                    "account_id": int(acc.id),
                    "account_name": acc.name,
                    "savepath": eff_savepath,
                    "status": "partial",
                    "pending_dirs": int(busy_exc.pending_dirs),
                    "waited": float(busy_exc.waited),
                }
            )
        except Exception as exc:
            logger.warning("工作流刷新缓存失败 account_id=%s err=%s", acc.id, exc)
            errors.append(f"{acc.name}: {exc}")

    # R2-144: 扫描锁等待超时降级为 partial，不掐断后续 STRM 步骤
    if busy_accounts and not errors:
        busy_desc = "、".join(f"account={aid} pending_dirs={pdirs}" for aid, _aname, pdirs in busy_accounts)
        msg = f"缓存刷新跳过（扫描进行中：{busy_desc}），STRM 使用现有缓存"
        return {
            "ok": True,
            "partial": True,
            "status": "partial",
            "message": msg,
            "detail": {
                "total": len(accounts),
                "ok": ok_cnt,
                "partial": len(busy_accounts),
                "scanned_dirs": total_scanned_dirs,
                "cached_items": total_cached_items,
                "accounts": per_account,
                "busy": [{"account_id": aid, "account_name": aname, "pending_dirs": pdirs} for aid, aname, pdirs in busy_accounts],
                "errors": [],
            },
        }

    all_ok = (len(errors) == 0) and (total_scanned_dirs > 0)
    if all_ok:
        wait_suffix = f"（等待扫描进行中完成：{'、'.join(waited_busy_notes)}）" if waited_busy_notes else ""
        msg = f"缓存刷新完成：{ok_cnt}/{len(accounts)} 个账号，扫描 {total_scanned_dirs} 目录 / {total_cached_items} 项{wait_suffix}"
    else:
        msg = f"缓存刷新未完成：{ok_cnt}/{len(accounts)} 个账号成功，扫描 {total_scanned_dirs} 目录；错误：{'；'.join(errors[:3])}"
    return {
        "ok": all_ok,
        "message": msg,
        "detail": {
            "total": len(accounts),
            "ok": ok_cnt,
            "scanned_dirs": total_scanned_dirs,
            "cached_items": total_cached_items,
            "accounts": per_account,
            "errors": errors[:5],
        },
    }


def _run_cas_generate(db: Session, cfg: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    from app.services import dl302_cas

    ids = _int_list(cfg.get("account_ids"))
    stmt = select(DriveAccount).where(
        DriveAccount.enabled.is_(True),
        DriveAccount.drive_type.in_(["115", "123pan", "aliyun", "cloud139", "cloud189", "quark", "uc", "guangya"]),
    )
    if ids:
        stmt = stmt.where(DriveAccount.id.in_(ids))
    accounts = list(db.scalars(stmt.order_by(DriveAccount.id.asc())).all())
    if not accounts:
        return {"ok": True, "skipped": True, "message": "没有支持 CAS 生成的启用账号"}

    ok_cnt = fail_cnt = 0
    errors: list[str] = []
    fast_compute = bool(cfg.get("fast_compute", False))
    for acc in accounts:
        try:
            dl302_cas.submit_dl302_cas_task(int(acc.id), db, fast_compute=fast_compute)
            ok_cnt += 1
        except Exception as exc:
            fail_cnt += 1
            errors.append(f"{acc.name}: {exc}")
    return {
        "ok": fail_cnt == 0,
        "message": f"CAS 生成触发完成：成功 {ok_cnt} / 失败 {fail_cnt}",
        "detail": {"ok": ok_cnt, "failed": fail_cnt, "errors": errors[:5]},
    }


def _run_strm_generate(db: Session, cfg: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """R2-17 / R2-21: 调用 media_post.strm.generate_strm 生成 STRM，并透传日志与失败/缓存陈旧原因。"""
    try:
        db.commit()
    except Exception:
        db.rollback()
    from app.services.media_post import strm as strm_service

    log_lines: list[str] = []
    res = strm_service.generate_strm(db, log_lines)
    ok = bool(res.get("ok", False))
    msg = str(res.get("message") or ("STRM 生成完成" if ok else "STRM 生成失败"))
    if log_lines and not msg:
        msg = log_lines[-1]
    return {
        "ok": ok,
        "message": msg,
        "detail": {**res, "logs": log_lines},
    }


def _run_strm_scrape(db: Session, cfg: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    from app.services.strm_scrape import scraper

    if bool(cfg.get("refresh_index_first", True)):
        scraper.refresh_index(db)
    mode = "overwrite" if str(cfg.get("mode") or "missing_only").strip().lower() == "overwrite" else "missing_only"
    res = scraper.scrape_items(
        db,
        dir_prefix=str(cfg.get("dir_prefix") or "").strip() or None,
        mode=mode,
        download_images=bool(cfg.get("download_images", True)),
        download_episode_thumbs=bool(cfg.get("download_episode_thumbs", False)),
    )
    return {
        "ok": bool(res.get("ok", True)),
        "message": str(res.get("message") or "STRM 刮削完成"),
        "detail": res,
    }


def _run_media_refresh(db: Session, cfg: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    from app.services.media_post import refresh as refresh_service

    target_ids = _int_list(cfg.get("target_ids"))
    paths = cfg.get("paths") if isinstance(cfg.get("paths"), list) else (ctx.get("changed_dirs") or [])
    if target_ids:
        targets = list(
            db.scalars(
                select(ExternalMediaTarget).where(
                    ExternalMediaTarget.id.in_(target_ids),
                    ExternalMediaTarget.enabled.is_(True),
                )
            ).all()
        )
        ok_cnt = fail_cnt = 0
        for t in targets:
            out = refresh_service.refresh_target(db, t, paths=paths or None, trigger="workflow")
            if out.get("ok"):
                ok_cnt += 1
            else:
                fail_cnt += 1
        return {
            "ok": fail_cnt == 0,
            "message": f"媒体库刷新完成：成功 {ok_cnt} / 失败 {fail_cnt}",
            "detail": {"total": len(targets), "ok": ok_cnt, "failed": fail_cnt},
        }

    log_lines: list[str] = []
    res = refresh_service.refresh_all_enabled(db, paths=paths or None, trigger="workflow", log=log_lines)
    return {
        "ok": bool(res.get("ok", True)),
        "message": str(res.get("message") or "媒体库刷新完成"),
        "detail": res,
    }


def _run_notify(db: Session, cfg: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    from app.services.notifications.sender import send_runtime

    title = str(cfg.get("title") or f"工作流通知：{ctx.get('workflow_name') or ''}").strip()
    lines = [
        f"工作流：{ctx.get('workflow_name') or '-'}",
        f"触发方式：{ctx.get('trigger_source') or 'manual'}",
    ]
    for step_summary in ctx.get("step_summaries") or []:
        lines.append(f"- {step_summary}")
    content = "\n".join(lines)
    results = send_runtime(db, title, content)
    sent_channels = [r for r in results if isinstance(r, dict) and r.get("error") != "not_configured" and r.get("error") != "disabled"]
    if not sent_channels:
        return {
            "ok": True,
            "skipped": True,
            "message": "未配置任何已启用的通知渠道，已跳过发送",
            "detail": {"title": title, "sent": 0, "failed": 0, "results": []},
        }
    ok_cnt = sum(1 for r in sent_channels if r.get("ok"))
    fail_cnt = len(sent_channels) - ok_cnt
    return {
        "ok": ok_cnt > 0,
        "message": f"工作流通知完成：成功 {ok_cnt} / 失败 {fail_cnt}",
        "detail": {"title": title, "sent": ok_cnt, "failed": fail_cnt, "results": sent_channels[:20]},
    }


MODULE_HANDLERS: dict[str, ModuleHandler] = {
    "drama_tasks": _run_drama_tasks,
    "sync_tasks": _run_sync_tasks,
    "monitor_organize": _run_monitor_organize,
    "refresh_cache": _run_refresh_cache,
    "cas_generate": _run_cas_generate,
    "strm_generate": _run_strm_generate,
    "strm_scrape": _run_strm_scrape,
    "media_refresh": _run_media_refresh,
    "notify": _run_notify,
}
