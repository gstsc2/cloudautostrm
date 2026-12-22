"""整理后处理链：生成 STRM（.strm 直链文件）。

增强链路（BUG-033 & F-013）：
- 云盘监控整理 apply 完成后，先对本次落盘的目标目录执行一次定向 lsdir 缓存刷新（`refresh_drive_account_lsdir_paths`），
  确保 `drive_account_lsdir_cache` 包含刚归档的新文件，再重建 `.strm`；
- 复用现网 STRM 配置（StrmEnabled / StrmPrefixURL / StrmRootDir / StrmMode / StrmLayout）；
- 把「未启用 / 没前缀 / 缓存陈旧（cache_stale）」等状态明确写进返回字典，绝不静默返回 0；
- 任何异常都自己吞掉，绝不让整理 run 失败。
"""

from __future__ import annotations

import logging
import posixpath
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount
from app.models.monitor_source import MonitorSource
from app.services.dl302_settings import load_dl302_config
from app.services.dl302_strm import maybe_auto_generate_dl302_strm
from app.services.notifications.display import display_label, display_message

logger = logging.getLogger(__name__)

# 默认 STRM 输出目录（与 dl302 设置里的默认值保持一致）
DEFAULT_STRM_ROOT_DIR = "/strm"


def load_strm_config_snapshot(db: Session) -> dict[str, Any]:
    """只读地取一份 dl302 配置快照（不创建设置行，避免读路径产生写副作用）。"""
    item = db.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
    if item is None:
        return {
            "strm_enabled": False,
            "strm_mode": "auto",
            "strm_layout": "account",
            "strm_root_dir": DEFAULT_STRM_ROOT_DIR,
            "strm_prefix_url": None,
        }
    return load_dl302_config(item)


def _skip_reason(db: Session) -> str:
    """`maybe_auto_generate_dl302_strm` 返回 None 时，尽量说清为什么跳过。"""
    try:
        config = load_strm_config_snapshot(db)
    except Exception:  # 配置读不出来也不能让后处理挂
        logger.warning("读取 dl302 配置失败，STRM 跳过原因未知", exc_info=True)
        return "config_unavailable"
    if not bool(config.get("strm_enabled")):
        return "strm_disabled"
    if not str(config.get("strm_prefix_url") or "").strip():
        return "no_prefix_url"
    return "skipped"


