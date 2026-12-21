"""Manual and scheduled runs share one job slot and the manager's history."""
import logging
from threading import Event

from app.core.errors import ApiError, bad_request, conflict
from app.core.net_safety import scrub_sensitive_text
from app.db.session import session_scope
from app.services import pro_engine_bridge
from app.services.background_jobs import background_job_manager
from app.services.builtin_extensions import is_builtin_module_enabled

from .config_store import load_config

NAME = "music_strm"


def _ready(*, scheduled):
    pro_engine_bridge.require_pro("音乐流 STRM 属于 Pro 进阶能力，请在『设置 → 授权与版本』激活 Pro 后使用。")
    with session_scope(auto_commit=False) as db:
        if not is_builtin_module_enabled(db, NAME):
            raise bad_request("VALIDATION_ERROR", scrub_sensitive_text("请先启用音乐流 STRM 插件。"))
        try:
            config = load_config(db)
        except ValueError as exc:
            raise bad_request("VALIDATION_ERROR", scrub_sensitive_text(str(exc))) from exc
        if not any(s["enabled"] for s in config["sources"]) or (scheduled and not config["interval_hours"]):
            raise bad_request("VALIDATION_ERROR", scrub_sensitive_text("请先配置并启用音乐来源。"))
        return config


def submit(*, scheduled=False):
    _ready(scheduled=scheduled)
    cancel_event = Event()

    def work(ctx):
        from .engine import MusicSync

        def progress(done, total):
            ctx.update(done=done, total=total, message=scrub_sensitive_text("正在同步音乐文件。"))

        try:
            config = _ready(scheduled=scheduled)
            return MusicSync(config, cancel_event=ctx.cancel_event, progress=progress).run()
        except Exception:
            return {"ok": False, "message": scrub_sensitive_text("同步未完成，请检查插件设置和本地目录。")}

    job = background_job_manager.submit(
        NAME, work, name="音乐流同步", namespace_label="音乐流同步", max_concurrency=1,
        dedup_key=NAME, on_duplicate="raise", cancel_event=cancel_event, on_cancel=cancel_event.set,
        duplicate_exc_factory=lambda _: conflict("VALIDATION_ERROR", scrub_sensitive_text("音乐正在同步，请勿重复启动。")),
    )
    return {"ok": True, "job_id": job["job_id"]}


def scheduled_sync():
    try:
        submit(scheduled=True)
    except ApiError as exc:
        logging.getLogger(__name__).info("音乐定时同步已跳过，%s", scrub_sensitive_text(exc.message))


def cancel():
    for job in background_job_manager.list_jobs(NAME, limit=1):
        if not job["finished"]:
            background_job_manager.cancel(NAME, job["job_id"], message=scrub_sensitive_text("正在停止同步。"))
            return True
    return False


def status():
    history = []
    progress = None
    for job in background_job_manager.list_jobs(NAME, limit=11):
        if not job["finished"]:
            progress = {"done": job["done"], "total": job["total"], "stopping": job["cancel_requested"]}
            continue
        result = job.get("result") or {}
        message = "已停止同步。" if job["status"] == "cancelled" else result.get("message") or "同步未完成。"
        history.append({
            **{k: int(result.get(k) or 0) for k in ("strm", "lyrics", "covers", "skipped", "deleted", "errors")},
            "message": scrub_sensitive_text(message), "finished_at": job["finished_at"],
            "ok": job["status"] == "completed" and bool(result.get("ok")),
        })
    return {"running": progress is not None, "progress": progress, "history": history[:10]}
