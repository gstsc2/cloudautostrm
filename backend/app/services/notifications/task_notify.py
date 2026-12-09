from __future__ import annotations

import logging
import re
from typing import Any

from app.models.task import Task
from app.models.task_execution import TaskExecution

logger = logging.getLogger(__name__)


DRAMA_NOTIFY_TITLE = "【智能追剧平台】"


def _normalize_savepath(value: str) -> str:
    s = str(value or "").strip()
    if not s:
        return "/"
    if not s.startswith("/"):
        s = "/" + s
    return re.sub(r"/{2,}", "/", s)


def extract_root_new_files(tree_summary: str | None) -> list[str]:
    if not tree_summary:
        return []
    result: list[str] = []
    for raw in str(tree_summary).splitlines():
        if "->" not in raw:
            continue
        right = str(raw).split("->", 1)[1].strip()
        if right:
            result.append(right)
    return result


def format_root_file_tree(names: list[str]) -> str:
    if not names:
        return ""
    if len(names) == 1:
        return f"└── 🎞️{names[0]}"
    lines: list[str] = []
    for idx, name in enumerate(names):
        prefix = "└── " if idx == len(names) - 1 else "├── "
        lines.append(f"{prefix}🎞️{name}")
    return "\n".join(lines)


def build_invalid_links_section(task: Task, execution: TaskExecution) -> str:
    """多链接场景下本次新失效的链接明细；无新失效时返回空串。

    数据由 TaskExecutor._attach_link_runtime_meta 挂在 execution 上（运行时属性，不入库）。
    """
    raw = getattr(execution, "_invalid_links", None)
    if not isinstance(raw, list) or not raw:
        return ""
    taskname = str(getattr(task, "taskname", "") or "")
    total = int(getattr(execution, "_link_total", 0) or 0)
    ok_count = int(getattr(execution, "_link_ok_count", 0) or 0)
    head = f"⚠️《{taskname}》分享链接失效 {len(raw)} 条"
    if total:
        head += f"（共 {total} 条，仍可用 {ok_count} 条）"
    lines = [head + "："]
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        reason = str(item.get("reason") or "").strip()
        if not url:
            continue
        lines.append(f"• {url}")
        if reason:
            lines.append(f"  原因: {reason}")
    if len(lines) == 1:
        return ""
    return "\n".join(lines)


def _extract_quality_runtime_meta(execution: TaskExecution) -> tuple[int, list[str], list[dict[str, Any]], dict[str, str]]:
    """提取本次执行的画质等待与洗版升级明细（兼容 execution 直挂属性与 _runtime_tree 回退）。"""
    rt_tree = getattr(execution, "_runtime_tree", None)
    waiting_count = int(
        getattr(execution, "_quality_waiting_count", None)
        or (getattr(rt_tree, "_quality_waiting_count", 0) if rt_tree is not None else 0)
        or 0
    )
    raw_eps = getattr(execution, "_quality_waiting_ep_keys", None)
    if not isinstance(raw_eps, list) and rt_tree is not None:
        raw_eps = getattr(rt_tree, "_quality_waiting_ep_keys", None)
    waiting_eps = [str(x).strip() for x in (raw_eps or []) if str(x or "").strip()]
    if waiting_eps and waiting_count < len(waiting_eps):
        waiting_count = len(waiting_eps)

    raw_upgrades = getattr(execution, "_quality_upgraded_details", None)
    if not isinstance(raw_upgrades, list) and rt_tree is not None:
        raw_upgrades = getattr(rt_tree, "_quality_upgraded_details", None)
    upgraded_details = [dict(x) for x in (raw_upgrades or []) if isinstance(x, dict)]

    raw_deadlines = getattr(execution, "_quality_pending_deadlines", None)
    deadlines: dict[str, str] = {}
    if isinstance(raw_deadlines, dict):
        deadlines = {str(k): str(v) for k, v in raw_deadlines.items() if k and v}
    elif rt_tree is not None and isinstance(getattr(rt_tree, "_quality_state", None), dict):
        pm = (getattr(rt_tree, "_quality_state", None) or {}).get("pending_episodes")
        if isinstance(pm, dict):
            deadlines = {
                str(k): str(v.get("wait_deadline"))
                for k, v in pm.items()
                if isinstance(v, dict) and v.get("wait_deadline")
            }
    return waiting_count, waiting_eps, upgraded_details, deadlines


