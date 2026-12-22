from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, defer, lazyload, selectinload

from app.core.errors import bad_request, conflict, not_found
from app.services import drama_autosource_ephemeral as ephemeral
from app.services.drama_candidate_log import safe_log, reason_text
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.task_executor import TaskExecutor
from app.models.operation_log import OperationLog
from app.models.sync_task import SyncTask
from app.models.sync_task_drama_link import SyncTaskDramaLink
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.schemas.task import TaskExecutionOut
from app.services.operation_logs import DRAMA_EVENTS, safe_load_detail_json
from app.services.task_share_links import load_share_links, sanitize_shareurl, set_share_links_from_urls

logger = logging.getLogger(__name__)


def _normalize_shareurls(value: list[str] | None) -> list[str]:
    urls = [sanitize_shareurl(x) for x in (value or [])]
    return list(dict.fromkeys(x for x in urls if x))


def _share_identity_or_url(url: str) -> Any:
    raw = str(url or "").strip()
    if not raw:
        return ""
    from app.services.resource_share_identity import normalize_share_identity

    return normalize_share_identity(raw) or raw


def _guard_drama_shareurls_not_zero_video(
    urls: list[str],
    *,
    account_name: str | None = None,
) -> None:
    """Pre-ingest guard: reject drama share links already confirmed by complete preview scan to have 0 video files.

    Strictly zero-I/O cache check: unprobed/offline links and transient/incomplete preview failures are never blocked.
    """
    from app.services.share_preview_batch import is_shareurl_confirmed_zero_video_in_cache
    from app.services.share_preview_outcome import ZERO_VIDEO_MESSAGE

    for raw_url in urls:
        url = str(raw_url or "").strip()
        if not url:
            continue
        if is_shareurl_confirmed_zero_video_in_cache(url, account_name=account_name):
            raise bad_request("TASK_SHAREURL_NO_VIDEO", ZERO_VIDEO_MESSAGE)


def _guard_updated_drama_shareurls(
    *,
    prev_task_type: str = "drama",
    eff_task_type: str,
    payload: dict[str, Any],
    shareurls: list[str] | None,
    eff_account_name: Any,
    account_changed: bool,
    prev_existing_urls: list[str],
    prev_existing_identities: set[Any],
    prev_shareurl_identity: Any,
) -> None:
    if eff_task_type != "drama":
        return
    promoted_to_drama = prev_task_type != "drama"
    if shareurls:
        if account_changed or promoted_to_drama:
            urls_to_guard = shareurls
        else:
            urls_to_guard = [
                u for idx, u in enumerate(shareurls)
                if _share_identity_or_url(u) not in prev_existing_identities
                or (idx == 0 and _share_identity_or_url(u) != prev_shareurl_identity)
            ]
        if urls_to_guard:
            _guard_drama_shareurls_not_zero_video(urls_to_guard, account_name=eff_account_name)
    elif "shareurl" in payload:
        active_in = sanitize_shareurl(payload.get("shareurl"))
        if active_in:
            if account_changed or promoted_to_drama:
                _guard_drama_shareurls_not_zero_video([active_in, *prev_existing_urls], account_name=eff_account_name)
            elif _share_identity_or_url(active_in) != prev_shareurl_identity:
                _guard_drama_shareurls_not_zero_video([active_in], account_name=eff_account_name)
        elif promoted_to_drama and prev_existing_urls:
            _guard_drama_shareurls_not_zero_video(prev_existing_urls, account_name=eff_account_name)
    elif (account_changed or promoted_to_drama) and prev_existing_urls:
        _guard_drama_shareurls_not_zero_video(prev_existing_urls, account_name=eff_account_name)


def _normalize_uids(value: list[str] | None) -> list[str]:
    if not value:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for raw in value:
        uid = str(raw or "").strip()
        if not uid or uid in seen:
            continue
        seen.add(uid)
        out.append(uid)
    return out


def _validate_sync_task_uids(db: Session, uids: list[str]) -> None:
    if not uids:
        return
    rows = db.execute(select(SyncTask.uid).where(SyncTask.uid.in_(uids))).scalars().all()
    existing = {str(x) for x in rows if x}
    missing = [uid for uid in uids if uid not in existing]
    if missing:
        raise bad_request("TASK_SYNC_TASK_NOT_FOUND", "关联同步任务不存在", detail=",".join(missing[:20]))


def _replace_sync_links_for_drama(db: Session, *, task_uid: str, sync_task_uids: list[str] | None) -> None:
    uids = _normalize_uids(sync_task_uids)
    if uids:
        existing_sync = {
            str(x)
            for x in db.execute(select(SyncTask.uid).where(SyncTask.uid.in_(uids))).scalars().all()
            if x
        }
        missing = [uid for uid in uids if uid not in existing_sync]
        if missing:
            current_linked = {
                str(x)
                for x in db.execute(
                    select(SyncTaskDramaLink.sync_task_uid).where(SyncTaskDramaLink.task_uid == str(task_uid))
                )
                .scalars()
                .all()
                if x
            }
            # 仅放行并自动剔除历史已挂在该追剧任务上的孤儿 UID，新传入的不存在伪造 UID 仍严格 400 拒绝
            truly_invalid = [uid for uid in missing if uid not in current_linked]
            if truly_invalid:
                raise bad_request("TASK_SYNC_TASK_NOT_FOUND", "关联同步任务不存在", detail=",".join(truly_invalid[:20]))
            uids = [uid for uid in uids if uid in existing_sync]
    db.query(SyncTaskDramaLink).filter(SyncTaskDramaLink.task_uid == str(task_uid)).delete(synchronize_session=False)
    if uids:
        db.add_all([SyncTaskDramaLink(sync_task_uid=str(uid), task_uid=str(task_uid), sort_order=idx) for idx, uid in enumerate(uids)])
    db.flush()


