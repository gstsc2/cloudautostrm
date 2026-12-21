"""Telegram Bot AI 对话模式与快捷运维（STRM/健康/离线）处理器 Mixin。"""

from __future__ import annotations

import logging
import threading
from typing import Any

from sqlalchemy.orm import Session

from app.services.notifications.display import display_label, display_message, post_skip_text
from app.services.telegram_bot.formatters import button, keyboard
from app.services.telegram_bot.session_store import save_session_data


logger = logging.getLogger(__name__)


class AiHandlerMixin:
    """Telegram Bot AI 对话模式与快捷运维（STRM/健康/离线）处理器 Mixin。"""

    def _ai_reply_keyboard(self, pending_approvals: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        rows: list[list[dict[str, str]]] = []
        for ap in (pending_approvals or [])[:5]:
            aid = int(ap.get("id") or 0)
            if aid > 0:
                rows.append(
                    [
                        button(f"✅ 批准执行 #{aid}", "ai", "approve", aid),
                        button(f"❌ 拒绝 #{aid}", "ai", "reject", aid),
                    ]
                )
        rows.append([button("🆕 新建对话", "ai", "reset"), button("🏠 主菜单", "home")])
        return keyboard(rows)

    def _enter_ai_mode(
        self,
        db: Session,
        chat_id: int,
        *,
        message_id: int | None,
        reset: bool = False,
        silent: bool = False,
    ) -> None:
        from app.services.ai_agent.config import load_agent_config
        from app.services.im_agent_bridge import get_or_create_im_session, resolve_im_admin_user

        cfg = load_agent_config(db)
        if reset:
            try:
                cur = resolve_im_admin_user(db)
                get_or_create_im_session(db, cur, channel="telegram", peer_id=str(chat_id), reset=True)
            except Exception as exc:
                logger.warning("reset telegram ai session failed: %s", exc)

        if silent:
            save_session_data(
                db,
                chat_id=chat_id,
                user_id=self.config.user_id,
                scene="ai_chat",
                step="await_ai_chat",
                context={},
                last_message_id=message_id,
            )
            db.commit()
            return
        status_note = (
            f"模型已就绪（{cfg.effective_model or '默认模型'}）"
            if (cfg.enabled and cfg.available)
            else "⚠️ AI 智能体尚未配置或未开启，请先在 Web「AI 智能体 → 设置」中启用并配置大模型 API"
        )
        prefix = "🆕 已开启全新 AI 智能体会话。\n\n" if reset else ""
        msg = (
            f"{prefix}🤖 AI 智能体对话模式\n"
            f"状态：{status_note}\n\n"
            "现在可以直接发送自然语言提问或指令，例如：\n"
            "• 帮我看看今天有哪些追剧任务失败了\n"
            "• 帮我搜一下「沙丘2」的夸克或 115 资源\n"
            "• 查看当前媒体库健康情况与网盘容量\n"
            "• 触发一次增量 STRM 同步\n\n"
            "涉及写操作会自动弹出「批准/拒绝」确认按钮；发送 /cancel 或点下方按钮返回主菜单。"
        )
        mid = self._edit_or_send(chat_id, msg, message_id=message_id, reply_markup=self._ai_reply_keyboard())
        save_session_data(
            db,
            chat_id=chat_id,
            user_id=self.config.user_id,
            scene="ai_chat",
            step="await_ai_chat",
            context={},
            last_message_id=mid,
        )
        db.commit()

    def _run_ai_chat_async(self, db: Session, chat_id: int, text: str, *, reset: bool = False) -> None:
        del db
        placeholder_mid = self._send(
            chat_id,
            "🤖 AI 智能体正在思考并调用工具，请稍候...",
            reply_markup=keyboard([[button("🏠 返回主菜单", "home")]]),
        )

        def worker() -> None:
            from app.services.im_agent_bridge import format_im_agent_reply, run_im_agent_chat
            from app.services.telegram_bot.formatters import truncate

            with self._open_session() as wdb:
                res = run_im_agent_chat(
                    wdb,
                    channel="telegram",
                    peer_id=str(chat_id),
                    text=text,
                    reset=reset,
                )
            body = truncate(format_im_agent_reply(res, channel="telegram"), limit=3600)
            markup = self._ai_reply_keyboard(res.get("pending_approvals"))
            if placeholder_mid:
                self._edit_or_send(chat_id, body, message_id=placeholder_mid, reply_markup=markup)
            else:
                self._send(chat_id, body, reply_markup=markup)

        from app.services.background_jobs import background_job_manager

        background_job_manager.submit_ephemeral(worker, name="tg-ai-chat")

    def _dispatch_ai(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        action = parts[0] if parts else ""
        if action == "reset":
            self._enter_ai_mode(db, chat_id, message_id=message_id, reset=True)
            return
        if action in {"approve", "reject"} and len(parts) >= 2 and parts[1].isdigit():
            aid = int(parts[1])
            approve_flag = action == "approve"
            self._edit_or_send(
                chat_id,
                f"{'⏳ 正在批准并执行' if approve_flag else '⏳ 正在拒绝'}操作 #{aid}...",
                message_id=message_id,
            )

            def worker() -> None:
                from app.services.im_agent_bridge import decide_im_agent_approval, format_im_agent_reply
                from app.services.telegram_bot.formatters import truncate

                with self._open_session() as wdb:
                    res = decide_im_agent_approval(
                        wdb,
                        channel="telegram",
                        peer_id=str(chat_id),
                        approval_id=aid,
                        approve=approve_flag,
                    )
                body = truncate(format_im_agent_reply(res, channel="telegram"), limit=3600)
                self._edit_or_send(
                    chat_id,
                    body,
                    message_id=message_id,
                    reply_markup=self._ai_reply_keyboard(res.get("pending_approvals")),
                )

            from app.services.background_jobs import background_job_manager

            background_job_manager.submit_ephemeral(worker, name=f"tg-ai-ap-{aid}")
            return
        self._enter_ai_mode(db, chat_id, message_id=message_id, reset=False)

    def _show_quick_strm(self, db: Session, chat_id: int, *, message_id: int | None) -> None:
        from app.services.dl302_strm import load_effective_strm_config

        cfg = load_effective_strm_config(db)
        enabled = bool(cfg.get("strm_enabled"))
        root_dir = str(cfg.get("strm_root_dir") or "/strm")
        prefix = str(cfg.get("strm_prefix_url") or "-")
        msg = (
            "🎬 STRM 快捷管理\n\n"
            f"• 启用状态：{'✅ 已开启' if enabled else '⚠️ 未开启'}\n"
            f"• 输出目录：{root_dir}\n"
            f"• 播放前缀：{prefix}\n\n"
            "点击下方「⚡ 增量生成 STRM」将立即增量同步新增媒体文件（不删除存量 .strm）。"
        )
        rows = [
            [button("⚡ 增量生成 STRM", "quick", "strm_run")],
            [button("🔄 刷新", "quick", "strm"), button("🏠 首页", "home")],
        ]
        mid = self._edit_or_send(chat_id, msg, message_id=message_id, reply_markup=keyboard(rows))
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="quick_strm", step="idle", context={}, last_message_id=mid)
        db.commit()

    def _show_quick_health(self, db: Session, chat_id: int, *, message_id: int | None) -> None:
        from app.services.library_health import get_latest_library_health_report

        data = get_latest_library_health_report(db, trend_limit=1)
        latest = data.get("latest") if isinstance(data, dict) else None
        if not latest:
            msg = "🩺 媒体库健康\n\n尚无健康扫描记录，点击下方「🔄 立即扫描」生成首份报告。"
        else:
            c = latest.get("counts") or {}
            msg = (
                "🩺 媒体库健康摘要\n\n"
                f"• 视频 {latest.get('total_videos', 0)} 个 / 作品 {latest.get('total_works', 0)} 部（忽略 {latest.get('ignored_count', 0)} 个）\n"
                f"• 汇总：需处理 {latest.get('severe_total', 0)} 项 / 仅提示 {latest.get('info_total', 0)} 项\n"
                f"• 重复 {c.get('duplicate', 0)} · 低码率 {c.get('low_bitrate', 0)} · 质量未知 {c.get('quality_unknown', 0)}\n"
                f"• 无字幕 {c.get('no_subtitle', 0)} · 字幕未知 {c.get('unknown_subtitle', 0)} · 无封面 {c.get('no_poster', 0)} · 命名 {c.get('bad_naming', 0)}"
            )
        rows = [
            [button("🔄 立即扫描", "quick", "health_scan"), button("🎬 补齐 MediaInfo", "quick", "mediainfo_sync")],
            [button("🏠 首页", "home")],
        ]
        mid = self._edit_or_send(chat_id, msg, message_id=message_id, reply_markup=keyboard(rows))
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="quick_health", step="idle", context={}, last_message_id=mid)
        db.commit()

    def _show_quick_offline(self, db: Session, chat_id: int, *, message_id: int | None) -> None:
        from app.services.offline_downloads import list_offline_tasks_view

        view = list_offline_tasks_view(db)
        items = list(view.get("items") or [])[:8]
        lines = [f"🧲 115 离线任务（最近 {len(items)} 条）", ""]
        if not items:
            lines.append("暂无离线任务。")
        else:
            for it in items:
                st = it.get("offline_state") or {}
                status_txt = display_label(st.get("status") or ("启用" if it.get("enabled") else "已停用"))
                pct = st.get("percent")
                pct_txt = f" {pct}%" if pct is not None else ""
                lines.append(f"• {it.get('taskname') or '-'} [{status_txt}{pct_txt}] → {it.get('savepath') or '-'}")
        lines.append("")
        lines.append("💡 提示：直接向机器人发送 magnet:? / http(s):// / ed2k:// 链接即可自动提交 115 离线下载。")
        rows = [[button("🔄 刷新", "quick", "offline"), button("🏠 首页", "home")]]
        mid = self._edit_or_send(chat_id, "\n".join(lines), message_id=message_id, reply_markup=keyboard(rows))
        save_session_data(db, chat_id=chat_id, user_id=self.config.user_id, scene="quick_offline", step="idle", context={}, last_message_id=mid)
        db.commit()

    def _dispatch_quick(self, db: Session, chat_id: int, message_id: int, parts: list[str]) -> None:
        action = parts[0] if parts else ""
        if action == "strm":
            self._show_quick_strm(db, chat_id, message_id=message_id)
            return
        if action == "strm_run":
            def _job_strm(wdb: Session) -> str:
                from app.services.dl302_strm import run_strm_sync

                res = run_strm_sync(wdb, mode="incremental", trigger="telegram")
                if not res.get("ok"):
                    return display_message(res.get("message") or res.get("reason") or "执行失败")
                if skip := post_skip_text(res):
                    return skip
                return (
                    f"{display_label(res.get('mode'))}，新增或更新 {res.get('written', 0)}，"
                    f"跳过 {res.get('skipped', 0)}，总计 {res.get('total', 0)}"
                )

            self._run_async(chat_id, message_id, "⏳ 正在增量生成 STRM，请稍候...", _job_strm, "🎬 STRM 增量同步完成")
            return
        if action == "health":
            self._show_quick_health(db, chat_id, message_id=message_id)
            return
        if action == "health_scan":
            def _job_health(wdb: Session) -> str:
                from app.services.library_health import run_library_health_job

                del wdb
                rep = run_library_health_job(root="/媒体库", trigger="telegram", action="manual", send_notify=False)
                return (
                    f"视频 {rep.get('total_videos', 0)} 个 / 作品 {rep.get('total_works', 0)} 部；"
                    f"需处理 {rep.get('severe_total', 0)} 项 / 仅提示 {rep.get('info_total', 0)} 项"
                )

            self._run_async(chat_id, message_id, "⏳ 正在扫描媒体库健康，请稍候...", _job_health, "🩺 媒体库健康扫描完成")
            return
        if action == "mediainfo_sync":
            def _job_mi(wdb: Session) -> str:
                from app.services.mediainfo_sync import sync_mediainfo_from_emby

                del wdb
                res = sync_mediainfo_from_emby(None, root="/媒体库", probe_missing=False, rescan_health=True, trigger="telegram")
                return str(res.get("message") or "同步完成")

            self._run_async(chat_id, message_id, "⏳ 正在从 Emby 补齐 MediaInfo，请稍候...", _job_mi, "🎬 MediaInfo 同步结果")
            return
        if action == "offline":
            self._show_quick_offline(db, chat_id, message_id=message_id)
            return
        self._show_home(db, chat_id, message_id=message_id)
