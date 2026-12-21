"""T5: 一键全量自检后台任务执行器（202 + job_id / 180s 硬超时 / 结构化 progress / Markdown 报告）。"""

from __future__ import annotations

import logging
import time
from typing import Any

from app.core.deadline import remaining_seconds, run_with_deadline
from app.core.version import APP_VERSION
from app.db.session import SessionLocal
from app.services import operation_logs
from app.services.background_jobs import JobContext, background_job_manager
from app.services.selfcheck import checks as sc_checks

logger = logging.getLogger(__name__)

_SELFCHECK_NAMESPACE = "selfcheck"
_DEFAULT_TIMEOUT_SECONDS = 180.0


def _snapshot_from_bg_job(bg: dict[str, Any]) -> dict[str, Any]:
    extra = bg.get("extra") or {}
    raw_progress = extra.get("progress")
    if isinstance(raw_progress, dict):
        progress = dict(raw_progress)
    else:
        progress = {
            "stage": str(bg.get("stage") or ""),
            "done": int(bg.get("done") or 0),
            "total": int(bg.get("total") or 0),
            "message": str(bg.get("message") or ""),
        }
    return {
        "job_id": bg["job_id"],
        "status": bg["status"],
        "started_at": bg.get("started_at"),
        "finished_at": bg.get("finished_at"),
        "duration_ms": int(bg.get("duration_ms") or 0),
        "include_drive_scan": bool(extra.get("include_drive_scan", False)),
        "progress": progress,
        "summary": dict(extra.get("summary") or {"pass": 0, "warn": 0, "fail": 0, "skip": 0, "total": 0}),
        "checks": list(extra.get("checks") or []),
        "recommendations": list(extra.get("recommendations") or []),
        "error": bg.get("error"),
    }


def get_selfcheck_job(job_id: str) -> dict[str, Any] | None:
    bg = background_job_manager.get(_SELFCHECK_NAMESPACE, job_id)
    if bg is None:
        return None
    return _snapshot_from_bg_job(bg)


def list_selfcheck_jobs(limit: int = 10) -> list[dict[str, Any]]:
    cap = max(1, min(50, int(limit or 10)))
    return [_snapshot_from_bg_job(bg) for bg in background_job_manager.list_jobs(_SELFCHECK_NAMESPACE, limit=cap)]


def _compute_summary(results: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"pass": 0, "warn": 0, "fail": 0, "skip": 0, "total": len(results)}
    for r in results:
        st = str(r.get("status") or "warn").lower()
        if st in counts:
            counts[st] += 1
    return counts


_CHECK_FIX_ROUTES: dict[str, tuple[str, str]] = {
    "data.accounts_health": ("/drives?filter=abnormal", "检查异常网盘账号"),
    "data.strm_prefix": ("/drives/strm?sub=config", "检查 STRM 播放地址"),
    "data.naming_conflicts": ("/organize/records?status=needs_confirm", "处理命名冲突"),
    "data.three_way_reconcile": ("/drives/strm?sub=reconcile", "打开三方对账"),
    "data.library_health": ("/settings?section=plugins&builtin=library_health", "检查媒体库健康状况"),
    "resources.db_integrity": ("/logs?tab=cache", "数据库维护"),
    "resources.backups": ("/logs?tab=backup", "配置自动备份"),
    # 兼容旧的单数检查名。
    "resource.db_integrity": ("/logs?tab=cache", "数据库维护"),
    "resource.backup": ("/logs?tab=backup", "配置自动备份"),
}