def list_tasks(db: Session) -> list[Task]:
    return db.execute(select(Task).options(selectinload(Task.executions)).order_by(Task.id.desc())).scalars().all()


def list_tasks_recent_executions(
    db: Session,
    *,
    limit: int = 3,
    page: int | None = None,
    page_size: int | None = None,
    q: str | None = None,
    enabled: bool | None = None,
    include_run_log: bool = False,
    task_type: str | None = None,
    task_id: int | None = None,
) -> list[SimpleNamespace]:
    # 投影只读快照。绝不把最近 K 条写回受 delete-orphan 管理的关系。
    stmt = select(*Task.__table__.columns)
    if task_id is not None:
        stmt = stmt.where(Task.id == task_id)
    if task_type:
        stmt = stmt.where(Task.task_type == task_type)
    if q and str(q).strip():
        like = f"%{str(q).strip()}%"
        stmt = stmt.where((Task.taskname.like(like)) | (Task.savepath.like(like)))
    if enabled is not None:
        stmt = stmt.where(Task.enabled.is_(bool(enabled)))
    stmt = stmt.order_by(Task.id.desc())
    if page is not None and page_size is not None:
        safe_page = max(1, int(page))
        safe_size = max(1, min(int(page_size), 200))
        stmt = stmt.offset((safe_page - 1) * safe_size).limit(safe_size)
    tasks = [SimpleNamespace(**row, executions=[]) for row in db.execute(stmt).mappings()]
    if not tasks or limit <= 0:
        return tasks

    by_id = {t.id: t for t in tasks}
    order = (TaskExecution.started_at.desc(), TaskExecution.id.desc())
    ranked = select(
        TaskExecution.id,
        func.row_number().over(partition_by=TaskExecution.task_id, order_by=order).label("rn"),
    ).where(TaskExecution.task_id.in_(by_id)).subquery()
    recent = (
        select(TaskExecution)
        .join(ranked, ranked.c.id == TaskExecution.id)
        .where(ranked.c.rn <= limit)
        .options(lazyload(TaskExecution.task))
        .order_by(TaskExecution.task_id, *order)
    )
    if not include_run_log:
        recent = recent.options(defer(TaskExecution.run_log))
    for execution in db.scalars(recent):
        by_id[execution.task_id].executions.append(execution)
    return tasks


def get_task(db: Session, task_id: int) -> Task:
    task = db.execute(select(Task).options(selectinload(Task.executions)).where(Task.id == task_id)).scalars().first()
    if task is None:
        raise not_found('TASK_NOT_FOUND', '任务不存在')
    return task


def skip_drama_background_jobs() -> bool:
    from app.core.settings import settings

    return settings.environment == "test" or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _run_initial_transfer(tid: int, plan=None) -> None:
    from app.db.session import SessionLocal
    from app.services import audit
    from app.services.task_stream_runner import run_single_task

    try:
        with SessionLocal() as db, ephemeral.initial_run(plan):
            task = db.get(Task, tid)
            if not task or not task.enabled or task.task_type != "drama" or not (str(task.shareurl or "").strip() or ephemeral.is_linkless_autosource(task)):
                return
            run_single_task(
                db, task_id=tid, actor_user=audit.AUTO_ACTOR, client_ip=None,
                session_factory=SessionLocal, audit_source=audit.SOURCE_AUTO,
            )
    except Exception:
        logger.exception("追剧首次转存失败 task_id=%s", tid)
        raise


def trigger_async_initial_run_for_task(task_id: int, *, task_name: str | None = None, plan=None) -> None:
    if skip_drama_background_jobs():
        return
    from app.services.background_jobs import background_job_manager

    tid = int(task_id)
    try:
        background_job_manager.submit(
            "drama_initial_run", lambda _ctx: _run_initial_transfer(tid, plan),
            name=f"追剧首次转存（{task_name or tid}）", dedup_key=f"drama_initial_run:{tid}",
        )
    except Exception:
        logger.exception("追剧首次转存未能安排 task_id=%s", tid)


def _drama_display_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(safe_log(value)[:120].split())


def _drama_diff_reason(value: Any) -> str:
    text = _drama_display_text(value)
    code, _, detail = text.partition(": ")
    label = {
        "upgrade_episode": "集数更新", "upgrade_single_episode": "新增单集",
        "upgrade_resolution": "画质提升", "upgrade_coverage": "内容更完整",
        "upgrade_initial": "找到可用资源", "recover_equivalent": "找到同等质量的替代链接",
        "not_higher_episode": "集数未增加", "no_better_candidate": "未找到更合适的资源",
        "skip_cross_season_jump": "季度不符", "needs_manual": "需要手动确认",
    }.get(code)
    if not label:
        return text
    return f"{label}（{detail.replace(' -> ', ' → ')}）" if detail else label


