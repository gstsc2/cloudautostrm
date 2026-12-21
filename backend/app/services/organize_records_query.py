"""v3.3.1 (WP-B.3 / P1-1 / P1-4 / ROI-3): 整理记录纯只读 SQL 分面聚合、精确分页与整部作品全集查询。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fnmatch
import re
from typing import Any, Iterable

from sqlalchemy import String, case, cast, delete, func, literal, or_, select, union_all
from sqlalchemy.orm import Session

from app.core.path_utils import escape_like
from app.models.drive_account import DriveAccount
from app.models.execution_logs_v2 import TaskExecutionFile
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.services.monitor_organize import identify

_LOCAL_SOURCE_TYPES = {"local"}
_SUCCESS_STATUSES = ("applied", "transferred", "success", "done")
_NEEDS_CONFIRM_STATUSES = ("needs_confirm", "pending")
_FAILED_STATUSES = ("failed", "error")
_IGNORABLE_STATUSES = ("needs_confirm", "pending", "failed", "error")
_RESOLVED_FILE_RECORD_STATUSES = ("applied", "skipped")


def _active_monitor_plan_item_cond() -> Any:
    """过滤已被后续入库/跳过核销的陈旧历史 needs_confirm/pending 行，以及已入库文件的陈旧 failed 行（保留 file_record_id 为 NULL 的孤立行）。"""
    item_st = func.lower(func.coalesce(MonitorOrganizePlanItem.status, ""))
    rec_st = func.lower(func.coalesce(MonitorFileRecord.status, ""))
    stale_confirm = item_st.in_(_NEEDS_CONFIRM_STATUSES) & rec_st.in_(_RESOLVED_FILE_RECORD_STATUSES)
    stale_failed = item_st.in_(_FAILED_STATUSES) & (rec_st == "applied")
    return ~(stale_confirm | stale_failed)


def resolve_superseded_failed_items(
    db: Session,
    *,
    run_id: int | None = None,
    source_id: int | None = None,
    items: Iterable[Any] = (),
    resolved_fids: Iterable[str] = (),
    resolved_origin_paths: Iterable[str] = (),
    resolved_target_paths: Iterable[str] = (),
    exclude_item_ids: Iterable[int] = (),
) -> int:
    """同路径 / 同 fid 后续整理成功（或目标已存在）时，自动将更早的旧 failed/error 记录归档降级为 resolved。

    仅修改数据库历史状态红点，绝不触碰网盘文件、本地文件或 STRM。
    """
    rec_ids: set[int] = set()
    fids: set[str] = {str(f).strip() for f in resolved_fids if str(f or "").strip()}
    origin_paths: set[str] = set()
    for p in resolved_origin_paths:
        raw = str(p or "").strip()
        if raw:
            origin_paths.add(raw)
            norm = _norm_path(raw)
            if norm:
                origin_paths.add(norm)
    target_paths: set[str] = set()
    for p in resolved_target_paths:
        raw = str(p or "").strip()
        if raw:
            target_paths.add(raw)
            norm = _norm_path(raw)
            if norm:
                target_paths.add(norm)
    excluded: set[int] = {int(i) for i in exclude_item_ids if i is not None and int(i) > 0}

    for it in items:
        st = str(getattr(it, "status", "") or "").strip().lower()
        reason_text = str(getattr(it, "reason", "") or "")
        is_target_exists_skip = st == "skipped" and ("已存在" in reason_text or "目标" in reason_text and "存在" in reason_text)
        if st not in ("applied", "transferred", "success", "done", "redundant") and not is_target_exists_skip:
            continue
        it_id = getattr(it, "id", None)
        if it_id is not None and int(it_id) > 0:
            excluded.add(int(it_id))
        rid = getattr(it, "file_record_id", None)
        if rid is not None:
            rec_ids.add(int(rid))
        fid = str(getattr(it, "fid", "") or "").strip()
        if fid:
            fids.add(fid)
        op = str(getattr(it, "origin_path", "") or "").strip()
        if op:
            origin_paths.add(op)
            norm_op = _norm_path(op)
            if norm_op:
                origin_paths.add(norm_op)
        td = str(getattr(it, "target_dir", "") or "").strip()
        tn = str(getattr(it, "target_name", "") or "").strip()
        if td and tn:
            joined = _join_path(td, tn)
            if joined:
                target_paths.add(joined)

    match_conds: list[Any] = []
    if rec_ids:
        match_conds.append(MonitorOrganizePlanItem.file_record_id.in_(rec_ids))
    if fids:
        match_conds.append(MonitorOrganizePlanItem.fid.in_(fids))
    if origin_paths:
        match_conds.append(MonitorOrganizePlanItem.origin_path.in_(origin_paths))
    if target_paths:
        match_conds.append(MonitorOrganizePlanItem.origin_path.in_(target_paths))
    if not match_conds:
        return 0

    where_conds: list[Any] = [
        func.lower(func.coalesce(MonitorOrganizePlanItem.status, "")).in_(_FAILED_STATUSES),
        or_(*match_conds),
    ]
    if run_id and int(run_id) > 0:
        if source_id and int(source_id) > 0:
            prev_run_ids_subq = (
                select(MonitorOrganizeRun.id)
                .where(MonitorOrganizeRun.source_id == int(source_id), MonitorOrganizeRun.id < int(run_id))
            )
            where_conds.append(MonitorOrganizePlanItem.run_id.in_(prev_run_ids_subq))
        else:
            where_conds.append(MonitorOrganizePlanItem.run_id < int(run_id))
    elif source_id and int(source_id) > 0:
        src_run_ids_subq = select(MonitorOrganizeRun.id).where(MonitorOrganizeRun.source_id == int(source_id))
        where_conds.append(MonitorOrganizePlanItem.run_id.in_(src_run_ids_subq))
    if excluded:
        where_conds.append(MonitorOrganizePlanItem.id.notin_(excluded))

    stale_rows = db.execute(select(MonitorOrganizePlanItem).where(*where_conds)).scalars().all()
    changed = 0
    for row in stale_rows:
        old_err = str(row.error or row.reason or "").strip()
        row.status = "resolved"
        row.error = None
        row.reason = f"后续整理已成功，旧失败记录已自动归档（原说明：{old_err[:240]}）" if old_err else "后续整理已成功，旧失败记录已自动归档"
        changed += 1
    if changed:
        db.flush()
    return changed


def ignore_organize_records(db: Session, *, record_ids: list[str]) -> dict[str, Any]:
    """将失败或待确认的整理记录标记为已忽略（仅消除异常红点，绝不触碰任何网盘文件、本地文件或 STRM）。"""
    mon_ids: list[int] = []
    dr_ids: list[int] = []
    seen: set[str] = set()
    for raw in record_ids or []:
        rid = str(raw or "").strip()
        if not rid or rid in seen:
            continue
        seen.add(rid)
        if rid.startswith("plan:") and rid[5:].isdigit():
            mon_ids.append(int(rid[5:]))
        elif rid.startswith("drama:") and rid[6:].isdigit():
            dr_ids.append(int(rid[6:]))

    if not mon_ids and not dr_ids:
        return {"ok": True, "ignored": 0, "skipped": 0}

    ignored = 0
    skipped = 0
    touched_file_record_ids: set[int] = set()

    if mon_ids:
        rows = db.execute(select(MonitorOrganizePlanItem).where(MonitorOrganizePlanItem.id.in_(mon_ids))).scalars().all()
        for row in rows:
            st = str(row.status or "").strip().lower()
            if st not in _IGNORABLE_STATUSES:
                skipped += 1
                continue
            old_note = str(row.error or row.reason or "").strip()
            row.status = "ignored"
            row.error = None
            row.reason = f"已手动忽略（原说明：{old_note[:240]}）" if old_note else "已手动忽略"
            ignored += 1
            if row.file_record_id is not None:
                touched_file_record_ids.add(int(row.file_record_id))

    if touched_file_record_ids:
        f_rows = db.execute(
            select(MonitorFileRecord).where(MonitorFileRecord.id.in_(touched_file_record_ids))
        ).scalars().all()
        for frec in f_rows:
            if str(frec.status or "").strip().lower() in _IGNORABLE_STATUSES:
                frec.status = "skipped"
                frec.last_error = None

    if dr_ids:
        d_rows = db.execute(select(TaskExecutionFile).where(TaskExecutionFile.id.in_(dr_ids))).scalars().all()
        for drow in d_rows:
            st = str(drow.status or "").strip().lower()
            if st not in _IGNORABLE_STATUSES:
                skipped += 1
                continue
            old_note = str(drow.reason or "").strip()
            drow.status = "ignored"
            drow.reason = f"已手动忽略（原说明：{old_note[:240]}）" if old_note else "已手动忽略"
            ignored += 1

    if ignored:
        db.flush()
    return {"ok": True, "ignored": ignored, "skipped": skipped}


def retire_superseded_needs_confirm_items(
    db: Session,
    *,
    run_id: int,
    source_id: int | None,
    items: Iterable[Any],
) -> int:
    """当同一文件在新一轮再次标为 needs_confirm，或已成功 applied/redundant/skipped 时，
    自动核销删除该监控源更早轮次中的旧 needs_confirm/pending 行，杜绝 1 个文件攒出几十条待确认与体积虚胖。
    """
    if not run_id or not source_id:
        return 0
    rec_ids: set[int] = set()
    fids: set[str] = set()
    for it in items:
        st = str(getattr(it, "status", "") or "").strip().lower()
        if st not in ("needs_confirm", "applied", "redundant", "skipped"):
            continue
        rid = getattr(it, "file_record_id", None)
        if rid is not None:
            rec_ids.add(int(rid))
        fid = str(getattr(it, "fid", "") or "").strip()
        if fid:
            fids.add(fid)
    if not rec_ids and not fids:
        return 0
    prev_run_ids_subq = (
        select(MonitorOrganizeRun.id)
        .where(MonitorOrganizeRun.source_id == int(source_id), MonitorOrganizeRun.id < int(run_id))
    )
    match_conds: list[Any] = []
    if rec_ids:
        match_conds.append(MonitorOrganizePlanItem.file_record_id.in_(rec_ids))
    if fids:
        match_conds.append(MonitorOrganizePlanItem.fid.in_(fids))
    stmt = (
        delete(MonitorOrganizePlanItem)
        .where(
            MonitorOrganizePlanItem.run_id.in_(prev_run_ids_subq),
            func.lower(func.coalesce(MonitorOrganizePlanItem.status, "")).in_(_NEEDS_CONFIRM_STATUSES),
            or_(*match_conds),
        )
    )
    res = db.execute(stmt)
    return int(res.rowcount or 0)


def count_organize_needs_confirm(db: Session) -> int:
    """与 `/organize/records?status=needs_confirm` 100% 同源的全表 SQL 聚合计数。"""
    mon_st = func.lower(func.coalesce(MonitorOrganizePlanItem.status, ""))
    dr_st = func.lower(func.coalesce(TaskExecutionFile.status, ""))
    mon_cnt = int(
        db.execute(
            select(func.count(MonitorOrganizePlanItem.id))
            .select_from(MonitorOrganizePlanItem)
            .outerjoin(MonitorFileRecord, MonitorOrganizePlanItem.file_record_id == MonitorFileRecord.id)
            .where(mon_st.in_(_NEEDS_CONFIRM_STATUSES), _active_monitor_plan_item_cond())
        ).scalar()
        or 0
    )
    dr_cnt = int(
        db.execute(
            select(func.count(TaskExecutionFile.id)).where(dr_st.in_(_NEEDS_CONFIRM_STATUSES))
        ).scalar()
        or 0
    )
    return mon_cnt + dr_cnt

DRIVE_TYPE_LABELS: dict[str, str] = {
    "quark": "夸克网盘",
    "115": "115网盘",
    "cloud189": "天翼云盘",
    "cloud139": "移动云盘",
    "baidu": "百度网盘",
    "aliyun": "阿里云盘",
    "uc": "UC网盘",
    "123pan": "123云盘",
    "xunlei": "迅雷云盘",
    "guangya": "光鸭云盘",
    "local": "本地目录",
}


def _shanghai_today_utc_naive() -> datetime:
    now_utc = datetime.now(timezone.utc)
    shanghai_midnight = (now_utc + timedelta(hours=8)).replace(hour=0, minute=0, second=0, microsecond=0)
    return (shanghai_midnight - timedelta(hours=8)).replace(tzinfo=None)


def _format_storage_label(is_local: bool, account_name: str, drive_type: str) -> str:
    if is_local:
        return "本地目录"
    if account_name.strip():
        return account_name.strip()
    dt = str(drive_type or "").strip().lower()
    return DRIVE_TYPE_LABELS.get(dt, dt if (dt and dt != "cloud") else "云盘")


def _to_utc_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    utc = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return utc.isoformat(timespec="seconds").replace("+00:00", "Z")


def _norm_path(path: str | None) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    if not text:
        return ""
    if not text.startswith("/") and not re.match(r"^[A-Za-z]:/", text):
        text = "/" + text
    return text.rstrip("/") or "/"


def _join_path(*parts: str | None) -> str:
    cleaned = [str(p or "").strip().replace("\\", "/").strip("/") for p in parts if str(p or "").strip()]
    if not cleaned:
        return ""
    raw = str(parts[0] or "").strip().replace("\\", "/")
    prefix = "" if re.match(r"^[A-Za-z]:/", raw) else "/"
    return prefix + "/".join(cleaned)


def _normalize_status_bucket(raw_status: str) -> str:
    st = str(raw_status or "").strip().lower()
    if st in _SUCCESS_STATUSES:
        return "success"
    if st in ("needs_confirm", "pending"):
        return "needs_confirm"
    if st in ("failed", "error"):
        return "failed"
    return "skipped"


def derive_identify_source(
    identify_stage: str | None,
    reason: str | None,
    *,
    is_override: bool = False,
    tmdb_id: int | None = None,
    error: str | None = None,
) -> str:
    stage = str(identify_stage or "").strip().lower()
    rsn = "\n".join(part for part in (str(reason or "").strip(), str(error or "").strip()) if part)
    if is_override:
        return "manual"
    if stage in ("lineage", "fingerprint"):
        return stage
    if stage == "ai" or "AI 命中" in rsn or "AI 兜底识别" in rsn:
        return "ai_hit"
    if "AI 未给出可信结果" in rsn or "AI 置信度不足" in rsn:
        return "ai_miss"
    if stage == "tmdb" or (tmdb_id is not None and int(tmdb_id) > 0 and stage in ("", "none")):
        return "tmdb"
    return "rule"


def _wildcard_to_sql_like(raw_q: str) -> str:
    escaped = escape_like(raw_q.strip().lower())
    pattern = escaped.replace("*", "%").replace("?", "_")
    return pattern if ("*" in raw_q or "?" in raw_q) else f"%{pattern}%"


def _today_success_count(created_at: Any, status: Any, today_utc: datetime) -> Any:
    today = (created_at >= today_utc) & (created_at < today_utc + timedelta(days=1))
    return func.count(case((today & status.in_(_SUCCESS_STATUSES), 1))).label("today_success")


def _query_global_facets(db: Session, today_utc: datetime) -> tuple[dict[str, int], list[str]]:
    """2 条轻量 SQL 聚合全局未过滤分面 `counts` 与 `accounts`（不随当前筛选坍缩）。"""
    mon_ai_hit = (
        (func.lower(func.coalesce(MonitorOrganizePlanItem.identify_stage, "")) == "ai")
        | func.coalesce(MonitorOrganizePlanItem.reason, "").like("%AI 命中%")
        | func.coalesce(MonitorOrganizePlanItem.reason, "").like("%AI 兜底识别%")
    )
    mon_ai_miss = (
        func.coalesce(MonitorOrganizePlanItem.reason, "").like("%AI 未给出可信结果%")
        | func.coalesce(MonitorOrganizePlanItem.reason, "").like("%AI 置信度不足%")
        | func.coalesce(MonitorOrganizePlanItem.error, "").like("%AI 未给出可信结果%")
        | func.coalesce(MonitorOrganizePlanItem.error, "").like("%AI 置信度不足%")
    )
    mon_is_local = func.lower(func.coalesce(MonitorSource.source_type, "account")) == "local"
    mon_st = func.lower(func.trim(func.coalesce(MonitorOrganizePlanItem.status, "")))
    mon_row = db.execute(
        select(
            func.count(MonitorOrganizePlanItem.id),
            func.coalesce(func.sum(case((mon_is_local, 0), else_=1)), 0),
            func.coalesce(func.sum(case((mon_is_local, 1), else_=0)), 0),
            func.coalesce(func.sum(case((mon_st.in_(("needs_confirm", "pending")), 1), else_=0)), 0),
            func.coalesce(func.sum(case((mon_st.in_(("failed", "error")), 1), else_=0)), 0),
            func.coalesce(func.sum(case((mon_st.not_in(_SUCCESS_STATUSES + _IGNORABLE_STATUSES), 1), else_=0)), 0),
            func.coalesce(func.sum(case((MonitorOrganizePlanItem.created_at >= today_utc, 1), else_=0)), 0),
            func.coalesce(func.sum(case((MonitorOrganizePlanItem.is_override.is_(False) & mon_ai_hit, 1), else_=0)), 0),
            func.coalesce(func.sum(case((MonitorOrganizePlanItem.is_override.is_(False) & (~mon_ai_hit) & mon_ai_miss, 1), else_=0)), 0),
            _today_success_count(MonitorOrganizePlanItem.created_at, mon_st, today_utc),
        )
        .select_from(MonitorOrganizePlanItem)
        .outerjoin(MonitorFileRecord, MonitorOrganizePlanItem.file_record_id == MonitorFileRecord.id)
        .outerjoin(MonitorOrganizeRun, MonitorOrganizePlanItem.run_id == MonitorOrganizeRun.id)
        .outerjoin(MonitorOrganizeTask, MonitorOrganizeRun.task_id == MonitorOrganizeTask.id)
        .outerjoin(MonitorSource, func.coalesce(MonitorOrganizeTask.source_id, MonitorOrganizeRun.source_id) == MonitorSource.id)
        .where(_active_monitor_plan_item_cond())
    ).one()

    dr_st = func.lower(func.trim(func.coalesce(TaskExecutionFile.status, "")))
    dr_row = db.execute(
        select(
            func.count(TaskExecutionFile.id),
            func.coalesce(func.sum(case((dr_st.in_(("needs_confirm", "pending")), 1), else_=0)), 0),
            func.coalesce(func.sum(case((dr_st.in_(("failed", "error")), 1), else_=0)), 0),
            func.coalesce(func.sum(case((dr_st.not_in(_SUCCESS_STATUSES + _IGNORABLE_STATUSES), 1), else_=0)), 0),
            func.coalesce(func.sum(case((TaskExecutionFile.created_at >= today_utc, 1), else_=0)), 0),
            _today_success_count(TaskExecutionFile.created_at, dr_st, today_utc),
        ).select_from(TaskExecutionFile)
    ).one()

    ai_hit_total = int(mon_row[7] or 0)
    ai_miss_total = int(mon_row[8] or 0)
    counts = {
        "all": int(mon_row[0] or 0) + int(dr_row[0] or 0),
        "cloud": int(mon_row[1] or 0) + int(dr_row[0] or 0),
        "local": int(mon_row[2] or 0),
        "needs_confirm": int(mon_row[3] or 0) + int(dr_row[1] or 0),
        "failed": int(mon_row[4] or 0) + int(dr_row[2] or 0),
        "skipped": int(mon_row[5] or 0) + int(dr_row[3] or 0),
        "today": int(mon_row[6] or 0) + int(dr_row[4] or 0),
        "today_success": int(mon_row.today_success) + int(dr_row.today_success),
        "ai_fallback": ai_hit_total + ai_miss_total,
        "ai_hit": ai_hit_total,
        "ai_miss": ai_miss_total,
    }
    mon_accs = db.execute(
        select(MonitorSource.account_name).where(MonitorSource.source_type != "local", MonitorSource.account_name != "").distinct()
    ).scalars().all()
    dr_accs = db.execute(
        select(Task.account_name).join(TaskExecutionFile, TaskExecutionFile.task_id == Task.id).where(Task.account_name != "").distinct()
    ).scalars().all()
    accounts = sorted({str(a).strip() for a in (*mon_accs, *dr_accs) if str(a or "").strip()})
    return counts, accounts


def _build_monitor_filter_conds(*, storage: str, account_name: str, status: str, identify_source: str, q: str, today_utc: datetime) -> list[Any]:
    conds: list[Any] = []
    is_local_col = func.lower(func.coalesce(MonitorSource.source_type, "account")) == "local"
    if storage == "local":
        conds.append(is_local_col)
    elif storage == "cloud":
        conds.append(~is_local_col)
    if account_name:
        conds.append((~is_local_col) & (MonitorSource.account_name == account_name))
    st_col = func.lower(func.trim(func.coalesce(MonitorOrganizePlanItem.status, "")))
    if status == "today":
        conds.append(MonitorOrganizePlanItem.created_at >= today_utc)
    elif status == "success":
        conds.append(st_col.in_(_SUCCESS_STATUSES))
    elif status == "needs_confirm":
        conds.append(st_col.in_(("needs_confirm", "pending")))
    elif status == "failed":
        conds.append(st_col.in_(("failed", "error")))
    elif status == "skipped":
        conds.append(st_col.not_in(_SUCCESS_STATUSES + _IGNORABLE_STATUSES))
    ai_hit_expr = (
        (func.lower(func.coalesce(MonitorOrganizePlanItem.identify_stage, "")) == "ai")
        | func.coalesce(MonitorOrganizePlanItem.reason, "").like("%AI 命中%")
        | func.coalesce(MonitorOrganizePlanItem.reason, "").like("%AI 兜底识别%")
    )
    ai_miss_expr = (
        func.coalesce(MonitorOrganizePlanItem.reason, "").like("%AI 未给出可信结果%")
        | func.coalesce(MonitorOrganizePlanItem.reason, "").like("%AI 置信度不足%")
        | func.coalesce(MonitorOrganizePlanItem.error, "").like("%AI 未给出可信结果%")
        | func.coalesce(MonitorOrganizePlanItem.error, "").like("%AI 置信度不足%")
    )
    if identify_source == "manual":
        conds.append(MonitorOrganizePlanItem.is_override.is_(True))
    elif identify_source in ("lineage", "fingerprint"):
        conds.append(MonitorOrganizePlanItem.is_override.is_(False) & (MonitorOrganizePlanItem.identify_stage == identify_source))
    elif identify_source == "ai":
        conds.append(MonitorOrganizePlanItem.is_override.is_(False) & (ai_hit_expr | ai_miss_expr))
    elif identify_source == "ai_hit":
        conds.append(MonitorOrganizePlanItem.is_override.is_(False) & ai_hit_expr)
    elif identify_source == "ai_miss":
        conds.append(MonitorOrganizePlanItem.is_override.is_(False) & (~ai_hit_expr) & ai_miss_expr)
    elif identify_source == "tmdb":
        stage_low = func.lower(func.coalesce(MonitorOrganizePlanItem.identify_stage, ""))
        conds.append(
            MonitorOrganizePlanItem.is_override.is_(False) & (~ai_hit_expr) & (~ai_miss_expr)
            & ((stage_low == "tmdb") | ((MonitorOrganizePlanItem.tmdb_id > 0) & stage_low.in_(("", "none"))))
        )
    elif identify_source == "rule":
        stage_low = func.lower(func.coalesce(MonitorOrganizePlanItem.identify_stage, ""))
        conds.append(
            MonitorOrganizePlanItem.is_override.is_(False) & (~ai_hit_expr) & (~ai_miss_expr)
            & stage_low.notin_(("tmdb", "lineage", "fingerprint")) & (~((MonitorOrganizePlanItem.tmdb_id > 0) & stage_low.in_(("", "none"))))
        )
    if q.strip():
        pat = _wildcard_to_sql_like(q)
        conds.append(
            or_(
                func.lower(func.coalesce(MonitorOrganizePlanItem.title, "")).like(pat, escape="\\"),
                func.lower(func.coalesce(MonitorOrganizePlanItem.origin_name, "")).like(pat, escape="\\"),
                func.lower(func.coalesce(MonitorOrganizePlanItem.origin_path, "")).like(pat, escape="\\"),
                func.lower(func.coalesce(MonitorOrganizePlanItem.target_name, "")).like(pat, escape="\\"),
                func.lower(func.coalesce(MonitorOrganizePlanItem.target_dir, "")).like(pat, escape="\\"),
                func.lower(func.coalesce(MonitorSource.account_name, "")).like(pat, escape="\\"),
                func.lower(func.coalesce(MonitorOrganizeTask.name, "")).like(pat, escape="\\"),
            )
        )
    return conds


def _build_drama_filter_conds(*, account_name: str, status: str, identify_source: str, q: str, today_utc: datetime) -> list[Any]:
    conds: list[Any] = []
    if account_name:
        conds.append(Task.account_name == account_name)
    st_col = func.lower(func.trim(func.coalesce(TaskExecutionFile.status, "")))
    if status == "today":
        conds.append(TaskExecutionFile.created_at >= today_utc)
    elif status == "success":
        conds.append(st_col.in_(_SUCCESS_STATUSES))
    elif status == "needs_confirm":
        conds.append(st_col.in_(("needs_confirm", "pending")))
    elif status == "failed":
        conds.append(st_col.in_(("failed", "error")))
    elif status == "skipped":
        conds.append(st_col.not_in(_SUCCESS_STATUSES + _IGNORABLE_STATUSES))
    if identify_source in ("manual", "ai", "ai_hit", "ai_miss", "lineage", "fingerprint"):
        conds.append(literal(False))
    elif identify_source == "tmdb":
        conds.append(Task.tmdb_id.is_not(None) & (Task.tmdb_id > 0))
    elif identify_source == "rule":
        conds.append(Task.tmdb_id.is_(None) | (Task.tmdb_id <= 0))
    if q.strip():
        pat = _wildcard_to_sql_like(q)
        conds.append(
            or_(
                func.lower(func.coalesce(Task.taskname, "")).like(pat, escape="\\"),
                func.lower(func.coalesce(TaskExecutionFile.origin_name, "")).like(pat, escape="\\"),
                func.lower(func.coalesce(TaskExecutionFile.target_name, "")).like(pat, escape="\\"),
                func.lower(func.coalesce(TaskExecutionFile.relative_dir, "")).like(pat, escape="\\"),
                func.lower(func.coalesce(Task.savepath, "")).like(pat, escape="\\"),
                func.lower(func.coalesce(Task.account_name, "")).like(pat, escape="\\"),
            )
        )
    return conds


def monitor_identity(item, drive_type, target, recorded_dest=None):
    """对路径摘要只使用可核对的文件位置，不能按当前任务配置猜测旧文件位置。"""
    from app.services.drive_account_lsdir_cache import compact_lsdir_cache_fid

    fid = str(item.fid or "")
    if not fid.startswith("olp:"):
        return fid, target
    if item.status in ("applied", "redundant"):
        if recorded_dest and compact_lsdir_cache_fid(recorded_dest, drive_type) == fid:
            target = recorded_dest
        path = target
    else:
        path = item.origin_path
    # 历史路径摘要无法还原时只展示记录，禁止用同名文件补齐。
    return (path if path and compact_lsdir_cache_fid(path, drive_type) == fid else ""), target


def _hydrate_monitor_rows(db: Session, ids: list[int], accounts_by_name: dict[str, DriveAccount], *, for_delete=False) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    rows = db.execute(
        select(
            MonitorOrganizePlanItem, MonitorOrganizeRun.task_id, MonitorOrganizeRun.source_id,
            MonitorOrganizeRun.finished_at, MonitorOrganizeRun.started_at, MonitorOrganizeTask.name,
            MonitorOrganizeTask.source_id, MonitorOrganizeTask.target_root,
            MonitorSource.source_type, MonitorSource.account_name, MonitorSource.dir_path,
            MonitorFileRecord if for_delete else literal(None), MonitorOrganizeRun.mode,
            func.coalesce(MonitorFileRecord.size, 0).label("file_size"), MonitorFileRecord.dest_path,
        )
        .select_from(MonitorOrganizePlanItem)
        .outerjoin(MonitorFileRecord, MonitorOrganizePlanItem.file_record_id == MonitorFileRecord.id)
        .outerjoin(MonitorOrganizeRun, MonitorOrganizePlanItem.run_id == MonitorOrganizeRun.id)
        .outerjoin(MonitorOrganizeTask, MonitorOrganizeRun.task_id == MonitorOrganizeTask.id)
        .outerjoin(MonitorSource, func.coalesce(MonitorOrganizeTask.source_id, MonitorOrganizeRun.source_id) == MonitorSource.id)
        .where(MonitorOrganizePlanItem.id.in_(ids)).execution_options(populate_existing=for_delete)
    ).all()
    out: dict[int, dict[str, Any]] = {}
    for item, task_id, run_src_id, fin_at, st_at, task_name, task_src_id, target_root_col, src_type_col, acc_name_col, src_dir, record, run_mode, file_sz, recorded_dest in rows:
        src_type = str(src_type_col or "account").strip().lower()
        is_local = src_type in _LOCAL_SOURCE_TYPES
        acc_name = "" if is_local else str(acc_name_col or "")
        acc = accounts_by_name.get(acc_name)
        drive_type = "local" if is_local else str(getattr(acc, "drive_type", "") or "cloud")
        target_root = str((src_dir if item.action == "rename" else target_root_col) or src_dir or "").strip()
        target_dir_full = (
            _join_path(target_root, item.target_dir)
            if (item.target_dir and target_root and not re.match(r"^(?:/|[A-Za-z]:[\\/])", str(item.target_dir)))
            else _norm_path(item.target_dir or target_root)
        )
        target_full_path = _join_path(target_dir_full, item.target_name) if item.target_name else target_dir_full
        fid, target_full_path = monitor_identity(item, drive_type, target_full_path, recorded_dest)
        created_dt = item.created_at or fin_at or st_at
        out[int(item.id)] = {
            "record_id": f"plan:{item.id}", "raw_id": int(item.id), "source_kind": "monitor",
            "source_id": int(task_src_id or run_src_id) if (task_src_id or run_src_id) else None,
            "source_label": "监控整理", "task_id": int(task_id) if task_id else None, "task_name": str(task_name or ""),
            "run_id": int(item.run_id), "storage_kind": "local" if is_local else "cloud",
            "storage_label": _format_storage_label(is_local, acc_name, drive_type),
            "account_id": int(acc.id) if acc is not None else None, "account_name": acc_name, "drive_type": drive_type,
            "fid": fid, "origin_name": str(item.origin_name or ""), "origin_path": _norm_path(item.origin_path),
            "target_dir": target_dir_full, "target_name": str(item.target_name or ""), "target_path": target_full_path,
            "action": str(item.action or "move"), "status": _normalize_status_bucket(item.status), "raw_status": str(item.status or ""),
            "media_type": str(item.media_type or ""), "title": str(item.title or "").strip() or str(item.origin_name or ""),
            "year": item.year, "season": item.season, "episode": item.episode, "tmdb_id": item.tmdb_id,
            "category": str(item.category or ""), "file_size": int(file_sz or 0),
            "identify_stage": str(getattr(item, "identify_stage", "") or ""),
            "identify_source": derive_identify_source(getattr(item, "identify_stage", None), str(item.reason or ""), is_override=bool(item.is_override), tmdb_id=item.tmdb_id, error=str(item.error or "")),
            "reason": str(item.error or item.reason or ""), "created_at": _to_utc_iso(created_dt),
        }
        if for_delete:
            from app.services.monitor_organize.recovery import monitor_landing

            row = out[int(item.id)]
            row["file_record_id"] = item.file_record_id
            row["target_identity"] = monitor_landing(item, record, row, run_src_id, run_mode)
    return out


def _hydrate_drama_rows(db: Session, ids: list[int], accounts_by_name: dict[str, DriveAccount], *, parse_media: bool = True) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    rows = db.execute(
        select(TaskExecutionFile, Task.taskname, Task.account_name, Task.savepath, Task.tmdb_id, Task.tmdb_media_type)
        .select_from(TaskExecutionFile)
        .outerjoin(Task, TaskExecutionFile.task_id == Task.id)
        .where(TaskExecutionFile.id.in_(ids))
    ).all()
    out: dict[int, dict[str, Any]] = {}
    for row, taskname, acc_name_col, savepath_col, tmdb_id_val, tmdb_mt in rows:
        acc_name = str(acc_name_col or "")
        acc = accounts_by_name.get(acc_name)
        drive_type = str(getattr(acc, "drive_type", "") or "cloud")
        savepath = _norm_path(savepath_col or "")
        rel_dir = str(row.relative_dir or "").strip().strip("/")
        target_dir = _join_path(savepath, rel_dir) if rel_dir else savepath
        eff_name = str(row.target_name or row.origin_name or "")
        target_path = _join_path(target_dir, eff_name) if eff_name else target_dir
        parsed = identify.parse_media_name(eff_name, parent_dir=savepath) if parse_media else None
        mt_val = str(tmdb_mt or (parsed.media_type if parsed else "") or "tv")
        title_val = str(taskname or (parsed.title if parsed else "") or eff_name)
        out[int(row.id)] = {
            "record_id": f"drama:{row.id}", "raw_id": int(row.id), "source_kind": "drama", "source_label": "追剧转存",
            "task_id": int(row.task_id), "task_name": str(taskname or f"任务 #{row.task_id}"), "run_id": int(row.execution_id),
            "storage_kind": "cloud", "storage_label": _format_storage_label(False, acc_name, drive_type),
            "account_id": int(acc.id) if acc is not None else None, "account_name": acc_name, "drive_type": drive_type,
            "fid": str(row.saved_fid or ""), "origin_name": str(row.origin_name or ""), "origin_path": _join_path(target_dir, row.origin_name),
            "target_dir": target_dir, "target_name": eff_name, "target_path": target_path, "action": "transfer",
            "status": _normalize_status_bucket(row.status), "raw_status": str(row.status or ""),
            "media_type": mt_val, "title": title_val,
            "year": parsed.year if parsed else None, "season": parsed.season if parsed else None, "episode": parsed.episode if parsed else None,
            "tmdb_id": int(tmdb_id_val) if tmdb_id_val else None, "category": "追剧转存", "file_size": int(row.file_size or 0),
            "identify_stage": "tmdb" if tmdb_id_val else "rule",
            "identify_source": derive_identify_source("tmdb" if tmdb_id_val else "rule", str(row.reason or ""), tmdb_id=int(tmdb_id_val) if tmdb_id_val else None),
            "reason": str(row.reason or ""), "created_at": _to_utc_iso(row.created_at),
        }
    return out


def list_organize_records_sql(
    db: Session,
    *,
    q: str = "",
    storage: str = "all",
    account_name: str = "",
    source: str = "all",
    status: str = "all",
    identify_source: str = "all",
    group_by: str = "item",
    page: int = 1,
    page_size: int = 30,
) -> dict[str, Any]:
    """SQL 下推分页 + 全局未过滤分面计数 + 当前页惰性 parse_media_name + SQL 联表按作品聚合。"""
    today_utc = _shanghai_today_utc_naive()
    counts, accounts = _query_global_facets(db, today_utc)
    accounts_by_name = {str(a.name): a for a in db.execute(select(DriveAccount)).scalars().all() if getattr(a, "name", None)}
    safe_page = max(1, int(page))
    safe_size = max(1, min(200, int(page_size)))

    include_mon = source in ("all", "monitor")
    include_drama = source in ("all", "drama") and storage != "local"
    union_parts: list[Any] = []
    if include_mon:
        mon_conds = _build_monitor_filter_conds(storage=storage, account_name=account_name, status=status, identify_source=identify_source, q=q, today_utc=today_utc)
        mon_sel = (
            select(
                literal("monitor").label("sk"),
                MonitorOrganizePlanItem.id.label("rid"),
                MonitorOrganizePlanItem.created_at.label("ts"),
            )
            .select_from(MonitorOrganizePlanItem)
            .outerjoin(MonitorFileRecord, MonitorOrganizePlanItem.file_record_id == MonitorFileRecord.id)
            .outerjoin(MonitorOrganizeRun, MonitorOrganizePlanItem.run_id == MonitorOrganizeRun.id)
            .outerjoin(MonitorOrganizeTask, MonitorOrganizeRun.task_id == MonitorOrganizeTask.id)
            .outerjoin(MonitorSource, func.coalesce(MonitorOrganizeTask.source_id, MonitorOrganizeRun.source_id) == MonitorSource.id)
            .where(_active_monitor_plan_item_cond(), *mon_conds)
        )
        if group_by == "work":
            item = MonitorOrganizePlanItem
            mon_sel = mon_sel.add_columns(
                MonitorSource.source_type, MonitorSource.account_name, item.tmdb_id,
                item.title, item.origin_name, MonitorFileRecord.size.label("file_size"),
                item.status, item.identify_stage, item.reason, item.is_override, item.error,
            )
        union_parts.append(mon_sel)
    if include_drama:
        dr_conds = _build_drama_filter_conds(account_name=account_name, status=status, identify_source=identify_source, q=q, today_utc=today_utc)
        dr_sel = (
            select(literal("drama").label("sk"), TaskExecutionFile.id.label("rid"), TaskExecutionFile.created_at.label("ts"))
            .select_from(TaskExecutionFile)
            .outerjoin(Task, TaskExecutionFile.task_id == Task.id)
            .where(*dr_conds)
        )
        if group_by == "work":
            dr_sel = dr_sel.add_columns(
                literal("account").label("source_type"), Task.account_name, Task.tmdb_id,
                Task.taskname.label("title"),
                func.coalesce(func.nullif(TaskExecutionFile.target_name, ""), TaskExecutionFile.origin_name).label("origin_name"),
                TaskExecutionFile.file_size, TaskExecutionFile.status, literal(None).label("identify_stage"),
                TaskExecutionFile.reason, literal(False).label("is_override"), literal(None).label("error"),
            )
        union_parts.append(dr_sel)

    if not union_parts:
        return {"group_by": group_by, "total": 0, "page": safe_page, "page_size": safe_size, "counts": counts, "accounts": accounts, "items": [], "works": []}

    u = union_all(*union_parts).subquery("unified_records")

    if group_by == "item":
        total = int(db.execute(select(func.count()).select_from(u)).scalar() or 0)
        page_keys = db.execute(
            select(u.c.sk, u.c.rid).order_by(u.c.ts.desc(), u.c.rid.desc()).offset((safe_page - 1) * safe_size).limit(safe_size)
        ).all()
        mon_ids = [int(rid) for sk, rid in page_keys if sk == "monitor"]
        dr_ids = [int(rid) for sk, rid in page_keys if sk == "drama"]
        mon_map = _hydrate_monitor_rows(db, mon_ids, accounts_by_name)
        dr_map = _hydrate_drama_rows(db, dr_ids, accounts_by_name, parse_media=True)
        items = [mon_map[int(rid)] if sk == "monitor" else dr_map[int(rid)] for sk, rid in page_keys if (int(rid) in (mon_map if sk == "monitor" else dr_map))]
        return {"group_by": "item", "total": total, "page": safe_page, "page_size": safe_size, "counts": counts, "accounts": accounts, "items": items, "works": []}

    # First occurrence fixes the work's rank. Stream all matches but only keep
    # aggregates for the requested page, then hydrate its eight samples per work.
    start = (safe_page - 1) * safe_size
    seen: set[str] = set()
    buckets: dict[str, dict[str, Any]] = {}
    stmt = select(u).order_by(u.c.ts.desc(), u.c.rid.desc(), u.c.sk).execution_options(yield_per=500)
    for row in db.execute(stmt):
        local = str(row.source_type or "").strip().lower() in _LOCAL_SOURCE_TYPES
        account = "" if local else str(row.account_name or "")
        title = str(row.title or "").strip() or str(row.origin_name or "").strip()
        ident = f"tmdb:{row.tmdb_id}" if row.tmdb_id else f"title:{title.lower()}"
        wkey = f"{'local' if local else 'cloud'}|{account}|{ident}"
        if wkey not in seen:
            seen.add(wkey)
            if not start < len(seen) <= start + safe_size:
                continue
            buckets[wkey] = {
                "work_key": wkey, "sample_keys": [], "record_ids_truncated": False,
                "item_count": 0, "total_size": 0, "needs_confirm_count": 0, "failed_count": 0,
                "ai_hit_count": 0, "ai_miss_count": 0, "identify_sources": [],
                "source_labels": [], "record_ids": [],
            }
        g = buckets.get(wkey)
        if g is None:
            continue
        monitor = row.sk == "monitor"
        g["item_count"] += 1
        g["total_size"] += int(row.file_size or 0)
        bucket = _normalize_status_bucket(row.status)
        if bucket == "needs_confirm":
            g["needs_confirm_count"] += 1
        if bucket == "failed":
            g["failed_count"] += 1
        stage = row.identify_stage if monitor else ("tmdb" if row.tmdb_id else "rule")
        id_src = derive_identify_source(stage, row.reason, is_override=row.is_override, tmdb_id=row.tmdb_id, error=row.error)
        if id_src == "ai_hit":
            g["ai_hit_count"] += 1
        elif id_src == "ai_miss":
            g["ai_miss_count"] += 1
        if id_src not in g["identify_sources"]:
            g["identify_sources"].append(id_src)
        label = "监控整理" if monitor else "追剧转存"
        if label not in g["source_labels"]:
            g["source_labels"].append(label)
        # The existing delete dialog treats this array as the entire selection.
        # Never offer a partial selection as if it covered the whole work.
        if g["item_count"] <= 500:
            g["record_ids"].append(f"{'plan' if monitor else 'drama'}:{row.rid}")
        elif not g["record_ids_truncated"]:
            g["record_ids"].clear()
            g["record_ids_truncated"] = True
        if len(g["sample_keys"]) < 8:
            g["sample_keys"].append((row.sk, row.rid))

    samples = {}
    keys = [key for g in buckets.values() for key in g["sample_keys"]]
    for i in range(0, len(keys), 500):
        batch = keys[i:i + 500]
        mon = _hydrate_monitor_rows(db, [rid for sk, rid in batch if sk == "monitor"], accounts_by_name)
        dr = _hydrate_drama_rows(db, [rid for sk, rid in batch if sk == "drama"], accounts_by_name, parse_media=False)
        samples.update({(sk, rid): (mon if sk == "monitor" else dr).get(rid) for sk, rid in batch})
    works = []
    for g in buckets.values():
        items = [samples[key] for key in g.pop("sample_keys") if samples[key]]
        if not items:  # All samples were deleted between the cursor and the detail query.
            continue
        g.update({k: items[0][k] for k in ("title", "year", "tmdb_id", "media_type", "category", "storage_kind",
                                          "storage_label", "account_name", "drive_type", "target_dir")})
        g.update(latest_at=items[0]["created_at"], sample_items=items)
        works.append(g)
    return {
        "group_by": "work", "total": len(seen), "page": safe_page, "page_size": safe_size,
        "counts": counts, "accounts": accounts, "items": [], "works": works,
    }


def list_work_record_items(db: Session, *, work_key: str, limit: int = 500) -> dict[str, Any]:
    """INV-52: 拉取指定作品全部整理记录明细（上限 500 条附 total/truncated，解决整部重整截断于 8 条）。"""
    safe_limit = max(1, min(500, int(limit or 500)))
    parts = str(work_key or "").split("|", 2)
    if len(parts) != 3:
        return {"work_key": work_key, "items": [], "total": 0, "truncated": False}
    storage_kind, account_name, key_ident = parts[0].strip(), parts[1].strip(), parts[2].strip()
    accounts_by_name = {str(a.name): a for a in db.execute(select(DriveAccount)).scalars().all() if getattr(a, "name", None)}
    is_tmdb = key_ident.startswith("tmdb:")
    tmdb_val = int(key_ident[5:]) if (is_tmdb and key_ident[5:].isdigit()) else None
    title_low = key_ident[6:].strip().lower() if key_ident.startswith("title:") else ""

    mon_conds: list[Any] = []
    is_local_col = func.lower(func.coalesce(MonitorSource.source_type, "account")) == "local"
    mon_conds.append(is_local_col if storage_kind == "local" else (~is_local_col))
    if storage_kind != "local":
        mon_conds.append(func.coalesce(MonitorSource.account_name, "") == account_name)
    if tmdb_val is not None:
        mon_conds.append(MonitorOrganizePlanItem.tmdb_id == tmdb_val)
    else:
        mon_conds.append(
            MonitorOrganizePlanItem.tmdb_id.is_(None)
            & (func.lower(func.coalesce(func.nullif(MonitorOrganizePlanItem.title, ""), MonitorOrganizePlanItem.origin_name, "")) == title_low)
        )
    union_parts: list[Any] = [
        select(literal("monitor").label("sk"), MonitorOrganizePlanItem.id.label("rid"), MonitorOrganizePlanItem.created_at.label("ts"))
        .select_from(MonitorOrganizePlanItem)
        .outerjoin(MonitorFileRecord, MonitorOrganizePlanItem.file_record_id == MonitorFileRecord.id)
        .outerjoin(MonitorOrganizeRun, MonitorOrganizePlanItem.run_id == MonitorOrganizeRun.id)
        .outerjoin(MonitorOrganizeTask, MonitorOrganizeRun.task_id == MonitorOrganizeTask.id)
        .outerjoin(MonitorSource, func.coalesce(MonitorOrganizeTask.source_id, MonitorOrganizeRun.source_id) == MonitorSource.id)
        .where(_active_monitor_plan_item_cond(), *mon_conds)
    ]
    if storage_kind != "local":
        dr_conds: list[Any] = [func.coalesce(Task.account_name, "") == account_name]
        if tmdb_val is not None:
            dr_conds.append(Task.tmdb_id == tmdb_val)
        else:
            dr_conds.append(
                Task.tmdb_id.is_(None)
                & (func.lower(func.coalesce(func.nullif(Task.taskname, ""), TaskExecutionFile.target_name, TaskExecutionFile.origin_name, "")) == title_low)
            )
        union_parts.append(
            select(literal("drama").label("sk"), TaskExecutionFile.id.label("rid"), TaskExecutionFile.created_at.label("ts"))
            .select_from(TaskExecutionFile)
            .outerjoin(Task, TaskExecutionFile.task_id == Task.id)
            .where(*dr_conds)
        )
    u = union_all(*union_parts).subquery("work_items_u")
    total = int(db.execute(select(func.count()).select_from(u)).scalar() or 0)
    keys = db.execute(select(u.c.sk, u.c.rid).order_by(u.c.ts.desc(), u.c.rid.desc()).limit(safe_limit)).all()
    mon_map = _hydrate_monitor_rows(db, [int(rid) for sk, rid in keys if sk == "monitor"], accounts_by_name)
    dr_map = _hydrate_drama_rows(db, [int(rid) for sk, rid in keys if sk == "drama"], accounts_by_name, parse_media=True)
    items = [mon_map[int(rid)] if sk == "monitor" else dr_map[int(rid)] for sk, rid in keys if int(rid) in (mon_map if sk == "monitor" else dr_map)]
    return {"work_key": work_key, "items": items, "total": total, "truncated": total > safe_limit}


def resolve_superseded_failed_from_manual_results(db: Session, results: list[dict[str, Any]]) -> int:
    """将手动整理成功结果中对应的旧失败记录归档为已处理。"""
    succ_rows = [r for r in results if str(r.get("status") or "").lower() == "success"]
    if not succ_rows:
        return 0
    return resolve_superseded_failed_items(
        db,
        resolved_fids=[str(r.get("fid") or "") for r in succ_rows if r.get("fid")],
        resolved_origin_paths=[str(r.get("origin_path") or "") for r in succ_rows if r.get("origin_path")],
        resolved_target_paths=[str(r.get("target_path") or "") for r in succ_rows if r.get("target_path")],
    )
