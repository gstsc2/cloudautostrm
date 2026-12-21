from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from itertools import groupby
from typing import Any

from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.services.media_parser.types import VIDEO_EXTS
from app.services.notifications.display import display_message, fold_long_url, fold_urls_in_text

logger = logging.getLogger(__name__)


DRAMA_NOTIFY_TITLE = "【智能追剧平台】"


def format_episode_ranges(pairs: Iterable[tuple[int, int]], *, style: str = "cn") -> str:
    """按季合并连续集号，保留缺集和特别篇。"""
    seasons: list[str] = []
    for season, entries in groupby(sorted(set(pairs)), key=lambda pair: pair[0]):
        ranges: list[tuple[int, int]] = []
        for _, episode in entries:
            if ranges and episode == ranges[-1][1] + 1:
                ranges[-1] = (ranges[-1][0], episode)
            else:
                ranges.append((episode, episode))
        if style == "se":
            spans = [f"E{a:02d}" if a == b else f"E{a:02d}-E{b:02d}" for a, b in ranges]
            seasons.append(f"S{season:02d}" + "、".join(spans))
        else:
            label = "特别篇" if season == 0 else f"第{season}季"
            spans = [str(a) if a == b else f"{a}-{b}" for a, b in ranges]
            prefix = "第" if len(ranges) == 1 and ranges[0][0] == ranges[0][1] else ""
            seasons.append(f"{label} {prefix}{'、'.join(spans)}集")
    return (" / " if style == "se" else "；").join(seasons)


_SAVED_EPISODE_RE = re.compile(
    r"(?:S(?:eason\s*)?(?P<season>\d{1,3})[ ._-]*|(?<![a-z0-9]))"
    r"E(?:P(?:isode)?)?\s*(?P<episode>\d{1,4})(?![a-z0-9])"
    r"|(?:第\s*(?P<cn_season>\d{1,3})\s*季\s*)?第\s*(?P<cn_episode>\d{1,4})\s*[集话話]",
    re.IGNORECASE,
)


_EXTRA_RE = re.compile(r"预告|花絮|(?<![a-z0-9])(?:trailers?|teasers?|samples?|extras?|pv)\d*(?![a-z0-9])", re.I)
_SEASON_DIR_RE = re.compile(r"(?<![a-z0-9])s(?:eason)?[ ._-]*(\d{1,3})(?![a-z0-9])|第\s*(\d{1,3})\s*季", re.I)


def _saved_episode(name: str) -> tuple[int, int] | None:
    *parents, filename = name.replace("\\", "/").split("/")
    if _EXTRA_RE.search(name):
        return None
    match = _SAVED_EPISODE_RE.search(filename)
    if not match:
        return None
    # 也接受没有文件扩展名的集号（如 Season01.Episode05）。
    dot = filename.rfind(".")
    if dot >= match.end() and filename[dot:].lower() not in VIDEO_EXTS:
        return None
    season = match["season"] or match["cn_season"]
    if season is None:
        for parent in reversed(parents):
            if hint := _SEASON_DIR_RE.search(parent):
                season = hint[1] or hint[2]
                break
    return int(season or 1), int(match["episode"] or match["cn_episode"])


def summarize_saved_files_for_notify(file_names: list[str]) -> tuple[str, str]:
    """只统计带明确集号的文件，电影年份、分辨率等数字保留在文件名中。"""
    episodes: set[tuple[int, int]] = set()
    others: list[str] = []
    for name in file_names:
        episode = _saved_episode(name)
        if episode:
            episodes.add(episode)
        else:
            others.append(name)
    preview = "、".join(others[:5]) + (f" 等 {len(others)} 个" if len(others) > 5 else "")
    if not episodes:
        return "", preview
    title = format_episode_ranges(episodes)
    detail = f"{title}（共 {len(episodes)} 集）"
    if preview:
        detail += f"；另含：{preview}"
    return title, detail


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


def _group_invalid_links(raw: Any) -> tuple[int, list[tuple[str, list[str]]]]:
    """按大白话原因分组归并失效链接并折叠超长 URL。"""
    if not isinstance(raw, list) or not raw:
        return 0, []
    grouped: dict[str, list[str]] = {}
    order: list[str] = []
    valid_count = 0
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        valid_count += 1
        raw_reason = str(item.get("reason") or "").strip()
        reason_label = display_message(_humanize_failure_reason(raw_reason)).strip() if raw_reason else "链接已失效"
        if not reason_label:
            reason_label = "链接已失效"
        if reason_label not in grouped:
            grouped[reason_label] = []
            order.append(reason_label)
        folded = fold_long_url(url, max_len=70)
        if folded not in grouped[reason_label]:
            grouped[reason_label].append(folded)
    return valid_count, [(r, grouped[r]) for r in order]


