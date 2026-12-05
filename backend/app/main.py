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


def create_app() -> FastAPI:
    setup_logging()
    _prepare_db_environment()
    _ensure_proxy_image_cache_dir()
    # 接入驱动 token 落库回调（xunlei/aliyun/cloud189/123pan 刷新、轮转后写回 drive_accounts）
    install_adapter_config_savers()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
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
            recover_incomplete_drive_account_lsdir_scans()
        except Exception as e:
            logger.warning("lsdir 扫描恢复失败: %s", e, exc_info=True)
        try:
            recover_incomplete_drive_account_static_scans()
        except Exception as e:
            logger.warning("静态 lsdir 扫描恢复失败: %s", e, exc_info=True)
        try:
            from app.services.library_repair.service import recover_library_repair_jobs_on_startup

            recover_library_repair_jobs_on_startup(mark_running_interrupted=True)
        except Exception as e:
            logger.warning("库内重整历史任务恢复失败: %s", e, exc_info=True)
        if bool(getattr(settings, "scheduler_enabled", True)):
            task_scheduler_manager.start()
        telegram_bot_manager.start()
        try:
            from app.services.telegram_user_monitor import telegram_user_monitor_manager

            telegram_user_monitor_manager.start()
        except Exception as e:
            logger.warning("Telegram 个人账号群组监控器启动失败: %s", e)
        try:
            from app.services import dl2_reverse_proxy

            if dl2_reverse_proxy.is_reverse_proxy_enabled():
                dl2_reverse_proxy.reload_reverse_proxy()
        except Exception as e:
            logger.warning("可选纯 Python 反代 302 插件启动失败: %s", e)
        yield
        try:
            from app.services import dl2_reverse_proxy

            dl2_reverse_proxy.stop_reverse_proxy()
        except Exception as e:
            logger.debug("可选纯 Python 反代 302 插件关闭异常: %s", e)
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
            from app.services.cache_freshness_coordinator import shutdown_coordinator

            shutdown_coordinator()
        except Exception as e:
            logger.debug("缓存新鲜度协调器关闭异常: %s", e)
        try:
            from app.services.dl2_stream_proxy import shutdown_stream_proxy_client

            await shutdown_stream_proxy_client()
        except Exception as e:
            logger.debug("流式代理异步客户端关闭异常: %s", e)
        try:
            from app.services.background_jobs import background_job_manager

            background_job_manager.shutdown(wait_seconds=10.0)
        except Exception as e:
            logger.debug("后台异步作业管理器关闭异常: %s", e)
        for _shutdown_label, _mod_path, _fn_name in (
            ("monitor_organize", "app.services.monitor_organize.runner", "shutdown_organize_executor"),
            ("library_repair", "app.services.library_repair.service", "shutdown_library_repair_executor"),
            ("dl302_strm", "app.services.dl302_strm", "shutdown_strm_sync_executor"),
            ("sync_task_triggers", "app.services.sync_task_triggers", "shutdown_sync_trigger_executor"),
            ("drive_signin", "app.services.drive_account_signin_jobs", "shutdown_drive_signin_executor"),
            ("cas_automation", "app.services.cas_automation", "shutdown_cas_automation"),
            ("native_cas", "app.services.native_cas", "shutdown_native_cas_executor"),
            ("tmdb_cache", "app.services.tmdb_cache", "shutdown_tmdb_cache_executors"),
            ("media_discovery", "app.services.media_discovery", "shutdown_media_discovery_executor"),
            ("custom_plugins", "app.services.custom_plugins", "shutdown_custom_plugin_executor"),
            ("telegram_capture", "app.services.telegram_capture", "shutdown_telegram_capture_executor"),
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

    app.include_router(api_router, prefix=settings.api_prefix)
    from app.api.routes.dl2 import router as dl2_router
    from app.api.routes.webdav import router as webdav_router

    app.include_router(dl2_router)
    app.include_router(webdav_router)
    return app


app = create_app()