def _refresh_target_lsdir_cache_if_needed(
    db: Session,
    *,
    task: Any,
    items: Iterable[Any] | None,
    log: list[str],
) -> dict[str, Any]:
    """BUG-033 / R2-21: 云盘整理 apply 成功后，先提交上层写事务再做定向 lsdir 缓存刷新。"""
    if task is None:
        return {"attempted": False, "ok": False, "scanned_dirs": 0, "cached_items": 0}
    applied_items = [it for it in (items or []) if str(getattr(it, "status", "") or "").lower() == "applied"]
    if not applied_items:
        return {"attempted": False, "ok": True, "scanned_dirs": 0, "cached_items": 0}

    # R2-21: 下游 refresh_drive_account_lsdir_paths 会通过 SessionLocal() 另开连接写 SQLite，
    # 必须先提交当前会话的未决写事务以释放 SQLite 写锁，防止 30s 超时 database is locked。
    source_id = getattr(task, "source_id", None)
    source = db.get(MonitorSource, source_id) if source_id else None
    if source is None or str(getattr(source, "source_type", "account") or "account").lower() == "local":
        return {"attempted": False, "ok": True, "scanned_dirs": 0, "cached_items": 0}

    account_name = str(getattr(source, "account_name", "") or "").strip()
    if not account_name:
        return {"attempted": False, "ok": False, "scanned_dirs": 0, "cached_items": 0, "error": "missing_account_name"}

    account = db.scalars(select(DriveAccount).where(DriveAccount.name == account_name)).first()
    if account is None:
        return {"attempted": False, "ok": False, "scanned_dirs": 0, "cached_items": 0, "error": "account_not_found"}

    action_type = str(getattr(task, "action_type", None) or getattr(task, "action", None) or "move").strip().lower()
    if action_type == "rename":
        savepath = str(getattr(source, "dir_path", "") or "/").strip() or "/"
    else:
        savepath = str(getattr(task, "target_root", "") or getattr(source, "dir_path", "") or "/").strip() or "/"

    rel_dirs: list[str] = []
    seen_dirs: set[str] = set()
    for it in applied_items:
        tdir = str(getattr(it, "target_dir", "") or "").strip().strip("/")
        if tdir and tdir not in seen_dirs:
            seen_dirs.add(tdir)
            rel_dirs.append(tdir)

    aid, name = account.id, account.name
    try:
        from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths, scan_is_complete
        from app.services.dl302_settings import extract_dl302_cache_base_paths, extract_dl302_strm_scan_base_paths
        from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
        from sqlalchemy import delete

        roots = set(extract_dl302_cache_base_paths(account) + extract_dl302_strm_scan_base_paths(account))
        parents = {posixpath.dirname(str(getattr(it, "origin_path", "") or "")) for it in applied_items}
        db.commit()

        stats = refresh_drive_account_lsdir_paths(
            int(aid),
            savepath=savepath,
            relative_dir_paths=rel_dirs or None,
            source="monitor_organize.post_strm",
            recursive_savepath=False,
            allow_static_path_rescan=True,
            wait_if_busy=True,
            max_wait_seconds=60.0,
            # R2-43: 交由后续 generate_strm 统一生成 STRM，避免二次生成把新增文件算进 unchanged
            trigger_strm=False,
        )
        if not scan_is_complete(stats):
            raise OSError("目标目录缓存未完整刷新")
        for parent in sorted(parents - {"", "/", savepath, *(posixpath.join(savepath, d) for d in rel_dirs)}):
            if not any(parent == root or parent.startswith(root.rstrip("/") + "/") for root in roots):
                continue
            src_stats = refresh_drive_account_lsdir_paths(
                int(aid), savepath=parent, relative_dir_paths=None, source="monitor_organize.post_strm",
                recursive_savepath=False, allow_static_path_rescan=True, wait_if_busy=True,
                max_wait_seconds=60.0, trigger_strm=False)
            if parent in getattr(src_stats, "missing_roots", ()) and parent not in roots:
                db.execute(delete(Cache).where(Cache.account_id == aid,
                    (Cache.full_path == parent) | Cache.full_path.startswith(parent + "/", autoescape=True)))
                db.commit()
                continue
            if not scan_is_complete(src_stats) or not getattr(src_stats, "scanned_dirs", 0):
                raise OSError("源目录缓存未刷新")
        scanned_dirs = int(getattr(stats, "scanned_dirs", 0) or 0)
        cached_items = int(getattr(stats, "cached_items", 0) or 0)
        if scanned_dirs <= 0:
            err_msg = (
                f"STRM 前置刷新 lsdir 缓存扫描目录数为 0（账号={name} savepath={savepath} "
                f"rel_dirs={rel_dirs[:5]}），可能目标路径在网盘不存在或与缓存路径配置不一致"
            )
            logger.warning(err_msg)
            log.append(err_msg)
            return {
                "attempted": True,
                "ok": False,
                "scanned_dirs": 0,
                "cached_items": cached_items,
                "error": "scanned_dirs_zero",
            }
        log.append(f"STRM 前置刷新 lsdir 缓存：账号={name} 目录={scanned_dirs} 缓存项={cached_items}")
        try:
            from app.services.cas_automation import enqueue_cas_auto_paths

            cas_dirs = [
                f"{str(savepath).rstrip('/')}/{d}" for d in rel_dirs
            ] if rel_dirs else [str(savepath)]
            enqueue_cas_auto_paths(int(aid), dir_paths=cas_dirs, source="monitor_organize")
        except Exception as cas_exc:
            logger.debug("监控整理后投递 CAS 自动化防抖队列失败 account_id=%s err=%s", aid, cas_exc)
        return {
            "attempted": True,
            "ok": True,
            "scanned_dirs": scanned_dirs,
            "cached_items": cached_items,
        }
    except Exception as exc:
        logger.warning("STRM 前置刷新 lsdir 缓存失败 account=%s: %s", aid, exc)
        log.append(f"STRM 前置刷新 lsdir 缓存失败，待重试")
        return {
            "attempted": True,
            "ok": False,
            "scanned_dirs": 0,
            "cached_items": 0,
            "error": str(exc),
        }