def _format_invalid_groups_lines(groups: list[tuple[str, list[str]]], *, max_urls_per_group: int = 2) -> list[str]:
    lines: list[str] = []
    for reason_label, urls in groups:
        if len(urls) > 1:
            lines.append(f"• {reason_label}（{len(urls)} 条）")
        else:
            lines.append(f"• {reason_label}")
        for u in urls[:max_urls_per_group]:
            lines.append(f"  {u}")
        if len(urls) > max_urls_per_group:
            lines.append(f"  … 其余 {len(urls) - max_urls_per_group} 条已折叠")
    return lines


def build_invalid_links_section(task: Task, execution: TaskExecution) -> str:
    """多链接场景下本次新失效的链接明细；按原因汇总计数并折叠超长链接，无新失效时返回空串。

    数据由 TaskExecutor._attach_link_runtime_meta 挂在 execution 上（运行时属性，不入库）。
    """
    raw = getattr(execution, "_invalid_links", None)
    valid_count, groups = _group_invalid_links(raw)
    if valid_count <= 0 or not groups:
        return ""
    taskname = str(getattr(task, "taskname", "") or "")
    total = int(getattr(execution, "_link_total", 0) or 0)
    ok_count = int(getattr(execution, "_link_ok_count", 0) or 0)
    if total > 0 and ok_count <= 0:
        head = f"⚠️《{taskname}》分享链接全部失效（共 {valid_count} 条），建议更换新资源链接"
    elif total > 0:
        head = f"⚠️《{taskname}》分享链接失效 {valid_count} 条（仍余 {ok_count} 条可用）"
    else:
        head = f"⚠️《{taskname}》分享链接失效 {valid_count} 条"
    lines = [head + "："]
    lines.extend(_format_invalid_groups_lines(groups))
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


_FAILURE_REASON_MAP: tuple[tuple[str, str], ...] = (
    (
        "needs_confirm: unmatched group episode",
        "待人工确认：所选 TMDB 分集组中未匹配到对应集号，请检查该剧的分集组设置或点「转存预演」核对",
    ),
    (
        "needs_confirm: episode group belongs to",
        "待人工确认：当前分集组与该剧 TMDB 信息不匹配，请重新选择分集组",
    ),
    (
        "needs_confirm: missing season/episode",
        "待人工确认：资源文件名缺少季/集信息，系统已暂缓自动转存以防错配",
    ),
    (
        "needs_confirm: invalid episode order",
        "待人工确认：剧集排序配置异常，请检查该任务的 TMDB 分集组或季集设置",
    ),
    (
        "needs_confirm:",
        "待人工确认：识别结果存在歧义，系统已暂缓自动转存，请点击「转存预演」核对",
    ),
)


def _humanize_failure_reason(raw: str) -> str:
    text = str(raw or "").strip().replace("驱动账号", "网盘账号")
    if not text:
        return "未知错误"
    low = text.lower()
    for prefix, friendly in _FAILURE_REASON_MAP:
        if prefix in low:
            return friendly
    if "没有可用的网盘账号" in text:
        return text.replace(
            "没有可用的网盘账号",
            "没有可用的对应网盘账号（请前往「网盘账号」确认已启用可写账号）",
        )
    return text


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
    message = display_message(getattr(execution, "message", "")).strip()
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
        runtime = getattr(execution, "_runtime_task_data", None) or {}
        savepath = _normalize_savepath(str(runtime.get("savepath") or getattr(task, "savepath", "") or ""))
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
        text = fold_urls_in_text(_humanize_failure_reason(message or "未知错误"), max_len=90)
        raw_invalid = getattr(execution, "_invalid_links", None)
        invalid_count, invalid_groups = _group_invalid_links(raw_invalid)
        if invalid_count > 0 and invalid_groups:
            total = int(getattr(execution, "_link_total", 0) or 0)
            ok_count = int(getattr(execution, "_link_ok_count", 0) or 0)
            if total > 0 and ok_count <= 0:
                lines = [f"❌《{taskname}》执行失败：分享链接全部失效（共 {invalid_count} 条），建议更换新资源链接"]
                lines.extend(_format_invalid_groups_lines(invalid_groups))
                return "\n".join(lines), True
            if total > 0:
                lines = [f"❌《{taskname}》执行失败（分享链接失效 {invalid_count} 条，仍余 {ok_count} 条可用）："]
            else:
                lines = [f"❌《{taskname}》执行失败（分享链接失效 {invalid_count} 条）："]
            sole_reason = invalid_groups[0][0] if len(invalid_groups) == 1 else ""
            if text and text != "未知错误" and text != sole_reason:
                lines.append(text)
            lines.extend(_format_invalid_groups_lines(invalid_groups))
            return "\n".join(lines), True
        return f"❌《{taskname}》执行失败：\n{text}", True

    return (invalid_section, True) if invalid_section else ("", False)


