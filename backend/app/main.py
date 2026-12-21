from __future__ import annotations

from contextlib import asynccontextmanager
import faulthandler
import logging
import os
from pathlib import Path
import threading

# v2.37.10: Alpine (musl) 默认线程栈仅 128 KB，在 ThreadPoolExecutor 内执行 TLS/SQLAlchemy/regex 易触发栈溢出 SIGSEGV；
# 统一提升新建线程栈至 2 MiB 并开启 faulthandler 以便原生异常可追溯。
try:
    faulthandler.enable()
except Exception as _fh_exc:
    logging.getLogger(__name__).debug("faulthandler.enable skipped: %s", _fh_exc)
try:
    if threading.stack_size() < 2 * 1024 * 1024:
        threading.stack_size(2 * 1024 * 1024)
except (ValueError, RuntimeError) as _ss_exc:
    logging.getLogger(__name__).debug("threading.stack_size skipped: %s", _ss_exc)

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from alembic import command
from alembic.config import Config

from app.api.router import api_router
from app.core.exception_handlers import api_error_handler, http_error_handler, validation_error_handler
from app.core.errors import ApiError
from app.core.logging import setup_logging
from app.core.settings import settings
from app.db.session import SessionLocal, driver
from app.extensions.runtime.telegram_bot_manager import telegram_bot_manager
from app.extensions.runtime.task_scheduler import task_scheduler_manager
from app.extensions.runtime.adapter_credential_store import install_adapter_config_savers
from app.middlewares.timing import TimingMiddleware
from app.services.proxy_image_cache import ensure_dir, resolve_proxy_image_cache_dir
from app.services.drive_account_lsdir_scan import recover_incomplete_drive_account_lsdir_scans, recover_incomplete_drive_account_static_scans
from app.services.monitor_organize.runner import (
    recover_running_monitor_organize_runs_on_startup,
    release_all_monitor_organize_locks_on_startup,
)
from app.services.sync_execution_recovery import recover_running_sync_executions_on_startup, release_all_sync_task_locks_on_startup
from app.services.setup import ensure_permissions_and_roles


logger = logging.getLogger(__name__)


def _prepare_db_environment() -> None:
    driver.prepare_environment()


def _ensure_proxy_image_cache_dir() -> None:
    path = resolve_proxy_image_cache_dir(
        app_data_dir=settings.resolved_app_data_dir,
        database_url=settings.database_url,
        explicit_dir=settings.media_proxy_image_cache_dir,
    )
    ensure_dir(path)


def _run_db_migrations_if_needed() -> None:
    flag = os.getenv("RUN_MIGRATIONS", "1").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return

    backend_dir = Path(__file__).resolve().parents[1]
    alembic_ini = backend_dir / "alembic.ini"
    cfg = Config(str(alembic_ini))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("prepend_sys_path", str(backend_dir))
    command.upgrade(cfg, "head")
    setup_logging(force=True)


