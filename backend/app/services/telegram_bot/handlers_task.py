"""Telegram Bot 追剧任务、分享链接、TMDB/魔术规则/账号/保存目录选择处理器 Mixin。"""

from __future__ import annotations

import logging
import re
import time
from types import SimpleNamespace
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.services.notifications.display import display_label, display_message
from app.services.savepath_reanchor import find_account_managed_root
from app.services.share_preview_outcome import is_preview_usable_for_binding
from app.services.telegram_capture import TG_PREVIEW_SECONDS, bounded_preview, preview_cancel
from app.services.telegram_bot.actions import MAX_BACKUP_LINKS, share_sort_timestamp
from app.services.telegram_bot.formatters import (
    button,
    keyboard,
    pagination_row,
    share_link_status_icon,
    share_link_status_label,
    task_detail_keyboard,
    task_detail_message,
    tasks_message,
)
from app.services.telegram_bot.handlers_helpers import (
    TASK_FIELDS,
    clean_share_title,
    clear_share_autofill,
    display_datetime,
    draft_backup_links,
    draft_share_urls,
    editor_title,
    extract_task_share_fid,
    get_nested,
    is_video_preview_item,
    join_remote_subdir,
    magic_rule_binding_label,
    magic_rule_brief,
    new_backup_link,
    normalize_task_save_subdir,
    preferred_task_id_from_session,
    prune_draft_backup_links,
    reconcile_share_autofill,
    same_drive_type,
    seed_task_draft,
    set_draft_backup_links,
    set_nested,
    share_folder_label,
    share_binding,
    share_links_label,
    short_link_text,
    suggest_taskname_from_share_text,
    sync_task_name_list,
    task_shareurl,
    tmdb_binding_label,
)
from app.services.telegram_bot.session_store import load_session_data, save_session_data


logger = logging.getLogger(__name__)


