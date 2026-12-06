from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.db.session import SessionLocal
from app.services.telegram_bot.actions import TelegramBotActions
from app.services.telegram_bot.callbacks import parse_callback
from app.services.telegram_bot.client import TelegramBotClient
from app.services.telegram_bot.config import TelegramBotConfig
from app.services.telegram_bot.formatters import (
    button,
    home_keyboard,
    home_message,
    keyboard,
    status_message,
    tmdb_loading_message,
)
from app.services.telegram_bot.handlers_helpers import (
    ACCOUNT_FIELDS,
    NOTIFICATION_FIELD_MAP,
    RESOURCE_SOURCE_FIELD_MAP,
    SETTING_FIELD_MAP,
    SYNC_FIELDS,
    TASK_FIELDS,
)
from app.services.telegram_bot.session_store import load_session_data, reset_session, save_session_data
from app.services.telegram_bot.handlers_ai import AiHandlerMixin
from app.services.telegram_bot.handlers_browser import BrowserHandlerMixin
from app.services.telegram_bot.handlers_editor import EditorHandlerMixin
from app.services.telegram_bot.handlers_search import SearchHandlerMixin
from app.services.telegram_bot.handlers_sync_account import SyncAccountHandlerMixin
from app.services.telegram_bot.handlers_task import TaskHandlerMixin


logger = logging.getLogger(__name__)