def _drama_source_detail(source: Any) -> dict[str, Any]:
    if not isinstance(source, dict):
        return {}
    result: dict[str, Any] = {}
    for key in ("files", "bytes"):
        value = source.get(key)
        if type(value) is int and 0 <= value < 2**63:
            result[key] = value
    for key in ("resolution", "max_ep", "shareurl"):
        value = source.get(key)
        if key == "shareurl" and isinstance(value, str):
            # 分享密码也可能位于查询参数或片段中。
            value = value.partition("?")[0].partition("#")[0]
        if text := _drama_display_text(value):
            result[key] = text
    return result


def _drama_source_line(source: dict[str, Any]) -> str:
    parts = []
    if source.get("resolution") and source["resolution"] != "unknown":
        parts.append(source["resolution"])
    if "files" in source:
        parts.append(f'{source["files"]} 个文件')
    if "bytes" in source:
        size = source["bytes"]
        parts.append(f"{size / 1024**3:.1f} GB" if size >= 1024**3 else f"{size / 1024**2:.1f} MB")
    if "max_ep" in source:
        parts.append(f'最新到 {source["max_ep"]}')
    return "，".join(parts) or source.get("shareurl", "")


def _build_drama_event_detail(
    log: OperationLog, detail: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str | None]:
    if detail is None:
        detail = safe_load_detail_json(log.detail_json)
    snapshot: dict[str, Any] = {"action": _drama_display_text(log.action)}
    lines = []
    search = detail.get("search")
    if isinstance(search, dict) and isinstance(search.get("keywords"), list):
        keywords = [text for word in search["keywords"][:6] if (text := _drama_display_text(word))]
        if keywords:
            snapshot["keywords"] = keywords
            lines.append("搜索关键词：" + "、".join(keywords))
    counts = []
    for data, key, label in (
        (search, "fetched_total", "搜到"), (detail.get("preview"), "preview_candidates", "预览"),
        (detail, "blocked_count", "跳过"),
    ):
        count = data.get(key) if isinstance(data, dict) else None
        if type(count) is int and 0 <= count < 2**63:
            snapshot[key] = count
            counts.append(f"{label} {count} 条")
    if counts:
        lines.append("，".join(counts))
    diff = detail.get("diff")
    if isinstance(diff, dict):
        for side, label in (("old", "原链接"), ("new", "候选链接")):
            source = _drama_source_detail(diff.get(side))
            if source:
                snapshot.setdefault("diff", {})[side] = source
                if comparison := _drama_source_line(source):
                    lines.append(f"{label}：{comparison}")
        if reason := _drama_diff_reason(diff.get("reason")):
            snapshot["reason"] = reason
            lines.append(f"原因：{reason}")
    if log.module == "drama_share_repair" and isinstance(detail.get("used_backup"), bool):
        lines.append("已启用备用链接" if detail["used_backup"] else "已通过重新搜源换链")
    if log.module == "drama_magnet_fallback" and isinstance(detail.get("submitted"), bool):
        lines.append("离线下载任务已提交" if detail["submitted"] else "离线下载任务提交失败")
    # v3.5.0-beta.6: 仅透传经过白名单过滤的脱敏结构化候选明细与汇总（绝不透传完整链接/提取码/原始响应）
    raw_summary = detail.get("summary")
    if isinstance(raw_summary, dict):
        safe_summary = {
            k: int(raw_summary[k])
            for k in ("found", "previewed", "entered_gate3", "passed", "skipped_or_rejected")
            if isinstance(raw_summary.get(k), int) and not isinstance(raw_summary.get(k), bool) and raw_summary[k] >= 0
        }
        if safe_summary:
            snapshot["summary"] = safe_summary
    raw_candidates = detail.get("candidates")
    if isinstance(raw_candidates, list):
        safe_cands = []
        for cand in raw_candidates[:50]:
            if not isinstance(cand, dict):
                continue
            safe_cands.append({
                "candidate_ref": f"C{len(safe_cands) + 1}",
                "drive_type": _drama_display_text(cand.get("drive_type")),
                "preview_video_count": int(cand["preview_video_count"])
                if isinstance(cand.get("preview_video_count"), int) and not isinstance(cand.get("preview_video_count"), bool)
                else 0,
                "season_source": _drama_display_text(cand.get("season_source")),
                "stopped_stage": _drama_display_text(cand.get("stopped_stage")),
                "reason_code": _drama_display_text(cand.get("reason_code")),
                "reason_text": reason_text(_drama_display_text(cand.get("reason_code")), _drama_display_text(cand.get("reason_text"))),
            })
        if safe_cands:
            snapshot["candidates"] = safe_cands
    return snapshot, safe_log("\n".join(lines)) or None


def _drama_event_out(task_id: int, log: OperationLog, detail: dict[str, Any]) -> TaskExecutionOut:
    kind, label = DRAMA_EVENTS[log.module]
    snapshot, run_log = _build_drama_event_detail(log, detail)
    summary = log.summary or ""
    if log.action == "skip_downgrade" and summary == "找到的资源画质较低，已保留原链接" and snapshot.get("reason"):
        from app.services.drama_share_autoupdate import downgrade_summary

        summary = downgrade_summary(snapshot["reason"])
    # 旧记录可能把内部原因或异常拼在摘要中。
    if summary.startswith(("后台自动搜源异常", "零链接初始搜源", "手动触发自动搜源")):
        summary = ""
    if not summary.strip():
        result = {
            "success": "已完成", "running": "进行中", "skipped": "已跳过",
            "partial": "暂未找到可用资源", "failed": "未成功",
        }.get(log.status, "暂无详情")
        summary = f"{label}{result}"
    return TaskExecutionOut(
        id=-log.id, task_id=task_id, event_kind=kind, event_label=label,
        started_at=log.started_at, finished_at=log.finished_at, status=log.status, message=safe_log(summary),
        adapter_snapshot=snapshot, run_log=run_log,
    )


