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
import posixpath
from typing import Any, Iterable

from sqlalchemy.orm import Session

from app.services.media_post import nfo as nfo_module
from app.services.media_post import notify as notify_module
from app.services.media_post import refresh as refresh_module
from app.services.media_post import strm as strm_module
from app.services.notifications.display import display_label, post_skip_text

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
    if skip := post_skip_text(result):
        label = {STRM: " STRM", NFO: " NFO", REFRESH: "刷库", NOTIFY: "通知"}.get(step, "")
        return f"后处理{label}：{skip}"
    if step == STRM:
        extra = f"，原因：{display_label(result.get('reason'), '未说明原因')}" if result.get("reason") else ""
        mode = display_label(result.get("mode"))
        refreshed = int(result.get("cache_refreshed") or 0)
        cache_part = f"，刷新缓存 {refreshed} 项" if refreshed else ""
        return f"后处理 STRM：{mode}生成 {result.get('files', 0)} 个文件{cache_part}{extra}"
    if step == NFO:
        return (
            f"后处理 NFO：写入 {result.get('written', 0)} / 未变 {result.get('unchanged', 0)}"
            f" / 跳过 {result.get('skipped', 0)} / 失败 {result.get('failed', 0)}"
        )
    if step == REFRESH:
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


def _destination(task, item, db=None):
    source = getattr(task, "__dict__", {}).get("source")
    if source is None and db is not None and getattr(task, "source_id", None):
        from app.models.monitor_source import MonitorSource
        source = db.get(MonitorSource, task.source_id)
    if str(getattr(source, "source_type", "")).lower() == "local":
        from pathlib import Path
        directory = Path(getattr(item, "target_dir", "") or "")
        if directory.is_absolute():
            return (directory / (item.target_name or item.origin_name)).as_posix()
    base = getattr(task, "target_root", "") if getattr(task, "action_type", "") != "rename" else ""
    return posixpath.join(base or getattr(source, "dir_path", "") or "/",
                          (getattr(item, "target_dir", "") or "").strip("/"),
                          getattr(item, "target_name", "") or getattr(item, "origin_name", "") or "")


def _record_size(db, item):
    from app.models.monitor_file_record import MonitorFileRecord
    rid = getattr(item, "file_record_id", None)
    return int(getattr(db.get(MonitorFileRecord, rid), "size", 0) or 0) if rid else 0