def _extract_recommendations(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    recs: list[dict[str, Any]] = []
    for r in results:
        rec = r.get("recommendation")
        if not rec:
            continue
        check_name = str(r.get("name") or "")
        fix_route, fix_label = _CHECK_FIX_ROUTES.get(check_name, (None, None))
        recs.append(
            {
                "priority": int(r.get("priority") or 3),
                "group": r.get("group"),
                "check": check_name,
                "title": r.get("title"),
                "status": r.get("status"),
                "action": str(rec),
                "fix_route": r.get("fix_route") or fix_route,
                "fix_label": r.get("fix_label") or fix_label,
            }
        )
    recs.sort(key=lambda x: (x["priority"], 0 if x["status"] == "fail" else 1))
    return recs


def render_selfcheck_markdown(job: dict[str, Any]) -> str:
    summary = job.get("summary") or {}
    status_val = str(job.get("status") or "unknown")
    progress = job.get("progress") or {}
    stage_val = str(progress.get("stage") or "")
    err_reason = str(job.get("error") or progress.get("message") or "").strip()

    drive_scan_source: str | None = None
    for c in job.get("checks") or []:
        if c.get("name") == "data.three_way_reconcile" and isinstance(c.get("evidence"), dict):
            drive_scan_source = c["evidence"].get("drive_scan_source")
            break

    lines: list[str] = [
        f"# cloudautostrm 系统全量自检报告（{APP_VERSION}）",
        "",
        f"- **任务 ID**：`{job.get('job_id')}`",
        f"- **状态**：`{status_val}`（stage=`{stage_val or '-'}`）",
        f"- **开始时间（UTC）**：`{job.get('started_at')}`",
        f"- **结束时间（UTC）**：`{job.get('finished_at') or '-'}`",
        f"- **总耗时**：`{job.get('duration_ms', 0)} ms`",
        f"- **汇总**：PASS `{summary.get('pass', 0)}` · WARN `{summary.get('warn', 0)}` · FAIL `{summary.get('fail', 0)}` · SKIP `{summary.get('skip', 0)}`",
    ]
    if drive_scan_source:
        lines.append(f"- **三方对账网盘来源（`drive_scan_source`）**：`{drive_scan_source}`")
    lines.append("")

    # R2-115: 结论与状态严格自洽，status != completed 绝不输出「全部健康」
    if status_val == "completed" and int(summary.get("fail") or 0) == 0:
        lines.append("> **结论**：全部通过，当前所有检查项健康。")
    elif stage_val == "aborted" or status_val in {"timeout", "cancelled"} or job.get("error"):
        lines.append(f"> **结论**：**自检未完成**（执行中断：{err_reason or status_val}），以下结果不完整。")
    else:
        lines.append(
            f"> **结论**：自检完成但发现 {int(summary.get('fail') or 0)} 项失败（status=`{status_val}`），请按下方建议逐项修复。"
        )

    lines.extend(
        [
            "",
            "## 检查明细",
            "",
            "| 分组 | 检查项 | 状态 | 耗时 (ms) | 结果说明 |",
            "|---|---|---|---|---|",
        ]
    )
    for c in job.get("checks") or []:
        st = str(c.get("status") or "").upper()
        msg = str(c.get("message") or "").replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {c.get('group')} | {c.get('title')} (`{c.get('name')}`) | **{st}** | {c.get('duration_ms', 0)} | {msg} |")

    lines.extend(["", "## 建议修复项", ""])
    recs = job.get("recommendations") or []
    if not recs:
        if status_val == "completed" and int(summary.get("fail") or 0) == 0:
            lines.append("- 全部通过，当前所有检查项健康，无需立即修复。")
        else:
            lines.append(f"- **自检未完成**（执行中断：{err_reason or status_val}），请先排查中断原因后重新执行自检。")
    else:
        for rec in recs:
            prio = int(rec.get("priority") or 3)
            marker = "▶ P1" if prio == 1 else ("▶ P2" if prio == 2 else "▶ P3")
            lines.append(f"- {marker} **[{rec.get('title')}]** {rec.get('action')}")
    lines.append("")
    return "\n".join(lines)


def _selfcheck_steps(
    *, include_drive_scan: bool, include_api_smoke: bool, include_static: bool,
) -> list[tuple[str, str, Any]]:
    steps: list[tuple[str, str, Any]] = []
    if include_static:
        steps.append(("static.f823", "程序运行检查", lambda db, rem: sc_checks.check_static_f823(rem)))
        steps.append(("static.swallow", "异常处理检查", lambda db, rem: sc_checks.check_static_swallow(rem)))
    if include_api_smoke:
        steps.append(("api.openapi_get_smoke", "服务可用性检查", lambda db, rem: sc_checks.check_api_openapi_smoke(db, remaining_s=rem)))
    steps.extend(
        [
            ("data.accounts_health", "网盘账号凭据与状态检查", lambda db, _rem: sc_checks.check_data_accounts(db)),
            ("data.webdav", "WebDAV", lambda db, _rem: sc_checks.check_data_webdav(db)),
            ("data.strm_prefix", "播放链接检查", lambda db, _rem: sc_checks.check_data_strm(db)),
            ("data.naming_conflicts", "命名冲突巡检", lambda db, _rem: sc_checks.check_data_naming_conflicts(db)),
            (
                "data.three_way_reconcile",
                "三方差集对账",
                lambda db, _rem: sc_checks.check_data_three_way_reconcile(db, include_drive_scan=include_drive_scan),
            ),
            ("data.library_health", "媒体库健康巡检", lambda db, _rem: sc_checks.check_data_library_health(db)),
            ("data.emby_drift", "Emby 反向对账", lambda db, _rem: sc_checks.check_data_emby_drift(db)),
            ("resources.db_integrity", "数据库完整性检查", lambda db, _rem: sc_checks.check_resources_db_integrity(db)),
            ("resources.backups", "备份快照清单检查", lambda _db, _rem: sc_checks.check_resources_backups()),
        ]
    )
    return steps


def _execute_selfcheck(
    ctx: JobContext,
    *,
    include_drive_scan: bool = False,
    include_api_smoke: bool = True,
    include_static: bool = True,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
) -> None:
    job_id = ctx.job_id
    t0 = time.monotonic()
    deadline_mono = t0 + max(10.0, float(timeout_seconds or _DEFAULT_TIMEOUT_SECONDS))
    steps = _selfcheck_steps(
        include_drive_scan=include_drive_scan, include_api_smoke=include_api_smoke, include_static=include_static,
    )
    total = len(steps)
    results: list[dict[str, Any]] = []
    timed_out = False

    ctx.update(
        stage="init",
        done=0,
        total=total,
        message=f"启动全量体检（共 {total} 项）",
        extra={
            "progress": {"stage": "init", "done": 0, "total": total, "message": f"启动全量体检（共 {total} 项）"},
        },
    )

    try:
        for idx, (step_name, step_title, runner_fn) in enumerate(steps, start=1):
            if ctx.cancelled:
                break
            rem = remaining_seconds(deadline_mono, minimum=0.0)
            if rem <= 0.0:
                timed_out = True
                results.append(
                    {
                        "group": step_name.split(".", 1)[0],
                        "name": step_name,
                        "title": step_title,
                        "status": "skip",
                        "duration_ms": 0,
                        "message": f"总耗时超过 {timeout_seconds:g} 秒，已自动停止",
                        "evidence": {"timeout_seconds": timeout_seconds},
                        "recommendation": "缩小自检范围（如关闭网盘实时扫描）后重试",
                        "priority": 2,
                    }
                )
                continue

            msg = f"[{idx}/{total}] 正在检查：{step_title}"
            ctx.update(
                stage=step_name,
                done=idx - 1,
                total=total,
                message=msg,
                extra={
                    "progress": {"stage": step_name, "done": idx - 1, "total": total, "message": msg},
                    "checks": list(results),
                    "summary": _compute_summary(results),
                },
            )

            def _invoke(fn=runner_fn, r=rem, name=step_name):
                if name == "data.strm_prefix":
                    return sc_checks.check_data_strm(None)
                with SessionLocal() as s:
                    return fn(s, r)

            res, err_tag = run_with_deadline(_invoke, deadline_mono=deadline_mono)
            if err_tag == "deadline_exceeded" or res is None:
                timed_out = True
                results.append(
                    {
                        "group": step_name.split(".", 1)[0],
                        "name": step_name,
                        "title": step_title,
                        "status": "fail",
                        "duration_ms": int(rem * 1000),
                        "message": f"检查超时，已达到 {timeout_seconds:g} 秒的时限",
                        "evidence": {"timeout_seconds": timeout_seconds},
                        "recommendation": f"排查 {step_title} 阻塞原因或单独运行该项诊断",
                        "priority": 1,
                    }
                )
            else:
                results.append(res)

            status_label = {"pass": "通过", "warn": "需关注", "fail": "失败", "skip": "已跳过"}
            done_msg = f"[{idx}/{total}] {step_title}（{status_label.get(results[-1]['status'], '已完成')}）"
            ctx.update(
                stage=step_name,
                done=idx,
                total=total,
                message=done_msg,
                extra={
                    "progress": {"stage": step_name, "done": idx, "total": total, "message": done_msg},
                    "checks": list(results),
                    "summary": _compute_summary(results),
                    "recommendations": _extract_recommendations(results),
                },
            )

        summary = _compute_summary(results)
        recs = _extract_recommendations(results)
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        if ctx.cancelled:
            final_status = "cancelled"
            final_stage = "aborted"
            final_msg = "体检任务已手动停止"
        else:
            final_status = "timeout" if timed_out else ("failed" if summary["fail"] > 0 else "completed")
            final_stage = "done"
            final_msg = f"体检完成，{summary['pass']} 项通过，{summary['warn']} 项需关注，{summary['fail']} 项失败，{summary['skip']} 项跳过"
        ctx.finish(
            status=final_status,
            stage=final_stage,
            done=len(results),
            total=total,
            message=final_msg,
            duration_ms=dur_ms,
            extra={
                "progress": {"stage": final_stage, "done": len(results), "total": total, "message": final_msg},
                "summary": summary,
                "checks": list(results),
                "recommendations": recs,
            },
        )
        try:
            operation_logs.write_operation_log(
                None,
                module="selfcheck",
                action="run",
                status="failed" if final_status in {"failed", "timeout"} else ("stopped" if final_status == "cancelled" else "success"),
                trigger="manual",
                target_type="selfcheck",
                target_id=job_id,
                target_name="系统全量体检",
                summary=final_msg,
                detail={"job_id": job_id, "status": final_status, "summary": summary},
                duration_ms=dur_ms,
            )
        except Exception as exc:
            logger.debug("selfcheck oplog write failed: %s", exc)
    except Exception as exc:
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        completed_before_abort = len(results)
        err_str = str(exc)[:500]
        logger.warning("selfcheck job failed job_id=%s err=%s", job_id, exc)
        # R2-115: 异常中断时补写 runner.error 占位 fail 项并统一重算 summary/recommendations，确保 status=failed 与 summary.fail>=1 自洽
        results.append(
            {
                "group": "runner",
                "name": "runner.error",
                "title": "自检执行器异常",
                "status": "fail",
                "duration_ms": dur_ms,
                "message": f"执行中断：{err_str[:240]}",
                "evidence": {"error": err_str, "completed_checks": completed_before_abort, "total_checks": total},
                "recommendation": "查看后端日志排查自检执行中断原因后重新运行",
                "priority": 1,
            }
        )
        summary = _compute_summary(results)
        recs = _extract_recommendations(results)
        abort_msg = f"自检未完成（执行中断：{err_str[:120]}）"
        ctx.finish(
            status="failed",
            stage="aborted",
            done=completed_before_abort,
            total=total,
            message=abort_msg,
            error=err_str,
            duration_ms=dur_ms,
            extra={
                "progress": {"stage": "aborted", "done": completed_before_abort, "total": total, "message": abort_msg},
                "summary": summary,
                "checks": list(results),
                "recommendations": recs,
            },
        )
        try:
            operation_logs.write_operation_log(
                None,
                module="selfcheck",
                action="run",
                status="failed",
                trigger="manual",
                target_type="selfcheck",
                target_id=job_id,
                target_name="系统全量体检",
                summary=abort_msg,
                detail={"job_id": job_id, "status": "failed", "stage": "aborted", "summary": summary},
                error_message=err_str,
                duration_ms=dur_ms,
            )
        except Exception as log_exc:
            logger.debug("selfcheck abort oplog write failed: %s", log_exc)


def start_selfcheck_job(
    *,
    include_drive_scan: bool = False,
    include_api_smoke: bool = True,
    include_static: bool = True,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    sync_for_test: bool = False,
) -> dict[str, Any]:
    initial_payload = {
        "include_drive_scan": bool(include_drive_scan),
        "progress": {"stage": "queued", "done": 0, "total": 9, "message": "已进入体检队列"},
        "summary": {"pass": 0, "warn": 0, "fail": 0, "skip": 0, "total": 0},
        "checks": [],
        "recommendations": [],
    }
    snap = background_job_manager.submit(
        _SELFCHECK_NAMESPACE,
        lambda ctx: _execute_selfcheck(
            ctx,
            include_drive_scan=include_drive_scan,
            include_api_smoke=include_api_smoke,
            include_static=include_static,
            timeout_seconds=timeout_seconds,
        ),
        name="系统一键全量体检",
        max_concurrency=1,
        timeout_seconds=max(60.0, float(timeout_seconds or _DEFAULT_TIMEOUT_SECONDS)),
        initial_payload=initial_payload,
        stoppable=True,
        sync=bool(sync_for_test),
    )
    job_id = snap["job_id"]
    latest = get_selfcheck_job(job_id)
    return {
        "ok": True,
        "job_id": job_id,
        "status": latest["status"] if latest else snap["status"],
        "message": "已启动系统全量自检，请轮询任务状态或查看运行日志进度",
    }