def _utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _matches_task(detail: dict[str, Any], uid: str, created_at: datetime) -> bool:
    if detail.get("task_uid", uid) != uid:
        return False
    if "task_created_at" not in detail:
        return True
    try:
        return _utc(datetime.fromisoformat(str(detail["task_created_at"]))) == _utc(created_at)
    except (ValueError, OverflowError):
        logger.debug("忽略任务创建时间格式错误的追剧日志")
        return False


def list_task_executions(db: Session, task_id: int, *, limit: int = 20) -> list[TaskExecutionOut]:
    """分别取最近的转存与追剧活动，合并后按开始时间倒序截取。"""
    from app.services.task_drama_ops import execution_out

    task = db.execute(select(Task.task_type, Task.task_uid, Task.created_at).where(Task.id == task_id)).one_or_none()
    if task is None:
        raise not_found('TASK_NOT_FOUND', '任务不存在')
    eff_limit = max(1, min(int(limit or 20), 50))
    executions = db.scalars(
        select(TaskExecution).options(lazyload(TaskExecution.task))
        .where(TaskExecution.task_id == task_id)
        .order_by(TaskExecution.started_at.desc(), TaskExecution.id.desc())
        .limit(eff_limit)
    )
    timeline = [execution_out(row) for row in executions]
    if task.task_type != "drama":
        return timeline
    # started_at is the operation timestamp. Compare columns directly so SQLite's
    # second-precision CURRENT_TIMESTAMP is not rebound with a .000000 suffix.
    statement = (
        select(OperationLog).options(lazyload(OperationLog.entries))
        .join(Task, Task.id == task_id)
        .where(
            Task.task_uid == task.task_uid,
            OperationLog.started_at >= Task.created_at,
            OperationLog.target_type == "task",
            OperationLog.target_id == str(task_id),
            OperationLog.module.in_(tuple(DRAMA_EVENTS)),
        )
        .order_by(OperationLog.started_at.desc(), OperationLog.id.desc())
        .limit(eff_limit)
    )
    # Only fetch another page if a mismatched identity consumed a result slot.
    remaining = eff_limit
    offset = 0
    while remaining:
        logs = db.scalars(statement.offset(offset)).all()
        for log in logs:
            detail = safe_load_detail_json(log.detail_json)
            if _matches_task(detail, task.task_uid, task.created_at):
                timeline.append(_drama_event_out(task_id, log, detail))
                remaining -= 1
                if not remaining:
                    break
        if len(logs) < eff_limit:
            break
        offset += len(logs)
    timeline.sort(key=lambda row: _utc(row.started_at), reverse=True)
    return timeline[:eff_limit]


def _validate_task_regex_field(field_name: str, value: Any) -> None:
    """R2-83: 任务保存时拦截 ReDoS 高危正则（允许 $MAGIC$ 魔法变量占位符）。"""
    text = str(value or "").strip()
    if not text or (text.startswith("$") and text.endswith("$")):
        return
    from app.core.net_safety import validate_safe_regex

    try:
        validate_safe_regex(text, max_length=512)
    except ValueError as exc:
        raise bad_request("REGEX_UNSAFE", f"{field_name} 正则表达式不安全：{exc}")


def _sanitize_task_extra_filters(extra: dict[str, Any]) -> dict[str, Any]:
    """规范化追剧任务 extra.exclude_keywords 并严格校验 extra.tmdb_season_skip_unmatched 为 bool。"""
    from app.extensions.runtime.drama_orchestrator.multi_version import drama_destination_options
    from app.services.drama_cross_progress import public_extra

    cleaned = public_extra(extra or {})
    for key, value in drama_destination_options(cleaned).items():
        if key in cleaned:
            cleaned[key] = value
    if "exclude_keywords" in cleaned:
        from app.services.monitor_organize.episode_seq import normalize_exclude_keywords

        cleaned["exclude_keywords"] = normalize_exclude_keywords(cleaned.get("exclude_keywords"))
    if "tmdb_season_skip_unmatched" in cleaned:
        raw_skip = cleaned.get("tmdb_season_skip_unmatched")
        if raw_skip is None:
            cleaned["tmdb_season_skip_unmatched"] = False
        elif not isinstance(raw_skip, bool):
            raise bad_request("VALIDATION_ERROR", "tmdb_season_skip_unmatched 必须为布尔值")
    if "gap_fill" in cleaned and cleaned.get("gap_fill") is not None:
        from app.services.drama_gap_fill_policy import normalize_gap_fill_config

        try:
            cleaned["gap_fill"] = normalize_gap_fill_config(cleaned.get("gap_fill"), strict=True)
        except ValueError as exc:
            raise bad_request("VALIDATION_ERROR", str(exc))
    return cleaned