def _refresh(db, task, run, items, log, results, retry_refresh, checkpointed):
    # v3.2.0-r15: 云盘监控整理若前序 STRM 步已成功落盘，优先使用真实本地 STRM 变动目录走精准刷新（含新作品补刷库与删源直删 Emby 条目），
    # 彻底避免将云盘裸路径（如 /转存目录、/媒体库）直接发给 Emby 导致 204 假绿或路径映射告警。
    is_local_src, _ = _resolve_source_context(db, task)
    strm_res = results.get(STRM) if isinstance(results.get(STRM), dict) else None
    if (not is_local_src) and strm_res and strm_res.get("ok") is True:
        s_changed = list(strm_res.get("changed_dirs") or [])
        s_removed = list(strm_res.get("removed_dirs") or [])
        s_removed_strms = list(strm_res.get("removed_strm_paths") or [])
        s_root = str(strm_res.get("strm_root_dir") or "").strip() or "/strm"
        if s_changed or s_removed or s_removed_strms:
            from app.services.dl302_strm_parts.media_refresh import refresh_media_for_strm_dirty_dirs

            if checkpointed:
                db.commit()
            ref_out = refresh_media_for_strm_dirty_dirs(
                db,
                root_dir=s_root,
                changed_dirs=s_changed,
                removed_dirs=s_removed,
                removed_strm_paths=s_removed_strms,
                trigger="monitor_organize",
            )
            detail = post_skip_text(ref_out) or (
                f"成功 {int(ref_out.get('success') or 0)} / 失败 {int(ref_out.get('failed') or 0)}"
            )
            log.append(f"后处理 STRM 局部刷库：{detail}")
            return ref_out
        if (
            not retry_refresh and "changed_dirs" in strm_res
            and int(strm_res.get("added_files") or strm_res.get("added") or 0) == 0
            and int(strm_res.get("updated_files") or strm_res.get("updated") or 0) == 0
            and int(strm_res.get("removed_files") or strm_res.get("removed") or 0) == 0
        ):
            log.append("后处理刷库：跳过（本次云盘整理未产生 .strm 变动，避免误发云盘裸路径给媒体服务器）")
            return {
                "ok": True,
                "total": 0,
                "success": 0,
                "failed": 0,
                "targets": [],
                "skipped": "no_strm_changes",
                "message": "无 STRM 变动，已跳过刷库",
            }
    # v2.42.0 / v3.0.0: 纯本地整理或未启用 STRM 时，同时通知旧目录与新目录双路径去重刷新；
    # 严格禁止在存在真实 run 且无任何变动目录时回退 paths=None 触发 Emby 整库刷新！
    if not is_local_src and (run is not None or items or getattr(task, 'source_id', None)):
        from app.services.media_lineage.store import _strm_path
        from app.services.dl302_strm import load_effective_strm_config
        from app.services.dl302_strm_parts.media_refresh import refresh_media_for_strm_dirty_dirs
        from app.models.drive_account import DriveAccount
        from sqlalchemy import select
        _, account_name = _resolve_source_context(db, task)
        account = db.scalar(select(DriveAccount).where(DriveAccount.name == account_name)) if account_name else None
        if account and (not strm_res or strm_res.get("ok")):
            cfg = load_effective_strm_config(db, create_if_missing=False)
            mapped = {_strm_path(account, cfg, _destination(task, it, db)) for it in items or []
                      if getattr(it, "status", "") == "applied"}
            dirs = sorted({posixpath.dirname(p) or p for p in mapped if p})
            if dirs:
                if checkpointed:
                    db.commit()
                return refresh_media_for_strm_dirty_dirs(db, root_dir=cfg.get("strm_root_dir") or "/strm",
                    changed_dirs=dirs, removed_dirs=[], removed_strm_paths=[], trigger="monitor_organize")
        if retry_refresh and any(getattr(it, "status", "") == "applied" for it in items or ()):
            return {"ok": False, "failed": 1, "message": "未找到待补刷的 STRM 目录，将继续重试"}
        log.append("未确认 STRM 映射，跳过媒体库刷新")
        return {"ok": True, "skipped": "no_strm_mapping", "failed": 0}
    applied_dirs = _local_refresh_paths(db, task, items, is_local_src)
    if applied_dirs is None:
        return {"ok": False, "failed": 1, "message": "无法确认本地目标目录"}
    if run is not None and not applied_dirs:
        log.append("后处理刷库：跳过（本次无变动目录，禁止触发整库刷新）")
        return {"ok": True, "total": 0, "success": 0, "failed": 0, "targets": [],
                "skipped": "no_changed_dirs", "message": "无变动目录，已跳过整库刷新"}
    return refresh_module.refresh_all_enabled(db, paths=applied_dirs or None, trigger="post_process", log=log)


def _local_refresh_paths(db, task, items, is_local_src):
    from pathlib import Path
    from app.services._parts_b7_fix1.post import LocalRefreshPaths

    applied_dirs = LocalRefreshPaths()
    seen_dirs: set[str] = set()
    for item in (items or []):
        status = str(getattr(item, "status", "") or "").lower()
        if status not in ("applied", "redundant"):
            continue
        origin_path = str(getattr(item, "origin_path", "") or "").strip().replace("\\", "/")
        origin_dir = posixpath.dirname(origin_path) if origin_path else ""
        if origin_dir and origin_dir != "/" and origin_dir not in seen_dirs:
            seen_dirs.add(origin_dir)
            applied_dirs.append(origin_dir)
        tdir = str(getattr(item, "target_dir", "") or "").strip()
        if is_local_src and status == "applied":
            if not Path(tdir).is_absolute():
                tdir = posixpath.dirname(_destination(task, item, db))
            if not Path(tdir).is_absolute():
                return None
            tdir = Path(tdir).as_posix()
            applied_dirs.destinations.add(tdir)
            if origin_dir:
                applied_dirs.sources.add(origin_dir)
        if tdir and tdir not in seen_dirs:
            seen_dirs.add(tdir)
            applied_dirs.append(tdir)
    return applied_dirs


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
    retry_refresh: bool = False,
    checkpointed: bool = False,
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
        return _refresh(db, task, run, items, log, results, retry_refresh, checkpointed)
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


