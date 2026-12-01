"""T5: 一键全量自检后台任务执行器（202 + job_id / 180s 硬超时 / 结构化 progress / Markdown 报告）。"""

from __future__ import annotations

from collections import OrderedDict
import logging
import os
import threading
import time
from typing import Any
import uuid

from app.core.deadline import remaining_seconds, run_with_deadline
from app.core.settings import settings
from app.core.version import APP_VERSION
from app.db.session import SessionLocal
from app.services import operation_logs, task_heartbeat
from app.services.selfcheck import checks as sc_checks

logger = logging.getLogger(__name__)

_JOBS_LOCK = threading.Lock()
_JOBS: OrderedDict[str, dict[str, Any]] = OrderedDict()
_MAX_JOBS = 20
_DEFAULT_TIMEOUT_SECONDS = 180.0


def _store_job(job: dict[str, Any]) -> None:
    with _JOBS_LOCK:
        _JOBS[job["job_id"]] = job
        while len(_JOBS) > _MAX_JOBS:
            _JOBS.popitem(last=False)


def _snapshot_job(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "started_at": job["started_at"],
        "finished_at": job["finished_at"],
        "duration_ms": job["duration_ms"],
        "include_drive_scan": job["include_drive_scan"],
        "progress": dict(job["progress"]),
        "summary": dict(job["summary"]),
        "checks": list(job["checks"]),
        "recommendations": list(job["recommendations"]),
        "error": job.get("error"),
    }


def get_selfcheck_job(job_id: str) -> dict[str, Any] | None:
    with _JOBS_LOCK:
        job = _JOBS.get(str(job_id or "").strip())
        if job is None:
            return None
        return _snapshot_job(job)


def list_selfcheck_jobs(limit: int = 10) -> list[dict[str, Any]]:
    with _JOBS_LOCK:
        items = list(_JOBS.values())[::-1][: max(1, min(50, int(limit or 10)))]
        return [_snapshot_job(j) for j in items]


def _compute_summary(results: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"pass": 0, "warn": 0, "fail": 0, "skip": 0, "total": len(results)}
    for r in results:
        st = str(r.get("status") or "warn").lower()
        if st in counts:
            counts[st] += 1
    return counts