def _validate_task_accounts_ingest_allowed(
    db: Session,
    *,
    task_type: str,
    account_name: str | None = None,
    preferred_accounts: Any = None,
) -> None:
    """追剧/离线任务禁止选中播放子号或纯秒传灾备盘账号。"""
    names: list[str] = []
    if isinstance(account_name, str) and account_name.strip():
        names.append(account_name.strip())
    if isinstance(preferred_accounts, (list, tuple)):
        for item in preferred_accounts:
            s = str(item or "").strip()
            if s and s not in names:
                names.append(s)
    if not names:
        return
    from app.models.drive_account import DriveAccount
    from app.services.drive_account_roles import get_account_role, is_non_ingest_role

    rows = db.execute(select(DriveAccount).where(DriveAccount.name.in_(names))).scalars().all()
    for acc in rows:
        role = get_account_role(acc)
        if role == "cas_backup":
            raise bad_request("VALIDATION_ERROR", f"账号「{acc.name}」已设为纯秒传灾备盘，禁止被追剧任务选中")
        if role == "sub_player":
            raise bad_request("VALIDATION_ERROR", f"账号「{acc.name}」为播放分流子号，禁止被追剧任务选中")
        if is_non_ingest_role(role):
            raise bad_request("VALIDATION_ERROR", f"账号「{acc.name}」的角色配置无效，请先检查网盘账号设置")


def _check_share_account(db: Session, account_name: str | None, url: str | None) -> None:
    from app.models.drive_account import DriveAccount
    from app.services.account_selector import drive_mismatch_message

    name = str(account_name or "").strip()
    if name and url and (drive := AdapterRegistry.detect_drive_type(url)):
        account_drive = db.scalar(select(DriveAccount.drive_type).where(DriveAccount.name == name))
        if message := drive_mismatch_message(name, account_drive, drive):
            raise bad_request("TASK_SHAREURL_INVALID", message)


def create_task(db: Session, **payload) -> Task:
    _validate_task_regex_field("pattern", payload.get("pattern"))
    _validate_task_regex_field("update_subdir", payload.get("update_subdir"))
    task_type = str(payload.get("task_type") or "drama").strip().lower() or "drama"
    force = bool(payload.pop("force", False))
    _validate_task_accounts_ingest_allowed(
        db,
        task_type=task_type,
        account_name=payload.get("account_name"),
        preferred_accounts=(payload.get("extra") or {}).get("preferred_accounts") if isinstance(payload.get("extra"), dict) else None,
    )
    shareurls = _normalize_shareurls(payload.get("shareurls"))
    if shareurls:
        if task_type != "drama" and len(shareurls) > 1:
            raise bad_request("TASK_SHAREURLS_NOT_ALLOWED", "仅追剧任务支持多个分享链接")
        payload["shareurl"] = shareurls[0]
    shareurl_clean = sanitize_shareurl(payload.get("shareurl"))
    payload["shareurl"] = shareurl_clean
    extra = _sanitize_task_extra_filters(dict(payload.get('extra') or {}))
    if shareurl_clean:
        if task_type == "offline":
            from app.services.offline_downloads import validate_offline_url

            shareurl_clean = validate_offline_url(
                db,
                shareurl_clean,
                account_name=(str(payload.get("account_name") or "").strip() or None),
            )
            payload["shareurl"] = shareurl_clean
        else:
            drive_type = AdapterRegistry.detect_drive_type(shareurl_clean)
            if drive_type is None:
                raise bad_request('TASK_SHAREURL_INVALID', '无法识别的网盘分享链接')
            if drive_type == "magnet":
                raise bad_request('TASK_SHAREURL_INVALID', '磁力链接仅支持离线下载任务（task_type=offline）')
            _check_share_account(db, payload.get("account_name"), shareurl_clean)
            if task_type == "drama" and not force:
                _guard_drama_shareurls_not_zero_video(
                    shareurls or [shareurl_clean],
                    account_name=payload.get("account_name"),
                )
    else:
        # 无链接的追剧任务创建后异步查找资源。
        # T10: 模板实例化生成的未启用草稿（force=True 且 enabled=False）允许先空链接占位，后续补填
        if task_type != "drama":
            if not (force and not bool(payload.get("enabled", True))):
                raise bad_request('TASK_SHAREURL_INVALID', '非追剧任务必须填写有效的网盘分享链接')
        else:
            auto_search_cfg = extra.get("auto_search")
            auto_search_cfg = dict(auto_search_cfg) if isinstance(auto_search_cfg, dict) else {}
            auto_search_cfg["enabled"] = True
            auto_search_cfg.setdefault("trigger", "both")
            auto_search_cfg.setdefault("keep_manual", False)
            auto_search_cfg["pending_initial_search"] = bool(payload.get("enabled", True))
            extra["auto_search"] = auto_search_cfg
    # R2-50: 同 (shareurl, task_type) 查重守卫，避免重复建任务产生双份转存；force=true 显式放行
    if not force and shareurl_clean:
        dup_task = (
            db.execute(
                select(Task).where(
                    Task.shareurl == shareurl_clean,
                    Task.task_type == task_type,
                )
            )
            .scalars()
            .first()
        )
        if dup_task is not None:
            raise conflict(
                "TASK_DUPLICATE_SHAREURL",
                f"已存在相同链接的任务「{dup_task.taskname}」（ID #{dup_task.id}）",
                detail=json.dumps({"id": int(dup_task.id), "taskname": dup_task.taskname}, ensure_ascii=False),
            )
    tmdb_media_type = payload.get("tmdb_media_type")
    if tmdb_media_type is not None:
        tmdb_media_type = str(tmdb_media_type).strip().lower() or None
        if tmdb_media_type is not None and tmdb_media_type not in ("movie", "tv"):
            raise bad_request("TASK_TMDB_MEDIA_TYPE_INVALID", "无效的 TMDB 类型")
    tmdb_id = payload.get("tmdb_id")
    if tmdb_id is not None:
        try:
            tmdb_id = int(tmdb_id)
        except Exception:
            raise bad_request("TASK_TMDB_ID_INVALID", "无效的 TMDB ID")
        if tmdb_id <= 0:
            raise bad_request("TASK_TMDB_ID_INVALID", "无效的 TMDB ID")
    if (
        str(payload.get('task_type') or 'generic') == 'drama'
        and tmdb_id
        and tmdb_media_type == 'tv'
        and 'runweek_mode' not in extra
        and not extra.get('runweek')
    ):
        extra['runweek_mode'] = 'auto'
        extra.setdefault('runweek', [])
    task = Task(
        task_uid=payload.get('task_uid') or uuid.uuid4().hex,
        task_type=payload.get('task_type') or 'generic',
        taskname=payload['taskname'],
        shareurl=payload['shareurl'],
        savepath=payload['savepath'],
        pattern=payload.get('pattern'),
        replace=payload.get('replace'),
        enddate=payload.get('enddate'),
        ignore_extension=payload.get('ignore_extension', False),
        sort_index=payload.get('sort_index'),
        startfid=payload.get('startfid'),
        account_name=payload.get('account_name'),
        update_subdir=payload.get('update_subdir'),
        tmdb_id=tmdb_id,
        tmdb_media_type=tmdb_media_type,
        enabled=payload.get('enabled', True),
        addition_json=json.dumps(payload.get('addition') or {}, ensure_ascii=False),
        extra_json=json.dumps(extra, ensure_ascii=False),
    )
    db.add(task)
    db.flush()
    if shareurls:
        set_share_links_from_urls(db, task, shareurls)
    sync_task_uids = payload.get("sync_task_uids")
    if str(getattr(task, "task_type", "") or "") == "drama":
        if sync_task_uids is not None:
            _replace_sync_links_for_drama(db, task_uid=str(task.task_uid), sync_task_uids=sync_task_uids)
    else:
        if _normalize_uids(sync_task_uids):
            raise bad_request("TASK_SYNC_LINK_NOT_ALLOWED", "仅追剧任务可关联同步任务")
    return task