def _format_wait_deadline_short(iso_text: str) -> str:
    raw = str(iso_text or "").strip()
    if not raw:
        return ""
    try:
        from datetime import datetime, timezone
        from app.services.drama_quality_policy import resolve_local_timezone

        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone(resolve_local_timezone())
        return local_dt.strftime("%H:%M")
    except (TypeError, ValueError) as exc:
        logger.debug("format wait_deadline failed raw=%r: %s", raw, exc)
        return raw[:16]


def build_quality_sections(task: Task, execution: TaskExecution) -> tuple[str, str]:
    """构建画质洗版升级明细段与等待高画质挂起段（无对应事件时返回空串）。"""
    waiting_count, waiting_eps, upgraded_details, deadlines = _extract_quality_runtime_meta(execution)

    upgrade_section = ""
    if upgraded_details:
        lines = [f"✨ 画质洗版升级（{len(upgraded_details)} 项）："]
        for item in upgraded_details[:10]:
            ep = str(item.get("ep_key") or "").strip() or "文件"
            old_q = str(item.get("from_quality") or item.get("old_quality") or "旧版").strip()
            new_q = str(item.get("to_quality") or item.get("new_quality") or "新版").strip()
            old_deleted = item.get("old_deleted")
            suffix = ""
            if old_deleted is True:
                suffix = "（旧版已安全移入回收站）"
            elif item.get("skip_delete_reason") == "staging_path":
                suffix = "（落入暂存目录，待整理替换）"
            elif item.get("skip_delete_reason"):
                suffix = "（已保留旧版）"
            lines.append(f"• {ep} {old_q} → {new_q}{suffix}")
        if len(upgraded_details) > 10:
            lines.append(f"… 等共 {len(upgraded_details)} 项")
        upgrade_section = "\n".join(lines)

    waiting_section = ""
    if waiting_count > 0:
        ep_preview = "、".join(waiting_eps[:6])
        if len(waiting_eps) > 6:
            ep_preview += f" 等 {len(waiting_eps)} 项"
        earliest_raw = min((deadlines.get(ep, "") for ep in (waiting_eps or list(deadlines.keys())) if deadlines.get(ep)), default="")
        hm = _format_wait_deadline_short(earliest_raw)
        deadline_note = f"（预计 {hm} 兜底转存）" if hm else ""
        if ep_preview:
            waiting_section = f"⏳ 等待高画质（{waiting_count} 项）：{ep_preview}{deadline_note}"
        else:
            waiting_section = f"⏳ 等待高画质：{waiting_count} 项已暂缓转存{deadline_note}"

    return upgrade_section, waiting_section


def build_task_quality_tg_reply_markup(task: Task, execution: TaskExecution) -> dict[str, Any] | None:
    """若本次执行存在挂起等待高画质集数，返回 TG 内联「⚡ 立刻转存」键盘。"""
    waiting_count, _eps, _ups, _dl = _extract_quality_runtime_meta(execution)
    task_id = int(getattr(task, "id", 0) or 0)
    if waiting_count <= 0 or task_id <= 0:
        return None
    from app.services.telegram_bot.formatters import task_quality_flush_keyboard

    return task_quality_flush_keyboard(task_id)


def build_scheduled_quality_tg_reply_markup(
    waiting_tasks: list[tuple[int, str]],
) -> dict[str, Any] | None:
    """v2.59.0 Stage 3-R: 定时追剧汇总通知存在挂起等待高画质任务时，组装 TG「⚡ 立刻转存」内联键盘（最多 5 行）。"""
    seen_ids: set[int] = set()
    normalized: list[tuple[int, str]] = []
    for raw_id, raw_name in waiting_tasks or []:
        tid = int(raw_id or 0)
        if tid <= 0 or tid in seen_ids:
            continue
        seen_ids.add(tid)
        name = str(raw_name or "").strip() or f"任务#{tid}"
        normalized.append((tid, name))
    if not normalized:
        return None
    from app.services.telegram_bot.callbacks import task_quality_flush_cb
    from app.services.telegram_bot.formatters import keyboard

    if len(normalized) == 1:
        tid, _name = normalized[0]
        return keyboard([[{"text": "⚡ 立刻转存", "callback_data": task_quality_flush_cb(tid)}]])

    rows: list[list[dict[str, str]]] = []
    for tid, name in normalized[:5]:
        short_name = name if len(name) <= 16 else (name[:15] + "…")
        rows.append([{"text": f"⚡ 立刻转存《{short_name}》", "callback_data": task_quality_flush_cb(tid)}])
    return keyboard(rows)