@dataclass
class TelegramBotHandler(
    TaskHandlerMixin,
    BrowserHandlerMixin,
    EditorHandlerMixin,
    SearchHandlerMixin,
    SyncAccountHandlerMixin,
    AiHandlerMixin,
):
    client: TelegramBotClient
    config: TelegramBotConfig

    def handle_update(self, update: dict[str, Any]) -> None:
        if isinstance(update.get("message"), dict):
            self._handle_message(update["message"])
            return
        if isinstance(update.get("channel_post"), dict):
            self._handle_group_or_channel_post(update["channel_post"], source="bot_channel")
            return
        if isinstance(update.get("callback_query"), dict):
            self._handle_callback(update["callback_query"])

    def _handle_group_or_channel_post(self, message: dict[str, Any], *, source: str = "bot_group") -> None:
        """v2.36.0: 监听白名单群组或频道消息，自动捕获磁力与网盘分享链接并执行 115 离线/转存。"""
        chat = message.get("chat") or {}
        chat_id = int(chat.get("id") or 0)
        chat_title = str(chat.get("title") or chat.get("username") or chat_id)
        text = str(message.get("text") or message.get("caption") or "").strip()
        if not chat_id or not text:
            return
        from app.services import telegram_capture

        with self._open_session() as db:
            cap_cfg = telegram_capture.get_capture_config(db)
            if not cap_cfg.get("auto_save_enabled"):
                return
            allowed = {str(x).strip() for x in (cap_cfg.get("allowed_chat_ids") or []) if str(x).strip()}
            chat_id_str = str(chat_id)
            username_str = f"@{chat.get('username')}" if chat.get("username") else ""
            if "*" not in allowed and chat_id_str not in allowed and (not username_str or username_str not in allowed):
                return
            res = telegram_capture.process_captured_message(
                db,
                source=source,
                chat_id=chat_id_str,
                chat_title=chat_title,
                message_id=str(message.get("message_id") or ""),
                text=text,
                dry_run=False,
            )
            db.commit()
            if res.get("processed", 0) > 0 and cap_cfg.get("reply_in_chat", True):
                lines = [f"🤖 自动捕获 {res['processed']} 条资源："]
                for item in (res.get("results") or [])[:5]:
                    lines.append(f"• [{item.get('drive_type')}] {item.get('title')} → {item.get('message')}")
                try:
                    self._send(chat_id, "\n".join(lines))
                except Exception as send_exc:
                    logger.debug("telegram group capture reply skipped: %s", send_exc)

    def _open_session(self):
        return SessionLocal()

    def _actions(self, db: Session) -> TelegramBotActions:
        return TelegramBotActions(db=db)

    def _allowed(self, chat_id: int, user_id: int) -> bool:
        return int(chat_id) == int(self.config.user_id) and int(user_id) == int(self.config.user_id)

    def _send(self, chat_id: int, text: str, *, reply_markup: dict[str, Any] | None = None) -> int | None:
        result = self.client.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
        message_id = result.get("message_id")
        return int(message_id) if isinstance(message_id, int) else None

    def _send_photo(self, chat_id: int, photo_bytes: bytes, *, caption: str | None = None) -> int | None:
        result = self.client.send_photo(chat_id=chat_id, photo_bytes=photo_bytes, caption=caption)
        message_id = result.get("message_id")
        return int(message_id) if isinstance(message_id, int) else None

    def _edit_or_send(self, chat_id: int, text: str, *, message_id: int | None = None, reply_markup: dict[str, Any] | None = None) -> int | None:
        if message_id:
            try:
                result = self.client.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup)
                message_id = result.get("message_id", message_id)
                return int(message_id) if isinstance(message_id, int) else message_id
            except Exception as exc:
                if "message is not modified" in str(exc).lower():
                    return message_id
        return self._send(chat_id, text, reply_markup=reply_markup)

    def _answer_callback(self, callback_query_id: str, text: str | None = None) -> None:
        try:
            self.client.answer_callback_query(callback_query_id=callback_query_id, text=text)
        except Exception as exc:
            logger.debug("telegram answer_callback_query ignored: %s", exc)

    def _show_home(self, db: Session, chat_id: int, *, message_id: int | None = None) -> None:
        mid = self._edit_or_send(chat_id, home_message(), message_id=message_id, reply_markup=home_keyboard())
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="home", step="idle", context={}, last_message_id=mid)
        db.commit()

    def _show_status(self, db: Session, chat_id: int, *, message_id: int | None = None) -> None:
        summary = self._actions(db).build_status_summary()
        mid = self._edit_or_send(chat_id, status_message(summary), message_id=message_id, reply_markup=keyboard([[button("🏠 首页", "home")]]))
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="status", step="idle", context={}, last_message_id=mid)
        db.commit()

    def _handle_message(self, message: dict[str, Any]) -> None:
        chat_id = int(((message.get("chat") or {}).get("id")) or 0)
        user_id = int(((message.get("from") or {}).get("id")) or 0)
        if not self._allowed(chat_id, user_id):
            # v2.36.0: 非管理员私聊时，检查是否为白名单群组消息自动捕获
            if chat_id != user_id and chat_id != 0:
                self._handle_group_or_channel_post(message, source="bot_group")
            return
        text = str(message.get("text") or message.get("caption") or "").strip()
        with self._open_session() as db:
            session = load_session_data(db, chat_id=chat_id, user_id=user_id)
            # v2.37.15: 用户新发文字或 /命令 时一律在聊天底部发送新消息回复（不再静默修改顶部历史控制台消息）；
            # 仅点击卡片内联按钮（_handle_callback）时原地编辑当前卡片，保持正常的上下文聊天体验。
            session.last_message_id = None
            if text.startswith("/"):
                self._handle_command(db, chat_id, text, None)
                return
            if session.step == "idle" and text:
                # v2.36.0: 管理员空闲态直接向 Bot 发送磁力或网盘链接，秒级自动提交 115 离线或网盘转存
                from app.services import telegram_capture

                cap_cfg = telegram_capture.get_capture_config(db)
                if cap_cfg.get("auto_save_enabled") and telegram_capture.extract_resource_links(text):
                    res = telegram_capture.process_captured_message(
                        db,
                        source="bot_dm",
                        chat_id=str(chat_id),
                        chat_title="管理员私聊",
                        message_id=str(message.get("message_id") or ""),
                        text=text,
                        dry_run=False,
                    )
                    db.commit()
                    lines = [f"⚡ 检测到 {res.get('matched_links', 0)} 条资源链接："]
                    for item in (res.get("results") or [])[:8]:
                        lines.append(f"• [{item.get('drive_type')}] {item.get('title')} → {item.get('message')}")
                    self._send(chat_id, "\n".join(lines))
                    return
            if session.step == "await_ai_chat" and text:
                self._run_ai_chat_async(db, chat_id, text, reset=False)
                return
            if session.step == "await_keyword":
                if self._handle_share_text(db, chat_id, text, session):
                    return
                replace_task_id = int((session.context.get("replace_task_id") or 0) or 0) or None
                selected_tmdb: dict[str, Any] = {}
                if int(session.context.get("tmdb_id") or 0) > 0 and str(session.context.get("tmdb_media_type") or "").strip():
                    selected_tmdb = {
                        "id": int(session.context.get("tmdb_id") or 0),
                        "media_type": str(session.context.get("tmdb_media_type") or ""),
                        "display_title": str(session.context.get("tmdb_title") or text),
                        "standard_keyword": str(session.context.get("tmdb_title") or text),
                    }
                    self._run_search_resources(
                        db,
                        chat_id,
                        input_keyword=text,
                        resource_keyword=str(selected_tmdb.get("standard_keyword") or text),
                        replace_task_id=replace_task_id,
                        message_id=session.last_message_id,
                        selected_tmdb=selected_tmdb,
                    )
                    return
                loading_mid = self._edit_or_send(
                    chat_id,
                    tmdb_loading_message(text, replace_mode=bool(replace_task_id)),
                    message_id=session.last_message_id,
                    reply_markup=keyboard([[button("✖️ 取消", "cancel"), button("🏠 首页", "home")]]),
                )
                result = self._actions(db).search_tmdb_media(text)
                if bool(result.get("configured")) and list(result.get("items") or []):
                    self._show_tmdb_results(
                        db,
                        chat_id,
                        keyword=text,
                        items=list(result.get("items") or []),
                        page=1,
                        replace_task_id=replace_task_id,
                        message_id=loading_mid or session.last_message_id,
                    )
                else:
                    self._run_search_resources(
                        db,
                        chat_id,
                        input_keyword=text,
                        resource_keyword=text,
                        replace_task_id=replace_task_id,
                        message_id=loading_mid or session.last_message_id,
                    )
                return
            if session.step == "await_field_input":
                self._handle_field_input(db, chat_id, user_id, text, session)
                return
            if session.step == "await_backup_link_add":
                self._handle_backup_link_input(db, chat_id, user_id, text, session, replace=False)
                return
            if session.step == "await_backup_link_edit":
                self._handle_backup_link_input(db, chat_id, user_id, text, session, replace=True)
                return
            if session.step == "await_task_save_subdir":
                self._handle_task_save_subdir_input(db, chat_id, user_id, text, session)
                return
            if session.step == "await_auth_code":
                self._handle_auth_code_input(db, chat_id, text, session)
                return
            if session.step == "await_task_tmdb_keyword":
                loading_mid = self._edit_or_send(
                    chat_id,
                    tmdb_loading_message(text, replace_mode=False),
                    message_id=None,
                    reply_markup=keyboard([[button("✖️ 取消", "cancel"), button("🏠 首页", "home")]]),
                )
                result = self._actions(db).search_tmdb_media(text)
                self._show_tmdb_results(
                    db,
                    chat_id,
                    keyword=text,
                    items=list(result.get("items") or []),
                    page=1,
                    message_id=loading_mid,
                    message=str(result.get("message") or "").strip() or None,
                    bind_mode=True,
                )
                return
            if self._handle_share_text(db, chat_id, text, session):
                return
            if text:
                from app.services.ai_agent.config import load_agent_config

                ai_cfg = load_agent_config(db)
                if ai_cfg.enabled and ai_cfg.available:
                    self._enter_ai_mode(db, chat_id, message_id=None, reset=False, silent=True)
                    self._run_ai_chat_async(db, chat_id, text, reset=False)
                    return
            self._show_home(db, chat_id, message_id=None)

    def _handle_command(self, db: Session, chat_id: int, text: str, message_id: int | None) -> None:
        parts = text.split(None, 1)
        cmd = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd in {"/start", "/help", "/menu"}:
            self._show_home(db, chat_id, message_id=message_id)
        elif cmd in {"/ai", "/agent"}:
            if arg:
                if arg.lower() in {"new", "reset", "新对话"}:
                    self._enter_ai_mode(db, chat_id, message_id=message_id, reset=True)
                else:
                    self._enter_ai_mode(db, chat_id, message_id=None, reset=False, silent=True)
                    self._run_ai_chat_async(db, chat_id, arg, reset=False)
            else:
                self._enter_ai_mode(db, chat_id, message_id=message_id, reset=False)
        elif cmd == "/strm":
            self._show_quick_strm(db, chat_id, message_id=message_id)
        elif cmd == "/health":
            self._show_quick_health(db, chat_id, message_id=message_id)
        elif cmd == "/offline":
            self._show_quick_offline(db, chat_id, message_id=message_id)
        elif cmd == "/tasks":
            self._show_tasks(db, chat_id, page=1, message_id=message_id)
        elif cmd == "/sync":
            self._show_sync_tasks(db, chat_id, page=1, message_id=message_id)
        elif cmd == "/accounts":
            self._show_accounts(db, chat_id, page=1, message_id=message_id)
        elif cmd == "/search":
            self._show_search_prompt(db, chat_id, message_id=message_id)
        elif cmd == "/settings":
            self._show_settings_menu(db, chat_id, message_id=message_id)
        elif cmd == "/status":
            self._show_status(db, chat_id, message_id=message_id)
        elif cmd == "/cancel":
            reset_session(db, chat_id=chat_id, user_id=self.config.user_id, preserve_message_id=False)
            db.commit()
            self._show_home(db, chat_id, message_id=None)
        else:
            self._send(chat_id, "未知命令，可使用 /menu 返回主菜单，或发送 /ai <问题> 调用 AI 智能体。")

    def _handle_callback(self, callback_query: dict[str, Any]) -> None:
        data = str(callback_query.get("data") or "")
        parts = parse_callback(data)
        callback_id = str(callback_query.get("id") or "")
        message = callback_query.get("message") or {}
        chat_id = int(((message.get("chat") or {}).get("id")) or 0)
        message_id = int(message.get("message_id") or 0)
        user_id = int(((callback_query.get("from") or {}).get("id")) or 0)
        if not self._allowed(chat_id, user_id):
            self._answer_callback(callback_id, "无权限")
            return
        with self._open_session() as db:
            try:
                self._dispatch_callback(db, chat_id, message_id, parts)
                self._answer_callback(callback_id)
            except Exception as exc:
                logger.exception("telegram callback failed parts=%s", parts)
                self._answer_callback(callback_id, str(exc)[:100])
                self._send(chat_id, f"处理失败: {exc}")

    def _dispatch_callback(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        if not parts:
            self._show_home(db, chat_id, message_id=message_id)
            return
        head = parts[0]
        if head == "home":
            self._show_home(db, chat_id, message_id=message_id)
            return
        if head == "cancel":
            reset_session(db, chat_id=chat_id, user_id=self.config.user_id, preserve_message_id=False)
            db.commit()
            self._show_home(db, chat_id, message_id=message_id)
            return
        if head == "back":
            self._dispatch_back(db, chat_id, message_id)
            return
        if head == "menu":
            target = parts[1] if len(parts) > 1 else "home"
            if target == "ai":
                self._enter_ai_mode(db, chat_id, message_id=message_id, reset=False)
            elif target == "tasks":
                self._show_tasks(db, chat_id, page=1, message_id=message_id)
            elif target == "sync":
                self._show_sync_tasks(db, chat_id, page=1, message_id=message_id)
            elif target == "accounts":
                self._show_accounts(db, chat_id, page=1, message_id=message_id)
            elif target == "search":
                self._show_search_prompt(db, chat_id, message_id=message_id)
            elif target == "settings":
                self._show_settings_menu(db, chat_id, message_id=message_id)
            elif target == "status":
                self._show_status(db, chat_id, message_id=message_id)
            else:
                self._show_home(db, chat_id, message_id=message_id)
            return
        if head == "ai":
            self._dispatch_ai(db, chat_id, message_id, parts[1:])
            return
        if head == "quick":
            self._dispatch_quick(db, chat_id, message_id, parts[1:])
            return
        if head == "tsk":
            self._dispatch_task(db, chat_id, message_id, parts[1:])
            return
        if head == "syn":
            self._dispatch_sync(db, chat_id, message_id, parts[1:])
            return
        if head == "acc":
            self._dispatch_account(db, chat_id, message_id, parts[1:])
            return
        if head == "cfg":
            self._dispatch_settings(db, chat_id, message_id, parts[1:])
            return
        if head == "sea":
            self._dispatch_search_results(db, chat_id, message_id, parts[1:])
            return
        if head == "tm":
            self._dispatch_tmdb_results(db, chat_id, message_id, parts[1:])
            return
        if head == "brw":
            self._dispatch_browser(db, chat_id, message_id, parts[1:])
            return
        if head == "msel":
            self._dispatch_multi_select(db, chat_id, message_id, parts[1:])
            return
        if head == "auth":
            self._dispatch_auth(db, chat_id, message_id, parts[1:])
            return
        if head == "asel":
            self._dispatch_task_account_selector(db, chat_id, message_id, parts[1:])
            return
        if head == "ssel":
            self._dispatch_sync_account_selector(db, chat_id, message_id, parts[1:])
            return
        if head == "rsel":
            self._dispatch_task_magic_rule_selector(db, chat_id, message_id, parts[1:])
            return
        if head == "lnk":
            self._dispatch_task_share_links(db, chat_id, message_id, parts[1:])
            return
        if head == "shr":
            self._dispatch_share_picker(db, chat_id, message_id, parts[1:])
            return
        if head == "confirm":
            self._dispatch_confirm(db, chat_id, message_id, parts[1:])
            return
        self._show_home(db, chat_id, message_id=message_id)

    def _run_async(self, chat_id: int, message_id: int, pending_text: str, job, success_title: str) -> None:
        self._edit_or_send(chat_id, pending_text, message_id=message_id, reply_markup=keyboard([[button("🏠 首页", "home")]]))

        def worker() -> None:
            with self._open_session() as db:
                try:
                    result = job(db)
                    lines = [success_title, str(result)]
                except Exception as exc:
                    lines = [f"{success_title}失败", str(exc)]
                self._send(chat_id, "\n".join(lines), reply_markup=keyboard([[button("🏠 首页", "home")]]))

        from app.services.background_jobs import background_job_manager

        background_job_manager.submit_ephemeral(worker, name="tg-bot-async")