def _clear_task_progress(db: Session, task: Task, *, keep_replicas: bool = False) -> None:
    from sqlalchemy import delete
    from app.models.task_savepath_snapshot import TaskSavepathSnapshot
    from app.services.drama_progress_index import delete_task_episode_progress

    db.execute(delete(TaskSavepathSnapshot).where(TaskSavepathSnapshot.task_uid == task.task_uid))
    if not keep_replicas:
        delete_task_episode_progress(db, task_id=task.id)


def _progress_identity(task: Task) -> tuple:
    return (task.tmdb_id, task.tmdb_media_type, task.episode_order_mode, task.tmdb_episode_group_id)


def clear_transfer_history(task: Task) -> None:
    task.transferred_history_json = None
    try:
        addition = json.loads(task.addition_json or "{}")
    except (TypeError, ValueError) as exc:
        logger.debug("清理转存历史失败 task_id=%s err=%s", task.id, exc)
        return
    if isinstance(addition, dict) and "transferred_history" in addition:
        del addition["transferred_history"]
        task.addition_json = json.dumps(addition, ensure_ascii=False)


def _check_updated_share_account(db, task, payload, shareurls, *, old_type: str = "", old_shareurl: str = ""):
    if (old_type == "offline" and payload.get("shareurl") is None and shareurls is None
            and old_shareurl and not old_shareurl.lower().startswith(("http://", "https://"))):
        raise bad_request("TASK_SHAREURL_INVALID", "离线任务切换为追剧或普通转存时，请先替换为有效的网盘分享链接")
    if "account_name" not in payload and payload.get("shareurl") is None and shareurls is None:
        return
    effective_url = sanitize_shareurl(payload["shareurl"]) if payload.get("shareurl") is not None else task.shareurl
    if shareurls is not None:
        effective_url = shareurls[0] if shareurls else ""
    _check_share_account(db, payload.get("account_name", task.account_name), effective_url)


