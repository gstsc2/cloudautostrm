"""进度卡只读取已获取的证据。空目录、网盘不可用和历史入库分别判断。"""
import json
import posixpath

from sqlalchemy import func, select

from app.models.drive_account import DriveAccount
from app.models.monitor_organize_run import MonitorOrganizePlanItem as Plan, MonitorOrganizeRun as Run
from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.services.task_savepath_snapshot import matching_snapshot, snapshot_segments


def _organized_tasks(db, tasks):
    by_work = {}
    for t in tasks:
        if t.account_name and t.tmdb_id and t.savepath and t.savepath != "/":
            by_work.setdefault((t.account_name, t.tmdb_id), []).append(t)
    if not by_work:
        return set()
    rows = db.execute(
        select(MonitorSource.account_name, MonitorSource.dir_path, Plan.tmdb_id, Plan.origin_path,
               Plan.target_dir, Plan.created_at, Plan.media_type)
        .select_from(Plan).join(Run, Run.id == Plan.run_id).join(MonitorSource, MonitorSource.id == Run.source_id)
        .where(MonitorSource.source_type == "account", MonitorSource.account_name.in_({k[0] for k in by_work}),
               Plan.tmdb_id.in_({k[1] for k in by_work}), Run.mode == "apply", Run.status.in_(["success", "partial"]),
               Plan.status == "applied", Plan.action == "move")
    )
    confirmed = set()
    for account, root, tmdb, origin, target, stamp, media in rows:
        path = posixpath.normpath(posixpath.join(root, origin))
        for t in by_work.get((account, tmdb), ()):
            prefix = posixpath.normpath(t.savepath) + "/"
            if (path.startswith(prefix) and target and not (target.rstrip("/") + "/").startswith(prefix)
                    and (not media or media == t.tmdb_media_type)
                    and stamp.replace(tzinfo=None) >= t.created_at.replace(tzinfo=None)):
                confirmed.add(t.id)
    return confirmed


def progress_cards(db, tasks, snapshots, library):
    if not tasks:
        return {}
    accounts = {a.id: a for a in db.execute(select(
        DriveAccount.id, DriveAccount.name, DriveAccount.enabled, DriveAccount.runtime_status, DriveAccount.probe_fail_count
    ))}
    failures = dict(db.execute(
        select(OperationLog.target_id, func.max(OperationLog.started_at))
        .where(OperationLog.module == "drama", OperationLog.action == "savepath_scan",
               OperationLog.status == "failed", OperationLog.target_id.in_([str(t.id) for t in tasks]))
        .group_by(OperationLog.target_id)
    ).all())
    organized = _organized_tasks(db, [t for t in tasks if t.task_uid in snapshots
                                       and snapshots[t.task_uid].file_count == 0])
    from app.services.drama_variety import segment_evidence
    cards = {}
    for task in tasks:
        snap = matching_snapshot(task, snapshots.get(task.task_uid))
        prog = library.get(task.id) or {}
        acc = accounts.get(snap.drive_account_id) if snap else None
        failed = failures.get(str(task.id))
        available = (snap and acc and acc.enabled and (not task.account_name or task.account_name == acc.name)
                     and (acc.probe_fail_count or 0) < 2 and (acc.runtime_status or "").strip().lower() not in {
                         "invalid", "expired", "inactive", "disabled", "error", "offline", "unauthorized",
                         "reauth_required", "auth_failed", "login_failed", "invalid_cookie", "cookie_expired", "failed", "frozen",
                     }
                     and (not failed or failed.replace(tzinfo=None) < snap.captured_at.replace(tzinfo=None)))
        try:
            files = json.loads(snap.files_json) if available else None
        except (TypeError, ValueError):
            files = None
        try:
            history = json.loads(task.transferred_history_json or "[]")
        except (ValueError, TypeError):
            history = []
        saved = [h for h in history if isinstance(h, dict) and h.get("saved_fid")] if isinstance(history, list) else []
        segments = prog.get("segment_evidence") or segment_evidence(
            (n, [task.savepath, h.get("relative_dir")]) for h in saved
            for n in (h.get("origin_name"), h.get("target_name")) if isinstance(n, str))
        usable = bool(prog.get("saved_episodes") or prog.get("saved_episode_numbers") or segments or saved)
        state, message = None, None
        if not isinstance(files, list) or len(files) != snap.file_count:
            state, message = "scan_unavailable", "转存目录扫描不可用，请检查网盘登录和目录权限"
        elif not files:
            if not usable:
                state, message = "never_transferred", "转存目录暂无文件"
            elif task.id in organized:
                state, message = "organized_cleared", "已整理入库，转存目录已清空"
            elif saved and not prog.get("saved_episodes"):
                state, message = "empty_with_library_progress", "转存目录暂无文件，已有成功转存记录"
            else:
                state, message = "empty_with_library_progress", "转存目录暂无文件，当前进度来自媒体库"
        cards[task.id] = dict(savepath_empty_state=state, savepath_message=message,
                              library_cached=usable, library_updated_at=prog.get("library_updated_at"),
                              segment_evidence=snapshot_segments(snap) if available else [],
                              library_segment_evidence=segments)
    return cards
