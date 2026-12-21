from __future__ import annotations

from collections import deque
from hashlib import sha256
import logging
import os
import threading
import time

from sqlalchemy.exc import OperationalError

from app.core.version import APP_VERSION
from app.db.config_store import read_config_raw, write_config_raw
from app.db.session import SessionLocal, is_lock_error
from app.services import operation_logs
from app.services.background_jobs import background_job_manager
from app.services.telegram_capture import preview_cancel
from app.services.telegram_bot.client import TelegramBotClient
from app.services.telegram_bot.config import (
    TelegramBotConfig,
    classify_telegram_poll_error,
    humanize_telegram_error,
    is_telegram_api_business_error,
    is_telegram_local_db_error,
    load_telegram_bot_config,
    sanitize_telegram_error,
)
from app.services.telegram_bot.formatters import bot_startup_message, home_keyboard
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


def _run_db_op_with_retry(op_fn, *, attempts: int = 5, base_delay: float = 0.35, commit: bool = True):
    """在独立短会话内执行数据库读写与提交，覆盖 `flush()` 与 `commit()` 阶段的 SQLite 写锁重试。"""
    for attempt in range(1, attempts + 1):
        with SessionLocal() as db:
            try:
                result = op_fn(db)
                if commit:
                    db.commit()
                return result
            except OperationalError as exc:
                rollback_fn = getattr(db, "rollback", None)
                if callable(rollback_fn):
                    rollback_fn()
                if attempt < attempts and is_lock_error(exc):
                    time.sleep(base_delay * attempt)
                    continue
                raise


_STARTUP_NOTIFY_MAX_ATTEMPTS = 3
_TRANSIENT_POLL_ERR_CATEGORIES = frozenset({"network_proxy", "db_busy"})
_TRANSIENT_POLL_ERR_THRESHOLD = 3
_POLL_ERR_LOG_COOLDOWN_SEC = 1800.0
_MAX_UPDATES = 64
MAX_UPDATE_RETRIES = 3
UPDATE_RETRY_BACKOFFS: tuple[float, ...] = (2.0, 6.0, 15.0)


def _now_ts() -> float:
    return time.time()


def _mono_ts() -> float:
    return time.monotonic()


def _extract_update_chat_id(update: dict) -> int:
    if not isinstance(update, dict):
        return 0
    callback = update.get("callback_query") or {}
    message = update.get("message") or update.get("channel_post") or callback.get("message") or {}
    return int((message.get("chat") or {}).get("id") or 0)


def _attempt_backoff_cap(attempts: int) -> float:
    backoffs = UPDATE_RETRY_BACKOFFS or (2.0, 6.0, 15.0)
    if attempts <= 0:
        return max(backoffs, default=15.0)
    return float(backoffs[min(attempts - 1, len(backoffs) - 1)])


