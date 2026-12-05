"""Telegram Bot 网盘/分享/同步目录浏览器与多选处理器 Mixin。"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.services.telegram_bot.formatters import button, file_size_text, keyboard
from app.services.telegram_bot.handlers_helpers import (
    SYNC_FIELDS,
    TASK_FIELDS,
    display_datetime,
    drama_task_name_list,
    editor_title,
    extract_task_share_fid,
    get_nested,
    join_remote_subdir,
    local_parent_path,
    normalize_task_save_subdir,
    remote_parent_path,
    set_nested,
    share_folder_label,
    short_link_text,
    startfid_label_from_item,
    sync_task_name_list,
    task_shareurl,
)
from app.services.telegram_bot.session_store import load_session_data, save_session_data


class BrowserHandlerMixin:
    """Telegram Bot 网盘/分享/同步目录浏览器与多选处理器 Mixin。"""

    def _show_task_drive_browser(self, db: Session, chat_id: int, *, message_id: int | None = None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        browse_path = str(ctx.get("browse_path") or get_nested(draft, "savepath") or "/")
        payload = self._actions(db).browse_task_drive(
            dir_path=browse_path,
            account_name=get_nested(draft, "account_name"),
            shareurl=get_nested(draft, "shareurl"),
            max_items=20,
        )
        rows: list[list[dict[str, str]]] = []
        if payload.get("dir_path") not in {"", "/"}:
            rows.append([button("⬆️ 上一级", "brw", "task", "up")])
        taskname = str(get_nested(draft, "taskname") or "").strip()
        rows.append([button("✅ 选择当前目录", "brw", "task", "sel"), button("⌨️ 自定义子目录", "brw", "task", "custom")])
        if taskname:
            try:
                taskname_subdir = normalize_task_save_subdir(taskname, strict=False)
            except Exception:
                taskname_subdir = ""
            if taskname_subdir:
                rows.append([button(f"📁 当前目录/{taskname_subdir[:18]}", "brw", "task", "seltaskname"), button("🔄 刷新", "brw", "task", "refresh")])
            else:
                rows.append([button("🔄 刷新", "brw", "task", "refresh")])
        else:
            rows.append([button("🔄 刷新", "brw", "task", "refresh")])
        for idx, item in enumerate(payload.get("items") or []):
            prefix = "[DIR] " if item.get("is_dir") else "[FILE] "
            rows.append([button(f"{prefix}{str(item.get('name') or '')[:26]}", "brw", "task", "open", idx)])
        rows.append([button("✏️ 返回编辑器", "brw", "task", "back"), button("🏠 首页", "home")])
        text_lines = [
            "选择任务保存目录",
            f"账号: {payload.get('account_name') or '-'}",
            f"路径: {payload.get('dir_path') or '/'}",
        ]
        if taskname:
            text_lines.append(f"可快捷保存到: {join_remote_subdir(str(payload.get('dir_path') or '/'), taskname)}")
        else:
            text_lines.append("提示: 先填写任务名称后，可直接使用“当前目录/{taskname}”。")
        if not payload.get("exists"):
            text_lines.append("当前路径不存在，可先返回后手动输入。")
        mid = self._edit_or_send(chat_id, "\n".join(text_lines), message_id=message_id or session.last_message_id, reply_markup=keyboard(rows))
        ctx["browse_path"] = payload.get("dir_path") or "/"
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_browser", step="idle", context=ctx, last_message_id=mid)
        db.commit()

    def _show_task_share_browser(self, db: Session, chat_id: int, *, picker: str = "folder", message_id: int | None = None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        shareurl = str(get_nested(draft, "shareurl") or "").strip()
        if not shareurl:
            raise ValueError("请先填写分享链接")
        root_shareurl = str(ctx.get("share_root_shareurl") or task_shareurl(shareurl, "0")).strip() or shareurl
        stack = list(ctx.get("share_browse_stack") or [])
        current_pdir_fid = str((stack[-1] or {}).get("pdir_fid") or "").strip() if stack else str(extract_task_share_fid(shareurl) or "").strip()
        payload = self._actions(db).preview_task_share(
            shareurl=root_shareurl,
            account_name=get_nested(draft, "account_name"),
            pdir_fid=current_pdir_fid or None,
            max_items=500 if picker == "startfid" else 200,
            **self._task_preview_kwargs(draft),
        )
        current_shareurl = str(payload.get("resolved_shareurl") or task_shareurl(root_shareurl, payload.get("pdir_fid"))).strip() or root_shareurl
        current_fid = str(payload.get("pdir_fid") or "").strip()
        if not stack:
            if current_fid and current_fid != "0":
                stack = [{"name": "当前目录", "pdir_fid": current_fid}]
            else:
                stack = []
        items = list(payload.get("items") or [])
        rows: list[list[dict[str, str]]] = []
        lines: list[str] = []
        current_folder_label = share_folder_label(current_shareurl, stack)
        if picker == "folder":
            dir_items = [x for x in items if bool(x.get("is_dir"))]
            lines = [
                "选择分享目录",
                f"目录: {current_folder_label}",
                f"执行账号: {str(payload.get('suggested_account_name') or payload.get('account_name') or '自动')}",
            ]
            if stack:
                rows.append([button("⬆️ 上一级", "brw", "share", "up")])
            rows.append([button("✅ 选择当前目录", "brw", "share", "sel"), button("🔄 刷新", "brw", "share", "refresh")])
            for idx, item in enumerate(dir_items):
                rows.append([button(f"[DIR] {str(item.get('name') or '')[:26]}", "brw", "share", "open", idx)])
            preview_items = items[:12]
            if preview_items:
                lines.append("")
                lines.append("当前目录内容")
                for item in preview_items:
                    if bool(item.get("is_dir")):
                        count = int(item.get("children_count") or item.get("include_items") or 0) or None
                        suffix = f" · {count} 项" if count is not None else ""
                        updated = str(item.get("updated_at_display") or display_datetime(item.get("updated_at"))).strip()
                        time_text = f" · {updated}" if updated else ""
                        lines.append(f"📁 {str(item.get('name') or '-')}{suffix}{time_text}")
                    else:
                        original = str(item.get("file_name") or item.get("name") or "-")
                        renamed = str(item.get("file_name_re") or item.get("file_name_saved") or "x")
                        size_text = file_size_text(item.get("size"))
                        updated = str(item.get("updated_at_display") or display_datetime(item.get("updated_at"))).strip()
                        lines.append(f"📄 {short_link_text(original, 52)}")
                        lines.append(f"   -> {short_link_text(renamed, 52)}")
                        lines.append(f"   {size_text} · {updated}")
            ctx["share_dir_items"] = dir_items
        else:
            files = sorted([x for x in items if not bool(x.get("is_dir"))], key=lambda x: str(x.get("updated_at") or ""), reverse=True)
            lines = [
                "选择起始文件",
                f"目录: {current_folder_label}",
                "点击文件后会写入 startfid。",
            ]
            rows.append([button("🧹 清空起始文件", "brw", "start", "clear"), button("🔄 刷新", "brw", "start", "refresh")])
            for idx, item in enumerate(files):
                file_name = str(item.get("file_name") or item.get("name") or "")
                rows.append([button(f"[FILE] {file_name[:24]}", "brw", "start", "pick", idx)])
            preview_files = files[:12]
            if preview_files:
                lines.append("")
                lines.append("可选文件")
                for idx, item in enumerate(preview_files, start=1):
                    original = str(item.get("file_name") or item.get("name") or "-")
                    renamed = str(item.get("file_name_re") or item.get("file_name_saved") or "x")
                    size_text = file_size_text(item.get("size"))
                    updated = str(item.get("updated_at_display") or display_datetime(item.get("updated_at"))).strip()
                    lines.append(f"#{idx} 📄 {short_link_text(original, 48)}")
                    lines.append(f"   -> {short_link_text(renamed, 48)}")
                    lines.append(f"   {size_text} · {updated}")
            ctx["share_startfid_items"] = files
        set_nested(draft, "__share_folder_label__", current_folder_label)
        rows.append([button("✏️ 返回编辑器", "brw", picker if picker == "start" else "share", "back"), button("🏠 首页", "home")])
        mid = self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id or session.last_message_id, reply_markup=keyboard(rows))
        ctx["draft"] = draft
        ctx["share_picker_mode"] = picker
        ctx["share_root_shareurl"] = root_shareurl
        ctx["share_browse_shareurl"] = current_shareurl
        ctx["share_browse_stack"] = stack
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_share_browser", step="idle", context=ctx, last_message_id=mid)
        db.commit()

    def _show_sync_path_browser(self, db: Session, chat_id: int, *, field: str, message_id: int | None = None) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        path_type = str(get_nested(draft, field.replace(".path", ".type")) or "")
        account_id = get_nested(draft, field.replace(".path", ".account_id"))
        account_name = str(get_nested(draft, field.replace(".path", ".account_name")) or "").strip()
        browse_key = f"browse_path:{field}"
        browse_path = str(ctx.get(browse_key) or get_nested(draft, field) or ("" if path_type == "local" else "/"))
        payload = self._actions(db).browse_sync_path(path_type=path_type, dir_path=browse_path, max_items=20, account_id=account_id)
        rows: list[list[dict[str, str]]] = []
        dir_path = str(payload.get("dir_path") or "")
        base_path = str(payload.get("base_path") or "")
        is_root = dir_path in {"", "/"} or (base_path and dir_path == base_path)
        if not is_root:
            rows.append([button("⬆️ 上一级", "brw", "sync", "up")])
        if not (path_type == "local" and dir_path == ""):
            rows.append([button("✅ 选择当前目录", "brw", "sync", "sel"), button("🔄 刷新", "brw", "sync", "refresh")])
        else:
            rows.append([button("🔄 刷新", "brw", "sync", "refresh")])
        for idx, item in enumerate(payload.get("items") or []):
            prefix = "[DIR] " if item.get("is_dir") else "[FILE] "
            rows.append([button(f"{prefix}{str(item.get('name') or '')[:26]}", "brw", "sync", "open", idx)])
        rows.append([button("✏️ 返回编辑器", "brw", "sync", "back"), button("🏠 首页", "home")])
        text_lines = [
            f"选择同步路径: {field}",
            f"类型: {path_type}",
            f"路径: {dir_path or '/'}",
        ]
        if path_type == "netdisk":
            text_lines.append(f"账号: {account_name or '-'}")
            if base_path:
                text_lines.append(f"缓存路径: {base_path}")
        if path_type == "local" and dir_path == "":
            text_lines.append("本地根目录仅用于浏览，请继续进入子目录后再选择。")
        if not payload.get("exists"):
            text_lines.append("当前路径不存在，可先返回后手动输入。")
        mid = self._edit_or_send(chat_id, "\n".join(text_lines), message_id=message_id or session.last_message_id, reply_markup=keyboard(rows))
        ctx["browse_field"] = field
        ctx[browse_key] = dir_path
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="sync_browser", step="idle", context=ctx, last_message_id=mid)
        db.commit()

    def _dispatch_browser(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        mode = parts[0] if parts else ""
        action = parts[1] if len(parts) > 1 else "refresh"
        if mode == "task":
            current_path = str(ctx.get("browse_path") or "/")
            if action == "up":
                ctx["browse_path"] = remote_parent_path(current_path)
                save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, context=ctx)
                db.commit()
                self._show_task_drive_browser(db, chat_id, message_id=message_id)
                return
            if action == "open":
                idx = int(parts[2]) if len(parts) > 2 else -1
                payload = self._actions(db).browse_task_drive(
                    dir_path=current_path,
                    account_name=get_nested(ctx.get("draft") or {}, "account_name"),
                    shareurl=get_nested(ctx.get("draft") or {}, "shareurl"),
                    max_items=20,
                )
                items = list(payload.get("items") or [])
                if idx < 0 or idx >= len(items):
                    raise ValueError("目录项不存在")
                item = items[idx]
                if not item.get("is_dir"):
                    raise ValueError("只能选择目录")
                next_path = f"{current_path.rstrip('/')}/{item.get('name')}".replace("//", "/") if current_path not in {"", "/"} else f"/{item.get('name')}"
                ctx["browse_path"] = next_path
                save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, context=ctx)
                db.commit()
                self._show_task_drive_browser(db, chat_id, message_id=message_id)
                return
            if action == "sel":
                self._apply_task_savepath_browser_selection(db, chat_id, ctx=ctx, savepath=current_path if current_path != "/" else "/", message_id=message_id)
                return
            if action == "seltaskname":
                taskname = str(get_nested(ctx.get("draft") or {}, "taskname") or "").strip()
                if not taskname:
                    raise ValueError("请先填写任务名称")
                savepath = join_remote_subdir(current_path, taskname)
                self._apply_task_savepath_browser_selection(db, chat_id, ctx=ctx, savepath=savepath, message_id=message_id)
                return
            if action == "custom":
                self._show_task_save_subdir_prompt(db, chat_id, message_id=message_id)
                return
            if action in {"refresh", "back"}:
                if action == "back":
                    ctx.pop("browse_path", None)
                    save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_editor", step="idle", context=ctx, last_message_id=message_id)
                    db.commit()
                    self._start_editor(
                        db,
                        chat_id,
                        kind="task",
                        title=editor_title("task", int(ctx.get("target_id") or 0) or None),
                        fields=TASK_FIELDS,
                        draft=dict(ctx.get("draft") or {}),
                        target_id=int(ctx.get("target_id") or 0) or None,
                        message_id=message_id,
                        extras={k: v for k, v in ctx.items() if k != "draft"},
                    )
                    return
                self._show_task_drive_browser(db, chat_id, message_id=message_id)
                return
        if mode in {"share", "start"}:
            draft = dict(ctx.get("draft") or {})
            root_shareurl = str(ctx.get("share_root_shareurl") or task_shareurl(get_nested(draft, "shareurl"), "0")).strip()
            current_shareurl = str(ctx.get("share_browse_shareurl") or get_nested(draft, "shareurl") or "").strip()
            stack = list(ctx.get("share_browse_stack") or [])
            if action == "open":
                idx = int(parts[2]) if len(parts) > 2 else -1
                items = list(ctx.get("share_dir_items") or [])
                if idx < 0 or idx >= len(items):
                    raise ValueError("目录项不存在")
                item = dict(items[idx] or {})
                if not bool(item.get("is_dir")):
                    raise ValueError("只能选择目录")
                stack.append({"name": str(item.get("name") or ""), "pdir_fid": str(item.get("fid") or "")})
                ctx["share_browse_stack"] = stack
                ctx["share_browse_shareurl"] = task_shareurl(root_shareurl, str(item.get("fid") or ""))
                save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, context=ctx)
                db.commit()
                self._show_task_share_browser(db, chat_id, picker="folder", message_id=message_id)
                return
            if action == "up":
                if stack:
                    stack.pop()
                target_fid = str((stack[-1] or {}).get("pdir_fid") or "0") if stack else "0"
                ctx["share_browse_stack"] = stack
                ctx["share_browse_shareurl"] = task_shareurl(root_shareurl, target_fid)
                save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, context=ctx)
                db.commit()
                self._show_task_share_browser(db, chat_id, picker="folder", message_id=message_id)
                return
            if action == "sel":
                draft["shareurl"] = current_shareurl
                draft["startfid"] = ""
                draft["__startfid_label__"] = "-"
                draft["__share_folder_label__"] = share_folder_label(current_shareurl, stack)
                ctx["draft"] = draft
                for key in ("share_root_shareurl", "share_browse_shareurl", "share_browse_stack", "share_dir_items", "share_startfid_items", "share_picker_mode"):
                    ctx.pop(key, None)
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
            if action == "pick":
                files = list(ctx.get("share_startfid_items") or [])
                idx = int(parts[2]) if len(parts) > 2 else -1
                if idx < 0 or idx >= len(files):
                    raise ValueError("文件不存在")
                item = dict(files[idx] or {})
                draft["startfid"] = str(item.get("fid") or "")
                draft["__startfid_label__"] = startfid_label_from_item(item)
                draft["shareurl"] = current_shareurl
                draft["__share_folder_label__"] = share_folder_label(current_shareurl, stack)
                ctx["draft"] = draft
                for key in ("share_root_shareurl", "share_browse_shareurl", "share_browse_stack", "share_dir_items", "share_startfid_items", "share_picker_mode"):
                    ctx.pop(key, None)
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
            if action == "clear":
                draft["startfid"] = ""
                draft["__startfid_label__"] = "-"
                ctx["draft"] = draft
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
            if action in {"refresh", "back"}:
                if action == "back":
                    for key in ("share_root_shareurl", "share_browse_shareurl", "share_browse_stack", "share_dir_items", "share_startfid_items", "share_picker_mode"):
                        ctx.pop(key, None)
                    save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="task_editor", step="idle", context=ctx, last_message_id=message_id)
                    db.commit()
                    self._start_editor(
                        db,
                        chat_id,
                        kind="task",
                        title=editor_title("task", int(ctx.get("target_id") or 0) or None),
                        fields=TASK_FIELDS,
                        draft=dict(ctx.get("draft") or {}),
                        target_id=int(ctx.get("target_id") or 0) or None,
                        message_id=message_id,
                        extras={k: v for k, v in ctx.items() if k != "draft"},
                    )
                    return
                self._show_task_share_browser(db, chat_id, picker="startfid" if mode == "start" else "folder", message_id=message_id)
                return
        if mode == "sync":
            field = str(ctx.get("browse_field") or "")
            if not field:
                raise ValueError("缺少浏览字段")
            browse_key = f"browse_path:{field}"
            current_path = str(ctx.get(browse_key) or "")
            if action == "up":
                draft = dict(ctx.get("draft") or {})
                path_type = str(get_nested(draft, field.replace(".path", ".type")) or "")
                if path_type == "netdisk":
                    payload = self._actions(db).browse_sync_path(
                        path_type=path_type,
                        dir_path=current_path,
                        max_items=20,
                        account_id=get_nested(draft, field.replace(".path", ".account_id")),
                    )
                    base_path = str(payload.get("base_path") or "/")
                    parent_path = remote_parent_path(current_path)
                    ctx[browse_key] = base_path if parent_path == "/" or parent_path == current_path else parent_path
                else:
                    ctx[browse_key] = local_parent_path(current_path) if path_type == "local" else remote_parent_path(current_path)
                save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, context=ctx)
                db.commit()
                self._show_sync_path_browser(db, chat_id, field=field, message_id=message_id)
                return
            if action == "open":
                idx = int(parts[2]) if len(parts) > 2 else -1
                draft = dict(ctx.get("draft") or {})
                path_type = str(get_nested(draft, field.replace(".path", ".type")) or "")
                payload = self._actions(db).browse_sync_path(
                    path_type=path_type,
                    dir_path=current_path,
                    max_items=20,
                    account_id=get_nested(draft, field.replace(".path", ".account_id")),
                )
                items = list(payload.get("items") or [])
                if idx < 0 or idx >= len(items):
                    raise ValueError("目录项不存在")
                item = items[idx]
                if not item.get("is_dir"):
                    raise ValueError("只能选择目录")
                ctx[browse_key] = str(item.get("path") or "")
                save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, context=ctx)
                db.commit()
                self._show_sync_path_browser(db, chat_id, field=field, message_id=message_id)
                return
            if action == "sel":
                draft = dict(ctx.get("draft") or {})
                path_type = str(get_nested(draft, field.replace(".path", ".type")) or "")
                if path_type == "local" and current_path == "":
                    raise ValueError("请先进入本地子目录后再选择")
                set_nested(draft, field, current_path)
                ctx["draft"] = draft
                ctx.pop(browse_key, None)
                ctx.pop("browse_field", None)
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
                return
            if action in {"refresh", "back"}:
                if action == "back":
                    ctx.pop(browse_key, None)
                    ctx.pop("browse_field", None)
                    save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="sync_editor", step="idle", context=ctx, last_message_id=message_id)
                    db.commit()
                    self._start_editor(
                        db,
                        chat_id,
                        kind="sync",
                        title=editor_title("sync", int(ctx.get("target_id") or 0) or None),
                        fields=SYNC_FIELDS,
                        draft=dict(ctx.get("draft") or {}),
                        target_id=int(ctx.get("target_id") or 0) or None,
                        message_id=message_id,
                        extras={k: v for k, v in ctx.items() if k != "draft"},
                    )
                    return
                self._show_sync_path_browser(db, chat_id, field=field, message_id=message_id)
                return
        raise ValueError("不支持的浏览动作")

    def _dispatch_multi_select(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        session = load_session_data(db, chat_id=chat_id, user_id=self.config.user_id)
        ctx = dict(session.context or {})
        draft = dict(ctx.get("draft") or {})
        mode = parts[0] if parts else ""
        action = parts[1] if len(parts) > 1 else "list"
        if mode == "sync":
            options = self._actions(db).list_sync_task_options()
            value_key = "sync_task_uids"
            display_key = "sync_task_names"
            page_key = "sync_selector_page"
            kind = "task"
            fields = TASK_FIELDS
            title = editor_title("task", int(ctx.get("target_id") or 0) or None)
            selected = [str(x) for x in (get_nested(draft, value_key) or []) if str(x).strip()]
        elif mode == "drama":
            options = self._actions(db).list_drama_task_options()
            value_key = "drama_task_uids"
            display_key = "drama_task_names"
            page_key = "drama_selector_page"
            kind = "sync"
            fields = SYNC_FIELDS
            title = editor_title("sync", int(ctx.get("target_id") or 0) or None)
            selected = [str(x) for x in (get_nested(draft, value_key) or []) if str(x).strip()]
        else:
            raise ValueError("不支持的多选动作")
        if action == "list":
            page = int(parts[2]) if len(parts) > 2 and str(parts[2]).isdigit() else 1
            ctx[page_key] = page
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, context={**ctx, "draft": draft}, last_message_id=message_id)
            db.commit()
            if mode == "sync":
                self._show_task_sync_selector(db, chat_id, message_id=message_id)
            else:
                self._show_sync_drama_selector(db, chat_id, message_id=message_id)
            return
        if action == "toggle":
            uid = str(parts[2] or "") if len(parts) > 2 else ""
            if uid:
                if uid in selected:
                    selected = [x for x in selected if x != uid]
                else:
                    selected.append(uid)
            set_nested(draft, value_key, selected)
            if mode == "sync":
                set_nested(draft, display_key, sync_task_name_list(options, selected))
            else:
                set_nested(draft, display_key, drama_task_name_list(options, selected))
            ctx["draft"] = draft
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, context=ctx, last_message_id=message_id)
            db.commit()
            if mode == "sync":
                self._show_task_sync_selector(db, chat_id, message_id=message_id)
            else:
                self._show_sync_drama_selector(db, chat_id, message_id=message_id)
            return
        if action == "clear":
            set_nested(draft, value_key, [])
            set_nested(draft, display_key, [])
            ctx["draft"] = draft
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, context=ctx, last_message_id=message_id)
            db.commit()
            if mode == "sync":
                self._show_task_sync_selector(db, chat_id, message_id=message_id)
            else:
                self._show_sync_drama_selector(db, chat_id, message_id=message_id)
            return
        if action == "done":
            ctx.pop(page_key, None)
            ctx["draft"] = draft
            save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene=f"{kind}_editor", step="idle", context=ctx, last_message_id=message_id)
            db.commit()
            self._start_editor(
                db,
                chat_id,
                kind=kind,
                title=title,
                fields=fields,
                draft=draft,
                target_id=int(ctx.get("target_id") or 0) or None,
                message_id=message_id,
                extras={k: v for k, v in ctx.items() if k != "draft"},
            )
            return
        raise ValueError("不支持的多选动作")