class TaskHandlerMixin:
    """Telegram Bot 追剧任务、分享链接、TMDB/魔术规则/账号/保存目录选择处理器 Mixin。"""

    def _show_tasks(self, db: Session, chat_id: int, *, page: int = 1, _task_type: str | None = None, message_id: int | None = None) -> None:
        effective_task_type = "drama"
        payload = self._actions(db).list_tasks(page=page, task_type=effective_task_type)
        rows = [[button(f"#{item['id']} {item['taskname'][:20]}", "tsk", "detail", item["id"])] for item in payload["items"]]
        rows.append([button("➕ 新建任务", "tsk", "new"), button("🏠 首页", "home")])
        rows.append(pagination_row("tsk:list", payload["page"], payload["total"], payload["page_size"], effective_task_type))
        mid = self._edit_or_send(chat_id, tasks_message(payload, title="追剧任务"), message_id=message_id, reply_markup=keyboard(rows))
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="tasks",
            step="idle",
            context={"page": page, "task_type": effective_task_type},
            last_message_id=mid,
        )
        db.commit()

    def _show_task_detail(
        self,
        db: Session,
        chat_id: int,
        task_id: int,
        *,
        message_id: int | None = None,
        back_page: int = 1,
        task_type: str | None = None,
    ) -> None:
        item = self._actions(db).get_task_detail(task_id)
        mid = self._edit_or_send(
            chat_id,
            task_detail_message(item),
            message_id=message_id,
            reply_markup=task_detail_keyboard(
                task_id,
                bool(item.get("enabled")),
                back_page=back_page,
                task_type=task_type,
                pending_wait_count=int(item.get("pending_wait_count") or 0),
            ),
        )
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="task_detail",
            step="idle",
            context={"task_id": task_id, "page": back_page, "task_type": task_type or ""},
            last_message_id=mid,
        )
        db.commit()

    def _resume_task_editor(self, db: Session, chat_id: int, *, ctx: dict[str, Any], message_id: int | None = None) -> None:
        draft = dict(ctx.get("draft") or {})
        self._start_editor(
            db,
            chat_id,
            kind="task",
            title=editor_title("task", int(ctx.get("target_id") or 0) or None),
            fields=TASK_FIELDS,
            draft=draft,
            target_id=int(ctx.get("target_id") or 0) or None,
            message_id=message_id,
            extras={k: v for k, v in ctx.items() if k != "draft"},
        )

    def _show_task_tmdb_prompt(self, db: Session, chat_id: int, *, message_id: int | None = None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        lines = [
            "请输入 TMDB 关键词。",
            f"当前绑定: {tmdb_binding_label(draft)}",
            "会先搜索 TMDB，选择条目后自动回填到任务草稿。",
        ]
        rows = [[button("✏️ 返回编辑器", "tm", "back"), button("🏠 首页", "home")]]
        if int(get_nested(draft, "tmdb_id") or 0) > 0 and str(get_nested(draft, "tmdb_media_type") or "").strip():
            rows.insert(0, [button("🧹 清空绑定", "tm", "clear")])
        mid = self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id or session.last_message_id, reply_markup=keyboard(rows))
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="task_tmdb_input",
            step="await_task_tmdb_keyword",
            context=ctx,
            last_message_id=mid,
        )
        db.commit()

    def _show_task_save_subdir_prompt(self, db: Session, chat_id: int, *, message_id: int | None = None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        current_path = str(ctx.get("browse_path") or "/")
        lines = [
            "请输入自定义子目录名。",
            f"当前目录: {current_path}",
            "保存后会写成“当前目录/你输入的子目录”。",
            "仅支持单级目录名，不要输入 / 或 \\。",
        ]
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="task_browser",
            step="await_task_save_subdir",
            context=ctx,
            last_message_id=message_id or session.last_message_id,
        )
        db.commit()
        self._show_back_cancel_home(chat_id, "\n".join(lines), message_id=message_id or session.last_message_id)

    def _apply_task_savepath_browser_selection(self, db: Session, chat_id: int, *, ctx: dict[str, Any], savepath: str, message_id: int) -> None:
        draft = dict(ctx.get("draft") or {})
        draft.get("__share_auto__", {}).pop("savepath", None)
        set_nested(draft, "savepath", savepath)
        ctx["draft"] = draft
        ctx.pop("browse_path", None)
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_editor", step="idle", context=ctx, last_message_id=message_id)
        db.commit()
        self._start_editor(
            db,
            chat_id,
            kind="task",
            title=editor_title("task", int(ctx.get("target_id") or 0) or None),
            fields=TASK_FIELDS,
            draft=draft,
            target_id=int(ctx.get("target_id") or 0) or None,
            message_id=message_id,
            extras={k: v for k, v in ctx.items() if k != "draft"},
        )

    def _show_task_account_selector(self, db: Session, chat_id: int, *, message_id: int | None = None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        current = str(get_nested(draft, "account_name") or "").strip()
        options = self._actions(db).list_account_names()
        rows: list[list[dict[str, str]]] = []
        auto_mark = "✓" if not current else "○"
        rows.append([button(f"{auto_mark} 自动", "asel", "pick", "auto")])
        for idx, name in enumerate(options):
            mark = "✓" if current == str(name) else "○"
            rows.append([button(f"{mark} {str(name)}", "asel", "pick", idx)])
        rows.append([button("✏️ 返回编辑器", "asel", "back"), button("🏠 首页", "home")])
        lines = [
            "选择执行账号",
            f"当前: {current or '自动'}",
            "自动模式会按分享链接类型匹配默认可用账号。",
        ]
        mid = self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id or session.last_message_id, reply_markup=keyboard(rows))
        ctx["account_selector_options"] = options
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_account_selector", step="idle", context=ctx, last_message_id=mid)
        db.commit()

    def _show_task_magic_rule_selector(self, db: Session, chat_id: int, *, message_id: int | None = None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        page = max(1, int(ctx.get("magic_rule_page") or 1))
        rules = self._actions(db).list_magic_regex_rules()
        current_key = str(get_nested(draft, "__magic_rule_key__") or "").strip()
        page_size = 8
        total = len(rules)
        max_page = max(1, (total + page_size - 1) // page_size)
        page = min(page, max_page)
        start = (page - 1) * page_size
        items = rules[start : start + page_size]
        rows: list[list[dict[str, str]]] = []
        for idx, rule in enumerate(items, start=start):
            mark = "✓" if current_key and current_key == str(rule.get("key") or "") else "○"
            rows.append([button(f"{mark} {magic_rule_brief(rule)[:28]}", "rsel", "pick", idx)])
        rows.append([button("🧹 清空规则", "rsel", "clear"), button("✏️ 返回编辑器", "rsel", "back")])
        rows.append(pagination_row("rsel:list", page, total, page_size))
        rows.append([button("🏠 首页", "home")])
        lines = [
            "选择内置规则",
            f"当前: {magic_rule_binding_label(draft)}",
            f"页码: {page}/{max_page}",
            "选择后会把默认 pattern / replace 自动填入，之后仍可继续手动修改。",
        ]
        mid = self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id or session.last_message_id, reply_markup=keyboard(rows))
        ctx["magic_rule_options"] = rules
        ctx["magic_rule_page"] = page
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_magic_rule_selector", step="idle", context=ctx, last_message_id=mid)
        db.commit()

    def _show_task_share_links(self, db: Session, chat_id: int, *, notice: str | None = None, message_id: int | None = None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        main = str(get_nested(draft, "shareurl") or "").strip()
        backups = draft_backup_links(draft)
        lines = ["🔗 分享链接管理"]
        if notice:
            lines.append(f"ℹ️ {notice}")
        lines.append("")
        main_status = str(get_nested(draft, "__main_link_status__") or "unknown")
        lines.append(f"⭐ 主链接 {share_link_status_icon(main_status)} {short_link_text(main or '-', 72)}")
        main_reason = str(get_nested(draft, "__main_link_reason__") or "").strip()
        if main_reason:
            lines.append(f"   ⚠️ {short_link_text(main_reason, 68)}")
        lines.append("")
        lines.append(f"🧩 备用链接 {len(backups)}/{MAX_BACKUP_LINKS}")
        if not backups:
            lines.append("暂无备用链接")
        for idx, row in enumerate(backups):
            lines.append(f"#{idx + 1} {share_link_status_icon(row.get('status'))} {short_link_text(row.get('url'), 68)}")
            reason = str(row.get("reason") or "").strip()
            if reason:
                lines.append(f"   ⚠️ {short_link_text(display_message(reason), 64)}")
        lines.append("")
        lines.append("顺序即转存优先级：靠前的链接先转存，同一集在靠后链接会因去重自动跳过。")
        lines.append("备用链接必须与主链接同网盘类型；主链接失效时任务会自动改用其余健康链接。")
        rows: list[list[dict[str, str]]] = []
        for idx, row in enumerate(backups):
            rows.append([button(f"#{idx + 1} {share_link_status_icon(row.get('status'))} {short_link_text(row.get('url'), 26)}", "lnk", "pick", idx)])
        rows.append([button("➕ 添加备用链接", "lnk", "add"), button("🔍 校验全部", "lnk", "check")])
        rows.append([button("✏️ 返回编辑器", "lnk", "back"), button("🏠 首页", "home")])
        mid = self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id or session.last_message_id, reply_markup=keyboard(rows))
        ctx["draft"] = draft
        ctx.pop("link_index", None)
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_share_links", step="idle", context=ctx, last_message_id=mid)
        db.commit()

    def _show_task_share_link_detail(self, db: Session, chat_id: int, *, index: int, message_id: int | None = None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        backups = draft_backup_links(draft)
        if index < 0 or index >= len(backups):
            raise ValueError("备用链接不存在")
        row = backups[index]
        lines = [
            f"🔗 备用链接 #{index + 1} / {len(backups)}",
            f"状态: {share_link_status_icon(row.get('status'))} {share_link_status_label(row.get('status'))}",
            f"校验时间: {display_datetime(row.get('last_checked_at'))}",
        ]
        reason = str(row.get("reason") or "").strip()
        if reason:
            lines.append(f"失效说明: {short_link_text(display_message(reason), 72)}")
        lines.append("")
        lines.append(str(row.get("url") or "-"))
        rows = [
            [button("⭐ 设为主链接", "lnk", "promote", index), button("🗑️ 删除", "lnk", "del", index)],
            [button("⬆️ 上移", "lnk", "up", index), button("⬇️ 下移", "lnk", "down", index)],
            [button("✏️ 修改链接", "lnk", "edit", index)],
            [button("⬅️ 返回列表", "lnk", "list"), button("🏠 首页", "home")],
        ]
        mid = self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id or session.last_message_id, reply_markup=keyboard(rows))
        ctx["link_index"] = int(index)
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_share_link_detail", step="idle", context=ctx, last_message_id=mid)
        db.commit()

    def _show_task_share_link_prompt(self, db: Session, chat_id: int, *, index: int | None, message_id: int | None = None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        if not str(get_nested(draft, "shareurl") or "").strip():
            raise ValueError("请先填写主分享链接")
        backups = draft_backup_links(draft)
        if index is None:
            remaining = MAX_BACKUP_LINKS - len(backups)
            if remaining <= 0:
                raise ValueError(f"备用链接最多 {MAX_BACKUP_LINKS} 条")
            lines = [
                "请粘贴要添加的备用分享链接。",
                f"还可添加 {remaining} 条，可一次粘贴多条（换行或空格分隔）。",
                "备用链接必须与主链接同网盘类型，重复链接会自动跳过。",
                "添加后会与主链接一致自动定位到实际视频目录。",
            ]
            step = "await_backup_link_add"
        else:
            if index < 0 or index >= len(backups):
                raise ValueError("备用链接不存在")
            lines = [
                f"请粘贴用于替换备用链接 #{index + 1} 的新链接。",
                f"当前: {short_link_text(backups[index].get('url'), 72)}",
            ]
            step = "await_backup_link_edit"
        ctx["link_index"] = -1 if index is None else int(index)
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="task_share_links",
            step=step,
            context=ctx,
            last_message_id=message_id or session.last_message_id,
        )
        db.commit()
        self._show_back_cancel_home(chat_id, "\n".join(lines), message_id=message_id or session.last_message_id)

    def _resolve_backup_link(self, db: Session, draft: dict[str, Any], url: str, *, deadline: float) -> str:
        """与主链接一致：自动定位到实际视频目录，定位失败时保留原链接。"""
        raw = str(url or "").strip()
        if not raw:
            return raw
        probe = {"shareurl": raw, "account_name": get_nested(draft, "account_name") or ""}
        try:
            return bounded_preview(db, deadline, lambda reader: self._auto_resolve_task_share_folder(reader, probe)) or raw
        except Exception:
            logger.warning("读取备用链接目录失败", exc_info=True)
            return raw

    def _check_draft_share_links(self, db: Session, chat_id: int, *, message_id: int | None = None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        main = str(get_nested(draft, "shareurl") or "").strip()
        if not main:
            raise ValueError("请先填写主分享链接")
        backups = draft_backup_links(draft)
        urls = draft_share_urls(draft)
        target_id = int(ctx.get("target_id") or 0) or None
        mid = self._edit_or_send(
            chat_id,
            f"⏳ 正在校验 {len(urls)} 条分享链接...",
            message_id=message_id or session.last_message_id,
            reply_markup=keyboard([[button("🏠 首页", "home")]]),
        )
        actions = self._actions(db)
        if target_id:
            # 已保存任务：已落库的链接同时写回校验状态，草稿新增的链接仅拿到结果
            results = actions.check_task_share_links(target_id, shareurls=urls)
        else:
            results = actions.preview_share_links(urls, account_name=str(get_nested(draft, "account_name") or "").strip() or None)
        by_url = {str(x.get("url") or "").strip(): x for x in results}
        checked_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        ok_count = 0
        invalid_count = 0
        hit = by_url.get(main)
        if hit is not None:
            ok = bool(hit.get("ok"))
            set_nested(draft, "__main_link_status__", "ok" if ok else "invalid")
            set_nested(draft, "__main_link_reason__", None if ok else (hit.get("message") or None))
            ok_count += 1 if ok else 0
            invalid_count += 0 if ok else 1
        for row in backups:
            hit = by_url.get(str(row.get("url") or "").strip())
            if hit is None:
                continue
            ok = bool(hit.get("ok"))
            row["status"] = "ok" if ok else "invalid"
            row["reason"] = None if ok else (hit.get("message") or None)
            row["last_checked_at"] = checked_at
            ok_count += 1 if ok else 0
            invalid_count += 0 if ok else 1
        set_draft_backup_links(draft, backups)
        ctx["draft"] = draft
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_share_links", step="idle", context=ctx, last_message_id=mid)
        db.commit()
        self._show_task_share_links(db, chat_id, notice=f"校验完成: 可用 {ok_count} / 失效 {invalid_count}", message_id=mid)

    def _task_preview_kwargs(self, draft: dict[str, Any]) -> dict[str, Any]:
        tmdb_id_raw = get_nested(draft, "tmdb_id")
        tmdb_id = None
        if tmdb_id_raw not in (None, "", 0):
            try:
                tmdb_id = int(tmdb_id_raw)
            except Exception:
                tmdb_id = None
        return {
            "taskname": str(get_nested(draft, "taskname") or "").strip() or None,
            "pattern": str(get_nested(draft, "pattern") or "").strip() or None,
            "replace": str(get_nested(draft, "replace") or "").strip() or None,
            "sort_index": int(get_nested(draft, "sort_index") or 0) or None,
            "savepath": str(get_nested(draft, "savepath") or "").strip() or None,
            "ignore_extension": bool(get_nested(draft, "ignore_extension")) if get_nested(draft, "ignore_extension") is not None else None,
            "update_subdir": str(get_nested(draft, "update_subdir") or "").strip() or None,
            "startfid": str(get_nested(draft, "startfid") or "").strip() or None,
            "tmdb_id": tmdb_id,
            "tmdb_media_type": str(get_nested(draft, "tmdb_media_type") or "").strip() or None,
        }

    def _decorate_task_draft(self, draft: dict[str, Any], *, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(draft or {})
        reconcile_share_autofill(payload)
        shareurl = str(get_nested(payload, "shareurl") or "").strip()
        stack = list((ctx or {}).get("share_browse_stack") or [])
        payload["__share_folder_label__"] = share_folder_label(
            shareurl, stack, folder_path=get_nested(payload, "__share_folder_path__"),
        )
        set_nested(payload, "__share_links_label__", share_links_label(payload))
        set_nested(payload, "__magic_rule_label__", magic_rule_binding_label(payload))
        set_nested(payload, "__tmdb_label__", tmdb_binding_label(payload))
        startfid = str(get_nested(payload, "startfid") or "").strip()
        current_label = str(get_nested(payload, "__startfid_label__") or "").strip()
        if startfid and not current_label:
            set_nested(payload, "__startfid_label__", startfid)
        if not startfid:
            set_nested(payload, "__startfid_label__", "-")
        return payload

    def _auto_resolve_task_share_folder(self, db: Session, draft: dict[str, Any]) -> str | None:
        shareurl = str(get_nested(draft, "shareurl") or "").strip()
        if not shareurl:
            return None
        root_shareurl = task_shareurl(shareurl, "0")
        current_shareurl = shareurl
        chosen_account = str(get_nested(draft, "account_name") or "").strip() or None
        preview_kwargs = self._task_preview_kwargs(draft)
        names: list[str] = []
        for _depth in range(12):
            current_fid = extract_task_share_fid(current_shareurl)
            payload = self._actions(db).preview_task_share(
                shareurl=root_shareurl,
                account_name=chosen_account,
                pdir_fid=current_fid or None,
                max_items=50,
                **preview_kwargs,
            )
            items = list(payload.get("items") or [])
            files = [x for x in items if not bool(x.get("is_dir"))]
            dirs = [x for x in items if bool(x.get("is_dir"))]
            if any(is_video_preview_item(x) for x in files):
                if names:
                    draft["__share_folder_path__"] = "/" + "/".join(names)
                    if not str(draft.get("taskname") or "").strip():
                        draft["taskname"] = suggest_taskname_from_share_text(names[0], "") or names[0][:120]
                return str(payload.get("resolved_shareurl") or current_shareurl).strip() or current_shareurl
            if files or not dirs:
                break
            picked = max(dirs, key=lambda x: share_sort_timestamp(x.get("updated_at")))
            fid = str(picked.get("fid") or "").strip()
            if not fid or fid == current_fid:
                break
            name = str(picked.get("name") or picked.get("file_name") or "").strip()
            if name and name != fid:
                names.append(name)
            current_shareurl = task_shareurl(root_shareurl, fid)
        return None

    def _resolve_unscoped_folder(self, db, draft, info):
        # 预览已经确定范围时，禁止再进入其他子目录。
        if (info.get("resolved_pdir_fid") is not None or info.get("identified_tmdb_id")
                or not info.get("preview_ok") or extract_task_share_fid(draft["shareurl"])):
            return
        probe = dict(draft)
        deadline = info.get("preview_deadline") or time.monotonic() + TG_PREVIEW_SECONDS
        try:
            resolved = bounded_preview(db, deadline, lambda reader: self._auto_resolve_task_share_folder(reader, probe))
        except Exception:
            logger.warning("读取分享目录失败", exc_info=True)
            return
        if resolved:
            draft.update(probe, shareurl=resolved)

    def _fill_share_details(self, db, draft, info, text, picked, editing):
        given = suggest_taskname_from_share_text(text, picked)
        roots = [str(name).strip() for name in info.get("root_dir_names") or [] if name and str(name).strip()]
        root_name = roots[0] if len(roots) == 1 else ""
        if info.get("suggested_account_name"):
            draft["account_name"] = info["suggested_account_name"]
        path = str(draft.get("savepath") or "").strip()
        root = ""
        if not path or not editing:
            root, _ = find_account_managed_root(
                db, account_name=draft.get("account_name") or None, drive_type=info.get("drive_type") or None,
                mode="transfer",
            )
        item = SimpleNamespace(ok=info.get("preview_ok") and info.get("ok", True),
                               preview_complete=info.get("preview_complete"),
                               preview_state=info.get("preview_state"), video_count=info.get("video_count"))
        usable = is_preview_usable_for_binding(item)
        fallback = given or str(info.get("share_title") or "").strip()
        if root_name and extract_task_share_fid(draft["shareurl"]) and not extract_task_share_fid(picked):
            draft["__share_folder_path__"] = "/" + root_name
        if not usable:
            if not draft.get("taskname") and fallback:
                draft["taskname"] = clean_share_title(fallback)
            if not path and root:
                draft["savepath"] = root
            return
        if not editing and not draft.get("tmdb_id"):
            name = str(info.get("identified_title") or "").strip()
            binding = share_binding(
                db, draft.get("taskname") or given, path or root or "", post_title=given,
                managed=bool(root and root != "/" and (not path or path == root)),
                name=name, year=info.get("identified_year"), tmdb_id=info.get("identified_tmdb_id"),
                media_type=info.get("identified_media_type"), aliases=info.get("identified_aliases"),
            )
            if binding:
                draft.update(binding, __tmdb_title__=clean_share_title(name))
        fallback = fallback or root_name
        if not draft.get("taskname") and fallback:
            draft["taskname"] = clean_share_title(fallback)
        self._resolve_unscoped_folder(db, draft, info)
        latest = (info.get("latest_video") or {}).get("name")
        if not draft.get("taskname") and latest:
            draft["taskname"] = clean_share_title(suggest_taskname_from_share_text("", "", latest))
        if not draft.get("savepath") and root and root != "/":
            name = clean_share_title(str(draft.get("taskname") or ""))
            segment = re.sub(r"[/\\\x00-\x1f\x7f-\x9f]", "", name).strip(" .")
            draft["savepath"] = f"{root.rstrip('/')}/{segment}" if segment and "[tmdbid=" not in root.lower() else root

    def _apply_task_share_autofill(
        self,
        db: Session,
        draft: dict[str, Any],
        *,
        raw_text: str | None = None,
        selected_shareurl: str | None = None,
        info: dict[str, Any] | None = None,
        editing: bool = False,
    ) -> tuple[dict[str, Any], str | None]:
        editing = editing or bool(draft.get("id"))
        shareurl = str(draft.get("shareurl") or "").strip()
        if not editing:
            clear_share_autofill(draft)
        draft.pop("__share_folder_path__", None)
        if not shareurl:
            return draft, None
        before = dict(draft)
        parsed_text = str(raw_text or shareurl).strip() or shareurl
        picked = str(selected_shareurl or shareurl).strip() or shareurl
        if info is None:
            db.commit()
            info = self._actions(db).inspect_share_candidate(parsed_text, picked, editing=editing)
        if not info or not info.get("parsed"):
            return draft, (info or {}).get("preview_message") or "无法解析分享链接"
        draft["shareurl"] = str(info.get("resolved_shareurl") or info.get("shareurl") or picked).strip()
        self._fill_share_details(db, draft, info, parsed_text, picked, editing)
        if not editing:
            keys = ("taskname", "savepath", "tmdb_id", "tmdb_media_type", "__tmdb_title__")
            auto = {k: draft[k] for k in keys if draft.get(k) and draft.get(k) != before.get(k)}
            draft["__share_auto__"] = {**auto, "shareurl": draft["shareurl"]}
        set_nested(draft, "startfid", "")
        set_nested(draft, "__startfid_label__", "-")
        set_nested(draft, "__main_link_status__", "unknown")
        set_nested(draft, "__main_link_reason__", None)
        draft["__share_folder_label__"] = share_folder_label(
            draft["shareurl"], folder_path=draft.get("__share_folder_path__"),
        )
        return draft, str(info.get("preview_message") or "").strip() or None

    def _show_task_sync_selector(self, db: Session, chat_id: int, *, message_id: int | None = None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        page = max(1, int(ctx.get("sync_selector_page") or 1))
        options = self._actions(db).list_sync_task_options()
        selected = [str(x) for x in (get_nested(draft, "sync_task_uids") or []) if str(x).strip()]
        set_nested(draft, "sync_task_names", sync_task_name_list(options, selected))
        ctx["draft"] = draft

        page_size = 8
        total = len(options)
        max_page = max(1, (total + page_size - 1) // page_size)
        page = min(page, max_page)
        start = (page - 1) * page_size
        items = options[start : start + page_size]

        rows: list[list[dict[str, str]]] = []
        for item in items:
            uid = str(item.get("uid") or "")
            checked = "✓" if uid in selected else "○"
            status = "" if item.get("enabled") else " [停用]"
            rows.append([button(f"{checked} {item.get('name') or uid}{status}", "msel", "sync", "toggle", uid)])
        rows.append([button("🧹 清空已选", "msel", "sync", "clear"), button("✅ 完成", "msel", "sync", "done")])
        rows.append(pagination_row("msel:sync:list", page, total, page_size))
        rows.append([button("✏️ 返回编辑器", "msel", "sync", "done"), button("🏠 首页", "home")])
        selected_names = sync_task_name_list(options, selected)
        lines = [
            "选择关联同步任务",
            f"已选: {', '.join(selected_names) if selected_names else '-'}",
            f"页码: {page}/{max_page}",
            "点击任务可切换选中状态。",
        ]
        mid = self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id or session.last_message_id, reply_markup=keyboard(rows))
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="task_sync_selector",
            step="idle",
            context={**ctx, "draft": draft, "sync_selector_page": page},
            last_message_id=mid,
        )
        db.commit()

    def _show_share_candidate_picker(
        self,
        db: Session,
        chat_id: int,
        *,
        text: str,
        candidates: list[dict[str, Any]],
        session,
        message_id: int | None = None,
    ) -> None:
        rows: list[list[dict[str, str]]] = []
        lines = [
            "🔗 检测到多条网盘链接",
            "",
            "请选择要用于创建或修改任务的链接：",
        ]
        for idx, item in enumerate(candidates):
            shareurl = str(item.get("shareurl") or "").strip()
            drive_type = str(item.get("drive_type") or "").strip()
            name = "磁力链接" if drive_type == "magnet" else AdapterRegistry.get_drive_type_meta(drive_type).get("drive_name")
            label = name if name and name != drive_type else "网盘链接"
            lines.append(f"#{idx + 1} {label} · {short_link_text(shareurl, 72)}")
            rows.append([button(f"#{idx + 1} {label} · {short_link_text(shareurl, 28)}", "shr", "pick", idx)])
        rows.append([button("✖️ 取消", "cancel"), button("🏠 首页", "home")])
        mid = self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id, reply_markup=keyboard(rows))
        ctx = dict(session.context or {})
        ctx["share_target_id"] = preferred_task_id_from_session(session.scene, ctx)
        ctx["share_text"] = text
        ctx["share_candidates"] = candidates
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="share_picker",
            step="idle",
            context=ctx,
            last_message_id=mid,
        )
        db.commit()

    def _apply_share_text(self, db: Session, chat_id: int, text: str, session, *, selected_shareurl: str | None = None) -> bool:
        shareurl_hint = str(selected_shareurl or "").strip()
        candidates = self._actions(db).extract_share_candidates(text)
        if not candidates:
            return False
        if not shareurl_hint and len(candidates) > 1:
            self._show_share_candidate_picker(db, chat_id, text=text, candidates=candidates, session=session, message_id=None)
            return True
        picked_shareurl = shareurl_hint or str(candidates[0].get("shareurl") or "")
        ctx = dict(session.context or {})
        scene = str(getattr(session, "scene", "") or "")
        preferred_task_id = preferred_task_id_from_session(scene, ctx)
        if scene == "share_picker":
            preferred_task_id = ctx.get("share_target_id")
        db.commit()
        picker_mid = session.last_message_id if shareurl_hint else None
        loading_mid = self._edit_or_send(
            chat_id,
            "⏳ 正在读取分享链接，请稍候…",
            message_id=picker_mid,
            reply_markup=keyboard([[button("✖️ 取消", "cancel"), button("🏠 首页", "home")]]),
        )
        info = self._actions(db).inspect_share_candidate(text, picked_shareurl, editing=bool(preferred_task_id))
        cancel = preview_cancel.get()
        if cancel and cancel.is_set():
            self._edit_or_send(chat_id, "已取消读取分享链接", message_id=loading_mid)
            return True
        if not info or not bool(info.get("parsed")):
            self._edit_or_send(
                chat_id,
                "未能解析这条网盘分享链接，请检查链接或提取码后重试。",
                message_id=loading_mid or picker_mid,
                reply_markup=keyboard([[button("🏠 首页", "home")]]),
            )
            return True
        matched_task = dict(info.get("matched_task") or {})
        target_task_id = preferred_task_id or (int(matched_task.get("id") or 0) or None)
        shareurl = str(info.get("resolved_shareurl") or info.get("shareurl") or text).strip()
        extras = None
        if info.get("drive_type") == "magnet" or shareurl.lower().startswith("magnet:?"):
            target_task_id = None
            title = "基于磁力链接新建离线任务"
            seed = {
                "task_type": "offline", "shareurl": shareurl, "enabled": True,
                "taskname": info.get("suggested_taskname") or "",
                "account_name": info.get("suggested_account_name") or "",
                "savepath": info.get("suggested_savepath") or "/离线下载",
            }
        else:
            if target_task_id:
                seed = self._actions(db).get_task_detail(target_task_id)
                if shareurl and shareurl != str(seed.get("shareurl") or "").strip():
                    seed["shareurl"] = shareurl
                    seed["startfid"] = ""
                title = f"基于分享链接修改任务 #{target_task_id}"
            else:
                seed = dict(ctx.get("draft") or {}) if ctx.get("kind") == "task" else {}
                seed.update(task_type="drama", shareurl=shareurl, startfid="")
                seed.setdefault("enabled", True)
                title = "基于分享链接新建任务"
            seed, preview_message = self._apply_task_share_autofill(
                db, seed, raw_text=text, selected_shareurl=picked_shareurl, info=info, editing=bool(target_task_id),
            )
            if preview_message and not bool(info.get("preview_ok")):
                title += f"\n⚠️ {preview_message}"
            extras = {"page": int(ctx.get("page") or 1), "task_type": str(ctx.get("task_type") or seed.get("task_type") or "")}

        self._start_editor(
            db, chat_id, kind="task", title=title, fields=TASK_FIELDS,
            draft=seed_task_draft(TASK_FIELDS, seed), target_id=target_task_id,
            message_id=(loading_mid or picker_mid) if shareurl_hint else None, extras=extras,
        )
        if not shareurl_hint and loading_mid:
            try:
                self.client.delete_message(chat_id=chat_id, message_id=loading_mid)
            except Exception:
                logger.debug("清理分享链接等待提示失败", exc_info=True)
        return True

    def _handle_share_text(self, db: Session, chat_id: int, text: str, session) -> bool:
        return self._apply_share_text(db, chat_id, text, session)

    def _dispatch_task(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        action = parts[0] if parts else "list"
        if action == "list":
            page = 1
            task_type = None
            if len(parts) > 1:
                if str(parts[1]).isdigit():
                    page = int(parts[1])
                    if len(parts) > 2 and parts[2] not in {"all", ""}:
                        task_type = parts[2]
                else:
                    task_type = parts[1] if parts[1] not in {"all", ""} else None
                    if len(parts) > 2 and str(parts[2]).isdigit():
                        page = int(parts[2])
            task_type = "drama"
            self._show_tasks(db, chat_id, page=page, task_type=task_type, message_id=message_id)
        elif action == "detail":
            back_page = int(ctx.get("page") or 1)
            task_type = str(ctx.get("task_type") or "")
            self._show_task_detail(db, chat_id, int(parts[1]), message_id=message_id, back_page=back_page, task_type=task_type or None)
        elif action == "run":
            task_id = int(parts[1])
            self._run_async(chat_id, message_id, f"任务 #{task_id} 执行中...", lambda adb: self._actions(adb).run_task(task_id), "任务执行完成")
        elif action == "qflush":
            if len(parts) < 2 or not str(parts[1]).isdigit():
                raise ValueError("任务编号无效")
            task_id = int(parts[1])
            is_detail_scene = str(session.scene or "") == "task_detail" and int(ctx.get("task_id") or 0) == task_id
            back_page = int(ctx.get("page") or 1)
            task_type = str(ctx.get("task_type") or "") or None
            if is_detail_scene:
                self._edit_or_send(
                    chat_id,
                    f"⏳ 任务 #{task_id} 正在立刻转存挂起集数，请稍候...",
                    message_id=message_id,
                    reply_markup=keyboard([[button("📌 返回任务详情", "tsk", "detail", task_id), button("🏠 首页", "home")]]),
                )
            else:
                self._send(
                    chat_id,
                    f"⏳ 任务 #{task_id} 正在立刻转存挂起集数，完成后将发送结果...",
                    reply_markup=keyboard([[button("📌 查看任务详情", "tsk", "detail", task_id), button("🏠 首页", "home")]]),
                )

            def _qflush_worker() -> None:
                with self._open_session() as adb:
                    try:
                        result = self._actions(adb).flush_pending_quality_wait(task_id)
                        ok = bool(result.get("ok"))
                        msg = str(result.get("message") or ("已立刻转存" if ok else "立刻转存失败"))
                        icon = "✅" if ok else "❌"
                        self._send(
                            chat_id,
                            f"{icon} 任务 #{task_id} 立刻转存结果\n{msg}",
                            reply_markup=keyboard([[button("📌 查看任务详情", "tsk", "detail", task_id), button("🏠 首页", "home")]]),
                        )
                        if is_detail_scene:
                            self._show_task_detail(
                                adb,
                                chat_id,
                                task_id,
                                message_id=message_id,
                                back_page=back_page,
                                task_type=task_type,
                            )
                    except Exception as exc:
                        logger.warning("telegram qflush worker failed task_id=%s err=%s", task_id, exc)
                        self._send(
                            chat_id,
                            f"❌ 任务 #{task_id} 立刻转存失败\n{exc}",
                            reply_markup=keyboard([[button("📌 查看任务详情", "tsk", "detail", task_id), button("🏠 首页", "home")]]),
                        )

            from app.services.background_jobs import background_job_manager

            background_job_manager.submit_ephemeral(_qflush_worker, name=f"tg-qflush-{task_id}")
        elif action == "toggle":
            item = self._actions(db).toggle_task(int(parts[1]))
            self._show_task_detail(
                db,
                chat_id,
                int(item["id"]),
                message_id=message_id,
                back_page=int(ctx.get("page") or 1),
                task_type=str(ctx.get("task_type") or "") or None,
            )
        elif action == "edit":
            task_id = int(parts[1])
            item = self._actions(db).get_task_detail(task_id)
            self._start_editor(
                db,
                chat_id,
                kind="task",
                title=editor_title("task", task_id),
                fields=TASK_FIELDS,
                draft=seed_task_draft(TASK_FIELDS, item),
                target_id=task_id,
                message_id=message_id,
                extras={"page": int(ctx.get("page") or 1), "task_type": str(ctx.get("task_type") or "")},
            )
        elif action == "new":
            self._start_editor(
                db,
                chat_id,
                kind="task",
                title=editor_title("task"),
                fields=TASK_FIELDS,
                draft=seed_task_draft(TASK_FIELDS),
                target_id=None,
                message_id=message_id,
                extras={"page": int(ctx.get("page") or 1), "task_type": str(ctx.get("task_type") or "")},
            )
        elif action == "field":
            target_id = None if parts[1] == "new" else int(parts[1])
            field = parts[2]
            self._handle_editor_field_click(db, chat_id, message_id, kind="task", fields=TASK_FIELDS, target_id=target_id, field=field)
        elif action == "save":
            target_id = None if parts[1] == "new" else int(parts[1])
            self._handle_editor_save(db, chat_id, message_id, kind="task", fields=TASK_FIELDS, target_id=target_id)
        elif action == "search":
            task_id = int(parts[1])
            item = self._actions(db).get_task_detail(task_id)
            self._show_search_prompt(db, chat_id, replace_task_id=task_id, message_id=message_id)
            save_session_data(
                db,
                chat_id=chat_id,
                user_id=self.config.user_id,
                scene="search",
                step="await_keyword",
                context={
                    "replace_task_id": task_id,
                    "page": int(ctx.get("page") or 1),
                    "task_type": str(ctx.get("task_type") or ""),
                    "tmdb_id": int(item.get("tmdb_id") or 0),
                    "tmdb_media_type": str(item.get("tmdb_media_type") or ""),
                    "tmdb_title": str(item.get("taskname") or ""),
                },
                last_message_id=message_id,
            )
            db.commit()
        elif action == "execs":
            task_id = int(parts[1])
            rows = self._actions(db).list_task_executions(task_id, limit=5)
            lines = [f"任务 #{task_id} 最近执行"]
            for item in rows:
                lines.append(f"#{item.get('id')} {display_label(item.get('status'))} {display_message(item.get('message') or '-')}")
            self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id, reply_markup=keyboard([[button("📌 返回任务详情", "tsk", "detail", task_id)], [button("🏠 首页", "home")]]))
        elif action == "checklinks":
            task_id = int(parts[1])
            self._edit_or_send(
                chat_id,
                f"⏳ 正在校验任务 #{task_id} 的全部分享链接...",
                message_id=message_id,
                reply_markup=keyboard([[button("🏠 首页", "home")]]),
            )
            results = self._actions(db).check_task_share_links(task_id)
            ok_count = len([x for x in results if bool(x.get("ok"))])
            self._send(chat_id, f"链接校验完成: 可用 {ok_count} / 失效 {len(results) - ok_count}")
            self._show_task_detail(
                db,
                chat_id,
                task_id,
                message_id=message_id,
                back_page=int(ctx.get("page") or 1),
                task_type=str(ctx.get("task_type") or "") or None,
            )
        elif action == "delete":
            task_id = int(parts[1])
            self._edit_or_send(chat_id, f"⚠️ 确认删除任务 #{task_id} 吗？", message_id=message_id, reply_markup=keyboard([[button("🗑️ 确认删除", "confirm", "taskdel", task_id)], [button("✖️ 取消", "tsk", "detail", task_id)]]))

    def _dispatch_share_picker(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        candidates = list(ctx.get("share_candidates") or [])
        text = str(ctx.get("share_text") or "")
        action = parts[0] if parts else "list"
        if action == "pick":
            idx = int(parts[1]) if len(parts) > 1 else -1
            if idx < 0 or idx >= len(candidates):
                raise ValueError("分享链接不存在")
            shareurl = str((candidates[idx] or {}).get("shareurl") or "").strip()
            if not shareurl:
                raise ValueError("分享链接不存在")
            self._apply_share_text(db, chat_id, text, session, selected_shareurl=shareurl)
            return
        self._show_home(db, chat_id, message_id=message_id)

    def _dispatch_task_account_selector(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        options = list(ctx.get("account_selector_options") or [])
        action = parts[0] if parts else "back"
        if action == "pick":
            token = str(parts[1] or "") if len(parts) > 1 else ""
            if token == "auto":
                set_nested(draft, "account_name", "")
            else:
                idx = int(token) if token.isdigit() else -1
                if idx < 0 or idx >= len(options):
                    raise ValueError("账号不存在")
                set_nested(draft, "account_name", str(options[idx] or ""))
            ctx["draft"] = draft
            ctx.pop("account_selector_options", None)
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_editor", step="idle", context=ctx, last_message_id=message_id)
            db.commit()
            self._start_editor(
                db,
                chat_id,
                kind="task",
                title=editor_title("task", int(ctx.get("target_id") or 0) or None),
                fields=TASK_FIELDS,
                draft=draft,
                target_id=int(ctx.get("target_id") or 0) or None,
                message_id=message_id,
                extras={k: v for k, v in ctx.items() if k != "draft"},
            )
            return
        ctx.pop("account_selector_options", None)
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_editor", step="idle", context=ctx, last_message_id=message_id)
        db.commit()
        self._start_editor(
            db,
            chat_id,
            kind="task",
            title=editor_title("task", int(ctx.get("target_id") or 0) or None),
            fields=TASK_FIELDS,
            draft=draft,
            target_id=int(ctx.get("target_id") or 0) or None,
            message_id=message_id,
            extras={k: v for k, v in ctx.items() if k != "draft"},
        )

    def _dispatch_task_share_links(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        action = parts[0] if parts else "list"
        if action == "list":
            self._show_task_share_links(db, chat_id, message_id=message_id)
            return
        if action == "back":
            ctx.pop("link_index", None)
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_editor", step="idle", context=ctx, last_message_id=message_id)
            db.commit()
            self._resume_task_editor(db, chat_id, ctx=ctx, message_id=message_id)
            return
        if action == "add":
            self._show_task_share_link_prompt(db, chat_id, index=None, message_id=message_id)
            return
        if action == "check":
            self._check_draft_share_links(db, chat_id, message_id=message_id)
            return
        index = int(parts[1]) if len(parts) > 1 and str(parts[1]).lstrip("-").isdigit() else -1
        backups = draft_backup_links(draft)
        if index < 0 or index >= len(backups):
            raise ValueError("备用链接不存在")
        if action == "pick":
            self._show_task_share_link_detail(db, chat_id, index=index, message_id=message_id)
            return
        if action == "edit":
            self._show_task_share_link_prompt(db, chat_id, index=index, message_id=message_id)
            return
        if action in {"up", "down"}:
            target = index - 1 if action == "up" else index + 1
            if target < 0 or target >= len(backups):
                raise ValueError("已到达边界，无法继续移动")
            backups[index], backups[target] = backups[target], backups[index]
            set_draft_backup_links(draft, backups)
            ctx["draft"] = draft
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, context=ctx)
            db.commit()
            self._show_task_share_link_detail(db, chat_id, index=target, message_id=message_id)
            return
        if action == "del":
            removed = backups.pop(index)
            set_draft_backup_links(draft, backups)
            ctx["draft"] = draft
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_share_links", step="idle", context=ctx, last_message_id=message_id)
            db.commit()
            self._show_task_share_links(db, chat_id, notice=f"已删除: {short_link_text(removed.get('url'), 44)}", message_id=message_id)
            return
        if action == "promote":
            self._promote_draft_share_link(db, chat_id, ctx=ctx, draft=draft, index=index, message_id=message_id)
            return
        self._show_task_share_links(db, chat_id, message_id=message_id)

    def _promote_draft_share_link(
        self,
        db: Session,
        chat_id: int,
        *,
        ctx: dict[str, Any],
        draft: dict[str, Any],
        index: int,
        message_id: int | None = None,
    ) -> None:
        """备用链接升为主链接：已落库的链接直接调服务层立即生效，未保存的仅调整草稿。"""
        backups = draft_backup_links(draft)
        row = backups.pop(index)
        url = str(row.get("url") or "").strip()
        old_main = str(get_nested(draft, "shareurl") or "").strip()
        old_status = str(get_nested(draft, "__main_link_status__") or "unknown")
        old_reason = get_nested(draft, "__main_link_reason__")
        target_id = int(ctx.get("target_id") or 0) or None
        activated = False
        if target_id:
            persisted = {
                str(x.get("url") or "").strip()
                for x in (self._actions(db).get_task_detail(target_id).get("shareurls") or [])
            }
            if url in persisted:
                self._actions(db).promote_task_share_link(target_id, url)
                activated = True
        if not target_id and old_main != url:
            clear_share_autofill(draft)
        set_nested(draft, "shareurl", url)
        draft.pop("__share_folder_path__", None)
        set_nested(draft, "__main_link_status__", "ok" if activated else str(row.get("status") or "unknown"))
        set_nested(draft, "__main_link_reason__", None if activated else (row.get("reason") or None))
        # startfid 是旧主链接内的文件 fid，换主链接后已失效
        set_nested(draft, "startfid", "")
        set_nested(draft, "__startfid_label__", "-")
        if old_main:
            backups.insert(0, new_backup_link(old_main, status=old_status, reason=old_reason))
        set_draft_backup_links(draft, backups)
        prune_draft_backup_links(draft)
        # 主链接已变，分享目录浏览上下文必须丢弃，否则会沿用旧链接的 fid 堆栈
        for key in ("share_root_shareurl", "share_browse_shareurl", "share_browse_stack", "share_dir_items", "share_startfid_items", "share_picker_mode"):
            ctx.pop(key, None)
        ctx["draft"] = draft
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_share_links", step="idle", context=ctx, last_message_id=message_id)
        db.commit()
        notice = "已切换为主链接（已生效）" if activated else "已设为主链接，保存后生效"
        self._show_task_share_links(db, chat_id, notice=notice, message_id=message_id)

    def _handle_backup_link_input(self, db: Session, chat_id: int, user_id: int, text: str, session, *, replace: bool) -> None:
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        main = str(get_nested(draft, "shareurl") or "").strip()
        if not main:
            self._send(chat_id, "请先填写主分享链接")
            return
        candidates = [str((x or {}).get("shareurl") or "").strip() for x in self._actions(db).extract_share_candidates(text)]
        candidates = list(dict.fromkeys(x for x in candidates if x))
        if not candidates:
            self._send(chat_id, "未识别到网盘分享链接，请重新粘贴")
            return
        backups = draft_backup_links(draft)
        index = int(ctx.get("link_index") if ctx.get("link_index") is not None else -1)
        notes: list[str] = []
        deadline = time.monotonic() + TG_PREVIEW_SECONDS
        if replace:
            if index < 0 or index >= len(backups):
                self._send(chat_id, "备用链接不存在")
                return
            url = self._resolve_backup_link(db, draft, candidates[0], deadline=deadline)
            if not same_drive_type(main, url):
                self._send(chat_id, "备用链接必须与主链接同网盘类型")
                return
            if url == main or any(x["url"] == url for i, x in enumerate(backups) if i != index):
                self._send(chat_id, "该链接已存在")
                return
            backups[index] = new_backup_link(url)
            notes.append(f"已替换备用链接 #{index + 1}")
        else:
            used = {main} | {x["url"] for x in backups}
            added = 0
            skipped_duplicate = 0
            skipped_drive_type = 0
            skipped_limit = 0
            for raw in candidates:
                if len(backups) >= MAX_BACKUP_LINKS:
                    skipped_limit += 1
                    continue
                if not same_drive_type(main, raw):
                    skipped_drive_type += 1
                    continue
                url = self._resolve_backup_link(db, draft, raw, deadline=deadline)
                if url in used:
                    skipped_duplicate += 1
                    continue
                used.add(url)
                backups.append(new_backup_link(url))
                added += 1
            if added:
                notes.append(f"已添加 {added} 条备用链接")
            if skipped_duplicate:
                notes.append(f"跳过重复 {skipped_duplicate} 条")
            if skipped_drive_type:
                notes.append(f"跳过异网盘类型 {skipped_drive_type} 条")
            if skipped_limit:
                notes.append(f"超出上限跳过 {skipped_limit} 条")
        set_draft_backup_links(draft, backups)
        ctx["draft"] = draft
        ctx.pop("link_index", None)
        save_session_data(db, chat_id=chat_id, user_id=user_id, scene="task_share_links", step="idle", context=ctx)
        db.commit()
        self._show_task_share_links(db, chat_id, notice="；".join(notes) or None, message_id=session.last_message_id)

    def _dispatch_task_magic_rule_selector(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        rules = list(ctx.get("magic_rule_options") or self._actions(db).list_magic_regex_rules())
        action = parts[0] if parts else "back"
        if action == "list":
            page = int(parts[1]) if len(parts) > 1 and str(parts[1]).isdigit() else 1
            ctx["magic_rule_page"] = page
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, context=ctx, last_message_id=message_id)
            db.commit()
            self._show_task_magic_rule_selector(db, chat_id, message_id=message_id)
            return
        if action == "pick":
            idx = int(parts[1]) if len(parts) > 1 and str(parts[1]).isdigit() else -1
            if idx < 0 or idx >= len(rules):
                raise ValueError("内置规则不存在")
            rule = dict(rules[idx] or {})
            set_nested(draft, "pattern", str(rule.get("pattern") or ""))
            set_nested(draft, "replace", str(rule.get("replace") or ""))
            set_nested(draft, "__magic_rule_key__", str(rule.get("key") or ""))
            set_nested(draft, "__magic_rule_label__", magic_rule_brief(rule))
            ctx["draft"] = draft
        elif action == "clear":
            set_nested(draft, "pattern", "")
            set_nested(draft, "replace", "")
            set_nested(draft, "__magic_rule_key__", "")
            set_nested(draft, "__magic_rule_label__", "")
            ctx["draft"] = draft
        ctx.pop("magic_rule_options", None)
        ctx.pop("magic_rule_page", None)
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_editor", step="idle", context=ctx, last_message_id=message_id)
        db.commit()
        self._resume_task_editor(db, chat_id, ctx=ctx, message_id=message_id)

    def _handle_task_save_subdir_input(self, db: Session, chat_id: int, user_id: int, text: str, session) -> None:
        ctx = dict(session.context or {})
        current_path = str(ctx.get("browse_path") or "/")
        try:
            subdir = normalize_task_save_subdir(text)
            savepath = join_remote_subdir(current_path, subdir)
        except Exception as exc:
            self._send(chat_id, f"输入无效: {exc}")
            return
        self._apply_task_savepath_browser_selection(db, chat_id, ctx=ctx, savepath=savepath, message_id=session.last_message_id)
