"""整理后处理链：发通知。

只看两件事：
- 标题：`【监控整理】{task.name} 完成`；
- 正文：扫描 / 新增 / 计划 / 成功 / 跳过 / 失败 / 淘汰 等计数（从 `run.stats_json` 读，
  缺失的项直接不输出该行）+ 可选的后处理链摘要。

底层复用 `app.services.notifications.sender.send_runtime`（它自己会吞异常并返回结果列表），
本模块再兜一层 try/except，保证通知失败不影响整理 run。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services.notifications.display import display_label, display_message, post_skip_text
from app.services.notifications.sender import send_runtime
from app.services.notifications.task_notify import format_episode_ranges

logger = logging.getLogger(__name__)

_ISSUE_COOLDOWN_LOCK = threading.Lock()
_ISSUE_COOLDOWN_CACHE: dict[tuple[str, str], float] = {}
_ISSUE_COOLDOWN_TTL_SEC = 21600.0  # 同一任务相同的纯待确认/失败项 6 小时内不重复定时刷屏
_ISSUE_COOLDOWN_MAX_ENTRIES = 512


def reset_issue_notify_cooldown() -> None:
    """供测试复位纯待确认/失败通知冷却状态。"""
    with _ISSUE_COOLDOWN_LOCK:
        _ISSUE_COOLDOWN_CACHE.clear()


def _item_issue_key(it: Any) -> tuple[str, str]:
    st = str(getattr(it, "status", "") or "").strip().lower()
    ident = (
        str(getattr(it, "fid", "") or "").strip()
        or str(getattr(it, "origin_path", "") or "").strip()
        or str(getattr(it, "origin_name", "") or "").strip()
        or str(getattr(it, "title", "") or "").strip()
    )
    return (st, ident)


def _compute_issue_fingerprint(
    run_status: str,
    err_items: list[Any],
    confirm_cnt: int,
    failed_cnt: int,
) -> str:
    keys = sorted(_item_issue_key(it) for it in err_items)
    payload = json.dumps(
        {"status": run_status, "confirm": confirm_cnt, "failed": failed_cnt, "items": keys},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha1(payload.encode("utf-8", errors="ignore")).hexdigest()[:24]


def _task_cooldown_key(task: Any, run: Any) -> str:
    tid = getattr(task, "id", None) if task is not None else None
    if tid is None and run is not None:
        tid = getattr(run, "task_id", None)
    if tid is not None:
        return f"task:{tid}"
    return f"name:{str(getattr(task, 'name', '') or '').strip()}"


def _is_duplicate_scheduled_issue_notify(
    db: Session,
    *,
    task: Any,
    run: Any,
    fingerprint: str,
    err_items: list[Any],
) -> bool:
    """定时轮询产生与上次完全一致的纯待确认/失败项时，在 6 小时冷却窗内抑制重复推送（重启后查库续接剩余 TTL）。"""
    if run is None or str(getattr(run, "trigger", "") or "").strip().lower() != "schedule":
        return False
    tkey = _task_cooldown_key(task, run)
    now_mono = time.monotonic()
    with _ISSUE_COOLDOWN_LOCK:
        exp = _ISSUE_COOLDOWN_CACHE.get((tkey, fingerprint))
        if exp is not None:
            if exp > now_mono:
                return True
            # 内存冷却窗已自然到期：立即清除并放行一次提醒，绝不落入 DB 形成滑动永寂
            _ISSUE_COOLDOWN_CACHE.pop((tkey, fingerprint), None)
            return False
    task_id = getattr(run, "task_id", None) or (getattr(task, "id", None) if task is not None else None)
    run_id = getattr(run, "id", None)
    if task_id is None or run_id is None or db is None:
        return False
    try:
        from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun

        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        cutoff = now_utc - timedelta(seconds=_ISSUE_COOLDOWN_TTL_SEC)
        prev_runs = list(
            db.execute(
                select(MonitorOrganizeRun)
                .where(
                    MonitorOrganizeRun.task_id == int(task_id),
                    MonitorOrganizeRun.id < int(run_id),
                    MonitorOrganizeRun.started_at >= cutoff,
                )
                .order_by(MonitorOrganizeRun.id.desc())
                .limit(100)
            )
            .scalars()
            .all()
        )
        cur_keys = sorted(_item_issue_key(it) for it in err_items)
        for prev in prev_runs:
            pstats = _load_stats(prev)
            p_applied = int(pstats.get("applied") or 0)
            p_redundant = int(pstats.get("redundant_moved") or pstats.get("redundant") or 0)
            if p_applied > 0 or p_redundant > 0:
                return False
            p_post = pstats.get("post_actions") if isinstance(pstats.get("post_actions"), dict) else {}
            p_notify = p_post.get("notify") if isinstance(p_post.get("notify"), dict) else {}
            # 仅统计真实发送过的记录（sent > 0），严禁把 skipped=unchanged_issues_cooldown 当成续期锚点
            if int(p_notify.get("sent") or 0) <= 0:
                continue
            prev_fp = str(p_notify.get("issue_fingerprint") or "").strip()
            matched = bool(prev_fp and prev_fp == fingerprint)
            if not matched and not prev_fp:
                prev_items = list(
                    db.execute(
                        select(MonitorOrganizePlanItem).where(
                            MonitorOrganizePlanItem.run_id == int(prev.id),
                            MonitorOrganizePlanItem.status.in_(("failed", "needs_confirm")),
                        )
                    )
                    .scalars()
                    .all()
                )
                matched = bool(prev_items and sorted(_item_issue_key(it) for it in prev_items) == cur_keys)
            if matched:
                prev_started = getattr(prev, "started_at", None)
                elapsed_sec = max(0.0, (now_utc - prev_started).total_seconds()) if isinstance(prev_started, datetime) else 0.0
                rem_ttl = _ISSUE_COOLDOWN_TTL_SEC - elapsed_sec
                if rem_ttl <= 0.0:
                    return False
                with _ISSUE_COOLDOWN_LOCK:
                    _ISSUE_COOLDOWN_CACHE[(tkey, fingerprint)] = now_mono + rem_ttl
                return True
    except Exception as exc:
        logger.debug("检查历史重复待确认通知跳过 task_id=%s: %s", task_id, exc)
    return False


def _record_scheduled_issue_notified(task: Any, run: Any, fingerprint: str) -> None:
    if run is None or str(getattr(run, "trigger", "") or "").strip().lower() != "schedule":
        return
    tkey = _task_cooldown_key(task, run)
    now_mono = time.monotonic()
    with _ISSUE_COOLDOWN_LOCK:
        if len(_ISSUE_COOLDOWN_CACHE) >= _ISSUE_COOLDOWN_MAX_ENTRIES:
            expired = [k for k, v in _ISSUE_COOLDOWN_CACHE.items() if v <= now_mono]
            for k in expired:
                _ISSUE_COOLDOWN_CACHE.pop(k, None)
            while len(_ISSUE_COOLDOWN_CACHE) >= _ISSUE_COOLDOWN_MAX_ENTRIES:
                _ISSUE_COOLDOWN_CACHE.pop(next(iter(_ISSUE_COOLDOWN_CACHE)), None)
        _ISSUE_COOLDOWN_CACHE[(tkey, fingerprint)] = now_mono + _ISSUE_COOLDOWN_TTL_SEC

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


def _post_line(step: str, result: Any, *, compact: bool = False) -> str | None:
    if not isinstance(result, dict):
        return None
    label = dict(_POST_ROW_LABELS).get(step, step)
    if skip := post_skip_text(result):
        return f"· {label}：{skip}"
    if compact:
        if step == "notify":
            return None
        if "written" in result:
            parts: list[str] = []
            for name, key in (("写入", "written"), ("未变", "unchanged"), ("跳过", "skipped"), ("失败", "failed")):
                val = int(result.get(key, 0) or 0)
                if val > 0:
                    parts.append(f"{name} {val}")
            if not parts:
                return None
            return f"· {label}：{' / '.join(parts)}"
        if "files" in result:
            if not result.get("ok"):
                return f"· {label}：未成功"
            delta_parts: list[str] = []
            for name, key in (("新增", "added"), ("更新", "updated"), ("清理", "removed")):
                val = int(result.get(key, 0) or 0)
                if val > 0:
                    delta_parts.append(f"{name} {val}")
            if delta_parts:
                return f"· {label}：{' / '.join(delta_parts)}"
            changed_dirs = result.get("changed_dirs")
            if isinstance(changed_dirs, list) and changed_dirs:
                return f"· {label}：已同步 {len(changed_dirs)} 个目录"
            return f"· {label}：已同步"
        if "success" in result and "failed" in result:
            succ = int(result.get("success", 0) or 0)
            fail = int(result.get("failed", 0) or 0)
            parts = []
            if succ > 0:
                parts.append(f"成功 {succ}")
            if fail > 0:
                parts.append(f"失败 {fail}")
            if not parts:
                return None
            return f"· {label}：{' / '.join(parts)}"
        if "sent" in result:
            sent_n = int(result.get("sent", 0) or 0)
            return f"· {label}：已发送 {sent_n} 条" if sent_n > 0 else None
        return f"· {label}：{'成功' if result.get('ok') else '未成功'}"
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


def post_summary_lines(summary: dict[str, Any], *, compact: bool = False) -> list[str]:
    """整理日志与推送正文共用同一组步骤摘要。"""
    lines = []
    for step, _ in _POST_ROW_LABELS:
        result = summary.get(step)
        if compact and isinstance(result, dict) and result.get("skipped") in ("no_applied_changes", "no_changed_dirs"):
            continue
        if line := _post_line(step, result, compact=compact):
            lines.append(line)
    return lines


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
        lines.append(f"模式：{display_label(mode)}")
    status = str(getattr(run, "status", "") or "").strip() if run is not None else ""
    if status:
        lines.append(f"状态：{display_label(status)}")

    stats = _load_stats(run)
    if stats:
        parts: list[str] = []
        for label, keys in _STAT_ROWS:
            value = _first_value(stats, keys)
            if value is None:
                continue
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0:
                continue
            parts.append(f"{label} {display_message(value)}")
        if parts:
            lines.append("统计：" + " / ".join(parts))

    if isinstance(post_summary, dict) and post_summary:
        post_lines = post_summary_lines(post_summary)
        if post_lines:
            lines.append("后处理：")
            lines.extend(post_lines)

    message = str(getattr(run, "message", "") or "").strip() if run is not None else ""
    if message:
        lines.append(f"说明：{display_message(message)}")

    return title, "\n".join(lines)


def _build_notify_render_ctx(
    *,
    task: Any,
    run: Any,
    task_name: str,
    run_status: str,
    content: str,
    items_list: list[Any],
    applied_items: list[Any],
    err_items: list[Any],
    post_summary: dict[str, Any] | None,
    eff_applied: int,
    eff_confirm: int,
    skipped_cnt: int,
    redundant_cnt: int,
    is_confirm_only: bool,
) -> tuple[dict[str, Any], str, str]:
    """从整理明细与后处理摘要构建模板上下文，返回 (ctx, storage_label, err_msg)。"""
    works_map: dict[str, list[Any]] = {}
    for it in applied_items:
        wt = str(getattr(it, "title", "") or getattr(it, "origin_name", "") or "").strip()
        wy = getattr(it, "year", None)
        wkey = f"{wt} ({wy})" if (wt and wy) else (wt or "未知作品")
        works_map.setdefault(wkey, []).append(it)

    first_item = applied_items[0] if applied_items else (items_list[0] if items_list else None)
    if len(works_map) == 1:
        title_year = next(iter(works_map.keys()))
        eps = (
            (int(getattr(it, "season", 0) or 0), int(it.episode))
            for it in applied_items
            if getattr(it, "episode", None) is not None
        )
        season_episode = format_episode_ranges(eps, style="se")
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

    post_parts = post_summary_lines(post_summary, compact=True) if isinstance(post_summary, dict) else []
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
        "post_summary": "\n".join(post_parts),
        "err_msg": err_msg,
        "status": run_status or "success",
        "applied": eff_applied,
        "file_count": eff_confirm if is_confirm_only else eff_applied,
        "skipped": skipped_cnt,
        "redundant": redundant_cnt,
        "count": eff_confirm if is_confirm_only else eff_applied,
        "reason": str(getattr(run, "message", "") or content or ""),
    }
    return ctx, storage_label, err_msg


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
    confirm_items = [it for it in items_list if str(getattr(it, "status", "") or "").lower() == "needs_confirm"]
    failed_items = [it for it in items_list if str(getattr(it, "status", "") or "").lower() == "failed"]
    err_items = [*failed_items, *confirm_items]
    eff_applied = max(applied_cnt, len(applied_items))
    eff_confirm = max(confirm_cnt, len(confirm_items))
    eff_failed = max(failed_cnt, len(failed_items))
    eff_errors = max(eff_failed + eff_confirm, len(err_items))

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

    is_issues_only = bool(run is not None and eff_applied == 0 and redundant_cnt == 0 and eff_errors > 0)
    issue_fp = _compute_issue_fingerprint(run_status, err_items, eff_confirm, eff_failed) if is_issues_only else ""
    if is_issues_only and _is_duplicate_scheduled_issue_notify(
        db, task=task, run=run, fingerprint=issue_fp, err_items=err_items
    ):
        if log is not None:
            log.append("通知跳过：相同的待确认/异常文件已在冷却期内提醒过，避免定时轮询重复刷屏")
        return {
            "ok": True,
            "sent": 0,
            "title": "",
            "skipped": "unchanged_issues_cooldown",
            "issue_fingerprint": issue_fp,
            "message": "相同的待确认/异常文件已在冷却期内提醒过，已跳过重复推送",
        }

    try:
        title, content = build_message(task=task, run=run, post_summary=post_summary)
    except Exception as exc:  # 构造正文失败也不能炸
        logger.warning("构造整理通知正文失败：%s", exc, exc_info=True)
        title, content = TITLE_TEMPLATE.format(name="整理任务"), f"构造通知正文失败：{exc}"

    task_name = str(getattr(task, "name", "") or "整理任务").strip()
    is_confirm_only = bool(is_issues_only and run_status != "failed" and eff_failed == 0 and eff_confirm > 0)
    if run_status == "failed" or (is_issues_only and eff_failed > 0):
        event_key = "organize_failed"
    elif is_confirm_only:
        event_key = "organize_needs_confirm"
    else:
        event_key = "organize_done"

    ctx, storage_label, err_msg = _build_notify_render_ctx(
        task=task,
        run=run,
        task_name=task_name,
        run_status=run_status,
        content=content,
        items_list=items_list,
        applied_items=applied_items,
        err_items=err_items,
        post_summary=post_summary,
        eff_applied=eff_applied,
        eff_confirm=eff_confirm,
        skipped_cnt=skipped_cnt,
        redundant_cnt=redundant_cnt,
        is_confirm_only=is_confirm_only,
    )
    if is_confirm_only:
        title = f"⚠️ {task_name} 有 {eff_confirm} 个文件待人工确认"
        content = (
            f"存储：{storage_label} · 本次无自动入库文件，有 {eff_confirm} 个文件待人工确认"
            + (f"\n待确认文件：{err_msg}" if err_msg else "")
            + "\n请前往「整理记录 → 待确认 → 去校对确认」处理"
        )
    try:
        results = send_runtime(db, title, content, event_key=event_key, ctx=ctx) or []
    except Exception as exc:
        logger.warning("发送整理通知失败：%s", exc, exc_info=True)
        if log is not None:
            log.append(f"通知失败：{exc}")
        return {"ok": False, "sent": 0, "title": title, "skipped": "error", "message": str(exc)}

    sent = sum(isinstance(r, dict) and r.get("ok") is True for r in results) if isinstance(results, list) else 0
    if results and not sent:
        return {"ok": False, "failed": 1, "sent": 0, "title": title, "message": "通知未送达"}
    if sent > 0 and is_issues_only and issue_fp:
        _record_scheduled_issue_notified(task, run, issue_fp)
    skipped = None if sent else "no_channel"
    if log is not None:
        log.append(f"通知完成：已发送 {sent} 条" if sent else "通知跳过：没有可用渠道")
    out_res: dict[str, Any] = {
        "ok": sent > 0,
        "sent": sent,
        "title": title,
        "skipped": skipped,
        "message": None if sent else "没有可用通知渠道",
    }
    if is_issues_only and issue_fp:
        out_res["issue_fingerprint"] = issue_fp
    return out_res


__all__ = ["TITLE_TEMPLATE", "build_message", "notify_run", "post_summary_lines", "reset_issue_notify_cooldown"]