def generate_strm(
    db: Session,
    log: list[str],
    *,
    task: Any = None,
    items: Iterable[Any] | None = None,
    skip_async_nfo_backfill: bool = False,
    skip_post_hooks: bool = False,
) -> dict[str, Any]:
    """按前一次整理结果先刷新定向 lsdir 缓存，再生成/增量更新 .strm 文件。

    返回 `{ok, skipped, mode, files, generated, cache_refreshed, reason, message}`：
    - `ok=True` 表示这次真的跑了一遍生成且成功；
    - `skipped` 非空表示没生成，取值为 `strm_disabled` / `no_prefix_url` / `config_unavailable` / `error`；
    - `reason="cache_stale"`（F-013）表示本次有新落盘文件但缓存刷新未成功或仍未产出新 STRM，提示待补生成。
    """
    applied_count = sum(1 for it in (items or []) if str(getattr(it, "status", "") or "").lower() == "applied")

    # 仅在确实启用了 STRM 且有新落盘文件时执行前置定向 lsdir 缓存刷新（避免未启用时白发网盘请求，也兼容单测直接 mock maybe_auto_generate_dl302_strm）
    cache_info: dict[str, Any] = {"attempted": False, "ok": True, "scanned_dirs": 0, "cached_items": 0}
    if task is not None and applied_count > 0:
        try:
            cfg = load_strm_config_snapshot(db)
            if bool(cfg.get("strm_enabled")) and str(cfg.get("strm_prefix_url") or "").strip():
                cache_info = _refresh_target_lsdir_cache_if_needed(db, task=task, items=items, log=log)
        except Exception as cfg_exc:
            logger.debug("监控整理前置加载 STRM 配置跳过", exc_info=True)
            cache_info["ok"] = False

    if not cache_info["ok"]:
        log.append("目录缓存未确认，本次不生成 STRM，等待重试")
        return {"ok": False, "reason": "cache_stale", "skipped": None, "files": 0,
                "generated": 0, "cache_refreshed": 0, "cache_scanned_dirs": cache_info.get("scanned_dirs", 0)}

    try:
        import inspect as _inspect

        _sig = _inspect.signature(maybe_auto_generate_dl302_strm)
        _call_kw: dict[str, Any] = {"source": "monitor_organize"}
        if "skip_async_nfo_backfill" in _sig.parameters:
            _call_kw["skip_async_nfo_backfill"] = bool(skip_async_nfo_backfill)
        if "skip_post_hooks" in _sig.parameters:
            _call_kw["skip_post_hooks"] = bool(skip_post_hooks)
        result = maybe_auto_generate_dl302_strm(db, **_call_kw)
    except Exception as exc:  # 生成失败不能影响整理主流程
        logger.warning("STRM 后处理生成失败：%s", exc, exc_info=True)
        log.append(f"STRM 生成异常：{exc}")
        return {
            "ok": False,
            "skipped": "error",
            "mode": None,
            "files": 0,
            "cache_refreshed": int(cache_info.get("cached_items") or 0),
            "message": str(exc),
        }

    if result is None:
        reason = _skip_reason(db)
        mode = None
        try:
            mode = str(load_strm_config_snapshot(db).get("strm_mode") or "auto")
        except Exception:
            mode = None
        label = display_label(reason, "未说明原因")
        log.append(f"STRM 跳过：{label}")
        return {
            "ok": False,
            "skipped": reason,
            "mode": mode,
            "files": 0,
            "cache_refreshed": int(cache_info.get("cached_items") or 0),
            "message": f"未生成（{label}）",
        }

    files = int(result.get("generated_files") or 0)
    added = int(result.get("added_files") or 0)
    updated = int(result.get("updated_files") or 0)
    generated_delta = added + updated
    mode = str(result.get("mode") or "auto")
    ok = bool(result.get("ok"))
    message = str(result.get("message") or "")
    if not ok:
        skipped = "no_prefix_url" if "前缀" in message else "error"
        log.append(f"STRM 未生成：{display_message(message or skipped)}")
        return {
            "ok": False,
            "skipped": skipped,
            "mode": mode,
            "files": 0,
            "cache_refreshed": int(cache_info.get("cached_items") or 0),
            "message": message,
        }

    # F-013 & BUG-036: 透传 tv_only_no_cookie 或 cache_stale 原因，绝不静默报 0
    upstream_reason = str(result.get("reason") or "").strip() or None
    cookie_missing_accounts = list(result.get("cookie_missing_accounts") or [])
    stale_reason: str | None = upstream_reason
    if not stale_reason and applied_count > 0:
        if not cache_info.get("ok"):
            stale_reason = "cache_stale"
        elif files == 0:
            stale_reason = "cache_stale"

    unchanged = int(result.get("unchanged_files") or 0)
    removed = int(result.get("removed_files") or 0)
    out: dict[str, Any] = {
        "ok": stale_reason != "cache_stale",
        "skipped": None,
        "mode": mode,
        "files": files,
        "total_files": files,
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
        "removed": removed,
        "added_files": added,
        "updated_files": updated,
        "unchanged_files": unchanged,
        "removed_files": removed,
        "generated": generated_delta,
        "skipped_accounts": int(result.get("skipped_accounts") or 0),
        "cache_refreshed": int(cache_info.get("cached_items") or 0),
        "cache_scanned_dirs": int(cache_info.get("scanned_dirs") or 0),
        "changed_dirs": list(result.get("changed_dirs") or []),
        "removed_dirs": list(result.get("removed_dirs") or []),
        "removed_strm_paths": list(result.get("removed_strm_paths") or result.get("pruned_paths") or []),
        "changed_strm_paths": list(result.get("changed_strm_paths") or []),
        "strm_root_dir": str(result.get("strm_root_dir") or ""),
        "message": message,
    }
    if cookie_missing_accounts:
        out["cookie_missing_accounts"] = cookie_missing_accounts
    counts = f"{display_label(mode)}，共 {files} 个文件，新增 {added} 个，更新 {updated} 个"
    if stale_reason:
        out["reason"] = stale_reason
        if stale_reason == "tv_only_no_cookie":
            log.append("STRM 已跳过缺少网页登录凭据的账号，请为夸克或 UC 账号重新扫码登录")
        else:
            log.append(f"STRM 生成完成：{counts}。{display_label(stale_reason, '未说明原因')}，请检查账号缓存路径配置")
    else:
        log.append(f"STRM 生成完成：{counts}")
    return out


def run_strm_for_items(
    db: Session,
    items: Iterable[Any] | None = None,
    *,
    log: list[str] | None = None,
    task: Any = None,
    paths: list[str] | None = None,
) -> dict[str, Any]:
    """兼容入口（R2-17）：供工作流/扩展调用生成 STRM，内部委托给 `generate_strm`。"""
    _ = paths
    log_buf = log if log is not None else []
    return generate_strm(db, log_buf, task=task, items=items)


__all__ = ["DEFAULT_STRM_ROOT_DIR", "generate_strm", "load_strm_config_snapshot", "run_strm_for_items"]
