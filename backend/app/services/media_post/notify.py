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
    """发一条整理完成通知。返回 `{ok, sent, title, skipped, message}`。"""
    del items  # 通知只依赖统计，items 仅为统一签名保留
    try:
        title, content = build_message(task=task, run=run, post_summary=post_summary)
    except Exception as exc:  # 构造正文失败也不能炸
        logger.warning("构造整理通知正文失败：%s", exc, exc_info=True)
        title, content = TITLE_TEMPLATE.format(name="整理任务"), f"构造通知正文失败：{exc}"

    run_status = str(getattr(run, "status", "") or "").strip().lower() if run is not None else ""
    stats = _load_stats(run)
    task_name = str(getattr(task, "name", "") or "整理任务").strip()
    event_key = "organize_failed" if run_status == "failed" else "organize_done"
    ctx = {
        "task_name": task_name,
        "status": run_status or "success",
        "applied": int(stats.get("applied") or 0),
        "skipped": int(stats.get("skipped") or 0),
        "redundant": int(stats.get("redundant_moved") or stats.get("redundant") or 0),
        "count": int(stats.get("applied") or 0),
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
