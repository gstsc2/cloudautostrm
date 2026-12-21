"""Telegram Bot 跨盘同步任务与网盘账号管理/认证处理器 Mixin。"""

from __future__ import annotations

import base64
import logging
from typing import Any

from sqlalchemy.orm import Session

from app.services.notifications.display import display_label, display_message
from app.services.telegram_bot.formatters import (
    account_detail_keyboard,
    account_detail_message,
    accounts_message,
    button,
    keyboard,
    pagination_row,
    sync_detail_keyboard,
    sync_detail_message,
    sync_tasks_message,
)
from app.services.telegram_bot.handlers_helpers import (
    ACCOUNT_FIELDS,
    SYNC_FIELDS,
    drama_task_name_list,
    editor_title,
    flatten_seed,
    get_nested,
    set_nested,
)
from app.services.telegram_bot.session_store import load_session_data, save_session_data


logger = logging.getLogger(__name__)


class SyncAccountHandlerMixin:
    """Telegram Bot 跨盘同步任务与网盘账号管理/认证处理器 Mixin。"""

    def _show_sync_tasks(self, db: Session, chat_id: int, *, page: int = 1, message_id: int | None = None) -> None:
        payload = self._actions(db).list_sync_tasks(page=page)
        rows = [[button(f"#{item['id']} {item['name'][:20]}", "syn", "detail", item["id"])] for item in payload["items"]]
        rows.append([button("➕ 新建同步", "syn", "new")])
        rows.append(pagination_row("syn:list", payload["page"], payload["total"], payload["page_size"]))
        mid = self._edit_or_send(chat_id, sync_tasks_message(payload), message_id=message_id, reply_markup=keyboard(rows))
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="sync", step="idle", context={"page": page}, last_message_id=mid)
        db.commit()

    def _show_sync_detail(self, db: Session, chat_id: int, sync_task_id: int, *, message_id: int | None = None, back_page: int = 1) -> None:
        item = self._actions(db).get_sync_task_detail(sync_task_id)
        mid = self._edit_or_send(
            chat_id,
            sync_detail_message(item),
            message_id=message_id,
            reply_markup=sync_detail_keyboard(sync_task_id, bool(item.get("enabled")), back_page=back_page),
        )
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="sync_detail",
            step="idle",
            context={"sync_task_id": sync_task_id, "page": back_page},
            last_message_id=mid,
        )
        db.commit()

    def _show_accounts(self, db: Session, chat_id: int, *, page: int = 1, message_id: int | None = None) -> None:
        payload = self._actions(db).list_accounts(page=page)
        rows = [[button(f"#{item['id']} {item['name'][:20]}", "acc", "detail", item["id"])] for item in payload["items"]]
        rows.append([button("➕ 新建账号", "acc", "new"), button("🔄 刷新资料", "acc", "refresh")])
        rows.append(pagination_row("acc:list", payload["page"], payload["total"], payload["page_size"]))
        mid = self._edit_or_send(chat_id, accounts_message(payload), message_id=message_id, reply_markup=keyboard(rows))
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="accounts", step="idle", context={"page": page}, last_message_id=mid)
        db.commit()

    def _show_account_detail(self, db: Session, chat_id: int, account_id: int, *, message_id: int | None = None, back_page: int = 1) -> None:
        item = self._actions(db).get_account_detail(account_id)
        mid = self._edit_or_send(
            chat_id,
            account_detail_message(item),
            message_id=message_id,
            reply_markup=account_detail_keyboard(
                account_id,
                bool(item.get("enabled")),
                bool(item.get("is_default")),
                back_page=back_page,
                supports_sign_in=bool(item.get("supports_sign_in", False)),
            ),
        )
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="account_detail",
            step="idle",
            context={"account_id": account_id, "page": back_page},
            last_message_id=mid,
        )
        db.commit()

    def _show_sync_account_selector(
        self,
        db: Session,
        chat_id: int,
        *,
        endpoint: str,
        message_id: int | None = None,
    ) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        endpoint = "source" if endpoint == "source" else "target"
        current_id = int(get_nested(draft, f"{endpoint}.account_id") or 0)
        options = self._actions(db).list_sync_netdisk_accounts()
        rows: list[list[dict[str, str]]] = []
        for idx, item in enumerate(options):
            mark = "✓" if current_id and current_id == int(item.get("id") or 0) else "○"
            text = f"{mark} {str(item.get('name') or '')} · {str(item.get('base_path') or '/')}"
            rows.append([button(text[:56], "ssel", endpoint, "pick", idx)])
        rows.append([button("✏️ 返回编辑器", "ssel", endpoint, "back"), button("🏠 首页", "home")])
        lines = [
            f"选择{ '源' if endpoint == 'source' else '目标' }端网盘账号",
            f"当前: {str(get_nested(draft, f'{endpoint}.account_name') or '-')}",
            "仅显示已启用且已配置缓存路径的 netdisk 账号。",
        ]
        mid = self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id or session.last_message_id, reply_markup=keyboard(rows))
        ctx["sync_account_selector_endpoint"] = endpoint
        ctx["sync_account_selector_options"] = options
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="sync_account_selector", step="idle", context=ctx, last_message_id=mid)
        db.commit()

    def _show_sync_drama_selector(self, db: Session, chat_id: int, *, message_id: int | None = None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        page = max(1, int(ctx.get("drama_selector_page") or 1))
        options = self._actions(db).list_drama_task_options()
        selected = [str(x) for x in (get_nested(draft, "drama_task_uids") or []) if str(x).strip()]
        set_nested(draft, "drama_task_names", drama_task_name_list(options, selected))
        ctx["draft"] = draft

        page_size = 8
        total = len(options)
        max_page = max(1, (total + page_size - 1) // page_size)
        page = min(page, max_page)
        start = (page - 1) * page_size
        items = options[start : start + page_size]

        rows: list[list[dict[str, str]]] = []
        for item in items:
            uid = str(item.get("task_uid") or "")
            checked = "✓" if uid in selected else "○"
            status = "" if item.get("enabled") else " [停用]"
            rows.append([button(f"{checked} {item.get('taskname') or uid}{status}", "msel", "drama", "toggle", uid)])
        rows.append([button("🧹 清空已选", "msel", "drama", "clear"), button("✅ 完成", "msel", "drama", "done")])
        rows.append(pagination_row("msel:drama:list", page, total, page_size))
        rows.append([button("✏️ 返回编辑器", "msel", "drama", "done"), button("🏠 首页", "home")])
        selected_names = drama_task_name_list(options, selected)
        lines = [
            "选择关联追剧任务",
            f"已选: {', '.join(selected_names) if selected_names else '-'}",
            f"页码: {page}/{max_page}",
            "点击任务可切换选中状态。",
        ]
        mid = self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id or session.last_message_id, reply_markup=keyboard(rows))
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="sync_drama_selector",
            step="idle",
            context={**ctx, "draft": draft, "drama_selector_page": page},
            last_message_id=mid,
        )
        db.commit()

    def _show_account_auth(self, db: Session, chat_id: int, auth_payload: dict[str, Any], *, message_id: int | None = None, back_page: int = 1) -> None:
        account_id = int(auth_payload.get("account_id") or 0)
        method = str(auth_payload.get("method") or "")
        payload = auth_payload.get("payload") or {}
        rows: list[list[dict[str, str]]] = []
        lines = [f"账号 #{account_id} 认证", f"方式: {method or '-'}"]
        if method == "qrcode":
            lines.append(f"二维码链接: {payload.get('qrcode_url') or '-'}")
            lines.append(f"状态: {display_label(payload.get('status') or 'NEW')}")
            if payload.get("message"):
                lines.append(f"说明: {display_message(payload.get('message'))}")
            rows.append([button("🔄 轮询状态", "auth", "poll"), button("🔁 重新开始", "auth", "restart")])
        elif method == "sms":
            lines.append(f"手机号: {payload.get('mobile') or '-'}")
            if payload.get("show_name"):
                lines.append(f"账号: {payload.get('show_name')}")
            rows.append([button("📨 发送短信", "auth", "smssend"), button("🔢 输入验证码", "auth", "input")])
        elif method == "captcha":
            lines.append("已发送验证码图片，请直接回复验证码。")
            rows.append([button("🔢 输入验证码", "auth", "input"), button("🔁 重新开始", "auth", "restart")])
            image_base64 = str(payload.get("image_base64") or "")
            if image_base64:
                try:
                    self._send_photo(chat_id, base64.b64decode(image_base64), caption="cloud189 图形验证码")
                except Exception:
                    logger.exception("telegram captcha image send failed")
        elif method == "done":
            lines.append("认证已完成，账号状态已更新。")
        else:
            lines.append(str(auth_payload.get("message") or "当前账号无需额外认证"))
        rows.append([button("👤 返回账号详情", "acc", "detail", account_id), button("🏠 首页", "home")])
        mid = self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id, reply_markup=keyboard(rows))
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="account_auth",
            step="idle",
            context={"account_id": account_id, "auth_session_id": auth_payload.get("session_id") or "", "auth_method": method, "page": back_page},
            last_message_id=mid,
        )
        db.commit()

    def _dispatch_sync(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        action = parts[0] if parts else "list"
        if action == "list":
            page = int(parts[1]) if len(parts) > 1 and str(parts[1]).isdigit() else 1
            self._show_sync_tasks(db, chat_id, page=page, message_id=message_id)
        elif action == "detail":
            self._show_sync_detail(db, chat_id, int(parts[1]), message_id=message_id, back_page=int(ctx.get("page") or 1))
        elif action == "run":
            sync_task_id = int(parts[1])
            self._run_async(chat_id, message_id, f"同步任务 #{sync_task_id} 执行中...", lambda adb: self._actions(adb).run_sync_task(sync_task_id), "同步执行完成")
        elif action == "cancel":
            sync_task_id = int(parts[1])
            result = self._actions(db).cancel_sync_task(sync_task_id)
            text = f"已请求取消同步任务 #{sync_task_id}" if result else "当前没有运行中的同步执行"
            self._edit_or_send(chat_id, text, message_id=message_id, reply_markup=keyboard([[button("🔄 返回同步详情", "syn", "detail", sync_task_id)], [button("🏠 首页", "home")]]))
        elif action == "toggle":
            item = self._actions(db).toggle_sync_task(int(parts[1]))
            self._show_sync_detail(db, chat_id, int(item["id"]), message_id=message_id, back_page=int(ctx.get("page") or 1))
        elif action == "edit":
            sync_task_id = int(parts[1])
            item = self._actions(db).get_sync_task_detail(sync_task_id)
            self._start_editor(
                db,
                chat_id,
                kind="sync",
                title=editor_title("sync", sync_task_id),
                fields=SYNC_FIELDS,
                draft=flatten_seed(SYNC_FIELDS, item),
                target_id=sync_task_id,
                message_id=message_id,
                extras={"page": int(ctx.get("page") or 1)},
            )
        elif action == "new":
            self._start_editor(
                db,
                chat_id,
                kind="sync",
                title=editor_title("sync"),
                fields=SYNC_FIELDS,
                draft=flatten_seed(SYNC_FIELDS),
                message_id=message_id,
                extras={"page": int(ctx.get("page") or 1)},
            )
        elif action == "field":
            target_id = None if parts[1] == "new" else int(parts[1])
            field = parts[2]
            self._handle_editor_field_click(db, chat_id, message_id, kind="sync", fields=SYNC_FIELDS, target_id=target_id, field=field)
        elif action == "save":
            target_id = None if parts[1] == "new" else int(parts[1])
            self._handle_editor_save(db, chat_id, message_id, kind="sync", fields=SYNC_FIELDS, target_id=target_id)
        elif action == "execs":
            sync_task_id = int(parts[1])
            rows = self._actions(db).list_sync_executions(sync_task_id, limit=5)
            lines = [f"同步 #{sync_task_id} 最近执行"]
            for item in rows:
                lines.append(f"#{item.get('id')} {display_label(item.get('status'))} {display_message(item.get('message') or '-')}")
            self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id, reply_markup=keyboard([[button("🔄 返回同步详情", "syn", "detail", sync_task_id)], [button("🏠 首页", "home")]]))
        elif action == "delete":
            sync_task_id = int(parts[1])
            self._edit_or_send(chat_id, f"⚠️ 确认删除同步任务 #{sync_task_id} 吗？", message_id=message_id, reply_markup=keyboard([[button("🗑️ 确认删除", "confirm", "syncdel", sync_task_id)], [button("✖️ 取消", "syn", "detail", sync_task_id)]]))

    def _dispatch_account(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        action = parts[0] if parts else "list"
        if action == "list":
            page = int(parts[1]) if len(parts) > 1 and str(parts[1]).isdigit() else 1
            self._show_accounts(db, chat_id, page=page, message_id=message_id)
        elif action == "detail":
            self._show_account_detail(db, chat_id, int(parts[1]), message_id=message_id, back_page=int(ctx.get("page") or 1))
        elif action == "default":
            item = self._actions(db).set_account_default(int(parts[1]))
            self._show_account_detail(db, chat_id, int(item["id"]), message_id=message_id, back_page=int(ctx.get("page") or 1))
        elif action == "toggle":
            item = self._actions(db).toggle_account(int(parts[1]))
            self._show_account_detail(db, chat_id, int(item["id"]), message_id=message_id, back_page=int(ctx.get("page") or 1))
        elif action == "probe":
            item = self._actions(db).probe_account(int(parts[1]))
            self._show_account_detail(db, chat_id, int(item["id"]), message_id=message_id, back_page=int(ctx.get("page") or 1))
        elif action == "signin":
            account_id = int(parts[1])
            result = self._actions(db).sign_in_account(account_id)
            lines = [f"账号 #{account_id} 签到结果", str(result)]
            self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id, reply_markup=keyboard([[button("👤 返回账号详情", "acc", "detail", account_id)], [button("🏠 首页", "home")]]))
        elif action == "auth":
            account_id = int(parts[1])
            payload = self._actions(db).start_account_auth(account_id)
            if payload.get("method") == "done":
                self._show_account_detail(db, chat_id, account_id, message_id=message_id, back_page=int(ctx.get("page") or 1))
            else:
                self._show_account_auth(db, chat_id, payload, message_id=message_id, back_page=int(ctx.get("page") or 1))
        elif action == "refresh":
            items = self._actions(db).refresh_accounts()
            self._edit_or_send(chat_id, f"已刷新 {len(items)} 个账号资料", message_id=message_id, reply_markup=keyboard([[button("👥 返回账号列表", "acc", "list", 1)], [button("🏠 首页", "home")]]))
        elif action == "edit":
            account_id = int(parts[1])
            item = self._actions(db).get_account_detail(account_id)
            draft = flatten_seed(ACCOUNT_FIELDS, item)
            drive_types = [x.get("code") for x in self._actions(db).get_drive_types()]
            self._start_editor(
                db,
                chat_id,
                kind="account",
                title=f"编辑账号 #{account_id}",
                fields=ACCOUNT_FIELDS,
                draft=draft,
                target_id=account_id,
                message_id=message_id,
                extras={"drive_types": [x for x in drive_types if x], "page": int(ctx.get("page") or 1)},
            )
        elif action == "new":
            drive_types = [x.get("code") for x in self._actions(db).get_drive_types()]
            draft = flatten_seed(ACCOUNT_FIELDS)
            if drive_types:
                set_nested(draft, "drive_type", drive_types[0])
            self._start_editor(
                db,
                chat_id,
                kind="account",
                title="新建账号",
                fields=ACCOUNT_FIELDS,
                draft=draft,
                message_id=message_id,
                extras={"drive_types": [x for x in drive_types if x], "page": int(ctx.get("page") or 1)},
            )
        elif action == "field":
            target_id = None if parts[1] == "new" else int(parts[1])
            field = parts[2]
            self._handle_editor_field_click(db, chat_id, message_id, kind="account", fields=ACCOUNT_FIELDS, target_id=target_id, field=field)
        elif action == "save":
            target_id = None if parts[1] == "new" else int(parts[1])
            self._handle_editor_save(db, chat_id, message_id, kind="account", fields=ACCOUNT_FIELDS, target_id=target_id)

    def _dispatch_auth(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        account_id = int(ctx.get("account_id") or 0)
        auth_session_id = str(ctx.get("auth_session_id") or "")
        page = int(ctx.get("page") or 1)
        action = parts[0] if parts else "status"
        if action == "restart":
            payload = self._actions(db).start_account_auth(account_id)
            self._show_account_auth(db, chat_id, payload, message_id=message_id, back_page=page)
            return
        if not auth_session_id:
            raise ValueError("认证会话已失效")
        if action == "poll":
            result = self._actions(db).poll_account_auth_qrcode(auth_session_id)
            if result.get("done"):
                self._show_account_detail(db, chat_id, int(result["account"]["id"]), message_id=message_id, back_page=page)
            else:
                self._show_account_auth(db, chat_id, result, message_id=message_id, back_page=page)
            return
        if action == "smssend":
            result = self._actions(db).send_account_auth_sms(auth_session_id)
            info = self._actions(db).get_account_auth_status(auth_session_id)
            info["payload"] = {**dict(info.get("payload") or {}), "message": str(result.get("message") or "短信已发送")}
            self._show_account_auth(db, chat_id, info, message_id=message_id, back_page=page)
            return
        if action == "input":
            save_session_data(
                db,
                chat_id=chat_id,
                user_id=self.config.user_id,
                scene="account_auth_input",
                step="await_auth_code",
                context=ctx,
                last_message_id=message_id,
            )
            db.commit()
            self._show_back_cancel_home(chat_id, "请输入认证验证码。", message_id=message_id)
            return

    def _dispatch_sync_account_selector(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        endpoint = str(parts[0] or ctx.get("sync_account_selector_endpoint") or "source") if parts else str(ctx.get("sync_account_selector_endpoint") or "source")
        endpoint = "source" if endpoint == "source" else "target"
        action = parts[1] if len(parts) > 1 else "back"
        options = list(ctx.get("sync_account_selector_options") or [])
        if action == "pick":
            idx = int(parts[2]) if len(parts) > 2 and str(parts[2]).isdigit() else -1
            if idx < 0 or idx >= len(options):
                raise ValueError("账号不存在")
            item = dict(options[idx] or {})
            set_nested(draft, f"{endpoint}.account_id", int(item.get("id") or 0) or None)
            set_nested(draft, f"{endpoint}.account_name", str(item.get("name") or ""))
            set_nested(draft, f"{endpoint}.path", str(item.get("base_path") or "/"))
            ctx["draft"] = draft
        ctx.pop("sync_account_selector_options", None)
        ctx.pop("sync_account_selector_endpoint", None)
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="sync_editor", step="idle", context=ctx, last_message_id=message_id)
        db.commit()
        self._start_editor(
            db,
            chat_id,
            kind="sync",
            title=editor_title("sync", int(ctx.get("target_id") or 0) or None),
            fields=SYNC_FIELDS,
            draft=draft,
            target_id=int(ctx.get("target_id") or 0) or None,
            message_id=message_id,
            extras={k: v for k, v in ctx.items() if k != "draft"},
        )

    def _handle_auth_code_input(self, db: Session, chat_id: int, text: str, session) -> None:
        ctx = dict(session.context or {})
        auth_session_id = str(ctx.get("auth_session_id") or "")
        if not auth_session_id:
            raise ValueError("认证会话已失效")
        result = self._actions(db).submit_account_auth_code(auth_session_id, text)
        if result.get("done"):
            self._show_account_detail(db, chat_id, int(result["account"]["id"]), message_id=session.last_message_id, back_page=int(ctx.get("page") or 1))
            return
        self._show_account_auth(db, chat_id, result, message_id=session.last_message_id, back_page=int(ctx.get("page") or 1))