def build_task_section(task: Task, execution: TaskExecution) -> tuple[str, bool]:
    status = str(getattr(execution, "status", "") or "")
    taskname = str(getattr(task, "taskname", "") or "")
    message = str(getattr(execution, "message", "") or "").strip()
    # 多链接场景：部分链接失效但其他链接成功时任务整体仍为 success，
    # 必须单独抛出失效链接，否则链接逐条死掉而用户全程无感知
    invalid_section = build_invalid_links_section(task, execution)
    upgrade_section, waiting_section = build_quality_sections(task, execution)

    if status == "success":
        names = extract_root_new_files(getattr(execution, "tree_summary", None))
        if not names:
            parts: list[str] = []
            if upgrade_section:
                parts.append(f"✨《{taskname}》画质洗版完成：\n{upgrade_section}")
            if waiting_section:
                parts.append(f"⏳《{taskname}》暂缓转存：\n{waiting_section}")
            if invalid_section:
                parts.append(invalid_section)
            if not parts:
                return "", False
            return "\n\n".join(parts), True
        savepath = _normalize_savepath(str(getattr(task, "savepath", "") or ""))
        tree = format_root_file_tree(names)
        parts = [f"✅《{taskname}》添加追更：\n{savepath}\n{tree}"]
        if upgrade_section:
            parts.append(upgrade_section)
        if waiting_section:
            parts.append(waiting_section)
        if invalid_section:
            parts.append(invalid_section)
        return "\n\n".join(parts), True

    if status == "partial":
        parts = [f"⚠️《{taskname}》部分完成：\n{message or '部分文件未能转存'}"]
        if upgrade_section:
            parts.append(upgrade_section)
        if waiting_section:
            parts.append(waiting_section)
        if invalid_section:
            parts.append(invalid_section)
        return "\n\n".join(parts), True

    if status == "skipped":
        return (invalid_section, True) if invalid_section else ("", False)

    if status == "failed":
        text = message or "未知错误"
        section = f"❌《{taskname}》执行失败：\n{text}"
        if invalid_section:
            section = f"{section}\n\n{invalid_section}"
        return section, True

    return (invalid_section, True) if invalid_section else ("", False)


def notify_drama_task_added(db: Any, task: Task) -> list[dict[str, Any]]:
    """v2.41.4: 新增追剧/订阅任务后发送 `sub_added` 通知。"""
    from app.services.notifications.sender import send_runtime

    tname = str(getattr(task, "taskname", "") or "").strip()
    if not tname:
        return []
    mt_raw = str(getattr(task, "tmdb_media_type", "") or "").lower()
    mt_lbl = "电影" if mt_raw == "movie" else ("剧集" if mt_raw == "tv" else "追剧")
    storage_lbl = str(getattr(task, "account_name", "") or "").strip() or "云盘"
    savepath = _normalize_savepath(str(getattr(task, "savepath", "") or ""))
    has_link = bool(str(getattr(task, "shareurl", "") or "").strip())
    link_hint = "" if has_link else "\n状态：暂未绑定分享链，已进入自动搜源队列"
    default_title = f"📌 {tname} 已加入追更"
    default_body = f"类型：{mt_lbl} · 网盘：{storage_lbl}\n目录：{savepath}{link_hint}"
    return send_runtime(
        db,
        default_title,
        default_body,
        event_key="sub_added",
        ctx={
            "task_name": tname,
            "title_year": tname,
            "media_type_label": mt_lbl,
            "type": mt_lbl,
            "storage_label": storage_lbl,
            "save_path": f"{savepath}{link_hint}",
        },
    )


def notify_drama_task_added_async(task_id: int) -> None:
    """后台短任务异步推送新增追剧通知，避免阻塞 HTTP 创建接口或持有 SQLite 写锁。"""
    from app.db.session import SessionLocal
    from app.services.background_jobs import background_job_manager

    def _worker() -> None:
        with SessionLocal() as ndb:
            try:
                row = ndb.get(Task, int(task_id))
                if row is None or str(getattr(row, "task_type", "") or "") != "drama":
                    return
                notify_drama_task_added(ndb, row)
                ndb.commit()
            except Exception:
                ndb.rollback()

    background_job_manager.submit_ephemeral(_worker, name=f"notify-sub-added-{task_id}")
