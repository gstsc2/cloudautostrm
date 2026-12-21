"""Coordinate local SHA1 cache fills and Emby fallback with one cancellable writer."""
from __future__ import annotations

from concurrent.futures import CancelledError, wait
from datetime import datetime
import logging
import os
import secrets
import threading
import time

import requests

from app.core.errors import not_found
from app.services import audit, library_health, mediainfo_sha1_cache as cache, mediainfo_sync as sync
from app.services.background_jobs import JobContext, background_job_manager
from app.services.outbound_probe_coordinator import outbound_probe_coordinator

logger = logging.getLogger(__name__)
_NAMESPACE = "mediainfo_sync_job"
_LOCK = threading.RLock()
_ACTIVE = None
_COUNTERS = ("total_strm", "sha1_matched", "skipped_no_sha1", "ff_cache_hits", "rejected_poisoned",
             "cache_errors", "emby_matched", "written", "skipped_existing", "write_failed")
_SUM = ("written", "created", "skipped_existing", "would_create", "would_overwrite", "write_failed")


class _Control:
    def __init__(self, options):
        self.event = threading.Event()
        self.ctx: JobContext | None = None
        self.handled: set[str] = set()
        self.report = dict.fromkeys(_COUNTERS + _SUM, 0)
        self.report.update(ok=True, root=options["root"], dry_run=options["dry_run"], planned_samples=[],
                           targets=[], matched_emby=0, rescanned=False, partial=False, message="")
        self.last_update = 0.0
        self.emby_base = 0

    def check(self):
        if self.event.is_set():
            raise CancelledError

    def wait(self, seconds):
        self.event.wait(seconds)
        self.check()

    def replace(self, src, dest):
        # Serialize only the final rename against cancellation, never network or file generation.
        with _LOCK:
            self.check()
            os.replace(src, dest)

    def request(self, method, url, **kwargs):
        return self.call(requests.request, method, url, **kwargs)

    def call(self, fn, /, *args, **kwargs):
        self.check()
        if not self.ctx:
            return fn(*args, **kwargs)
        future = outbound_probe_coordinator.submit(fn, *args, **kwargs)
        while not wait([future], timeout=0.05).done:
            if self.event.is_set():
                future.cancel()
                raise CancelledError
        self.check()
        return future.result()

    def publish(self, stage, percent, **extra):
        self.check()
        if self.ctx:
            counts = {k: self.report[k] for k in _COUNTERS}
            counts.update(extra, progress_pct=percent)
            self.ctx.update(stage=stage, done=percent, total=100, extra=counts)

    def emby_start(self, total):
        self.report["total_strm"] = total
        self.emby_base = 67 if self.report.get("strm_root") else 1
        if not self.last_update:
            self.publish("emby", self.emby_base)

    def emby_progress(self, matched, counters):
        if self.ctx and time.monotonic() - self.last_update >= 0.1:
            self.last_update = time.monotonic()
            left = max(1, self.report["total_strm"] - len(self.handled))
            pct = self.emby_base + (98 - self.emby_base) * min(left, matched) // left
            self.publish("emby", pct, emby_matched=matched, written=self.report["written"] + counters["written"],
                         skipped_existing=self.report["skipped_existing"] + counters["skipped_existing"])


def _combine(control, emby):
    report = control.report
    if emby is not None:
        if not report.get("strm_root"):
            report.update(emby)
        else:
            combined = {k: report[k] + emby.get(k, 0) for k in _SUM}
            samples = (report["planned_samples"] + emby.get("planned_samples", []))[:15]
            errors = (report.get("write_failed_samples", []) + emby.get("write_failed_samples", []))[:10]
            report.update(emby)
            report.update(combined, planned_samples=samples, write_failed_samples=errors)
            if report.get("unmatched_strm") is not None:
                report["unmatched_strm"] = max(0, report["unmatched_strm"] - len(control.handled))
            if len(control.handled) > report["skipped_existing"] and not emby["ok"]:
                report.update(ok=True, partial=True)
        report["emby_matched"] = emby.get("matched_emby", 0)
    else:
        report["unmatched_strm"] = report["total_strm"] - len(control.handled)
    if report["cache_errors"] or report["rejected_poisoned"] or report["write_failed"]:
        report["partial"] = True
        if not emby and not report["ff_cache_hits"] and report["cache_errors"]:
            report["ok"] = False
        if not report["written"] and report["write_failed"]:
            report["ok"] = False
    if control.handled or report["cache_errors"] or report["rejected_poisoned"] or not emby:
        parts = [f"SHA1 缓存命中 {report['ff_cache_hits']} 项", f"媒体库匹配 {report['emby_matched']} 项"]
        if report["dry_run"]:
            planned = sum(report.get(k, 0) for k in ("would_create", "would_merge", "would_overwrite"))
            parts.append(f"预演预计写入 {planned} 项")
        else:
            parts.append(f"共写入 {report['written']} 项")
        for key, label in (("skipped_existing", "已有完整跳过"), ("rejected_poisoned", "拒绝异常记录"),
                           ("write_failed", "写入失败"), ("cache_errors", "缓存请求失败")):
            if report[key]:
                parts.append(f"{label} {report[key]} 项")
        if report["message"] and (not emby or not emby["ok"] or emby.get("partial")):
            parts.append(report["message"])
        report["message"] = "，".join(parts)
    return report