class _NormalizeApiTrailingSlashMiddleware:
    """BUG-R2-15: 统一去掉 `/api/.../` 尾斜杠再交由路由分发，避免 307 丢端口或被前端 Nginx 兜底为 HTML。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = scope.get("path") or ""
            if path.startswith("/api/") and len(path) > 5 and path.endswith("/"):
                scope = dict(scope)
                scope["path"] = path.rstrip("/")
        await self.app(scope, receive, send)


def _push_initial_dataplane_snapshot() -> None:
    from app.services import uds_control_service as _uds

    _uds.push_dataplane_snapshot()


def _reset_process_shutdown_latches() -> None:
    """Wave 0 纯内存复位：防止同进程多次启停 lifespan 时残留停机哨兵拦截站内直推/局部刷新/伴随镜像。"""
    for _label, _mod_path, _fn_name in (
        ("internal_hook", "app.services.monitor_organize.internal_hook", "reset_internal_hook_state"),
        ("media_refresh", "app.services.dl302_strm_parts.media_refresh", "reset_media_refresh_shutdown"),
        ("sidecar_mirror", "app.services.dl302_strm_parts.sidecar_mirror", "reset_sidecar_mirror_shutdown"),
    ):
        try:
            import importlib

            getattr(importlib.import_module(_mod_path), _fn_name)()
        except Exception as _exc:
            logger.debug("Wave 0 复位停机哨兵忽略 (%s): %s", _label, _exc)


def _shutdown(startup_sequencer) -> None:
    """Stop producers, drain accepted work, then persist final access records and checkpoint WAL."""
    from app.services import core_client as _core_client

    try:
        startup_sequencer.stop(wait_seconds=1.0)
    except Exception as e:
        logger.debug("开机错峰编排器停止异常: %s", e)
    try:
        if bool(getattr(settings, "scheduler_enabled", True)):
            task_scheduler_manager.shutdown()
    except Exception as exc:
        logger.warning("调度器停止异常: %s", exc)
    try:
        from app.services.lsdir_engine.life_115_daemon import life_115_realtime_daemon

        life_115_realtime_daemon.stop()
    except Exception as e:
        logger.debug("115 生活事件高频实时监听器关闭异常: %s", e)
    try:
        from app.services.monitor_organize.local_watcher import local_monitor_watch_manager

        local_monitor_watch_manager.stop(shutdown_executor=True)
    except Exception as e:
        logger.debug("本地监控源实时监听器关闭异常: %s", e)
    try:
        from app.services.telegram_user_monitor import telegram_user_monitor_manager

        telegram_user_monitor_manager.shutdown()
    except Exception as e:
        logger.debug("Telegram 个人账号群组监控器关闭异常: %s", e)
    try:
        telegram_bot_manager.shutdown()
    except Exception as exc:
        logger.warning("Telegram Bot 停止异常: %s", exc)
    try:
        from app.services.drive_account_lsdir_scan import pause_all_running_scans

        pause_all_running_scans()
    except Exception as e:
        logger.debug("活跃扫盘协作暂停异常: %s", e)
    try:
        from app.services.background_jobs import background_job_manager
        from app.services.post_ingest_pipeline import post_ingest_pipeline

        try:
            post_ingest_pipeline.flush_now(sync=False)
            if not background_job_manager.wait_idle(timeout_seconds=6.0, namespaces={"post_ingest"}):
                logger.warning("入库后处理未能在停机等待期内排空，正在请求协作停止")
        finally:
            post_ingest_pipeline.shutdown(wait_seconds=5.0)
    except Exception as e:
        logger.debug("入库后处理编排管线关闭异常: %s", e)
    try:
        from app.services.outbound_probe_coordinator import outbound_probe_coordinator

        outbound_probe_coordinator.shutdown(wait=False)
    except Exception as e:
        logger.debug("出网探测调度协调器关闭异常: %s", e)
    try:
        from app.services.cache_freshness_coordinator import shutdown_coordinator

        shutdown_coordinator()
    except Exception as e:
        logger.debug("缓存/通知聚合定时器关闭异常: %s", e)
    for _shutdown_label, _mod_path, _fn_name in (
        ("library_repair", "app.services.library_repair.service", "shutdown_library_repair_executor"),
        ("dl302_strm", "app.services.dl302_strm", "shutdown_strm_sync_executor"),
        ("native_cas", "app.services.native_cas", "shutdown_native_cas_executor"),
    ):
        try:
            import importlib

            _mod = importlib.import_module(_mod_path)
            getattr(_mod, _fn_name)(wait=False)
        except Exception as _sd_exc:
            logger.debug("后台任务协作取消钩子异常 (%s): %s", _shutdown_label, _sd_exc)
    try:
        from app.services.background_jobs import background_job_manager

        background_job_manager.shutdown(wait_seconds=10.0)
    except Exception as e:
        logger.debug("后台异步作业管理器关闭异常: %s", e)
    for _shutdown_label, _mod_path, _fn_name in (
        ("monitor_organize", "app.services.monitor_organize.runner", "shutdown_organize_executor"),
        ("custom_plugins", "app.services.custom_plugins", "shutdown_custom_plugin_executor"),
        ("cas_automation", "app.services.cas_automation", "shutdown_cas_automation"),
        ("drive_provider", "app.services.drive_provider_service", "shutdown_drive_provider_pool"),
    ):
        try:
            import importlib

            _mod = importlib.import_module(_mod_path)
            getattr(_mod, _fn_name)(wait=False)
        except Exception as _sd_exc:
            logger.debug("后台线程池关闭异常 (%s): %s", _shutdown_label, _sd_exc)

    try:
        _core_client.stop_playback_replica_maintenance()
    except Exception as exc:
        logger.warning("副本访问记录刷盘异常: %s", exc)
    try:
        from app.services.notifications.sender import flush_window_aggregated_notifications

        with SessionLocal() as db:
            db.info["notification_worker"] = True
            flush_window_aggregated_notifications(db, force=True)
            db.commit()
    except Exception as exc:
        logger.warning("停机发送聚合通知异常: %s", exc)
    try:
        from app.db.session import engine

        if engine.dialect.name == "sqlite":
            with engine.connect() as conn:
                conn.exec_driver_sql("PRAGMA wal_checkpoint(PASSIVE)").close()
    except Exception as exc:
        logger.warning("停机 WAL 检查点未完成，保留日志供下次启动恢复: %s", exc)


def create_app(app_role: str | None = None) -> FastAPI:
    from app.services import core_client as _core_client
    from app.services.playback_sync import (
        get_app_role,
        is_dual_process_enabled,
        playback_state_watcher,
    )

    role = str(app_role or get_app_role()).strip().lower()
    if role not in {"all", "control"}:
        role = "all"
    engine_mode = _core_client.get_core_mode()

    setup_logging()
    _prepare_db_environment()
    _ensure_proxy_image_cache_dir()
    # 接入驱动 token 落库回调（xunlei/aliyun/cloud189/123pan 刷新、轮转后写回 drive_accounts）
    install_adapter_config_savers()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Wave 0 (T=0s, yield 前): 仅执行迁移、权限/遗留脱敏与脏锁/中断态清理
        _reset_process_shutdown_latches()
        _run_db_migrations_if_needed()
        try:
            with SessionLocal() as db:
                ensure_permissions_and_roles(db)
                from app.services.backup_scheduler import migrate_legacy_backup_schedule_secrets
                from app.services.sync_plugin_legacy_migration import migrate_retired_legacy_media_sync_plugins
                from app.services.ai_agent.runtime import sanitize_legacy_agent_secrets
                from app.services.diagnostics import restore_diagnostic_mode_on_startup
                from app.services.runtime_memory_profile import hydrate_runtime_memory_profile_on_startup
                from app.services.workflow_engine import recover_running_workflow_runs_on_startup

                migrate_legacy_backup_schedule_secrets(db)
                migrate_retired_legacy_media_sync_plugins(db)
                sanitize_legacy_agent_secrets(db)
                restore_diagnostic_mode_on_startup(db)
                recover_running_sync_executions_on_startup(db)
                release_all_sync_task_locks_on_startup(db)
                recover_running_monitor_organize_runs_on_startup(db)
                release_all_monitor_organize_locks_on_startup(db)
                hydrate_runtime_memory_profile_on_startup(db)
                recover_running_workflow_runs_on_startup(db)
                db.commit()
        except Exception as e:
            logger.warning("权限初始化失败: %s", e, exc_info=True)
        try:
            from app.services.library_repair.service import recover_library_repair_jobs_on_startup

            recover_library_repair_jobs_on_startup(mark_running_interrupted=True)
        except Exception as e:
            logger.warning("库内重整历史任务恢复失败: %s", e, exc_info=True)
        if _core_client.get_core_mode() != "external":
            try:
                from app.services.startup_sequencer import reconcile_zombie_cas_tasks_wave0

                reconcile_zombie_cas_tasks_wave0()
            except Exception as e:
                logger.warning("Wave 0 CAS 僵尸任务自愈失败: %s", e, exc_info=True)

        # Wave 1 (T+3~8s) & Wave 2 (T+20~45s): 经轻量开机编排器错峰启动，彻底消除冷启前 60s SQLite 写锁惊群
        from app.services.startup_sequencer import StartupStep, startup_sequencer

        from app.services._parts_a3a import listeners

        def _start_local_monitor_watcher() -> None:
            from app.services.monitor_organize.local_watcher import local_monitor_watch_manager

            local_monitor_watch_manager.sync_watches()

        from app.services import startup_sequencer as _sq

        from app.services.monitor_organize.recovery import recover_on_startup

        wave_steps: list[StartupStep] = [
            StartupStep(name="recover_monitor_organize", wave=2, delay_seconds=15.0, fn=recover_on_startup),
            StartupStep(name="hydrate_playback_write_budget", wave=1, delay_seconds=0.5, fn=_sq.run_wave1_hydrate_playback_write_budget),
            StartupStep(name="telegram_bot_manager", wave=1, delay_seconds=3.0, fn=listeners.start_bot),
            StartupStep(name="telegram_user_monitor", wave=1, delay_seconds=4.0, fn=listeners.start_user),
            StartupStep(name="local_monitor_watcher", wave=1, delay_seconds=5.0, fn=_start_local_monitor_watcher),
        ]
        core_mode = _core_client.get_core_mode()
        if core_mode == "inprocess":
            wave_steps.append(StartupStep(name="dataplane_snapshot_warmup", wave=1, delay_seconds=1.0, fn=_push_initial_dataplane_snapshot))
        elif core_mode == "external":
            wave_steps.append(StartupStep(name="cas_zombie_reconcile", wave=1, delay_seconds=5.5, fn=_core_client.reconcile_zombie_cas_tasks_on_startup))
        if bool(getattr(settings, "scheduler_enabled", True)):
            wave_steps.append(StartupStep(name="task_scheduler", wave=1, delay_seconds=8.0, fn=task_scheduler_manager.start))
        wave_steps.extend(
            [
                StartupStep(name="life_115_realtime_daemon", wave=2, delay_seconds=20.0, fn=listeners.start_life),
                StartupStep(name="recover_lsdir_scans", wave=2, delay_seconds=30.0, fn=recover_incomplete_drive_account_lsdir_scans, should_run=_sq.should_run_wave2_recover_lsdir),
                StartupStep(name="migrate_strm_manifest_to_db", wave=2, delay_seconds=35.0, fn=_sq.run_wave2_strm_manifest_migration_step, should_run=_sq.should_run_wave2_strm_manifest_migration),
                StartupStep(name="migrate_dl302_db_to_primary", wave=2, delay_seconds=38.0, fn=_sq.run_wave2_dl302_db_migration_step, should_run=_sq.should_run_wave2_dl302_db_migration),
                StartupStep(name="recover_storage_mutations", wave=2, delay_seconds=40.0, fn=_sq.run_wave2_storage_mutations),
                StartupStep(name="playback_replica_maintenance", wave=2, delay_seconds=42.0, fn=_core_client.start_playback_replica_maintenance),
                StartupStep(name="recover_static_scans", wave=2, delay_seconds=45.0, fn=recover_incomplete_drive_account_static_scans, should_run=_sq.should_run_wave2_recover_static_scans),
                StartupStep(name="drama_slot_backfill", wave=2, delay_seconds=48.0,
                            fn=_sq.run_wave2_drama_slots, should_run=_sq.should_run_wave2_drama_slots),
            ]
        )
        listeners.set_active(True)
        try:
            startup_sequencer.start(wave_steps)
            yield
        finally:
            listeners.set_active(False)
            _shutdown(startup_sequencer)

    from app.core.deps import require_permissions
    from app.core.json_utc import UTCJSONResponse
    from app.core.permissions import USER_READ
    from app.core.version import APP_VERSION
    from fastapi import Depends
    from fastapi.responses import JSONResponse

    expose_docs = bool(getattr(settings, "expose_api_docs", False))
    app = FastAPI(
        title=settings.app_name,
        version=APP_VERSION,
        openapi_url="/api/openapi.json" if expose_docs else None,
        docs_url="/api/docs" if expose_docs else None,
        redoc_url="/api/redoc" if expose_docs else None,
        default_response_class=UTCJSONResponse,
        lifespan=lifespan,
    )
    app.state.app_role = role

    # BUG-027: 默认关闭公开 /api/docs 与 /api/redoc，但保留需管理员/user:read 鉴权的 /api/openapi.json
    # 既防止未登录接口信息暴露，又支持 F-012 B-1 持 token 导出 OpenAPI 契约
    if not expose_docs:
        @app.get(
            "/api/openapi.json",
            include_in_schema=False,
            dependencies=[Depends(require_permissions(USER_READ))],
        )
        def _protected_openapi():
            return JSONResponse(app.openapi())

    app.add_middleware(TimingMiddleware)
    app.add_middleware(_NormalizeApiTrailingSlashMiddleware)

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[str(o) for o in settings.cors_origins],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, http_error_handler)

    # 兜底确保核心钩子（unknown_error_logger / writer_holder_provider / io_guard）在应用创建期完成注册
    from app.services import (  # noqa: F401
        operation_logs as _ensure_op_logs,
        task_heartbeat as _ensure_task_heartbeat,
        write_gate as _ensure_write_gate,
    )

    from app.api.routes.drive_provider_internal import router as drive_provider_internal_router
    from app.api.routes.health import router as health_router

    app.include_router(api_router, prefix=settings.api_prefix)
    app.include_router(drive_provider_internal_router, prefix="/api/internal/drive-provider/v1")
    _mount_core_routes(app, engine_mode)
    return app


def _mount_core_routes(app, engine_mode):
    if engine_mode == "external":
        from app.api.routes.core_absent_fallback import external_router
        app.include_router(external_router)
    elif engine_mode == "inprocess":
        from app.api.routes.routing_internal import router as routing_internal_router
        app.include_router(routing_internal_router, prefix="/internal/v1/routing")
        from app.api.routes.dl2 import router as dl2_router, stats_router as dl2_stats_router
        from app.api.routes.dl2_probe import router as dl2_probe_router
        from app.api.routes.uds_control import router as uds_control_router

        app.include_router(dl2_stats_router, prefix=f"{settings.api_prefix}/dl2", tags=["dl2"])
        app.include_router(dl2_probe_router, prefix=f"{settings.api_prefix}/dl2", tags=["dl2"])
        app.include_router(uds_control_router, prefix="/uds/v1")
        app.include_router(dl2_router)
    else:
        from app.api.routes.core_absent_fallback import router as core_absent_router

        app.include_router(core_absent_router)


app = create_app()
