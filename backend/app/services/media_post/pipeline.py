"""整理后处理链的编排入口：`run_post_actions`。

整理模块（`app.services.monitor_organize`）在「落盘 + 原有刷库钩子」之后调用：

    from app.services.media_post import run_post_actions
    run_post_actions(db, task=task, run=run, items=items, log=log)

契约：
- 动作清单来自 `task.post_actions_json`（JSON 数组，形如 `["strm","nfo","refresh","notify"]`）。
  该列是**另一个 agent 正在加的**，所以这里一律 `getattr` + try/except：列不存在 / 为空 /
  解析失败 → 返回 `{}`，等于「这个任务没配后处理」。
- 严格按数组顺序执行，每步独立 try/except，任何异常都不会让整理 run 失败。
- 返回值是 `{step: result, ..., "ok": bool, "errors": [...]}`，并把一行摘要 append 到 `log`。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Iterable

from sqlalchemy.orm import Session

from app.services.media_post import nfo as nfo_module
from app.services.media_post import notify as notify_module
from app.services.media_post import refresh as refresh_module
from app.services.media_post import strm as strm_module

logger = logging.getLogger(__name__)

# 支持的后处理动作（顺序无关，执行顺序以任务配置的数组为准）
STRM = "strm"
NFO = "nfo"
REFRESH = "refresh"
NOTIFY = "notify"
SUPPORTED_ACTIONS: tuple[str, ...] = (STRM, NFO, REFRESH, NOTIFY)


def parse_post_actions(task: Any) -> list[str]:
    """解析 `task.post_actions_json` 成去重后的动作列表（保持配置顺序）。

    - 列不存在 / 值为空 / 解析失败 → `[]`
    - 未知动作被丢弃并记 warning（避免拼错一个词就整条链不跑）
    """
    raw = getattr(task, "post_actions_json", None)
    if raw is None or raw == "":
        return []
    payload: Any = raw
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("post_actions_json 解析失败，按「未配置后处理」处理：%r", raw)
            return []
    if isinstance(payload, dict):
        payload = payload.get("actions")
    if not isinstance(payload, (list, tuple)):
        logger.warning("post_actions_json 不是数组，按「未配置后处理」处理：%r", raw)
        return []
    actions: list[str] = []
    for item in payload:
        name = str(item or "").strip().lower()
        if not name:
            continue
        if name not in SUPPORTED_ACTIONS:
            logger.warning("未知后处理动作被忽略：%s", name)
            continue
        if name not in actions:
            actions.append(name)
    return actions


def _summary_line(step: str, result: dict[str, Any]) -> str:
    if step == STRM:
        if result.get("skipped"):
            return f"后处理 STRM：跳过（{result.get('skipped')}）"
        extra = f"，原因={result.get('reason')}" if result.get("reason") else ""
        refreshed = int(result.get("cache_refreshed") or 0)
        cache_part = f" 缓存刷新={refreshed}" if refreshed else ""
        return f"后处理 STRM：mode={result.get('mode')} 生成 {result.get('files', 0)} 个文件{cache_part}{extra}"
    if step == NFO:
        return (
            f"后处理 NFO：写入 {result.get('written', 0)} / 未变 {result.get('unchanged', 0)}"
            f" / 跳过 {result.get('skipped', 0)} / 失败 {result.get('failed', 0)}"
        )
    if step == REFRESH:
        if result.get("message") == "no_enabled_target":
            return "后处理刷库：跳过（没有启用的媒体库目标）"
        return f"后处理刷库：成功 {result.get('success', 0)} / 失败 {result.get('failed', 0)}"
    if step == NOTIFY:
        return f"后处理通知：已发送 {result.get('sent', 0)} 条"
    return f"后处理 {step}：完成"


def _resolve_source_context(db: Session, task: Any) -> tuple[bool, str | None]:
    """根据整理任务解析来源类型（是否本地）与网盘账号名，供 NFO 路径对齐使用。"""
    source_id = getattr(task, "source_id", None) if task is not None else None
    if not source_id:
        return False, None
    try:
        from app.models.monitor_source import MonitorSource

        src = db.get(MonitorSource, int(source_id))
        if src is None:
            return False, None
        stype = str(getattr(src, "source_type", "") or "").strip().lower()
        is_local = stype == "local"
        acc_name = str(getattr(src, "account_name", "") or "").strip() or None
        return is_local, acc_name
    except Exception as exc:
        logger.debug("_resolve_source_context fallback source_id=%s: %s", source_id, exc)
        return False, None


def _run_step(
    step: str,
    db: Session,
    *,
    task: Any,
    run: Any,
    items: Any,
    log: list[str],
    results: dict[str, Any],
    actions: list[str] | None = None,
) -> dict[str, Any]:
    import inspect
    import posixpath

    if step == STRM:
        sig = inspect.signature(strm_module.generate_strm)
        kwargs: dict[str, Any] = {}
        if "task" in sig.parameters:
            kwargs["task"] = task
            kwargs["items"] = items
        has_nfo = bool(actions and (NFO in actions))
        has_refresh = bool(actions and (REFRESH in actions))
        if "skip_async_nfo_backfill" in sig.parameters and has_nfo:
            kwargs["skip_async_nfo_backfill"] = True
        if has_nfo or has_refresh:
            from app.services.dl302_strm import suppress_strm_post_hooks

            with suppress_strm_post_hooks(
                skip_nfo=has_nfo,
                skip_refresh=has_refresh,
                skip_mediainfo_preprobe=has_refresh,
            ):
                return strm_module.generate_strm(db, log, **kwargs)
        return strm_module.generate_strm(db, log, **kwargs)
    if step == NFO:
        is_local, acc_name = _resolve_source_context(db, task)
        nfo_kwargs: dict[str, Any] = {
            "log": log,
            "run": run,
            "target_root": getattr(task, "target_root", None),
            "download_images": True,
        }
        nfo_sig = inspect.signature(nfo_module.write_nfo_for_items)
        if "account_name" in nfo_sig.parameters:
            nfo_kwargs["account_name"] = acc_name
        if "is_local" in nfo_sig.parameters:
            nfo_kwargs["is_local"] = is_local
        return nfo_module.write_nfo_for_items(db, items, **nfo_kwargs)
    if step == REFRESH:
        # v2.42.0: 同时通知旧目录（清理移除残留）与新目录（扫描新入库），双路径去重刷新
        applied_dirs: list[str] = []
        seen_dirs: set[str] = set()
        for item in (items or []):
            status = str(getattr(item, "status", "") or "").lower()
            if status != "applied":
                continue
            origin_path = str(getattr(item, "origin_path", "") or "").strip().replace("\\", "/")
            origin_dir = posixpath.dirname(origin_path) if origin_path else ""
            if origin_dir and origin_dir != "/" and origin_dir not in seen_dirs:
                seen_dirs.add(origin_dir)
                applied_dirs.append(origin_dir)
            tdir = str(getattr(item, "target_dir", "") or "").strip()
            if tdir and tdir not in seen_dirs:
                seen_dirs.add(tdir)
                applied_dirs.append(tdir)
        return refresh_module.refresh_all_enabled(
            db,
            paths=applied_dirs or None,
            trigger="post_process",
            log=log,
        )
    if step == NOTIFY:
        return notify_module.notify_run(
            db,
            task=task,
            run=run,
            items=items,
            post_summary=dict(results),
            log=log,
        )
    raise ValueError(f"未知后处理动作：{step}")


def run_post_actions(
    db: Session,
    *,
    task: Any = None,
    run: Any = None,
    items: Iterable[Any] | None = None,
    log: list[str] | None = None,
) -> dict[str, Any]:
    """按任务的 `post_actions_json` 顺序跑后处理链。"""
    log_lines: list[str] = log if isinstance(log, list) else []
    try:
        actions = parse_post_actions(task)
    except Exception as exc:  # 解析本身也不允许影响整理
        logger.warning("解析后处理动作失败：%s", exc, exc_info=True)
        return {}

    if not actions:
        return {}

    # v2.39.13: 空转静默门禁——当本次监控整理 0 变动且 0 异常/待确认时，跳过无意义的 STRM/NFO/刷库/空通知，终结定时轮询刷屏
    items_list = list(items or [])
    run_status = str(getattr(run, "status", "") or "").strip().lower() if run is not None else ""
    raw_stats: dict[str, Any] = {}
    if run is not None and getattr(run, "stats_json", None):
        try:
            parsed_stats = json.loads(str(run.stats_json))
            if isinstance(parsed_stats, dict):
                raw_stats = parsed_stats
        except (TypeError, ValueError):
            raw_stats = {}
    applied_cnt = int(raw_stats.get("applied") or 0) + sum(
        1 for it in items_list if str(getattr(it, "status", "") or "").lower() == "applied"
    )
    redundant_cnt = int(raw_stats.get("redundant_moved") or raw_stats.get("redundant") or 0)
    failed_cnt = int(raw_stats.get("failed") or 0) + sum(
        1 for it in items_list if str(getattr(it, "status", "") or "").lower() == "failed"
    )
    confirm_cnt = int(raw_stats.get("needs_confirm") or 0) + sum(
        1 for it in items_list if str(getattr(it, "status", "") or "").lower() == "needs_confirm"
    )
    has_meaningful_change = (
        applied_cnt > 0
        or redundant_cnt > 0
        or failed_cnt > 0
        or confirm_cnt > 0
        or run_status in ("failed", "partial")
    )
    if run is not None and not has_meaningful_change:
        log_lines.append("本次监控扫描无新增入库变动且无异常，已自动跳过空通知与空后处理")
        return {
            step: {"ok": True, "sent": 0, "skipped": "no_changes", "message": "无新增变动，已跳过空后处理"}
            for step in actions
        } | {"ok": True, "errors": [], "skipped": "no_changes"}

    results: dict[str, Any] = {}
    errors: list[str] = []

    for step in actions:
        try:
            result = _run_step(step, db, task=task, run=run, items=items_list, log=log_lines, results=results, actions=actions)
            if not isinstance(result, dict):
                result = {"ok": bool(result), "raw": result}
        except Exception as exc:
            logger.warning("后处理动作 %s 失败：%s", step, exc, exc_info=True)
            result = {"ok": False, "skipped": "error", "message": str(exc), "error": repr(exc)}
            errors.append(f"{step}: {exc}")
        results[step] = result
        try:
            log_lines.append(_summary_line(step, result))
        except Exception:  # 摘要失败不影响结果
            logger.debug("生成后处理摘要失败 step=%s", step, exc_info=True)

        # A-M4: 当动作链包含 REFRESH 时，Step 1 已抑制 mediainfo_preprobe，待 REFRESH 完成后再入队预探测
        if step == REFRESH and isinstance(results.get(STRM), dict):
            strm_res = results[STRM]
            changed_strm_paths = list(strm_res.get("changed_strm_paths") or [])
            changed_strm_cnt = int(strm_res.get("added_files") or strm_res.get("added") or 0) + int(
                strm_res.get("updated_files") or strm_res.get("updated") or 0
            )
            if changed_strm_paths or changed_strm_cnt > 0:
                try:
                    from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

                    post_ingest_pipeline.enqueue(
                        PostIngestRequest(
                            storage_kind="cloud",
                            want_strm=False,
                            want_sidecar=False,
                            want_nfo=False,
                            want_media_refresh=False,
                            want_cas=False,
                            want_prewarm=False,
                            want_mediainfo_preprobe=True,
                            changed_strm_paths=changed_strm_paths,
                            changed_strm_count=max(changed_strm_cnt, len(changed_strm_paths)),
                            root_dir=str(strm_res.get("strm_root_dir") or "").strip() or None,
                            trigger="media_post_refresh",
                        )
                    )
                except Exception as preprobe_exc:
                    logger.debug("media_post REFRESH 后入队 mediainfo_preprobe 跳过: %s", preprobe_exc)

    results["ok"] = not errors
    results["errors"] = errors

    try:
        db.flush()
    except Exception as exc:
        # flush 失败交给调用方的事务回滚逻辑（这里不 commit，也不吞掉上层事务状态）
        logger.warning("后处理链 flush 失败：%s", exc, exc_info=True)
        results["ok"] = False
        errors.append(f"flush: {exc}")

    # v2.46.0: 整理入库成功后触发已启用的 organize 自定义插件（异常严格隔离，绝不拖垮整理主流程）
    if applied_cnt > 0:
        try:
            from app.services.plugin_triggers import dispatch_organize_plugins

            applied_items_summary = []
            for it in items_list:
                if str(getattr(it, "status", "") or "").lower() != "applied":
                    continue
                applied_items_summary.append(
                    {
                        "title": getattr(it, "title", None) or getattr(it, "tmdb_title", None) or "",
                        "media_type": getattr(it, "media_type", None) or "",
                        "season": getattr(it, "season", None),
                        "episode": getattr(it, "episode", None),
                        "tmdb_id": getattr(it, "tmdb_id", None),
                        "source_path": getattr(it, "source_path", None) or "",
                        "dest_path": getattr(it, "dest_path", None) or "",
                        "size": int(getattr(it, "size", 0) or 0),
                    }
                )
            plugin_res = dispatch_organize_plugins(
                {
                    "event": "organize_done",
                    "task_id": getattr(task, "id", None),
                    "task_name": str(getattr(task, "name", "") or ""),
                    "target_root": str(getattr(task, "target_root", "") or ""),
                    "applied_count": applied_cnt,
                    "failed_count": failed_cnt,
                    "items": applied_items_summary[:100],
                },
                db=db,
            )
            if plugin_res.get("ran"):
                results["organize_plugins"] = plugin_res
                log_lines.append(
                    f"后处理整理插件：执行 {plugin_res.get('ran', 0)} 个（成功 {plugin_res.get('ok', 0)} / 失败 {plugin_res.get('failed', 0)}）"
                )
        except Exception as plug_exc:
            logger.warning("触发 organize 自定义插件失败: %s", plug_exc)

    return results


__all__ = [
    "NFO",
    "NOTIFY",
    "REFRESH",
    "STRM",
    "SUPPORTED_ACTIONS",
    "parse_post_actions",
    "run_post_actions",
]