def update_task(db: Session, task_id: int, **payload) -> Task:
    task = get_task(db, task_id)
    from app.services.drama_writer_scope import guard_task_edit
    guard_task_edit(db, task, changes=payload)
    from app.services.drama_start_anchor import explicit_anchor_edit
    explicit = explicit_anchor_edit(payload, task.startfid)
    old_identity = _progress_identity(task)
    old_account, old_type = task.account_name, task.task_type
    sync_task_uids_present = "sync_task_uids" in payload
    sync_task_uids = payload.get("sync_task_uids") if sync_task_uids_present else None
    shareurls = _normalize_shareurls(payload.get("shareurls")) if payload.get("shareurls") is not None else None
    old_shareurl = str(getattr(task, "shareurl", "") or "").strip()
    prev_account_name = str(old_account or "").strip()
    prev_existing_urls = [x["url"] for x in load_share_links(task)]
    prev_existing_identities = {_share_identity_or_url(u) for u in prev_existing_urls if u}
    prev_shareurl_identity = _share_identity_or_url(old_shareurl)
    old_savepath = str(getattr(task, "savepath", "") or "").strip().rstrip("/")
    eff_task_type = str(payload.get("task_type") or getattr(task, "task_type", "") or "drama").strip().lower() or "drama"
    eff_account_name = payload.get("account_name") if "account_name" in payload else old_account
    if isinstance(eff_account_name, str) and not eff_account_name.strip():
        eff_account_name = None
    account_changed = str(eff_account_name or "").strip() != prev_account_name
    _validate_task_accounts_ingest_allowed(
        db,
        task_type=eff_task_type,
        account_name=payload.get("account_name") if "account_name" in payload else None,
        preferred_accounts=(payload.get("extra") or {}).get("preferred_accounts") if isinstance(payload.get("extra"), dict) else None,
    )
    if eff_task_type != "offline":
        _check_updated_share_account(db, task, payload, shareurls,
                                     old_type=str(old_type or "").strip().lower(), old_shareurl=old_shareurl)
    _guard_updated_drama_shareurls(
        prev_task_type=str(old_type or "").strip().lower(),
        eff_task_type=eff_task_type,
        payload=payload,
        shareurls=shareurls,
        eff_account_name=eff_account_name,
        account_changed=account_changed,
        prev_existing_urls=prev_existing_urls,
        prev_existing_identities=prev_existing_identities,
        prev_shareurl_identity=prev_shareurl_identity,
    )
    task.shareurl_ban = None
    clearable_fields = {'pattern', 'replace', 'enddate', 'sort_index', 'startfid', 'account_name', 'update_subdir', 'tmdb_id', 'tmdb_media_type'}
    for key in (
        'task_type', 'taskname', 'shareurl', 'savepath', 'pattern', 'replace', 'enddate',
        'ignore_extension', 'sort_index', 'startfid', 'account_name', 'update_subdir',
        'tmdb_id', 'tmdb_media_type', 'enabled',
    ):
        if key not in payload:
            continue
        if key in clearable_fields:
            value = payload[key]
            if key == "tmdb_media_type":
                if value is not None:
                    value = str(value).strip().lower() or None
                if value is not None and value not in ("movie", "tv"):
                    raise bad_request("TASK_TMDB_MEDIA_TYPE_INVALID", "无效的 TMDB 类型")
            if key == "tmdb_id":
                if value in ("", 0):
                    value = None
                if value is not None:
                    try:
                        value = int(value)
                    except Exception:
                        raise bad_request("TASK_TMDB_ID_INVALID", "无效的 TMDB ID")
                    if value <= 0:
                        raise bad_request("TASK_TMDB_ID_INVALID", "无效的 TMDB ID")
            if isinstance(value, str) and not value.strip():
                value = None
            if key in ("pattern", "update_subdir") and value is not None:
                _validate_task_regex_field(key, value)
            setattr(task, key, value)
            continue
        if payload[key] is not None:
            if key == "shareurl":
                val = sanitize_shareurl(payload[key])
                if val and not str(val).lower().startswith(("http://", "https://", "magnet:")):
                    raise bad_request("TASK_SHAREURL_INVALID", "分享链接仅支持 http://、https:// 或 magnet: 协议")
            else:
                val = payload[key]
            setattr(task, key, val)
    if "episode_order_mode" in payload or "tmdb_episode_group_id" in payload:
        task.tmdb_episode_group_id = payload.get("tmdb_episode_group_id")
        task.episode_order_mode = payload.get("episode_order_mode") or (
            "episode_group" if task.tmdb_episode_group_id else "aired"
        )
    if payload.get('addition') is not None:
        task.addition_json = json.dumps(payload['addition'], ensure_ascii=False)
    new_savepath = str(getattr(task, "savepath", "") or "").strip().rstrip("/")
    new_identity = _progress_identity(task)
    destination_changed = (old_account, old_savepath) != (task.account_name, new_savepath)
    changed = old_type != task.task_type or destination_changed or new_identity != old_identity
    if payload.get("extra") is not None or changed:
        from app.services.drama_cross_progress import edited_extra
        from app.services.task_share_links import preserve_monotonic_binding_version

        supplied = _sanitize_task_extra_filters(dict(payload["extra"])) if payload.get("extra") is not None else None
        merged_extra = preserve_monotonic_binding_version(task, edited_extra(task, supplied, changed))
        task.extra_json = json.dumps(merged_extra, ensure_ascii=False)
    movie = "movie" in (old_identity[1], task.tmdb_media_type)
    if new_savepath != old_savepath or (movie and (old_identity[:2] != new_identity[:2] or destination_changed)):
        clear_transfer_history(task)
    if destination_changed or new_identity != old_identity:
        switched = old_account != task.account_name and bool(old_account and task.account_name)
        _clear_task_progress(db, task, keep_replicas=switched and new_identity == old_identity)

    if shareurls is not None:
        if not shareurls:
            is_drama = str(getattr(task, "task_type", "") or "") == "drama"
            cur_extra = json.loads(task.extra_json) if getattr(task, "extra_json", None) else {}
            auto_enabled = (
                bool((cur_extra.get("auto_search") or {}).get("enabled"))
                or bool(cur_extra.get("dynamic_search_each_run"))
            ) if isinstance(cur_extra, dict) else False
            if not (is_drama and auto_enabled):
                raise bad_request("TASK_SHAREURLS_EMPTY", "分享链接列表不能为空")
            task.shareurl = ""
            task.shareurl_list_json = "[]"
            task.shareurl_ban = None
            db.flush()
        else:
            if str(getattr(task, "task_type", "") or "") != "drama" and len(shareurls) > 1:
                raise bad_request("TASK_SHAREURLS_NOT_ALLOWED", "仅追剧任务支持多个分享链接")
            set_share_links_from_urls(db, task, shareurls)
    elif "shareurl" in payload and str(getattr(task, "task_type", "") or "") == "drama":
        active = str(getattr(task, "shareurl", "") or "").strip()
        if active:
            # F-066: 放开跨网盘备用链接，更新主链接时不再静默丢弃其他网盘的备用链接
            kept = [
                u for u in prev_existing_urls
                if u != active and str(u).strip().lower().startswith(("http://", "https://"))
            ]
            set_share_links_from_urls(db, task, [active] + kept)

    if (shareurls is not None or payload.get("shareurl") is not None) and task.shareurl:
        try:
            extra = json.loads(task.extra_json or "{}")
            if isinstance(extra, dict):
                if task.shareurl != old_shareurl:
                    extra.pop("pending_episode_share_queue", None)
                auto = extra.get("auto_search")
                if isinstance(auto, dict):
                    auto["pending_initial_search"] = False
                task.extra_json = json.dumps(extra, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            logger.debug("shareurl 变更清理待搜源状态失败 task_id=%s err=%s", task.id, exc)

    new_shareurl_str = str(getattr(task, "shareurl", "") or "").strip()
    if new_shareurl_str != str(old_shareurl or "").strip():
        from app.services.task_share_links import _bump_binding_version
        _bump_binding_version(task, source="manual", db=db)
    if eff_task_type == "drama" and (explicit or new_shareurl_str != old_shareurl):
        from app.services.task_share_links import switch_start_anchor
        switch_start_anchor(db, task, new_shareurl_str, explicit=explicit)

    if "task_type" in payload and str(getattr(task, "task_type", "") or "") != "drama":
        from app.services.drama_progress_index import delete_task_episode_progress

        db.query(SyncTaskDramaLink).filter(SyncTaskDramaLink.task_uid == str(task.task_uid)).delete(synchronize_session=False)
        delete_task_episode_progress(db, task_id=int(task.id))
        if _normalize_uids(sync_task_uids):
            raise bad_request("TASK_SYNC_LINK_NOT_ALLOWED", "仅追剧任务可关联同步任务")

    if sync_task_uids_present:
        if str(getattr(task, "task_type", "") or "") != "drama":
            if _normalize_uids(sync_task_uids):
                raise bad_request("TASK_SYNC_LINK_NOT_ALLOWED", "仅追剧任务可关联同步任务")
        else:
            _replace_sync_links_for_drama(db, task_uid=str(task.task_uid), sync_task_uids=sync_task_uids)
    db.flush()
    if str(getattr(task, "task_type", "") or "") == "offline" or str(payload.get("task_type") or "") == "offline":
        try:
            from app.services import offline_downloads

            offline_downloads.mark_pending_offline_tasks_dirty()
        except Exception as exc:
            logger.debug("update_task mark_pending_offline_tasks_dirty skipped err=%s", exc)
    return task


def set_task_enabled(db: Session, task_id: int, enabled: bool) -> Task:
    task = get_task(db, task_id)
    task.enabled = enabled
    return task


def delete_task(db: Session, task_id: int) -> None:
    from sqlalchemy import update as sa_update
    from app.models.subreq import SubreqRequest
    from app.models.subscriptions import DoubanSubscriptionItem, MoviePilotSubscription

    task = get_task(db, task_id)
    from app.services.drama_writer_scope import guard_task_edit
    guard_task_edit(db, task, deleting=True)
    tid = int(task.id)

    db.query(SyncTaskDramaLink).filter(SyncTaskDramaLink.task_uid == str(task.task_uid)).delete(synchronize_session=False)
    _clear_task_progress(db, task)
    # v2.42.0: 清除外部求片/豆瓣/MoviePilot 订阅表中的悬空 linked_task_id
    db.execute(sa_update(SubreqRequest).where(SubreqRequest.linked_task_id == tid).values(linked_task_id=None))
    db.execute(sa_update(DoubanSubscriptionItem).where(DoubanSubscriptionItem.linked_task_id == tid).values(linked_task_id=None))
    db.execute(sa_update(MoviePilotSubscription).where(MoviePilotSubscription.linked_task_id == tid).values(linked_task_id=None))
    from app.models.drama_progress_mark import DramaProgressMark
    db.query(DramaProgressMark).filter_by(task_id=tid).delete(synchronize_session=False)
    db.delete(task)
    db.flush()


def run_task(db: Session, task_id: int):
    with Session(db.get_bind()) as reader:
        task = get_task(reader, task_id)
    return TaskExecutor(db).run_task(task, bypass_runweek=True)