def _queue_preprobe(results):
    # A-M4: 当动作链包含 REFRESH 时，Step 1 已抑制 mediainfo_preprobe，待 REFRESH 完成后再入队预探测
    if isinstance(results.get(STRM), dict):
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



def run_post_actions(
    db: Session,
    *,
    task: Any = None,
    run: Any = None,
    items: Iterable[Any] | None = None,
    log: list[str] | None = None,
    checkpoints=None,
    ordered_nfo=None,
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
    applied_cnt = int(raw_stats.get("applied") or 0) or sum(
        1 for it in items_list if str(getattr(it, "status", "") or "").lower() == "applied"
    )
    redundant_cnt = int(raw_stats.get("redundant_moved") or raw_stats.get("redundant") or 0)
    failed_cnt = int(raw_stats.get("failed") or 0) or sum(
        1 for it in items_list if str(getattr(it, "status", "") or "").lower() == "failed"
    )
    confirm_cnt = int(raw_stats.get("needs_confirm") or 0) or sum(
        1 for it in items_list if str(getattr(it, "status", "") or "").lower() == "needs_confirm"
    )
    has_storage_mutation = applied_cnt > 0 or redundant_cnt > 0
    has_meaningful_change = (
        has_storage_mutation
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

    results = checkpoints.completed(actions) if checkpoints else {}
    errors: list[str] = []

    for step in actions:
        if checkpoints and checkpoints.done.get(step):
            continue
        # v3.0.0: 0 入库且 0 冗余迁移（例如仅有待确认/失败项）时，严禁触发全库 STRM 扫描、NFO 写入或 Emby 整库刷新
        if run is not None and not has_storage_mutation and step in (STRM, NFO, REFRESH):
            result = {
                "ok": True,
                "skipped": "no_applied_changes",
                "message": "本次无实际入库或迁移变动，已跳过媒体库后处理",
            }
            results[step] = result
            log_lines.append(_summary_line(step, result))
            continue
        try:
            if step == NFO and ordered_nfo:
                result = ordered_nfo()
            elif step == REFRESH and STRM in actions and (results.get(STRM) or {}).get("ok") is False:
                result = {"ok": False, "failed": 1, "message": "等待 STRM 生成成功后补刷"}
            else:
                result = _run_step(step, db, task=task, run=run, items=items_list, log=log_lines,
                                   results=results, actions=actions,
                                   retry_refresh=bool(checkpoints and checkpoints.retry_refresh),
                                   checkpointed=checkpoints is not None)
            if not isinstance(result, dict):
                result = {"ok": bool(result), "raw": result}
        except Exception as exc:
            logger.warning("后处理动作 %s 失败：%s", step, exc, exc_info=True)
            result = {"ok": False, "skipped": "error", "message": str(exc), "error": repr(exc)}
            errors.append(f"{step}: {exc}")
        if step == STRM and result.get("skipped") in ("strm_disabled", "no_prefix_url"):
            result = {**result, "ok": True}
        if (step == REFRESH and result.get("message") == "no_enabled_target") or (
                step == NOTIFY and result.get("skipped") == "no_channel"):
            result = {**result, "ok": True, "skipped": result.get("skipped") or result.get("message")}
        if checkpoints:
            checkpoints.record(step, result)
            if step == STRM and checkpoints.refresh_ctx and result.get("ok"):
                result = {**result, **checkpoints.refresh_ctx}
        if (result.get("ok") is False or result.get("failed")) and not any(e.startswith(step + ":") for e in errors):
            errors.append(f"{step}: {result.get('message') or result.get('reason') or '执行失败'}")
        results[step] = result
        try:
            log_lines.append(_summary_line(step, result))
        except Exception:  # 摘要失败不影响结果
            logger.debug("生成后处理摘要失败 step=%s", step, exc_info=True)

        if step == REFRESH and result.get("ok") and not result.get("failed"):
            _queue_preprobe(results)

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
    if applied_cnt > 0 and not (checkpoints and checkpoints.resuming):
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
                        "source_path": getattr(it, "origin_path", None) or "",
                        "dest_path": _destination(task, it, db) or "",
                        "size": _record_size(db, it),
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