def _extract_recommendations(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    recs: list[dict[str, Any]] = []
    for r in results:
        rec = r.get("recommendation")
        if not rec:
            continue
        recs.append(
            {
                "priority": int(r.get("priority") or 3),
                "group": r.get("group"),
                "check": r.get("name"),
                "title": r.get("title"),
                "status": r.get("status"),
                "action": str(rec),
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
    elif stage_val == "aborted" or status_val == "timeout" or job.get("error"):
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


def _execute_selfcheck(
    job_id: str,
    *,
    include_drive_scan: bool = False,
    include_api_smoke: bool = True,
    include_static: bool = True,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
) -> None:
    t0 = time.monotonic()
    deadline_mono = t0 + max(10.0, float(timeout_seconds or _DEFAULT_TIMEOUT_SECONDS))

    steps: list[tuple[str, str, Any]] = []
    if include_static:
        steps.append(("static.f823", "静态检查（F823 + 裸 datetime）", lambda db, rem: sc_checks.check_static_f823(rem)))
        steps.append(("static.swallow", "静默 except 基线检查", lambda db, rem: sc_checks.check_static_swallow(rem)))
    if include_api_smoke:
        steps.append(("api.openapi_get_smoke", "全量接口 GET 冒烟", lambda db, rem: sc_checks.check_api_openapi_smoke(db, remaining_s=rem)))
    steps.extend(
        [
            ("data.accounts_health", "网盘账号凭据与状态检查", lambda db, _rem: sc_checks.check_data_accounts(db)),
            ("data.strm_prefix", "STRM 巡检与前缀审计", lambda db, _rem: sc_checks.check_data_strm(db)),
            ("data.naming_conflicts", "命名冲突巡检", lambda db, _rem: sc_checks.check_data_naming_conflicts(db)),
            (
                "data.three_way_reconcile",
                "三方差集对账",
                lambda db, _rem: sc_checks.check_data_three_way_reconcile(db, include_drive_scan=include_drive_scan),
            ),
            ("data.library_health", "媒体库健康巡检", lambda db, _rem: sc_checks.check_data_library_health(db)),
            ("data.emby_drift", "Emby 反向对账", lambda db, _rem: sc_checks.check_data_emby_drift(db)),
            ("resources.db_integrity", "数据库完整性与 WAL 检查", lambda db, _rem: sc_checks.check_resources_db_integrity(db)),
            ("resources.backups", "备份快照清单检查", lambda _db, _rem: sc_checks.check_resources_backups()),
        ]
    )

    total = len(steps)
    results: list[dict[str, Any]] = []
    timed_out = False

    def _update_job(**patch: Any) -> None:
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
            if job is not None:
                job.update(patch)

    _update_job(
        status="running",
        progress={"stage": "init", "done": 0, "total": total, "message": f"启动全量体检（共 {total} 项）"},
    )

    try:
        with task_heartbeat.start_task(
            f"selfcheck:{job_id}",
            kind="selfcheck",
            module="selfcheck",
            action="run",
            name="系统一键全量体检",
            stage="init",
            progress="启动全量体检",
            timeout_seconds=max(60.0, float(timeout_seconds)),
        ) as hb:
            for idx, (step_name, step_title, runner_fn) in enumerate(steps, start=1):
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
                            "message": f"总耗时超过 {timeout_seconds:g}s 自动中断",
                            "evidence": {"timeout_seconds": timeout_seconds},
                            "recommendation": "缩小自检范围（如关闭网盘实时扫描）后重试",
                            "priority": 2,
                        }
                    )
                    continue

                msg = f"[{idx}/{total}] 正在检查：{step_title}"
                hb.beat(step_name, progress=msg, done=idx - 1, total=total)
                _update_job(
                    progress={"stage": step_name, "done": idx - 1, "total": total, "message": msg},
                    checks=list(results),
                    summary=_compute_summary(results),
                )

                def _invoke(fn=runner_fn, r=rem):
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
                            "message": f"检查项超时（总预算 {timeout_seconds:g}s 已耗尽）",
                            "evidence": {"timeout_seconds": timeout_seconds},
                            "recommendation": f"排查 {step_title} 阻塞原因或单独运行该项诊断",
                            "priority": 1,
                        }
                    )
                else:
                    results.append(res)

                done_msg = f"[{idx}/{total}] 完成：{step_title}（{results[-1]['status']}）"
                hb.beat(step_name, progress=done_msg, done=idx, total=total)
                _update_job(
                    progress={"stage": step_name, "done": idx, "total": total, "message": done_msg},
                    checks=list(results),
                    summary=_compute_summary(results),
                    recommendations=_extract_recommendations(results),
                )

        summary = _compute_summary(results)
        recs = _extract_recommendations(results)
        dur_ms = max(0, int((time.monotonic() - t0) * 1000))
        final_status = "timeout" if timed_out else ("failed" if summary["fail"] > 0 else "completed")
        final_msg = f"体检完成：PASS {summary['pass']} / WARN {summary['warn']} / FAIL {summary['fail']} / SKIP {summary['skip']}"
        _update_job(
            status=final_status,
            finished_at=sc_checks.utc_now_iso(),
            duration_ms=dur_ms,
            progress={"stage": "done", "done": total, "total": total, "message": final_msg},
            summary=summary,
            checks=list(results),
            recommendations=recs,
        )
        try:
            operation_logs.write_operation_log(
                None,
                module="selfcheck",
                action="run",
                status="failed" if final_status in {"failed", "timeout"} else "success",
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
        _update_job(
            status="failed",
            finished_at=sc_checks.utc_now_iso(),
            duration_ms=dur_ms,
            error=err_str,
            progress={"stage": "aborted", "done": completed_before_abort, "total": total, "message": abort_msg},
            summary=summary,
            checks=list(results),
            recommendations=recs,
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
    job_id = uuid.uuid4().hex[:16]
    job = {
        "job_id": job_id,
        "status": "queued",
        "started_at": sc_checks.utc_now_iso(),
        "finished_at": None,
        "duration_ms": 0,
        "include_drive_scan": bool(include_drive_scan),
        "progress": {"stage": "queued", "done": 0, "total": 9, "message": "已进入体检队列"},
        "summary": {"pass": 0, "warn": 0, "fail": 0, "skip": 0, "total": 0},
        "checks": [],
        "recommendations": [],
        "error": None,
    }
    _store_job(job)
    if sync_for_test:
        _execute_selfcheck(
            job_id,
            include_drive_scan=include_drive_scan,
            include_api_smoke=include_api_smoke,
            include_static=include_static,
            timeout_seconds=timeout_seconds,
        )
    else:
        threading.Thread(
            target=_execute_selfcheck,
            kwargs={
                "job_id": job_id,
                "include_drive_scan": include_drive_scan,
                "include_api_smoke": include_api_smoke,
                "include_static": include_static,
                "timeout_seconds": timeout_seconds,
            },
            daemon=True,
            name=f"selfcheck-{job_id[:8]}",
        ).start()
    return {
        "ok": True,
        "job_id": job_id,
        "status": get_selfcheck_job(job_id)["status"] if get_selfcheck_job(job_id) else "queued",
        "message": "已启动系统全量自检，请轮询任务状态或查看运行日志进度",
    }
