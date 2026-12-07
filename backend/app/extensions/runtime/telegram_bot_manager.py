from __future__ import annotations

import logging
import threading
import time

from sqlalchemy.exc import OperationalError

from app.db.session import SessionLocal, is_lock_error
from app.services import operation_logs
from app.services.telegram_bot.client import TelegramBotClient
from app.services.telegram_bot.config import (
    TelegramBotConfig,
    humanize_telegram_error,
    is_telegram_api_business_error,
    is_telegram_local_db_error,
    load_telegram_bot_config,
    sanitize_telegram_error,
)
from app.services.telegram_bot.handlers import TelegramBotHandler
from app.services.telegram_bot.session_store import get_last_update_id, mark_poll_error, mark_polled, save_last_update_id


logger = logging.getLogger(__name__)


def _commit_with_retry(db, *, attempts: int = 3, base_delay: float = 0.2) -> None:
    for attempt in range(1, attempts + 1):
        try:
            db.commit()
            return
        except OperationalError as exc:
            db.rollback()
            if attempt < attempts and is_lock_error(exc):
                time.sleep(base_delay * attempt)
                continue
            raise


def _run_db_op_with_retry(op_fn, *, attempts: int = 5, base_delay: float = 0.35):
    """在独立短会话内执行数据库读写与提交，覆盖 `flush()` 与 `commit()` 阶段的 SQLite 写锁重试。"""
    for attempt in range(1, attempts + 1):
        with SessionLocal() as db:
            try:
                result = op_fn(db)
                db.commit()
                return result
            except OperationalError as exc:
                db.rollback()
                if attempt < attempts and is_lock_error(exc):
                    time.sleep(base_delay * attempt)
                    continue
                raise


