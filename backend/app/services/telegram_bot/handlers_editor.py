"""Telegram Bot 通用设置菜单、编辑器草稿与字段输入处理器 Mixin。"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.services.telegram_bot.formatters import (
    button,
    editor_keyboard,
    editor_message,
    keyboard,
    setting_domain_keyboard,
    setting_domain_message,
    settings_domains_keyboard,
    settings_domains_message,
)
from app.services.telegram_bot.handlers_helpers import (
    ACCOUNT_FIELDS,
    SYNC_FIELDS,
    TASK_FIELDS,
    collapse_payload,
    draft_share_urls,
    editor_fields,
    editor_title,
    field_meta,
    field_prompt,
    get_nested,
    parse_scalar,
    prune_draft_backup_links,
    reconcile_share_autofill,
    set_nested,
    setting_display_values,
    setting_field_meta,
    setting_fields,
)
from app.services.telegram_bot.session_store import load_session_data, reset_session, save_session_data


class EditorHandlerMixin:
    """Telegram Bot 通用设置菜单、编辑器草稿与字段输入处理器 Mixin。"""

    def _show_settings_menu(self, db: Session, chat_id: int, *, message_id: int | None = None) -> None:
        domains = self._actions(db).list_setting_domains()
        mid = self._edit_or_send(chat_id, settings_domains_message(domains), message_id=message_id, reply_markup=settings_domains_keyboard(domains))
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="settings", step="idle", context={}, last_message_id=mid)
        db.commit()

    def _show_setting_domain(self, db: Session, chat_id: int, domain_key: str, *, page: int = 1, message_id: int | None = None) -> None:
        domain = self._actions(db).get_setting_domain(domain_key)
        values = domain.get("values") or {}
        display_values = setting_display_values(domain_key, values)
        fields, total, page_size = setting_fields(self._actions(db), domain_key, values, page=page)
        mid = self._edit_or_send(
            chat_id,
            setting_domain_message(domain, fields, values=display_values),
            message_id=message_id,
            reply_markup=setting_domain_keyboard(
                domain_key,
                fields,
                display_values,
                page=page,
                total=total,
                page_size=page_size,
                test_notify=(domain_key == "notifications"),
            ),
        )
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="settings_domain", step="idle", context={"domain": domain_key, "page": page}, last_message_id=mid)
        db.commit()

    def _show_back_cancel_home(self, chat_id: int, text: str, *, message_id: int | None = None) -> None:
        self._edit_or_send(
            chat_id,
            text,
            message_id=message_id,
            reply_markup=keyboard(
                [
                    [button("⬅️ 返回", "back"), button("✖️ 取消", "cancel")],
                    [button("🏠 首页", "home")],
                ]
            ),
        )

    def _resume_editor(self, db: Session, chat_id: int, *, kind: str, ctx: dict[str, Any], message_id: int | None = None) -> None:
        draft = dict(ctx.get("draft") or {})
        fields = TASK_FIELDS if kind == "task" else SYNC_FIELDS if kind == "sync" else ACCOUNT_FIELDS
        self._start_editor(
            db,
            chat_id,
            kind=kind,
            title=editor_title(kind, int(ctx.get("target_id") or 0) or None),
            fields=fields,
            draft=draft,
            target_id=int(ctx.get("target_id") or 0) or None,
            message_id=message_id,
            extras={k: v for k, v in ctx.items() if k != "draft"},
        )

    def _start_editor(
        self,
        db: Session,
        chat_id: int,
        *,
        kind: str,
        title: str,
        fields: list[dict[str, Any]],
        draft: dict[str, Any],
        target_id: int | None = None,
        message_id: int | None = None,
        extras: dict[str, Any] | None = None,
    ) -> None:
        active_fields = editor_fields(fields)
        field_order = [str(x.get("key") or "") for x in active_fields]
        prefix = {"task": "tsk", "sync": "syn", "account": "acc"}[kind]
        if kind == "task":
            draft = self._decorate_task_draft(draft, ctx=extras)
        mid = self._edit_or_send(
            chat_id,
            editor_message(title, draft, active_fields),
            message_id=message_id,
            reply_markup=editor_keyboard(prefix, target_id, active_fields, draft),
        )
        context = {"kind": kind, "draft": draft, "target_id": target_id or 0, "field_order": field_order}
        if extras:
            context.update(extras)
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene=f"{kind}_editor", step="idle", context=context, last_message_id=mid)
        db.commit()

    def _dispatch_settings(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        action = parts[0] if parts else "menu"
        if action == "domain":
            domain = parts[1]
            page = int(parts[2]) if len(parts) > 2 and str(parts[2]).isdigit() else 1
            self._show_setting_domain(db, chat_id, domain, page=page, message_id=message_id)
        elif action == "field":
            domain = parts[1]
            field = parts[2]
            self._handle_settings_field_click(db, chat_id, message_id, domain, field)
        elif action == "testnotify":
            current = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
            current_page = int((current.context or {}).get("page") or 1)
            results = self._actions(db).send_notification_test("TG 测试通知", "这是一条来自 TG 控制台的测试消息。")
            lines = ["通知测试结果"] + [f"{x.get('channel')}: {'ok' if x.get('ok') else x.get('error') or 'failed'}" for x in results]
            self._edit_or_send(
                chat_id,
                "\n".join(lines),
                message_id=message_id,
                reply_markup=keyboard([[button("⚙️ 返回通知配置", "cfg", "domain", "notifications", current_page)], [button("🏠 首页", "home")]]),
            )
        else:
            self._show_settings_menu(db, chat_id, message_id=message_id)

    def _dispatch_confirm(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        action = parts[0] if parts else ""
        target_id = int(parts[1]) if len(parts) > 1 else 0
        if action == "taskdel":
            self._actions(db).delete_task(target_id)
            self._show_tasks(db, chat_id, page=int(ctx.get("page") or 1), task_type=str(ctx.get("task_type") or "") or None, message_id=message_id)
        elif action == "syncdel":
            self._actions(db).delete_sync_task(target_id)
            self._show_sync_tasks(db, chat_id, page=int(ctx.get("page") or 1), message_id=message_id)

    def _dispatch_back(self, db: Session, chat_id: int, message_id: int) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        step = str(session.step or "")
        scene = str(session.scene or "")
        if step == "await_field_input":
            kind = str(ctx.get("kind") or "")
            ctx.pop("field", None)
            if kind == "settings":
                save_session_data(
                    db,
                    chat_id=chat_id,
                    user_id=self.config.user_id,
                    scene="settings_domain",
                    step="idle",
                    context={"domain": str(ctx.get("domain") or ""), "page": int(ctx.get("page") or 1)},
                    last_message_id=message_id,
                )
                db.commit()
                self._show_setting_domain(db, chat_id, str(ctx.get("domain") or ""), page=int(ctx.get("page") or 1), message_id=message_id)
                return
            if kind in {"task", "sync", "account"}:
                save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene=f"{kind}_editor", step="idle", context=ctx, last_message_id=message_id)
                db.commit()
                self._resume_editor(db, chat_id, kind=kind, ctx=ctx, message_id=message_id)
                return
        if step == "await_task_save_subdir":
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_browser", step="idle", context=ctx, last_message_id=message_id)
            db.commit()
            self._show_task_drive_browser(db, chat_id, message_id=message_id)
            return
        if step in {"await_backup_link_add", "await_backup_link_edit"}:
            index = int(ctx.get("link_index") if ctx.get("link_index") is not None else -1)
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_share_links", step="idle", context=ctx, last_message_id=message_id)
            db.commit()
            if step == "await_backup_link_edit" and index >= 0:
                self._show_task_share_link_detail(db, chat_id, index=index, message_id=message_id)
            else:
                self._show_task_share_links(db, chat_id, message_id=message_id)
            return
        if step == "await_keyword" and scene == "search":
            replace_task_id = int(ctx.get("replace_task_id") or 0) or None
            if replace_task_id:
                save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_detail", step="idle", context=ctx, last_message_id=message_id)
                db.commit()
                self._show_task_detail(
                    db,
                    chat_id,
                    replace_task_id,
                    message_id=message_id,
                    back_page=int(ctx.get("page") or 1),
                    task_type=str(ctx.get("task_type") or "") or None,
                )
                return
            reset_session(db, chat_id=chat_id, user_id=self.config.user_id, preserve_message_id=False)
            db.commit()
            self._show_home(db, chat_id, message_id=message_id)
            return
        if step == "await_auth_code":
            auth_session_id = str(ctx.get("auth_session_id") or "")
            if auth_session_id:
                info = self._actions(db).get_account_auth_status(auth_session_id)
                self._show_account_auth(db, chat_id, info, message_id=message_id, back_page=int(ctx.get("page") or 1))
                return
        if step == "await_task_tmdb_keyword":
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_editor", step="idle", context=ctx, last_message_id=message_id)
            db.commit()
            self._resume_editor(db, chat_id, kind="task", ctx=ctx, message_id=message_id)
            return
        self._show_home(db, chat_id, message_id=message_id)

    def _editor_card_expired(self, session, chat_id: int, message_id: int, kind: str) -> bool:
        if kind not in {"task", "sync", "account"}:
            return False
        if (
            session.scene == f"{kind}_editor"
            and (session.context or {}).get("draft")
            and (not session.last_message_id or session.last_message_id == message_id)
        ):
            return False
        self._edit_or_send(
            chat_id, "这条编辑卡片已过期，请使用最新消息或返回首页重新操作。",
            message_id=message_id, reply_markup=keyboard([[button("🏠 返回首页", "home")]]),
        )
        return True

    def _handle_editor_field_click(
        self,
        db: Session,
        chat_id: int,
        message_id: int,
        *,
        kind: str,
        fields: list[dict[str, Any]],
        target_id: int | None,
        field: str,
    ) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        if self._editor_card_expired(session, chat_id, message_id, kind):
            return
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        if kind == "task" and field == "account_name":
            self._show_task_account_selector(db, chat_id, message_id=message_id)
            return
        if kind == "task" and field == "savepath":
            self._show_task_drive_browser(db, chat_id, message_id=message_id)
            return
        if kind == "task" and field == "__share_folder__":
            self._show_task_share_browser(db, chat_id, picker="folder", message_id=message_id)
            return
        if kind == "task" and field == "__share_links__":
            if not str(get_nested(draft, "shareurl") or "").strip():
                raise ValueError("请先填写主分享链接")
            self._show_task_share_links(db, chat_id, message_id=message_id)
            return
        if kind == "task" and field == "__magic_rule__":
            self._show_task_magic_rule_selector(db, chat_id, message_id=message_id)
            return
        if kind == "task" and field == "__tmdb_bind__":
            self._show_task_tmdb_prompt(db, chat_id, message_id=message_id)
            return
        if kind == "task" and field == "startfid":
            self._show_task_share_browser(db, chat_id, picker="startfid", message_id=message_id)
            return
        if kind == "task" and field == "sync_task_uids":
            self._show_task_sync_selector(db, chat_id, message_id=message_id)
            return
        if kind == "sync" and field == "drama_task_uids":
            self._show_sync_drama_selector(db, chat_id, message_id=message_id)
            return
        if kind == "sync" and field in {"source.__account__", "target.__account__"}:
            self._show_sync_account_selector(db, chat_id, endpoint="source" if field.startswith("source.") else "target", message_id=message_id)
            return
        if kind == "sync" and field in {"source.path", "target.path"}:
            endpoint = "source" if field.startswith("source.") else "target"
            if str(get_nested(draft, f"{endpoint}.type") or "") == "netdisk" and not get_nested(draft, f"{endpoint}.account_id"):
                raise ValueError("请先选择网盘账号")
            self._show_sync_path_browser(db, chat_id, field=field, message_id=message_id)
            return
        meta = field_meta(fields, field)
        field_type = meta["type"]
        if field_type == "bool":
            current = bool(get_nested(draft, field))
            set_nested(draft, field, not current)
            ctx["draft"] = draft
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, context=ctx)
            db.commit()
            self._start_editor(
                db,
                chat_id,
                kind=kind,
                title=editor_title(kind, target_id),
                fields=fields,
                draft=draft,
                target_id=target_id,
                message_id=message_id,
                extras={k: v for k, v in ctx.items() if k != "draft"},
            )
            return
        if field_type in {"enum", "enum_dynamic"}:
            options = list(meta.get("options") or [])
            if field_type == "enum_dynamic":
                options = list(ctx.get(str(meta.get("options_key") or "")) or [])
            if not options:
                raise ValueError("没有可用选项")
            current = get_nested(draft, field)
            try:
                idx = options.index(current)
            except ValueError:
                idx = -1
            next_value = options[(idx + 1) % len(options)]
            set_nested(draft, field, next_value)
            if kind == "sync" and field in {"source.type", "target.type"}:
                endpoint = "source" if field.startswith("source.") else "target"
                if next_value != "netdisk":
                    set_nested(draft, f"{endpoint}.account_id", None)
                    set_nested(draft, f"{endpoint}.account_name", "")
                    if next_value == "local":
                        set_nested(draft, f"{endpoint}.path", "")
                    else:
                        set_nested(draft, f"{endpoint}.path", "/")
            ctx["draft"] = draft
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, context=ctx)
            db.commit()
            self._start_editor(
                db,
                chat_id,
                kind=kind,
                title=editor_title(kind, target_id),
                fields=fields,
                draft=draft,
                target_id=target_id,
                message_id=message_id,
                extras={k: v for k, v in ctx.items() if k != "draft"},
            )
            return
        prompt = field_prompt(meta)
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            step="await_field_input",
            context={**ctx, "draft": draft, "field": field, "kind": kind, "target_id": target_id or 0},
            last_message_id=message_id,
        )
        db.commit()
        self._show_back_cancel_home(chat_id, prompt, message_id=message_id)

    def _handle_editor_save(self, db: Session, chat_id: int, message_id: int, *, kind: str, fields: list[dict[str, Any]], target_id: int | None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        if self._editor_card_expired(session, chat_id, message_id, kind):
            return
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        if kind == "task":
            reconcile_share_autofill(draft)
            raw_url = str(get_nested(draft, "shareurl") or "").strip().lower()
            cur_type = str(get_nested(draft, "task_type") or "").strip().lower()
            if raw_url.startswith("magnet:?") or cur_type == "offline":
                set_nested(draft, "task_type", "offline")
                if not str(get_nested(draft, "savepath") or "").strip():
                    set_nested(draft, "savepath", "/离线下载")
            else:
                set_nested(draft, "task_type", "drama")
        payload = collapse_payload(fields, draft)
        if kind == "task" and payload.get("task_type") != "offline":
            # 草稿是链接列表的唯一来源：必须总是下发 shareurls，否则删除备用链接不会生效
            share_urls = draft_share_urls(draft)
            if share_urls:
                payload["shareurls"] = share_urls
        actions = self._actions(db)
        if kind == "task":
            item = actions.save_task(task_id=target_id, payload=payload)
            self._show_task_detail(
                db,
                chat_id,
                int(item["id"]),
                message_id=message_id,
                back_page=int(ctx.get("page") or 1),
                task_type=str(ctx.get("task_type") or "") or None,
            )
            return
        if kind == "sync":
            item = actions.save_sync_task(sync_task_id=target_id, payload=payload)
            self._show_sync_detail(db, chat_id, int(item["id"]), message_id=message_id, back_page=int(ctx.get("page") or 1))
            return
        if kind == "account":
            item = actions.save_account(account_id=target_id, payload=payload)
            self._show_account_detail(db, chat_id, int(item["id"]), message_id=message_id, back_page=int(ctx.get("page") or 1))
            return

    def _handle_field_input(self, db: Session, chat_id: int, user_id: int, text: str, session) -> None:
        ctx = dict(session.context or {})
        field = str(ctx.get("field") or "")
        kind = str(ctx.get("kind") or "")
        if kind == "settings":
            domain = str(ctx.get("domain") or "")
            current_domain = self._actions(db).get_setting_domain(domain)
            current_values = current_domain.get("values") or {}
            current = None
            if domain == "resource_sources":
                source_key, _, source_field = field.partition(".")
                for item in current_values.get("sources") or []:
                    if str(item.get("key") or "") == source_key:
                        current = item.get(source_field)
                        break
            else:
                current = current_values.get(field)
            meta = setting_field_meta(domain, field, current)
            value = parse_scalar(text, str(meta.get("type") or "str"))
            self._actions(db).update_setting_value(domain, field, value)
            self._show_setting_domain(db, chat_id, domain, page=int(ctx.get("page") or 1), message_id=session.last_message_id)
            return
        if kind == "auth":
            self._handle_auth_code_input(db, chat_id, text, session)
            return
        target_id = int(ctx.get("target_id") or 0) or None
        draft = dict(ctx.get("draft") or {})
        fields = TASK_FIELDS if kind == "task" else SYNC_FIELDS if kind == "sync" else ACCOUNT_FIELDS
        meta = field_meta(fields, field)
        try:
            value = parse_scalar(text, meta["type"])
        except Exception as exc:
            self._send(chat_id, f"输入无效: {exc}")
            return
        if kind == "task" and field in ("taskname", "savepath"):
            auto = draft.get("__share_auto__", {})
            auto.pop(field, None)
            if field == "taskname" and value != draft.get(field) and auto.get("tmdb_id") == draft.get("tmdb_id"):
                for key in ("tmdb_id", "tmdb_media_type", "__tmdb_title__", "savepath"):
                    if key in auto and draft.get(key) == auto[key]:
                        draft[key] = None if key == "tmdb_id" else ""
                    auto.pop(key, None)
        set_nested(draft, field, value)
        if kind == "task" and field == "shareurl":
            draft, _message = self._apply_task_share_autofill(db, draft, editing=bool(target_id))
            # 主链接换盘后残留的异盘备用链接会让保存直接失败，这里直接丢弃
            dropped = prune_draft_backup_links(draft)
            if dropped:
                self._send(chat_id, f"主链接已变更，已移除 {dropped} 条不同网盘类型或重复的备用链接")
            for key in ("share_root_shareurl", "share_browse_shareurl", "share_browse_stack", "share_dir_items", "share_startfid_items", "share_picker_mode"):
                ctx.pop(key, None)
        if kind == "task" and field in {"pattern", "replace"}:
            if str(get_nested(draft, "__magic_rule_key__") or "").strip():
                set_nested(draft, "__magic_rule_key__", "")
                set_nested(draft, "__magic_rule_label__", "已手动修改")
        ctx["draft"] = draft
        ctx.pop("field", None)
        save_session_data(db, chat_id=chat_id, user_id=user_id, step="idle", context=ctx)
        db.commit()
        self._start_editor(
            db,
            chat_id,
            kind=kind,
            title=editor_title(kind, target_id),
            fields=fields,
            draft=draft,
            target_id=target_id,
            message_id=session.last_message_id,
            extras={k: v for k, v in ctx.items() if k != "draft"},
        )

    def _handle_settings_field_click(self, db: Session, chat_id: int, message_id: int, domain: str, field: str) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        page = int((session.context or {}).get("page") or 1)
        domain_data = self._actions(db).get_setting_domain(domain)
        values = domain_data.get("values") or {}
        if domain == "resource_sources":
            source_key, _, source_field = field.partition(".")
            current = None
            for item in values.get("sources") or []:
                if str(item.get("key") or "") == source_key:
                    current = item.get(source_field)
                    break
        else:
            current = values.get(field)
        meta = setting_field_meta(domain, field, current)
        if str(meta.get("type") or "") == "bool":
            self._actions(db).update_setting_value(domain, field, not current)
            self._show_setting_domain(db, chat_id, domain, page=page, message_id=message_id)
            return
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="settings_input",
            step="await_field_input",
            context={"domain": domain, "field": field, "kind": "settings", "page": page},
            last_message_id=message_id,
        )
        db.commit()
        self._show_back_cancel_home(chat_id, field_prompt(meta), message_id=message_id)