def build_scheduled_drama_summary(
    entries: list[tuple[Task, TaskExecution, str]],
) -> dict[str, Any]:
    """构建追剧定时汇总通知：去重标题、明确列出更新片名与新增集数，避免重复拼接。"""
    sections: list[str] = []
    updated_shows: list[tuple[str, int]] = []
    warning_shows: list[str] = []
    waiting_shows: list[str] = []
    total_new_files = 0

    for task, execution, section in entries:
        sec_text = str(section or "").strip()
        if not sec_text:
            continue
        sections.append(sec_text)
        tname = str(getattr(task, "taskname", "") or "").strip() or "未命名任务"
        status = str(getattr(execution, "status", "") or "").strip().lower()
        new_files = extract_root_new_files(getattr(execution, "tree_summary", None))
        if status == "success" and new_files:
            cnt = len(new_files)
            total_new_files += cnt
            updated_shows.append((tname, cnt))
        elif status == "success" and int(getattr(execution, "_quality_waiting_count", 0) or 0) > 0:
            waiting_shows.append(tname)
        else:
            warning_shows.append(tname)

    if updated_shows:
        brief = "、".join(f"《{name}》+{cnt}集" for name, cnt in updated_shows[:3])
        if len(updated_shows) > 3:
            brief += f" 等 {len(updated_shows)} 部"
        if warning_shows:
            task_name = f"{brief}（另有 {len(warning_shows)} 部异常）"
        else:
            task_name = brief
        title = f"🎬 追剧更新：{task_name}"
    elif warning_shows:
        brief = "、".join(f"《{name}》" for name in warning_shows[:3])
        if len(warning_shows) > 3:
            brief += f" 等 {len(warning_shows)} 部"
        task_name = f"{brief} 巡检异常"
        title = f"⚠️ 追剧巡检异常：{brief}"
    elif waiting_shows:
        brief = "、".join(f"《{name}》" for name in waiting_shows[:3])
        if len(waiting_shows) > 3:
            brief += f" 等 {len(waiting_shows)} 部"
        task_name = f"{brief} 等待高画质"
        title = f"⏳ 追剧暂缓转存：{brief}"
    else:
        task_name = f"定时汇总（{len(sections)} 项）"
        title = f"🎬 追剧更新：{task_name}"

    body_parts: list[str] = []
    if len(updated_shows) > 1:
        overview = "、".join(f"《{name}》+{cnt}集" for name, cnt in updated_shows[:5])
        if len(updated_shows) > 5:
            overview += f" 等 {len(updated_shows)} 部"
        body_parts.append(f"本次更新 {len(updated_shows)} 部（共 {total_new_files} 个文件）：{overview}")
    body_parts.extend(sections)
    body = "\n\n".join(body_parts)

    return {
        "title": title,
        "task_name": task_name,
        "body": body,
        "total_files": total_new_files,
        "updated_count": len(updated_shows),
        "warning_count": len(warning_shows),
    }


def dispatch_scheduled_drama_summary_notify(
    scheduled_entries: list[tuple[Task, Any, str]],
    sections: list[str],
    waiting_quality_tasks: list[tuple[int, str]],
) -> None:
    """定时追剧汇总通知分发封装（收口模板渲染上下文与 TG 内联键盘）。"""
    from app.core.net_safety import scrub_sensitive_text
    from app.services.notifications.sender import send_runtime_async

    try:
        summary = build_scheduled_drama_summary(scheduled_entries)
        joined = scrub_sensitive_text(str(summary["body"] or "\n\n".join(sections)), max_len=65536)
        summary_title = scrub_sensitive_text(str(summary["title"] or DRAMA_NOTIFY_TITLE), max_len=240)
        summary_task_name = scrub_sensitive_text(str(summary["task_name"] or ""), max_len=200)
        tg_markup = build_scheduled_quality_tg_reply_markup(waiting_quality_tasks)
        send_runtime_async(
            summary_title,
            joined,
            event_key="task_done",
            ctx={
                "task_name": summary_task_name,
                "summary_title": summary_title,
                "summary_body": joined,
                "count": int(summary["total_files"] or 0),
                "status": "success" if int(summary["warning_count"] or 0) == 0 else "partial",
                "reason": joined,
            },
            job_name="追剧定时汇总通知",
            tg_reply_markup=tg_markup,
        )
    except Exception as notify_exc:
        logger.debug("追剧定时汇总通知入队跳过: %s", notify_exc)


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