class TelegramBotManager:
    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wakeup = threading.Event()
        self._config_signature: tuple[str, int, str, bool, str, str, str, str, str] | None = None
        self._client: TelegramBotClient | None = None
        self._handler: TelegramBotHandler | None = None
        self._last_logged_err: str = ""
        self._last_logged_err_at: float = 0.0
        self._had_poll_error: bool = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._wakeup.clear()
        self._thread = threading.Thread(target=self._run, name="telegram-bot-manager", daemon=True)
        self._thread.start()

    def reload(self) -> None:
        """保存 Bot 配置后立即唤醒后台轮询线程，跳过退避休眠并用新配置重连。"""
        self._config_signature = None
        self._wakeup.set()

    def shutdown(self) -> None:
        self._stop.set()
        self._wakeup.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def _record_bot_log(
        self,
        *,
        action: str,
        status: str,
        summary: str,
        error_message: str | None = None,
        detail: dict | None = None,
    ) -> None:
        safe_summary = sanitize_telegram_error(summary)[:240]
        safe_err = sanitize_telegram_error(error_message)[:500] if error_message else None
        try:
            # M-25: 经由 _run_db_op_with_retry 在每次锁重试时于新会话重建 OperationLog，避免 rollback 后空提交静默丢日志
            _run_db_op_with_retry(
                lambda db: operation_logs.write_operation_log(
                    db,
                    module="telegram",
                    action=action,
                    status=status,
                    trigger="scheduler",
                    target_type="telegram_bot",
                    target_id="default",
                    target_name="Telegram 机器人",
                    summary=safe_summary,
                    error_message=safe_err,
                    detail=detail,
                ),
                attempts=4,
                base_delay=0.25,
            )
        except Exception as log_exc:
            logger.debug("write telegram bot operation log failed: %s", log_exc)

    def _load_runtime(self) -> tuple[TelegramBotConfig | None, TelegramBotClient | None, TelegramBotHandler | None]:
        with SessionLocal() as db:
            config = load_telegram_bot_config(db)
        if not config.enabled:
            return None, None, None
        signature = (
            config.token,
            config.user_id,
            config.api_host,
            config.channel_enabled,
            config.proxy_scheme,
            config.proxy_host,
            config.proxy_port,
            config.proxy_auth,
            config.fallback_proxy_url,
        )
        if signature != self._config_signature or self._client is None or self._handler is None:
            self._client = TelegramBotClient(config)
            self._handler = TelegramBotHandler(client=self._client, config=config)
            self._config_signature = signature
            try:
                self._client.set_my_commands(
                    [
                        {"command": "start", "description": "启动控制台"},
                        {"command": "menu", "description": "主菜单"},
                        {"command": "ai", "description": "AI 智能体对话"},
                        {"command": "tasks", "description": "任务管理"},
                        {"command": "sync", "description": "同步任务"},
                        {"command": "search", "description": "搜片与追剧"},
                        {"command": "strm", "description": "一键生成 STRM"},
                        {"command": "health", "description": "媒体库健康与 MediaInfo"},
                        {"command": "offline", "description": "115 离线任务"},
                        {"command": "accounts", "description": "账号管理"},
                        {"command": "settings", "description": "系统设置"},
                        {"command": "status", "description": "运行状态"},
                        {"command": "cancel", "description": "退出当前模式"},
                    ]
                )
                self._record_bot_log(
                    action="bot_connect",
                    status="success",
                    summary=f"机器人已初始化并注册指令菜单（出口：{config.proxy_summary}）",
                    detail={"proxy_source": config.proxy_source, "proxy_summary": config.proxy_summary},
                )
            except Exception as exc:
                safe_err = sanitize_telegram_error(str(exc))
                logger.warning("telegram setMyCommands failed: %s", safe_err)
                ctx_tag = "已连通 Telegram API" if is_telegram_api_business_error(safe_err) else f"出口：{config.proxy_summary}"
                self._record_bot_log(
                    action="bot_connect",
                    status="failed",
                    summary=f"初始化指令菜单失败（{ctx_tag}）：{humanize_telegram_error(safe_err)}",
                    error_message=safe_err,
                    detail={"proxy_source": config.proxy_source, "proxy_summary": config.proxy_summary},
                )
        return config, self._client, self._handler

    def _run(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            self._wakeup.clear()
            config, client, handler = self._load_runtime()
            if not config or not client or not handler:
                self._wakeup.wait(timeout=5.0)
                continue
            try:
                last_update_id = _run_db_op_with_retry(get_last_update_id, attempts=5, base_delay=0.35)
                updates = client.get_updates(offset=last_update_id + 1, timeout=20)
                try:
                    _run_db_op_with_retry(mark_polled, attempts=5, base_delay=0.35)
                except OperationalError as poll_db_exc:
                    if is_lock_error(poll_db_exc):
                        # 心跳时间戳写入遇到大扫盘写锁时降级跳过，不中断已拉取消息的处理，也不误报代理异常
                        logger.info(
                            "telegram mark_polled skipped due to transient sqlite lock (polling healthy): %s",
                            sanitize_telegram_error(str(poll_db_exc))[:160],
                        )
                    else:
                        raise
                if self._had_poll_error:
                    self._had_poll_error = False
                    self._last_logged_err = ""
                    self._record_bot_log(
                        action="bot_poll",
                        status="success",
                        summary=f"机器人轮询已恢复正常（出口：{config.proxy_summary}）",
                        detail={"proxy_source": config.proxy_source},
                    )
                for update in updates:
                    if self._stop.is_set():
                        break
                    update_id = int(update.get("update_id") or 0)
                    try:
                        handler.handle_update(update)
                    except Exception as exc:
                        safe_err = sanitize_telegram_error(str(exc))
                        logger.warning("telegram update handling failed update_id=%s err=%s", update_id or None, safe_err)
                        try:
                            _run_db_op_with_retry(
                                lambda db, _uid=update_id, _err=safe_err: mark_poll_error(db, f"update_id={_uid or 0}: {_err}"),
                                attempts=4,
                                base_delay=0.3,
                            )
                        except Exception as persist_upd_exc:
                            logger.warning("telegram update error persist failed: %s", persist_upd_exc)
                        self._record_bot_log(
                            action="bot_update",
                            status="failed",
                            summary=f"处理消息 update_id={update_id or 0} 失败：{humanize_telegram_error(safe_err)}",
                            error_message=safe_err,
                        )
                    finally:
                        if update_id > 0:
                            _run_db_op_with_retry(
                                lambda db, _uid=update_id: save_last_update_id(db, _uid),
                                attempts=5,
                                base_delay=0.35,
                            )
                backoff = 2.0
            except Exception as exc:
                safe_err = sanitize_telegram_error(str(exc))
                logger.warning("telegram polling loop failed: %s", safe_err)
                try:
                    _run_db_op_with_retry(
                        lambda db, _err=safe_err: mark_poll_error(db, _err),
                        attempts=4,
                        base_delay=0.3,
                    )
                except Exception as persist_exc:
                    logger.warning("telegram poll error state persist failed: %s", persist_exc)
                self._had_poll_error = True
                now_mono = time.monotonic()
                if safe_err != self._last_logged_err or (now_mono - self._last_logged_err_at) >= 300.0:
                    self._last_logged_err = safe_err
                    self._last_logged_err_at = now_mono
                    if is_telegram_local_db_error(safe_err) or (isinstance(exc, OperationalError) and is_lock_error(exc)):
                        ctx_tag = "本地数据库繁忙 · 与代理无关"
                    elif is_telegram_api_business_error(safe_err):
                        ctx_tag = "已连通 Telegram API"
                    else:
                        ctx_tag = f"出口：{config.proxy_summary}"
                    self._record_bot_log(
                        action="bot_poll",
                        status="failed",
                        summary=f"机器人轮询失败（{ctx_tag}）：{humanize_telegram_error(safe_err)}",
                        error_message=safe_err,
                        detail={"proxy_source": config.proxy_source, "proxy_summary": config.proxy_summary},
                    )
                self._wakeup.wait(timeout=backoff)
                backoff = min(backoff * 2, 30.0)


telegram_bot_manager = TelegramBotManager()
