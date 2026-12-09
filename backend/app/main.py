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


def create_app(app_role: str | None = None) -> FastAPI:
    from app.services import core_client as _core_client
    from app.services.playback_sync import (
        get_app_role,
        is_dual_process_enabled,
        playback_state_watcher,
    )

    role = str(app_role or get_app_role()).strip().lower()
    if role not in {"all", "control", "playback"}:
        role = "all"
    local_core_ready = _core_client.is_local_core_available()
    split_playback = role == "control" and is_dual_process_enabled() and local_core_ready

    setup_logging()
    _prepare_db_environment()
    _ensure_proxy_image_cache_dir()
    # 接入驱动 token 落库回调（xunlei/aliyun/cloud189/123pan 刷新、轮转后写回 drive_accounts）
    install_adapter_config_savers()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if role == "playback":
            if not local_core_ready:
                logger.warning("playback 角色未检测到本地核心模块（dl2_redirect 缺失），仅启动健康检查与 503 兜底路由")
                yield
                return
            # v2.46.1 / v2.60.0 (M-2): 纯播放数据面（:8001）不跑迁移/定时调度/扫盘/STRM，
            # 显式等待 dl302_settings 表就绪（而非仅 SELECT 1），再只读启动播放反代与 5s 轻量配置监听
            import time as _time
            from sqlalchemy import text as _sa_text

            deadline = _time.monotonic() + 20.0
            while _time.monotonic() < deadline:
                try:
                    with SessionLocal() as _pdb:
                        _pdb.execute(_sa_text("SELECT id FROM dl302_settings LIMIT 1"))
                    break
                except Exception as _wait_exc:
                    logger.debug("playback role waiting for dl302_settings ready: %s", _wait_exc)
                    _time.sleep(0.5)
            try:
                from app.services import dl2_reverse_proxy

                if dl2_reverse_proxy.is_reverse_proxy_enabled():
                    dl2_reverse_proxy.reload_reverse_proxy()
            except Exception as e:
                logger.warning("播放面反代 302 插件启动失败: %s", e)
            try:
                from app.services import playback_accel

                playback_accel.refresh_accel_config_from_db()
            except Exception as e:
                logger.debug("播放面预加载 playback_accel 配置跳过: %s", e)
            playback_state_watcher.start()
            yield
            playback_state_watcher.stop()
            try:
                from app.services import dl2_reverse_proxy

                dl2_reverse_proxy.stop_reverse_proxy()
            except Exception as e:
                logger.debug("播放面反代 302 插件关闭异常: %s", e)
            try:
                from app.services.dl2_stream_proxy import shutdown_stream_proxy_client

                await shutdown_stream_proxy_client()
            except Exception as e:
                logger.debug("播放面流式代理异步客户端关闭异常: %s", e)
            # m-05: 播放面进程 (:8001) 停机同步收口后台作业引擎（Webhook/边缘告警线程），防止非优雅残留
            try:
                from app.services.background_jobs import background_job_manager

                background_job_manager.shutdown(wait_seconds=3.0)
            except Exception as e:
                logger.debug("播放面后台作业管理器关闭异常: %s", e)
            return

        # Wave 0 (T=0s, yield 前): 仅执行迁移、权限/遗留脱敏、脏锁/中断态清理与纯只读反代加载
        _run_db_migrations_if_needed()
        try:
            with SessionLocal() as db:
                ensure_permissions_and_roles(db)
                from app.services.backup_scheduler import migrate_legacy_backup_schedule_secrets
                from app.services.ai_agent.runtime import sanitize_legacy_agent_secrets
                from app.services.diagnostics import restore_diagnostic_mode_on_startup

                migrate_legacy_backup_schedule_secrets(db)
                sanitize_legacy_agent_secrets(db)
                restore_diagnostic_mode_on_startup(db)
                recover_running_sync_executions_on_startup(db)
                release_all_sync_task_locks_on_startup(db)
                recover_running_monitor_organize_runs_on_startup(db)
                release_all_monitor_organize_locks_on_startup(db)
                db.commit()
        except Exception as e:
            logger.warning("权限初始化失败: %s", e, exc_info=True)
        try:
            from app.services.library_repair.service import recover_library_repair_jobs_on_startup

            recover_library_repair_jobs_on_startup(mark_running_interrupted=True)
        except Exception as e:
            logger.warning("库内重整历史任务恢复失败: %s", e, exc_info=True)
        if not split_playback and local_core_ready:
            try:
                from app.services import dl2_reverse_proxy

                if dl2_reverse_proxy.is_reverse_proxy_enabled():
                    dl2_reverse_proxy.reload_reverse_proxy()
            except Exception as e:
                logger.warning("可选纯 Python 反代 302 插件启动失败: %s", e)

        # Wave 1 (T+3~8s) & Wave 2 (T+20~45s): 经轻量开机编排器错峰启动，彻底消除冷启前 60s SQLite 写锁惊群
        from app.services.startup_sequencer import StartupStep, startup_sequencer

        def _start_tg_user_monitor() -> None:
            from app.services.telegram_user_monitor import telegram_user_monitor_manager

            telegram_user_monitor_manager.start()

        def _start_local_monitor_watcher() -> None:
            from app.services.monitor_organize.local_watcher import local_monitor_watch_manager

            local_monitor_watch_manager.sync_watches()

        def _start_life_115_daemon() -> None:
            from app.services.lsdir_engine.life_115_daemon import life_115_realtime_daemon

            life_115_realtime_daemon.start()

        wave_steps: list[StartupStep] = [
            StartupStep(name="telegram_bot_manager", wave=1, delay_seconds=3.0, fn=telegram_bot_manager.start),
            StartupStep(name="telegram_user_monitor", wave=1, delay_seconds=4.0, fn=_start_tg_user_monitor),
            StartupStep(name="local_monitor_watcher", wave=1, delay_seconds=5.0, fn=_start_local_monitor_watcher),
        ]
        if bool(getattr(settings, "scheduler_enabled", True)):
            wave_steps.append(
                StartupStep(name="task_scheduler", wave=1, delay_seconds=8.0, fn=task_scheduler_manager.start)
            )
        wave_steps.extend(
            [
                StartupStep(name="life_115_realtime_daemon", wave=2, delay_seconds=20.0, fn=_start_life_115_daemon),
                StartupStep(
                    name="recover_lsdir_scans",
                    wave=2,
                    delay_seconds=30.0,
                    fn=recover_incomplete_drive_account_lsdir_scans,
                ),
                StartupStep(
                    name="recover_static_scans",
                    wave=2,
                    delay_seconds=45.0,
                    fn=recover_incomplete_drive_account_static_scans,
                ),
            ]
        )
        startup_sequencer.start(wave_steps)
        yield
        try:
            startup_sequencer.stop(wait_seconds=1.0)
        except Exception as e:
            logger.debug("开机错峰编排器停止异常: %s", e)
        if not split_playback and local_core_ready:
            try:
                from app.services import dl2_reverse_proxy

                dl2_reverse_proxy.stop_reverse_proxy()
            except Exception as e:
                logger.debug("可选纯 Python 反代 302 插件关闭异常: %s", e)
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
        telegram_bot_manager.shutdown()
        if bool(getattr(settings, "scheduler_enabled", True)):
            task_scheduler_manager.shutdown()
        try:
            from app.services.drive_account_lsdir_scan import pause_all_running_scans

            pause_all_running_scans()
        except Exception as e:
            logger.debug("活跃扫盘协作暂停异常: %s", e)
        try:
            from app.services.post_ingest_pipeline import post_ingest_pipeline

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
            logger.debug("缓存新鲜度协调器关闭异常: %s", e)
        if local_core_ready:
            try:
                from app.services.dl2_stream_proxy import shutdown_stream_proxy_client

                await shutdown_stream_proxy_client()
            except Exception as e:
                logger.debug("流式代理异步客户端关闭异常: %s", e)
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

    if role == "playback":
        # v2.46.1 / v2.61.0: 独立播放数据面仅挂载健康探针、/internal/v1/*、/api/dl2/*、/dl2/*、/dl/* 与 /dav/*
        app.include_router(health_router, prefix=settings.api_prefix)
        if local_core_ready:
            from app.api.routes.core_internal import router as core_internal_router
            from app.api.routes.dl2 import router as dl2_router, stats_router as dl2_stats_router
            from app.api.routes.dl2_probe import router as dl2_probe_router
            from app.api.routes.webdav import router as webdav_router

            app.include_router(core_internal_router, prefix="/internal/v1")
            app.include_router(dl2_stats_router, prefix=f"{settings.api_prefix}/dl2")
            app.include_router(dl2_probe_router, prefix=f"{settings.api_prefix}/dl2")
            app.include_router(dl2_router)
            app.include_router(webdav_router)
        else:
            from app.api.routes.core_absent_fallback import router as core_absent_router

            app.include_router(core_absent_router)
        return app

    app.include_router(api_router, prefix=settings.api_prefix)
    app.include_router(drive_provider_internal_router, prefix="/api/internal/drive-provider/v1")
    if local_core_ready:
        from app.api.routes.core_internal import router as core_internal_router
        from app.api.routes.dl2 import router as dl2_router, stats_router as dl2_stats_router
        from app.api.routes.dl2_probe import router as dl2_probe_router
        from app.api.routes.webdav import router as webdav_router

        app.include_router(dl2_stats_router, prefix=f"{settings.api_prefix}/dl2", tags=["dl2"])
        app.include_router(dl2_probe_router, prefix=f"{settings.api_prefix}/dl2", tags=["dl2"])
        app.include_router(core_internal_router, prefix="/internal/v1")
        app.include_router(dl2_router)
        app.include_router(webdav_router)
    else:
        from app.api.routes.core_absent_fallback import router as core_absent_router

        app.include_router(core_absent_router)
    return app


app = create_app()
