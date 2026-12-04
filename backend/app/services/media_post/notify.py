"""整理后处理链：发通知。

只看两件事：
- 标题：`【监控整理】{task.name} 完成`；
- 正文：扫描 / 新增 / 计划 / 成功 / 跳过 / 失败 / 淘汰 等计数（从 `run.stats_json` 读，
  缺失的项直接不输出该行）+ 可选的后处理链摘要。

底层复用 `app.services.notifications.sender.send_runtime`（它自己会吞异常并返回结果列表），
本模块再兜一层 try/except，保证通知失败不影响整理 run。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy.orm import Session

from app.services.notifications.sender import send_runtime

logger = logging.getLogger(__name__)

TITLE_TEMPLATE = "【监控整理】{name} 完成"

# (展示名, 候选 stats 键) —— 命中第一个非 None 的值就输出该行
_STAT_ROWS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("扫描", ("scanned_files", "scanned", "scanned_count")),
    ("新增", ("new_files", "new", "new_count")),
    ("变更", ("changed_files", "changed")),
    ("计划", ("planned", "plan_count")),
    ("成功", ("applied", "success", "moved", "organized")),
    ("跳过", ("skipped", "skip")),
    ("失败", ("failed", "fail")),
    ("待确认", ("needs_confirm", "confirm")),
    ("淘汰", ("deduped", "eliminated", "eliminated_files", "purged", "pruned")),
    ("错误", ("errors", "error_count")),
)

# 后处理链各步骤在正文里的展示名与「取哪个字段做摘要」
_POST_ROW_LABELS: tuple[tuple[str, str], ...] = (
    ("strm", "STRM"),
    ("nfo", "NFO"),
    ("refresh", "刷库"),
    ("notify", "通知"),
)


def _load_stats(run: Any) -> dict[str, Any]:
    raw = getattr(run, "stats_json", None) if run is not None else None
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("run.stats_json 解析失败，通知里省略统计行")
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _first_value(stats: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in stats and stats[key] is not None:
            return stats[key]
    return None


def _post_line(step: str, result: Any) -> str | None:
    if not isinstance(result, dict):
        return None
    label = dict(_POST_ROW_LABELS).get(step, step)
    if result.get("skipped"):
        return f"· {label}：跳过（{result['skipped']}）"
    if "written" in result:
        return (
            f"· {label}：写入 {result.get('written', 0)} / 未变 {result.get('unchanged', 0)} / "
            f"跳过 {result.get('skipped', 0)} / 失败 {result.get('failed', 0)}"
        )
    if "files" in result:
        return f"· {label}：{result.get('files', 0)} 个文件" + ("" if result.get("ok") else "（未成功）")
    if "success" in result and "failed" in result:
        return f"· {label}：成功 {result.get('success', 0)} / 失败 {result.get('failed', 0)}"
    if "sent" in result:
        return f"· {label}：已发送 {result.get('sent', 0)} 条"
    return f"· {label}：{'成功' if result.get('ok') else '未成功'}"


def build_message(
    task: Any = None,
    run: Any = None,
    post_summary: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """构造通知标题与正文。"""
    name = str(getattr(task, "name", "") or "").strip() or "整理任务"
    title = TITLE_TEMPLATE.format(name=name)
    lines: list[str] = [f"任务：{name}"]

    mode = str(getattr(run, "mode", "") or "").strip() if run is not None else ""
    if mode:
        lines.append(f"模式：{mode}")
    status = str(getattr(run, "status", "") or "").strip() if run is not None else ""
    if status:
        lines.append(f"状态：{status}")

    stats = _load_stats(run)
    if stats:
        parts: list[str] = []
        for label, keys in _STAT_ROWS:
            value = _first_value(stats, keys)
            if value is None:
                continue
            parts.append(f"{label} {value}")
        if parts:
            lines.append("统计：" + " / ".join(parts))

    if isinstance(post_summary, dict) and post_summary:
        post_lines: list[str] = []
        for step, _label in _POST_ROW_LABELS:
            line = _post_line(step, post_summary.get(step))
            if line:
                post_lines.append(line)
        if post_lines:
            lines.append("后处理：")
            lines.extend(post_lines)

    message = str(getattr(run, "message", "") or "").strip() if run is not None else ""
    if message:
        lines.append(f"说明：{message}")

    return title, "\n".join(lines)


def notify_run(
    db: Session,
    *,
    task: Any = None,
    run: Any = None,
    items: Any = None,
    post_summary: dict[str, Any] | None = None,
    log: list[str] | None = None,
) -> dict[str, Any]:
    """发一条整理完成通知（v2.39.13：空转静默门禁 + 对标 MP v2 富文本影视变量）。"""
    items_list = list(items or [])
    run_status = str(getattr(run, "status", "") or "").strip().lower() if run is not None else ""
    stats = _load_stats(run)
    applied_cnt = int(stats.get("applied") or 0)
    skipped_cnt = int(stats.get("skipped") or 0)
    redundant_cnt = int(stats.get("redundant_moved") or stats.get("redundant") or 0)
    failed_cnt = int(stats.get("failed") or 0)
    confirm_cnt = int(stats.get("needs_confirm") or 0)

    applied_items = [it for it in items_list if str(getattr(it, "status", "") or "").lower() == "applied"]
    err_items = [
        it for it in items_list if str(getattr(it, "status", "") or "").lower() in ("failed", "needs_confirm")
    ]
    eff_applied = max(applied_cnt, len(applied_items))
    eff_errors = max(failed_cnt + confirm_cnt, len(err_items))

    # 空转静默门禁：0 变动且 0 异常时不发送通知，避免定时轮询每 10 分钟刷屏
    if (
        run is not None
        and eff_applied == 0
        and redundant_cnt == 0
        and eff_errors == 0
        and run_status not in ("failed", "partial")
    ):
        if log is not None:
            log.append("通知跳过：本次整理无新增入库变动且无异常")
        return {"ok": True, "sent": 0, "title": "", "skipped": "no_changes", "message": "无新增变动，已跳过空通知"}

    try:
        title, content = build_message(task=task, run=run, post_summary=post_summary)
    except Exception as exc:  # 构造正文失败也不能炸
        logger.warning("构造整理通知正文失败：%s", exc, exc_info=True)
        title, content = TITLE_TEMPLATE.format(name="整理任务"), f"构造通知正文失败：{exc}"

    task_name = str(getattr(task, "name", "") or "整理任务").strip()
    event_key = "organize_failed" if run_status == "failed" else "organize_done"

    # 从明细提炼 MP v2 级影视元数据变量（单部直出片名季集，多部汇总作品清单）
    works_map: dict[str, list[Any]] = {}
    for it in applied_items:
        wt = str(getattr(it, "title", "") or getattr(it, "origin_name", "") or "").strip()
        wy = getattr(it, "year", None)
        wkey = f"{wt} ({wy})" if (wt and wy) else (wt or "未知作品")
        works_map.setdefault(wkey, []).append(it)

    first_item = applied_items[0] if applied_items else (items_list[0] if items_list else None)
    if len(works_map) == 1:
        title_year = next(iter(works_map.keys()))
        eps = sorted(
            {
                (int(getattr(it, "season", 0) or 0), int(getattr(it, "episode", 0) or 0))
                for it in applied_items
                if getattr(it, "episode", None) is not None
            }
        )
        if len(eps) == 1:
            season_episode = f"S{eps[0][0]:02d}E{eps[0][1]:02d}"
        elif len(eps) > 1 and eps[0][0] == eps[-1][0]:
            season_episode = f"S{eps[0][0]:02d}E{eps[0][1]:02d}-E{eps[-1][1]:02d}"
        else:
            season_episode = ""
        works_summary = ""
    elif len(works_map) > 1:
        title_year = f"{task_name}（{len(works_map)} 部作品）"
        season_episode = ""
        works_summary = "、".join(f"《{k}》×{len(v)}" for k, v in list(works_map.items())[:5])
        if len(works_map) > 5:
            works_summary += f" 等 {len(works_map)} 部"
    else:
        title_year = task_name
        season_episode = ""
        works_summary = ""

    mt_raw = str(getattr(first_item, "media_type", "") or "").lower() if first_item is not None else ""
    media_type_label = "电影" if mt_raw == "movie" else ("剧集" if mt_raw == "tv" else "")
    category = str(getattr(first_item, "category", "") or "").strip() if first_item is not None else ""
    quality = ""
    if first_item is not None:
        try:
            from app.services.media_tags import extract_media_tags

            mtags = extract_media_tags(str(getattr(first_item, "origin_name", "") or ""))
            quality = " ".join(
                p for p in (mtags.get("resolution"), mtags.get("hdr"), mtags.get("video_codec")) if p
            )
        except Exception as exc:
            logger.debug("提取整理通知画质标签跳过: %s", exc)
            quality = ""

    post_parts: list[str] = []
    if isinstance(post_summary, dict):
        for step_key, _lbl in _POST_ROW_LABELS:
            ln = _post_line(step_key, post_summary.get(step_key))
            if ln:
                post_parts.append(ln)
    err_names = [
        str(getattr(it, "origin_name", "") or getattr(it, "title", "") or "")
        for it in err_items[:3]
    ]
    err_msg = "、".join(n for n in err_names if n)
    if len(err_items) > 3:
        err_msg += f" 等 {len(err_items)} 个"

    src_obj = getattr(task, "source", None) if task is not None else None
    storage_label = (
        "本地目录"
        if str(getattr(src_obj, "source_type", "") or "").lower() in ("local", "offline")
        else (str(getattr(src_obj, "account_name", "") or "").strip() or "云盘")
    )

    ctx = {
        "task_name": task_name,
        "title_year": title_year,
        "season_episode": season_episode,
        "media_type_label": media_type_label,
        "type": media_type_label,
        "category": category,
        "quality": quality,
        "resource_term": quality,
        "storage_label": storage_label,
        "works_summary": works_summary,
        "post_summary": "；".join(post_parts),
        "err_msg": err_msg,
        "status": run_status or "success",
        "applied": eff_applied,
        "file_count": eff_applied,
        "skipped": skipped_cnt,
        "redundant": redundant_cnt,
        "count": eff_applied,
        "reason": str(getattr(run, "message", "") or content or ""),
    }
    try:
        results = send_runtime(db, title, content, event_key=event_key, ctx=ctx) or []
    except Exception as exc:
        logger.warning("发送整理通知失败：%s", exc, exc_info=True)
        if log is not None:
            log.append(f"通知失败：{exc}")
        return {"ok": False, "sent": 0, "title": title, "skipped": "error", "message": str(exc)}

    sent = len(results) if isinstance(results, list) else 0
    skipped = None if sent else "no_channel"
    if log is not None:
        log.append(f"通知完成：已发送 {sent} 条" if sent else "通知跳过：没有可用渠道")
    return {
        "ok": sent > 0,
        "sent": sent,
        "title": title,
        "skipped": skipped,
        "message": None if sent else "没有可用通知渠道",
    }


__all__ = ["TITLE_TEMPLATE", "build_message", "notify_run"]