def _execute(control, *, use_sha1_cache, use_emby_sync, **options):
    control.check()
    report = control.report
    if not use_sha1_cache and not use_emby_sync:
        return dict(report, ok=False, message="请选择至少一种 MediaInfo 来源")
    if use_sha1_cache:
        try:
            cache.sync_from_sha1_cache(root=options["root"], overwrite=options["overwrite"],
                                       dry_run=options["dry_run"], control=control, report=report,
                                       use_emby_sync=use_emby_sync)
        except (ValueError, OSError) as exc:
            logger.warning("MediaInfo cache unavailable (%s)", type(exc).__name__)
            report["cache_errors"] += 1
            if not use_emby_sync:
                report.update(ok=False, message="无法读取媒体目录或缓存配置")
    control.check()
    emby = None
    if use_emby_sync and (not report["total_strm"] or len(control.handled) < report["total_strm"]):
        emby = sync.sync_mediainfo_from_emby(None, **options, trigger="manual")
    control.check()
    result = _combine(control, emby)
    if options["rescan_health"] and not options["dry_run"] and result["written"] and not result["rescanned"]:
        control.publish("rescan", 99)
        try:
            library_health.run_library_health_job(root=options["root"])
            result["rescanned"] = True
        except Exception as exc:
            logger.warning("MediaInfo health rescan failed (%s)", type(exc).__name__)
            result["partial"] = True
    return result


def _run(control, options):
    token = sync._sync_control.set(control)
    try:
        return _execute(control, **options)
    finally:
        sync._sync_control.reset(token)


def active_mediainfo_job_id():
    with _LOCK:
        return _ACTIVE


def _release(job_id):
    global _ACTIVE
    with _LOCK:
        if _ACTIVE == job_id:
            _ACTIVE = None


def _worker(ctx, control, options, actor_id, ip):
    control.ctx = ctx
    try:
        try:
            result = _run(control, options)
            control.check()
            status = "failed" if not result["ok"] else "partial" if result["partial"] else "completed"
        except CancelledError:
            result, status = None, "cancelled"
        except Exception as exc:
            logger.warning("MediaInfo sync failed (%s)", type(exc).__name__)
            result, status = {"ok": False, "message": "MediaInfo 同步失败"}, "failed"
        with _LOCK:
            if ctx.cancelled:
                result, status = None, "cancelled"
            message = result.get("message", "") if result else "MediaInfo 同步已取消"
            extra = {k: result.get(k, 0) for k in _COUNTERS} if result else {}
            if result:
                extra["progress_pct"] = 100
            ctx.finish(status=status, stage=status, result=result, message=message, extra=extra)
            _release(ctx.job_id)
        audit.audit_log_standalone(actor=audit.user_actor(actor_id), action="library_health.sync_mediainfo",
                                   summary=message[:200], target_type="library_health", target_id=options["root"],
                                   ip=ip, success=status == "completed")
    finally:
        _release(ctx.job_id)


def submit_mediainfo_sync(*, async_job, actor_id, ip, **options):
    global _ACTIVE
    control = _Control(options)
    if options["dry_run"]:
        return _run(control, options)
    job_id = f"mi_sync_{datetime.now():%Y%m%d_%H%M%S}_{secrets.token_hex(4)}"
    with _LOCK:
        if _ACTIVE:
            return {"ok": False, "code": "MEDIAINFO_SYNC_ALREADY_RUNNING", "job_id": _ACTIVE,
                    "message": "MediaInfo 同步任务正在运行"}
        _ACTIVE = job_id

    def cancelled():
        control.event.set()
        _release(job_id)

    try:
        snapshot = background_job_manager.submit(
            _NAMESPACE, lambda ctx: _worker(ctx, control, options, actor_id, ip),
            name="MediaInfo 同步", job_id=job_id, max_concurrency=1, sync=not async_job,
            cancel_event=control.event, on_cancel=cancelled,
            initial_payload={**dict.fromkeys(_COUNTERS, 0), "progress_pct": 0, "root": options["root"]},
        )
    except Exception:
        _release(job_id)
        raise
    if not async_job:
        return snapshot["result"] or {"ok": False, "message": snapshot["message"]}
    return {"ok": True, "accepted": True, "job_id": job_id, "status": "queued",
            **{k: options[k] for k in ("root", "use_sha1_cache", "use_emby_sync")}}


def get_mediainfo_job(job_id, *, cancel=False):
    with _LOCK:
        if cancel:
            snap = background_job_manager.cancel(_NAMESPACE, job_id, message="MediaInfo 同步已取消")
        else:
            snap = background_job_manager.get(_NAMESPACE, job_id)
        if not snap:
            raise not_found("LIBRARY_HEALTH_JOB_NOT_FOUND", "MediaInfo 任务不存在或已过期")
        if snap["cancel_requested"]:
            # A blocked response may still drain. Its writes are fenced by _Control.replace.
            _release(snap["job_id"])
            snap.update(status="cancelled", stage="cancelled", finished=True)
        return {**snap["extra"], **{k: snap[k] for k in ("job_id", "status", "stage", "message", "result")}}