class _UpdateInbox:
    """getUpdates(offset) 会确认更小的 ID。先持久化待办，再允许下一次轮询。"""

    def __init__(self, key: str):
        self.key = key
        self.lock = threading.Lock()
        self.watermark = _run_db_op_with_retry(get_last_update_id)
        rows = _run_db_op_with_retry(lambda db: read_config_raw(db, key, strict=True), commit=False)
        now = _now_ts()
        now_mono = _mono_ts()
        # 按收到的顺序推进，Telegram 的 ID 不一定连续。None 表示已完成但前面还有待办。
        self.pending: dict[int, dict | None] = {}
        self.retry_state: dict[int, dict[str, int | float | str]] = {}
        self.retry_mono: dict[int, float] = {}
        for row in rows or ():
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            uid = int(row[0])
            if uid <= self.watermark:
                continue
            item = row[1]
            self.pending[uid] = item
            if item is not None and len(row) >= 3 and isinstance(row[2], dict):
                attempts = max(0, int(row[2].get("attempts") or 0))
                raw_next = float(row[2].get("next_retry_at") or 0.0)
                cap = _attempt_backoff_cap(attempts)
                next_retry_at = min(raw_next, now + cap) if raw_next > 0 else 0.0
                if attempts > 0 or next_retry_at > 0:
                    self.retry_state[uid] = {
                        "attempts": attempts,
                        "next_retry_at": next_retry_at,
                        "last_error": str(row[2].get("last_error") or "")[:240],
                    }
                    if next_retry_at > now:
                        self.retry_mono[uid] = now_mono + (next_retry_at - now)
        self.fetched = max(self.pending, default=self.watermark)
        self.ready: deque[dict] = deque()
        self.in_flight: set[int] = set()
        self._promote_due_locked(now, now_mono)
        self.dirty = bool(self.pending) and next(iter(self.pending.values())) is None

    def _clamp_retry_at_locked(self, uid: int, meta: dict[str, int | float | str], cur: float, cur_mono: float) -> float:
        raw_next = float(meta.get("next_retry_at") or 0.0)
        if raw_next <= 0.0:
            return 0.0
        cap = _attempt_backoff_cap(int(meta.get("attempts") or 0))
        if raw_next > cur + cap:
            raw_next = cur + cap
            meta["next_retry_at"] = raw_next
            mono_dl = self.retry_mono.get(uid)
            if mono_dl is None or mono_dl > cur_mono + cap:
                self.retry_mono[uid] = cur_mono + cap
        return raw_next

    def _remaining_retry_sec_locked(self, uid: int, meta: dict[str, int | float | str], cur: float, cur_mono: float) -> float:
        eff_next = self._clamp_retry_at_locked(uid, meta, cur, cur_mono)
        rem_wall = max(0.0, eff_next - cur)
        mono_dl = self.retry_mono.get(uid)
        if mono_dl is not None:
            return min(rem_wall, max(0.0, mono_dl - cur_mono))
        return rem_wall

    def _promote_due_locked(self, cur: float, cur_mono: float | None = None) -> int:
        """严格保持单会话 FIFO 队头阻塞：若同一 chat 存在更早未到期的重试消息，后续同 chat 消息绝不提前入队。"""
        eff_mono = _mono_ts() if cur_mono is None else float(cur_mono)
        promoted = 0
        blocked_chats: set[int] = set()
        for uid in sorted(self.pending):
            item = self.pending[uid]
            if item is None:
                continue
            chat_id = _extract_update_chat_id(item)
            if chat_id in blocked_chats:
                continue
            meta = self.retry_state.get(uid)
            if meta is not None:
                if self._remaining_retry_sec_locked(uid, meta, cur, eff_mono) > 0.0:
                    blocked_chats.add(chat_id)
                    continue
            if uid not in self.in_flight:
                self.ready.append(item)
                self.in_flight.add(uid)
                promoted += 1
        return promoted

    def _serialize_rows(
        self,
        pending: dict[int, dict | None] | None = None,
        retry_state: dict[int, dict[str, int | float | str]] | None = None,
    ) -> list[list]:
        eff_pending = self.pending if pending is None else pending
        eff_retry = self.retry_state if retry_state is None else retry_state
        rows: list[list] = []
        for uid, item in eff_pending.items():
            meta = eff_retry.get(uid) if item is not None else None
            if meta:
                rows.append([uid, item, dict(meta)])
            else:
                rows.append([uid, item])
        return rows

    def stage(self, updates: list[dict]) -> None:
        with self.lock:
            self._flush()
            additions = {uid: u for u in updates if (uid := int(u["update_id"])) > self.fetched}
            if not additions:
                return
            pending = {**self.pending, **additions}
            rows = self._serialize_rows(pending, self.retry_state)
            _run_db_op_with_retry(lambda db: write_config_raw(db, self.key, rows))
            self.pending = pending
            self.fetched = max(additions)
            self._promote_due_locked(_now_ts())

    def _flush(self) -> None:
        if not self.dirty:
            return
        watermark = self.watermark
        pending = self.pending.copy()
        retry_state = self.retry_state.copy()
        for uid, item in self.pending.items():
            if item is not None:
                break
            watermark = uid
            del pending[uid]
            retry_state.pop(uid, None)
            self.retry_mono.pop(uid, None)
        rows = self._serialize_rows(pending, retry_state)

        def save(db):
            write_config_raw(db, self.key, rows)
            if watermark > self.watermark:
                save_last_update_id(db, watermark)

        _run_db_op_with_retry(save)
        self.pending, self.retry_state, self.watermark, self.dirty = pending, retry_state, watermark, False

    def complete(self, uid: int) -> None:
        with self.lock:
            self.in_flight.discard(uid)
            self.retry_state.pop(uid, None)
            self.retry_mono.pop(uid, None)
            self.pending[uid] = None
            self.dirty = True
            try:
                self._flush()
            except Exception:
                logger.exception("保存机器人消息进度失败，下一轮重试 update_id=%s", uid)

    def record_failure(
        self,
        uid: int,
        update: dict,
        error_text: str,
        *,
        keep_in_flight: bool = False,
    ) -> tuple[bool, int, float]:
        """记录单条消息处理异常；未超最大重试次数时保留在待办队列并计算退避秒数，耗尽后转死信放行水位。"""
        with self.lock:
            prev = self.retry_state.get(uid)
            attempts = (int(prev.get("attempts") or 0) if prev else 0) + 1
            if attempts > MAX_UPDATE_RETRIES:
                self.in_flight.discard(uid)
                self.retry_state.pop(uid, None)
                self.retry_mono.pop(uid, None)
                self.pending[uid] = None
                self.dirty = True
                try:
                    self._flush()
                except Exception:
                    logger.exception("保存机器人死信消息进度失败，下一轮重试 update_id=%s", uid)
                return False, attempts, 0.0

            backoffs = UPDATE_RETRY_BACKOFFS or (2.0, 6.0, 15.0)
            delay_s = float(backoffs[min(attempts - 1, len(backoffs) - 1)])
            next_retry_at = _now_ts() + delay_s
            self.retry_mono[uid] = _mono_ts() + delay_s
            if uid not in self.pending or self.pending[uid] is None:
                self.pending[uid] = update
            if not keep_in_flight:
                self.in_flight.discard(uid)
            self.retry_state[uid] = {
                "attempts": attempts,
                "next_retry_at": next_retry_at,
                "last_error": str(error_text or "")[:240],
            }
            rows = self._serialize_rows(self.pending, self.retry_state)
            try:
                _run_db_op_with_retry(lambda db: write_config_raw(db, self.key, rows))
            except Exception:
                self.dirty = True
                logger.warning("持久化机器人消息重试状态暂缓，待下次写库恢复 update_id=%s attempts=%d", uid, attempts)
            return True, attempts, delay_s

    def promote_due_retries(self, now: float | None = None) -> int:
        """将已到退避时间且未在途的重试消息重新推入 ready 队列（严格遵守同会话 FIFO 与时钟回拨钳制）。"""
        cur = _now_ts() if now is None else float(now)
        with self.lock:
            return self._promote_due_locked(cur)

    def next_retry_delay(self, now: float | None = None) -> float | None:
        """返回尚未入队的最早待重试消息剩余等待秒数（无待提升重试时返回 None，自动钳制运行期时钟回拨）。"""
        cur = _now_ts() if now is None else float(now)
        cur_mono = _mono_ts()
        earliest: float | None = None
        blocked_chats: set[int] = set()
        with self.lock:
            for uid in sorted(self.pending):
                item = self.pending[uid]
                if item is None:
                    continue
                chat_id = _extract_update_chat_id(item)
                if chat_id in blocked_chats:
                    continue
                meta = self.retry_state.get(uid)
                if meta is not None:
                    rem = self._remaining_retry_sec_locked(uid, meta, cur, cur_mono)
                    if rem > 0.0:
                        blocked_chats.add(chat_id)
                        if uid not in self.in_flight:
                            if earliest is None or rem < earliest:
                                earliest = rem
                        continue
                if uid not in self.in_flight:
                    return 0.0
        return earliest

    def available(self) -> int:
        with self.lock:
            self._flush()
            return _MAX_UPDATES - len(self.pending)


