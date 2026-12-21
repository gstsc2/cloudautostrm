"""Telegram Bot 资源搜索、TMDB 搜索与结果分发处理器 Mixin。"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.core.net_safety import scrub_sensitive_text
from app.services.telegram_bot.actions import MAX_BACKUP_LINKS
from app.services.telegram_bot.formatters import (
    button,
    keyboard,
    search_loading_message,
    search_results_keyboard,
    search_results_message,
    tmdb_results_keyboard,
    tmdb_results_message,
)
from app.services.telegram_bot.handlers_helpers import TASK_FIELDS, seed_task_draft, set_nested
from app.services.telegram_bot.session_store import load_session_data, save_session_data


class SearchHandlerMixin:
    """Telegram Bot 资源搜索、TMDB 搜索与结果分发处理器 Mixin。"""

    def _show_search_prompt(self, db: Session, chat_id: int, *, replace_task_id: int | None = None, message_id: int | None = None) -> None:
        current = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        current_ctx = dict(current.context or {})
        text = "请输入搜索关键字。" if replace_task_id is None else f"请输入要为任务 #{replace_task_id} 搜索的新资源关键字。"
        if int(current_ctx.get("tmdb_id") or 0) > 0 and str(current_ctx.get("tmdb_media_type") or "").strip():
            text += f"\n\n当前已绑定 TMDB: {current_ctx.get('tmdb_media_type')} #{current_ctx.get('tmdb_id')}，输入后会优先按该 TMDB 标准标题搜索资源。"
        mid = self._edit_or_send(
            chat_id,
            text,
            message_id=message_id,
            reply_markup=keyboard([[button("⬅️ 返回", "back"), button("✖️ 取消", "cancel")], [button("🏠 首页", "home")]]),
        )
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="search",
            step="await_keyword",
            context={
                "replace_task_id": replace_task_id or 0,
                "page": int(current_ctx.get("page") or 1),
                "task_type": str(current_ctx.get("task_type") or ""),
                "tmdb_id": int(current_ctx.get("tmdb_id") or 0),
                "tmdb_media_type": str(current_ctx.get("tmdb_media_type") or ""),
                "tmdb_title": str(current_ctx.get("tmdb_title") or ""),
            },
            last_message_id=mid,
        )
        db.commit()

    def _show_search_results(
        self,
        db: Session,
        chat_id: int,
        *,
        keyword: str,
        results: list[dict[str, Any]],
        page: int = 1,
        replace_task_id: int | None = None,
        message_id: int | None = None,
        message: str | None = None,
    ) -> None:
        current = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        current_ctx = dict(current.context or {})
        selected_tmdb = dict(current_ctx.get("selected_tmdb") or {})
        clean_msg = scrub_sensitive_text(str(message or "").strip()) if message else ""
        payload = {"items": results, "selected_tmdb": selected_tmdb, "message": clean_msg or None}
        mid = self._edit_or_send(
            chat_id,
            search_results_message(keyword, payload, page=page, page_size=6, replace_mode=bool(replace_task_id)),
            message_id=message_id,
            reply_markup=search_results_keyboard(len(results), page=page, page_size=6, replace_mode=bool(replace_task_id)),
        )
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="search_results",
            step="idle",
            context={
                "keyword": keyword,
                "results": results,
                "search_message": clean_msg,
                "replace_task_id": replace_task_id or 0,
                "page": page,
                "selected_tmdb": selected_tmdb,
                "task_type": str(current_ctx.get("task_type") or ""),
            },
            last_message_id=mid,
        )
        db.commit()

    def _show_tmdb_results(
        self,
        db: Session,
        chat_id: int,
        *,
        keyword: str,
        items: list[dict[str, Any]],
        page: int = 1,
        replace_task_id: int | None = None,
        message_id: int | None = None,
        message: str | None = None,
        bind_mode: bool = False,
    ) -> None:
        current = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        current_ctx = dict(current.context or {})
        payload = {"items": items, "message": message}
        mid = self._edit_or_send(
            chat_id,
            tmdb_results_message(keyword, payload, page=page, page_size=5, replace_mode=bool(replace_task_id), bind_mode=bind_mode),
            message_id=message_id,
            reply_markup=tmdb_results_keyboard(
                len(items),
                page=page,
                page_size=5,
                bind_mode=bind_mode,
                has_binding=bool(int(current_ctx.get("tmdb_id") or 0) > 0 and str(current_ctx.get("tmdb_media_type") or "").strip()),
            ),
        )
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="tmdb_results",
            step="idle",
            context={
                **current_ctx,
                "keyword": keyword,
                "tmdb_results": items,
                "replace_task_id": replace_task_id or 0,
                "page": int(current_ctx.get("page") or 1),
                "task_type": str(current_ctx.get("task_type") or ""),
                "tmdb_bind_mode": bool(bind_mode),
            },
            last_message_id=mid,
        )
        db.commit()

    def _run_search_resources(
        self,
        db: Session,
        chat_id: int,
        *,
        input_keyword: str,
        resource_keyword: str,
        replace_task_id: int | None,
        message_id: int | None,
        selected_tmdb: dict[str, Any] | None = None,
    ) -> None:
        loading_mid = self._edit_or_send(
            chat_id,
            search_loading_message(resource_keyword, replace_mode=bool(replace_task_id)),
            message_id=message_id,
            reply_markup=keyboard([[button("✖️ 取消", "cancel"), button("🏠 首页", "home")]]),
        )
        ctx = dict(load_session_data(db, chat_id=chat_id, user_id=self.config.user_id).context or {})
        ctx["selected_tmdb"] = dict(selected_tmdb or {})
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="search",
            step="searching",
            context=ctx,
            last_message_id=loading_mid or message_id,
        )
        db.commit()
        tmdb_info = dict(selected_tmdb or {})
        tmdb_id = int(tmdb_info.get("id") or ctx.get("tmdb_id") or 0) or None
        media_type = str(tmdb_info.get("media_type") or ctx.get("tmdb_media_type") or "").strip() or None
        result = self._actions(db).search_resources(
            resource_keyword,
            tmdb_id=tmdb_id,
            media_type=media_type,
        )
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            context={**ctx, "selected_tmdb": tmdb_info},
            last_message_id=loading_mid or message_id,
        )
        db.commit()
        self._show_search_results(
            db,
            chat_id,
            keyword=input_keyword,
            results=list(result.get("items") or []),
            page=1,
            replace_task_id=replace_task_id,
            message_id=loading_mid or message_id,
            message=result.get("message"),
        )

    def _dispatch_tmdb_results(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        items = list(ctx.get("tmdb_results") or [])
        keyword = str(ctx.get("keyword") or "")
        replace_task_id = int(ctx.get("replace_task_id") or 0) or None
        action = parts[0] if parts else "list"
        bind_mode = bool(ctx.get("tmdb_bind_mode"))
        if action == "list":
            page = int(parts[1]) if len(parts) > 1 and str(parts[1]).isdigit() else 1
            self._show_tmdb_results(db, chat_id, keyword=keyword, items=items, page=page, replace_task_id=replace_task_id, message_id=message_id, bind_mode=bind_mode)
            return
        if action == "pick":
            idx = self._parse_callback_index(parts, len(items), "TMDB 条目不存在")
            item = dict(items[idx] or {})
            if bind_mode:
                draft = dict(ctx.get("draft") or {})
                set_nested(draft, "tmdb_id", int(item.get("id") or 0) or None)
                set_nested(draft, "tmdb_media_type", str(item.get("media_type") or ""))
                set_nested(draft, "__tmdb_title__", str(item.get("display_title") or item.get("title") or item.get("name") or "").strip())
                ctx["draft"] = draft
                ctx.pop("tmdb_results", None)
                ctx.pop("keyword", None)
                ctx.pop("tmdb_bind_mode", None)
                save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_editor", step="idle", context=ctx, last_message_id=message_id)
                db.commit()
                self._resume_task_editor(db, chat_id, ctx=ctx, message_id=message_id)
                return
            resource_keyword = str(item.get("standard_keyword") or item.get("display_title") or keyword).strip() or keyword
            self._run_search_resources(
                db,
                chat_id,
                input_keyword=keyword,
                resource_keyword=resource_keyword,
                replace_task_id=replace_task_id,
                message_id=message_id,
                selected_tmdb=item,
            )
            return
        if action == "input" and bind_mode:
            self._show_task_tmdb_prompt(db, chat_id, message_id=message_id)
            return
        if action == "back" and bind_mode:
            ctx.pop("tmdb_results", None)
            ctx.pop("keyword", None)
            ctx.pop("tmdb_bind_mode", None)
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_editor", step="idle", context=ctx, last_message_id=message_id)
            db.commit()
            self._resume_task_editor(db, chat_id, ctx=ctx, message_id=message_id)
            return
        if action == "clear" and bind_mode:
            draft = dict(ctx.get("draft") or {})
            set_nested(draft, "tmdb_id", None)
            set_nested(draft, "tmdb_media_type", "")
            set_nested(draft, "__tmdb_title__", "")
            ctx["draft"] = draft
            ctx.pop("tmdb_results", None)
            ctx.pop("keyword", None)
            ctx.pop("tmdb_bind_mode", None)
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_editor", step="idle", context=ctx, last_message_id=message_id)
            db.commit()
            self._resume_task_editor(db, chat_id, ctx=ctx, message_id=message_id)
            return
        if action == "skip":
            self._run_search_resources(
                db,
                chat_id,
                input_keyword=keyword,
                resource_keyword=keyword,
                replace_task_id=replace_task_id,
                message_id=message_id,
                selected_tmdb=None,
            )
            return
        self._show_tmdb_results(db, chat_id, keyword=keyword, items=items, page=1, replace_task_id=replace_task_id, message_id=message_id)

    @staticmethod
    def _parse_callback_index(parts: list[str], total: int, err_msg: str) -> int:
        if len(parts) < 2:
            raise ValueError(err_msg)
        try:
            idx = int(parts[1])
        except (TypeError, ValueError):
            raise ValueError(err_msg) from None
        if idx < 0 or idx >= total:
            raise ValueError(err_msg)
        return idx

    def _dispatch_search_results(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = session.context or {}
        results = list(ctx.get("results") or [])
        keyword = str(ctx.get("keyword") or "")
        replace_task_id = int(ctx.get("replace_task_id") or 0) or None
        selected_tmdb = dict(ctx.get("selected_tmdb") or {})
        action = parts[0] if parts else "list"
        if action == "list":
            page = int(parts[1]) if len(parts) > 1 and str(parts[1]).isdigit() else 1
            self._show_search_results(
                db,
                chat_id,
                keyword=keyword,
                results=results,
                page=page,
                replace_task_id=replace_task_id,
                message_id=message_id,
                message=str(ctx.get("search_message") or "") or None,
            )
        elif action == "create":
            idx = self._parse_callback_index(parts, len(results), "搜索结果不存在")
            item = results[idx]
            shareurl = str(item.get("shareurl") or "").strip()
            is_magnet = shareurl.lower().startswith("magnet:?") or str(item.get("drive_type") or "").strip().lower() == "magnet"
            seed: dict[str, Any] = {
                "task_type": "offline" if is_magnet else "drama",
                "taskname": item.get("taskname") or "",
                "shareurl": shareurl,
                "enabled": True,
            }
            if is_magnet:
                seed["savepath"] = "/离线下载"
            if int(selected_tmdb.get("id") or 0) > 0 and str(selected_tmdb.get("media_type") or "").strip():
                seed["tmdb_id"] = int(selected_tmdb.get("id") or 0)
                seed["tmdb_media_type"] = str(selected_tmdb.get("media_type") or "")
                seed["__tmdb_title__"] = str(selected_tmdb.get("display_title") or selected_tmdb.get("title") or selected_tmdb.get("name") or "")
                seed["taskname"] = str(selected_tmdb.get("display_title") or selected_tmdb.get("title") or selected_tmdb.get("name") or seed["taskname"])
            draft = seed_task_draft(TASK_FIELDS, seed)
            title = "基于搜索结果新建离线任务" if is_magnet else "基于搜索结果新建任务"
            self._start_editor(db, chat_id, kind="task", title=title, fields=TASK_FIELDS, draft=draft, message_id=message_id)
        elif action == "replace":
            idx = self._parse_callback_index(parts, len(results), "搜索结果不存在")
            if not replace_task_id:
                raise ValueError("没有指定要替换的任务")
            item = results[idx]
            task = self._actions(db).replace_task_shareurl(
                replace_task_id,
                str(item.get("shareurl") or ""),
                tmdb_id=int(selected_tmdb.get("id") or 0) or None,
                tmdb_media_type=str(selected_tmdb.get("media_type") or "") or None,
            )
            self._show_task_detail(
                db,
                chat_id,
                int(task["id"]),
                message_id=message_id,
                back_page=int(ctx.get("page") or 1),
                task_type=str(ctx.get("task_type") or "") or None,
            )
        elif action == "append":
            idx = self._parse_callback_index(parts, len(results), "搜索结果不存在")
            if not replace_task_id:
                raise ValueError("没有指定要追加备用链接的任务")
            item = results[idx]
            outcome = self._actions(db).append_task_share_links(replace_task_id, [str(item.get("shareurl") or "")])
            notes = [f"已追加 {int(outcome.get('added') or 0)} 条备用链接"]
            if int(outcome.get("skipped_duplicate") or 0):
                notes.append("链接已存在")
            if int(outcome.get("skipped_drive_type") or 0):
                notes.append("与主链接网盘类型不一致")
            if int(outcome.get("skipped_limit") or 0):
                notes.append(f"已达链接上限 {MAX_BACKUP_LINKS + 1} 条")
            self._send(chat_id, "；".join(notes))
            self._show_task_detail(
                db,
                chat_id,
                int((outcome.get("task") or {}).get("id") or replace_task_id),
                message_id=message_id,
                back_page=int(ctx.get("page") or 1),
                task_type=str(ctx.get("task_type") or "") or None,
            )