class TelegramBotManager:
    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wakeup = threading.Event()
        self._state_lock = threading.Lock()
        self._dispatch_lock = threading.Lock()
        self._update_lock = threading.Condition()
        self._chat_queues: dict[int, deque] = {}
        self._paused_chats: dict[int, float] = {}
        self._retry_timers: dict[int, threading.Timer] = {}
        self._inbox_retry_timer: threading.Timer | None = None
        self._pending_count = 0
        self._inbox: _UpdateInbox | None = None
        self._config_signature: tuple[str, int, str, bool, str, str, str, str, str] | None = None
        self._commands_registered_sig: tuple[str, int, str, bool, str, str, str, str, str] | None = None
        self._client: TelegramBotClient | None = None
        self._handler: TelegramBotHandler | None = None
        self._last_logged_err: str = ""
        self._last_logged_category: str = ""
        self._last_logged_err_at: float = 0.0
        self._had_poll_error: bool = False
        self._poll_error_logged: bool = False
        self._consecutive_poll_errors: int = 0
        self._suppressed_poll_errors: int = 0
        # 启动通知独立按 (token, user_id) 追踪，修改代理/频道不刷屏；瞬断失败支持最多 3 次退避重试
        self._startup_notified_identity: tuple[str, int] | None = None
        self._startup_notify_target_identity: tuple[str, int] | None = None
        self._startup_notify_attempts: int = 0
        self._startup_notify_next_at: float = 0.0
        self._allow_startup_notify_in_tests: bool = False

    def start(self) -> None:
        with self._state_lock:
            if self._thread and self._thread.is_alive() and not self._stop.is_set():
                return
            stop_ev = threading.Event()
            wake_ev = threading.Event()
            self._stop = stop_ev
            self._wakeup = wake_ev
            th = threading.Thread(
                target=self._run,
                args=(stop_ev, wake_ev),
                name="telegram-bot-manager",
                daemon=True,
            )
            self._thread = th
        th.start()

    def reload(self) -> None:
        """保存 Bot 配置后立即唤醒后台轮询线程，跳过退避休眠并用新配置重连（不重置已发送启动通知身份）。"""
        with self._state_lock:
            self._config_signature = None
            self._commands_registered_sig = None
            wake_ev = self._wakeup
        wake_ev.set()

    def shutdown(self) -> None:
        with self._state_lock:
            stop_ev = self._stop
            wake_ev = self._wakeup
            th = self._thread
            stop_ev.set()
            wake_ev.set()
        with self._update_lock:
            timers = list(self._retry_timers.values())
            self._retry_timers.clear()
            self._paused_chats.clear()
            inbox_timer = self._inbox_retry_timer
            self._inbox_retry_timer = None
            for queue in self._chat_queues.values():
                for _, _, cancel_ev, _ in queue:
                    cancel_ev.set()
        for t in timers:
            t.cancel()
        if inbox_timer is not None:
            inbox_timer.cancel()
        if th and th.is_alive():
            th.join(timeout=5)
        with self._update_lock:
            if self._stop is stop_ev:
                self._chat_queues.clear()
                self._paused_chats.clear()
                self._retry_timers.clear()
                self._inbox_retry_timer = None
                self._pending_count = 0
                self._inbox = None
                self._update_lock.notify_all()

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
        stop_ev = self._stop
        config = _run_db_op_with_retry(load_telegram_bot_config, attempts=5, base_delay=0.35, commit=False)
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
        notify_identity = (str(config.token or ""), int(config.user_id or 0))

        with self._state_lock:
            need_rebuild = signature != self._config_signature or self._client is None or self._handler is None
            if need_rebuild:
                self._client = TelegramBotClient(config)
                self._handler = TelegramBotHandler(client=self._client, config=config)
                self._config_signature = signature
            client = self._client
            handler = self._handler
            need_register_commands = self._commands_registered_sig != signature
            if self._startup_notify_target_identity != notify_identity:
                self._startup_notify_target_identity = notify_identity
                self._startup_notify_attempts = 0
                self._startup_notify_next_at = 0.0

        assert client is not None and handler is not None

        if need_register_commands and not stop_ev.is_set():
            try:
                client.set_my_commands(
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
                with self._state_lock:
                    if self._config_signature == signature:
                        self._commands_registered_sig = signature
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

        # 启动问候独立于指令注册：仅按 (token, user_id) 判定，改代理/频道不刷屏，瞬断支持有限次退避重试
        in_test_env = bool(os.getenv("PYTEST_CURRENT_TEST") or os.getenv("XXM_TESTING") == "1")
        allow_startup_send = (not in_test_env) or self._allow_startup_notify_in_tests
        if allow_startup_send and int(config.user_id or 0) > 0 and not stop_ev.is_set():
            now_mono = time.monotonic()
            with self._state_lock:
                should_send_startup = (
                    self._startup_notified_identity != notify_identity
                    and self._startup_notify_attempts < _STARTUP_NOTIFY_MAX_ATTEMPTS
                    and now_mono >= self._startup_notify_next_at
                )
            if should_send_startup and not stop_ev.is_set():
                try:
                    client.send_message(
                        chat_id=int(config.user_id),
                        text=bot_startup_message(APP_VERSION),
                        reply_markup=home_keyboard(),
                    )
                    with self._state_lock:
                        self._startup_notified_identity = notify_identity
                        self._startup_notify_attempts = 0
                        self._startup_notify_next_at = 0.0
                except Exception as notify_exc:
                    with self._state_lock:
                        self._startup_notify_attempts += 1
                        backoff_s = min(60.0, 2.0 * (2 ** max(0, self._startup_notify_attempts - 1)))
                        self._startup_notify_next_at = time.monotonic() + backoff_s
                        attempts_now = self._startup_notify_attempts
                    logger.warning(
                        "telegram startup greeting retryable failure (%d/%d): %s",
                        attempts_now,
                        _STARTUP_NOTIFY_MAX_ATTEMPTS,
                        sanitize_telegram_error(str(notify_exc)),
                    )
        return config, client, handler

    def _record_poll_recovered(self, config: TelegramBotConfig) -> None:
        was_logged = self._poll_error_logged
        suppressed = self._suppressed_poll_errors
        self._had_poll_error = False
        self._poll_error_logged = False
        self._consecutive_poll_errors = 0
        self._suppressed_poll_errors = 0
        self._last_logged_err = ""
        self._last_logged_category = ""
        if not was_logged:
            return
        suffix = f"（恢复前静默重试 {suppressed} 次）" if suppressed > 0 else ""
        self._record_bot_log(
            action="bot_poll",
            status="success",
            summary=f"机器人轮询已恢复正常（出口：{config.proxy_summary}）{suffix}",
            detail={"proxy_source": config.proxy_source, "suppressed_retries": suppressed},
        )

    def _maybe_record_poll_error(
        self,
        exc: Exception,
        safe_err: str,
        config: TelegramBotConfig | None,
        *,
        now_mono: float | None = None,
    ) -> bool:
        """代理/网络偶发抖动连续 ≥3 次才落运行日志，同故障类别 30 分钟冷却聚合防刷屏。"""
        now = time.monotonic() if now_mono is None else float(now_mono)
        is_db_busy = is_telegram_local_db_error(safe_err) or (isinstance(exc, OperationalError) and is_lock_error(exc))
        category = "db_busy" if is_db_busy else classify_telegram_poll_error(safe_err)
        self._had_poll_error = True
        self._consecutive_poll_errors += 1

        if category in _TRANSIENT_POLL_ERR_CATEGORIES and not self._poll_error_logged:
            if self._consecutive_poll_errors < _TRANSIENT_POLL_ERR_THRESHOLD:
                self._suppressed_poll_errors += 1
                logger.debug(
                    "telegram transient poll error suppressed (%d/%d, category=%s): %s",
                    self._consecutive_poll_errors,
                    _TRANSIENT_POLL_ERR_THRESHOLD,
                    category,
                    safe_err,
                )
                return False

        in_cooldown = (
            self._poll_error_logged
            and category == self._last_logged_category
            and (now - self._last_logged_err_at) < _POLL_ERR_LOG_COOLDOWN_SEC
        )
        if in_cooldown:
            self._suppressed_poll_errors += 1
            return False

        suppressed_before = self._suppressed_poll_errors
        self._suppressed_poll_errors = 0
        self._poll_error_logged = True
        self._last_logged_err = safe_err
        self._last_logged_category = category
        self._last_logged_err_at = now
        proxy_source = str(getattr(config, "proxy_source", "") or "unknown")
        proxy_summary = str(getattr(config, "proxy_summary", "") or "配置加载中")
        if is_db_busy:
            ctx_tag = "本地数据库繁忙 · 与代理无关"
        elif is_telegram_api_business_error(safe_err):
            ctx_tag = "已连通 Telegram API"
        else:
            ctx_tag = f"出口：{proxy_summary}"
        retry_note = f"（已连续重试 {self._consecutive_poll_errors} 次）" if self._consecutive_poll_errors > 1 else ""
        self._record_bot_log(
            action="bot_poll",
            status="failed",
            summary=f"机器人轮询失败（{ctx_tag}）：{humanize_telegram_error(safe_err)}{retry_note}",
            error_message=safe_err,
            detail={
                "proxy_source": proxy_source,
                "proxy_summary": proxy_summary,
                "error_category": category,
                "consecutive_failures": self._consecutive_poll_errors,
                "suppressed_before": suppressed_before,
            },
        )
        return True

    def _handle_one(
        self,
        handler,
        update: dict,
        inbox: _UpdateInbox | None = None,
        *,
        keep_in_flight: bool = False,
    ) -> tuple[bool, float]:
        update_id = int(update.get("update_id") or 0)
        try:
            handler.handle_update(update)
        except Exception as exc:
            safe_err = sanitize_telegram_error(str(exc))
            will_retry = False
            attempt_no = 1
            delay_s = 0.0
            if inbox is not None and update_id > 0:
                will_retry, attempt_no, delay_s = inbox.record_failure(
                    update_id,
                    update,
                    safe_err,
                    keep_in_flight=keep_in_flight,
                )
            if will_retry:
                logger.warning(
                    "telegram update handling failed (retry %d/%d in %.1fs) update_id=%s err=%s",
                    attempt_no,
                    MAX_UPDATE_RETRIES,
                    delay_s,
                    update_id or None,
                    safe_err,
                )
                err_tag = f"update_id={update_id or 0} (retry {attempt_no}/{MAX_UPDATE_RETRIES}): {safe_err}"
                try:
                    _run_db_op_with_retry(
                        lambda db, _msg=err_tag: mark_poll_error(db, _msg),
                        attempts=4,
                        base_delay=0.3,
                    )
                except Exception as persist_upd_exc:
                    logger.warning("telegram update error persist failed: %s", persist_upd_exc)
                self._record_bot_log(
                    action="bot_update",
                    status="failed",
                    summary=(
                        f"处理消息 update_id={update_id or 0} 暂时失败"
                        f"（将在 {delay_s:g} 秒后进行第 {attempt_no}/{MAX_UPDATE_RETRIES} 次重试）："
                        f"{humanize_telegram_error(safe_err)}"
                    ),
                    error_message=safe_err,
                    detail={
                        "update_id": update_id,
                        "attempt": attempt_no,
                        "max_retries": MAX_UPDATE_RETRIES,
                        "next_retry_delay_sec": delay_s,
                        "will_retry": True,
                    },
                )
                return False, delay_s

            logger.error(
                "telegram update dead-lettered after %d attempts update_id=%s err=%s",
                attempt_no,
                update_id or None,
                safe_err,
            )
            err_tag = f"update_id={update_id or 0} (dead-letter after {attempt_no} attempts): {safe_err}"
            try:
                _run_db_op_with_retry(
                    lambda db, _msg=err_tag: mark_poll_error(db, _msg),
                    attempts=4,
                    base_delay=0.3,
                )
            except Exception as persist_upd_exc:
                logger.warning("telegram update error persist failed: %s", persist_upd_exc)
            self._record_bot_log(
                action="bot_update_dead_letter" if inbox is not None and update_id > 0 else "bot_update",
                status="failed",
                summary=(
                    f"处理消息 update_id={update_id or 0} 连续重试 {MAX_UPDATE_RETRIES} 次仍失败，"
                    f"已记入死信跳过以免阻塞后续消息：{humanize_telegram_error(safe_err)}"
                    if inbox is not None and update_id > 0
                    else f"处理消息 update_id={update_id or 0} 失败：{humanize_telegram_error(safe_err)}"
                ),
                error_message=safe_err,
                detail={
                    "update_id": update_id,
                    "attempts": attempt_no,
                    "max_retries": MAX_UPDATE_RETRIES,
                    "dead_letter": bool(inbox is not None and update_id > 0),
                },
            )
            return True, 0.0

        if inbox is not None and update_id > 0:
            inbox.complete(update_id)
        return True, 0.0

    def _pause_chat_for_retry(self, chat_id: int, *, delay_s: float, resume_at: float) -> None:
        timer: threading.Timer | None = None
        with self._update_lock:
            if self._stop.is_set() or chat_id not in self._chat_queues:
                return
            self._paused_chats[chat_id] = resume_at
            old_timer = self._retry_timers.pop(chat_id, None)
            if old_timer is not None:
                old_timer.cancel()
            timer = threading.Timer(max(0.01, float(delay_s)), self._on_retry_timer, args=(chat_id,))
            timer.daemon = True
            self._retry_timers[chat_id] = timer
            self._update_lock.notify_all()
        timer.start()

    def _on_retry_timer(self, chat_id: int) -> None:
        self._resume_chat(chat_id, force=True)

    def _resume_due_paused_chats(self) -> None:
        now = _now_ts()
        max_backoff = max(UPDATE_RETRY_BACKOFFS, default=15.0)
        due_ids: list[int] = []
        rearm: list[tuple[int, float]] = []
        with self._update_lock:
            for cid, ts in list(self._paused_chats.items()):
                if ts > now + max_backoff:
                    clamped = now + max_backoff
                    self._paused_chats[cid] = clamped
                    rearm.append((cid, max_backoff))
                    ts = clamped
                if now >= ts:
                    due_ids.append(cid)
        for cid, delay_s in rearm:
            if cid not in due_ids:
                self._pause_chat_for_retry(cid, delay_s=delay_s, resume_at=_now_ts() + delay_s)
        for cid in due_ids:
            self._resume_chat(cid, force=True)

    def _resume_chat(self, chat_id: int, *, force: bool = False) -> None:
        with self._update_lock:
            if self._stop.is_set():
                return
            resume_at = self._paused_chats.get(chat_id)
            if resume_at is None:
                return
            if not force and _now_ts() < resume_at:
                return
            self._paused_chats.pop(chat_id, None)
            old_timer = self._retry_timers.pop(chat_id, None)
            if old_timer is not None:
                old_timer.cancel()
            if not self._chat_queues.get(chat_id):
                self._chat_queues.pop(chat_id, None)
                return
        try:
            background_job_manager.submit(
                "tg_bot_updates", lambda _ctx: self._drain_chat(chat_id),
                name="处理机器人消息", max_concurrency=4, stoppable=False,
            )
        except Exception as exc:
            logger.warning("telegram retry re-dispatch deferred chat_id=%s: %s", chat_id, exc)
            self._pause_chat_for_retry(chat_id, delay_s=1.0, resume_at=_now_ts() + 1.0)

    def _drain_chat(self, chat_id: int) -> None:
        while not self._stop.is_set():
            with self._update_lock:
                queue = self._chat_queues.get(chat_id)
                if not queue:
                    self._paused_chats.pop(chat_id, None)
                    return
                handler, update, cancel, inbox = queue[0]
            token = preview_cancel.set(cancel)
            done = True
            delay_s = 0.0
            try:
                done, delay_s = self._handle_one(handler, update, inbox, keep_in_flight=True)
            finally:
                preview_cancel.reset(token)
            if done:
                next_to_promote = False
                with self._update_lock:
                    queue = self._chat_queues.get(chat_id)
                    if queue:
                        queue.popleft()
                        self._pending_count -= 1
                        self._update_lock.notify_all()
                        if not queue:
                            del self._chat_queues[chat_id]
                            self._paused_chats.pop(chat_id, None)
                            next_to_promote = True
                    else:
                        self._paused_chats.pop(chat_id, None)
                        next_to_promote = True
                if next_to_promote:
                    if inbox is not None and not self._stop.is_set() and inbox.promote_due_retries() > 0:
                        self._dispatch_ready(handler, inbox)
                    return
            else:
                self._pause_chat_for_retry(chat_id, delay_s=delay_s, resume_at=_now_ts() + max(0.0, delay_s))
                return

    def _dispatch_update(self, handler, update: dict, stop_event: threading.Event | None = None) -> bool:
        """单个聊天按接收顺序处理。队列满时暂停接收，不跳过尚未接收的消息。"""
        stop_ev = stop_event or self._stop
        callback = update.get("callback_query") or {}
        message = update.get("message") or update.get("channel_post") or callback.get("message") or {}
        chat_id = _extract_update_chat_id(update)
        sender = (callback or message).get("from") or {}
        cancel = bool(chat_id) and (message.get("text") == "/cancel" or callback.get("data") == "cancel")
        with self._update_lock:
            if cancel and sender.get("id") == chat_id:
                for _, _, pending, _ in self._chat_queues.get(chat_id, ()):
                    pending.set()
            if stop_ev.is_set() or self._pending_count >= _MAX_UPDATES:
                return False
            queue = self._chat_queues.setdefault(chat_id, deque())
            queue.append((handler, update, threading.Event(), self._inbox))
            self._pending_count += 1
            if len(queue) > 1 or chat_id in self._paused_chats:
                return True
        try:
            background_job_manager.submit(
                "tg_bot_updates", lambda _ctx: self._drain_chat(chat_id),
                name="处理机器人消息", max_concurrency=4, stoppable=False,
            )
        except Exception:
            with self._update_lock:
                self._pending_count -= len(self._chat_queues.pop(chat_id, ()))
                self._paused_chats.pop(chat_id, None)
                self._update_lock.notify_all()
            raise
        return True

    def _schedule_inbox_retry_pump(
        self,
        handler,
        inbox: _UpdateInbox,
        delay_s: float,
        stop_event: threading.Event | None = None,
    ) -> None:
        stop_ev = stop_event or self._stop

        def _pump() -> None:
            if stop_ev.is_set():
                return
            inbox.promote_due_retries()
            self._dispatch_ready(handler, inbox, stop_ev)
            rem = inbox.next_retry_delay()
            if rem is not None and not stop_ev.is_set():
                self._schedule_inbox_retry_pump(handler, inbox, max(0.05, rem), stop_ev)

        with self._update_lock:
            if stop_ev.is_set():
                return
            old = self._inbox_retry_timer
            if old is not None:
                old.cancel()
            t = threading.Timer(max(0.01, float(delay_s)), _pump)
            t.daemon = True
            self._inbox_retry_timer = t
        t.start()

    def _dispatch_ready(
        self,
        handler,
        inbox: _UpdateInbox,
        stop_event: threading.Event | None = None,
    ) -> None:
        stop_ev = stop_event or self._stop
        with self._dispatch_lock:
            while not stop_ev.is_set():
                with inbox.lock:
                    if not inbox.ready:
                        break
                    item = inbox.ready[0]
                if self._dispatch_update(handler, item, stop_ev):
                    with inbox.lock:
                        if inbox.ready and inbox.ready[0] is item:
                            inbox.ready.popleft()
                else:
                    stop_ev.wait(0.2)
                    break

    def _poll_updates(
        self,
        config,
        client,
        handler,
        stop_event: threading.Event | None = None,
    ) -> bool:
        stop_ev = stop_event or self._stop
        identity = f"{getattr(config, 'token', '').partition(':')[0]}:{getattr(config, 'user_id', 0)}"
        key = "telegram_pending_" + sha256(identity.encode()).hexdigest()[:32]
        if stop_ev.is_set():
            return False
        if self._inbox is None or self._inbox.key != key:
            self._inbox = _UpdateInbox(key)
        inbox = self._inbox
        # 启动恢复或上次派发失败时，先交付已落盘及到期的重试消息。
        self._resume_due_paused_chats()
        inbox.promote_due_retries()
        self._dispatch_ready(handler, inbox, stop_ev)
        rem_delay = inbox.next_retry_delay()
        if rem_delay is not None and rem_delay > 0:
            self._schedule_inbox_retry_pump(handler, inbox, rem_delay, stop_ev)
        while not stop_ev.is_set():
            self._resume_due_paused_chats()
            inbox.promote_due_retries()
            self._dispatch_ready(handler, inbox, stop_ev)
            with self._update_lock:
                slots = _MAX_UPDATES - self._pending_count
            capacity = min(slots, inbox.available()) if slots > 0 else 0
            if capacity > 0:
                # 超出容量的部分留在 Telegram，下次只确认已落盘的前缀。
                updates = client.get_updates(offset=inbox.fetched + 1, timeout=20)
                if stop_ev.is_set():
                    return False
                inbox.stage(updates[:capacity])
                self._dispatch_ready(handler, inbox, stop_ev)
                return True
            stop_ev.wait(0.2)
        return False

    def _run(
        self,
        stop_event: threading.Event | None = None,
        wakeup_event: threading.Event | None = None,
    ) -> None:
        stop_ev = stop_event or self._stop
        wake_ev = wakeup_event or self._wakeup
        backoff = 2.0
        while not stop_ev.is_set():
            wake_ev.clear()
            config: TelegramBotConfig | None = None
            try:
                config, client, handler = self._load_runtime()
                if stop_ev.is_set():
                    break
                if not config or not client or not handler:
                    backoff = 2.0
                    if stop_ev.is_set():
                        break
                    wake_ev.wait(timeout=5.0)
                    continue
                if not self._poll_updates(config, client, handler, stop_ev):
                    break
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
                    self._record_poll_recovered(config)
                backoff = 2.0
            except Exception as exc:
                if stop_ev.is_set():
                    break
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
                self._maybe_record_poll_error(exc, safe_err, config)
                if stop_ev.is_set():
                    break
                wake_ev.wait(timeout=backoff)
                backoff = min(backoff * 2, 60.0)


telegram_bot_manager = TelegramBotManager()
