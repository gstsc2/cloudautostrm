"""v2.55.0: 全网盘删源即时联动引擎（站内 0 秒 O(1) 删 STRM/单版本空目录 + 115 实时守护 + Emby 局部刷新统一状态与一键开启）。"""

from __future__ import annotations

import json
import logging
from typing import Any, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.services.dl302_strm_parts.incremental_ops import IncrementalStrmOp, apply_incremental_strm_ops

logger = logging.getLogger(__name__)


def _parse_bool_flag(raw: Any, default: bool = False) -> bool:
    if raw is None or str(raw).strip() == "":
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def apply_instant_cloud_delete_strm_sync(
    db: Session,
    *,
    account: DriveAccount,
    deleted_items: Sequence[dict[str, Any]],
    trigger: str = "file_manager_delete",
) -> dict[str, Any]:
    """全网盘站内删除 0 秒直推：将云端已删文件/目录立即转化为 O(1) 本地 `.strm`、伴随元数据、单版本空作品文件夹清理与 Emby 局部刷新。"""
    ops: list[IncrementalStrmOp] = []
    seen: set[tuple[str, bool]] = set()
    for it in deleted_items or ():
        if not isinstance(it, dict):
            continue
        raw_p = str(it.get("path") or it.get("full_path") or "").strip().replace("\\", "/")
        if not raw_p:
            continue
        if not raw_p.startswith("/"):
            raw_p = "/" + raw_p
        is_dir = bool(it.get("is_dir"))
        key = (raw_p, is_dir)
        if key in seen:
            continue
        seen.add(key)
        ops.append(
            IncrementalStrmOp(
                op="delete",
                full_path=raw_p,
                is_dir=is_dir,
                fid=str(it.get("fid") or ""),
            )
        )
    if not ops:
        return {
            "ok": True,
            "applied": False,
            "removed": 0,
            "removed_sidecars": 0,
            "removed_dirs": [],
            "media_refresh_triggered": False,
            "needs_full_rebuild": False,
        }
    try:
        res = apply_incremental_strm_ops(
            db,
            account=account,
            ops=ops,
            allow_delete=True,
            trigger=trigger,
        )
        return res
    except Exception as exc:
        logger.warning("站内删源 O(1) 联动清理 STRM 失败 account=%s err=%s", getattr(account, "name", ""), exc)
        return {
            "ok": False,
            "applied": False,
            "removed": 0,
            "removed_sidecars": 0,
            "removed_dirs": [],
            "media_refresh_triggered": False,
            "needs_full_rebuild": True,
            "error": str(exc)[:200],
        }


def get_strm_delete_sync_status(db: Session) -> dict[str, Any]:
    """聚合全栈「删源即时联动」就绪态（站内 0 秒直推 / 115 生活事件实时删源 / Emby·Jellyfin 局部刷新）。"""
    from app.services.dl302_strm import load_effective_strm_config
    from app.services.lsdir_engine.delta_115 import load_115_life_cursor
    from app.services.lsdir_engine.life_115_daemon import (
        _has_real_115_web_cookie,
        life_115_realtime_daemon,
        parse_realtime_interval_seconds,
    )
    from app.services.media_post.refresh import iter_enabled_targets

    cfg = load_effective_strm_config(db)
    strm_enabled = bool(cfg.get("strm_enabled"))
    strm_mode = str(cfg.get("strm_mode") or "auto")
    strm_auto_refresh_media = bool(cfg.get("strm_auto_refresh_media"))

    enabled_targets = list(iter_enabled_targets(db))
    media_servers_enabled = len(enabled_targets)
    media_server_names = [str(getattr(t, "name", "") or getattr(t, "kind", "")) for t in enabled_targets[:6]]

    daemon_stat = life_115_realtime_daemon.status()
    watched_ids = {int(w.get("account_id") or 0) for w in (daemon_stat.get("watched_accounts") or [])}

    all_enabled = list(
        db.scalars(
            select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.priority.asc(), DriveAccount.id.asc())
        ).all()
    )
    cloud115_accounts: list[dict[str, Any]] = []
    other_drive_count = 0
    for acc in all_enabled:
        dt = str(acc.drive_type or "").strip().lower()
        if dt != "115":
            other_drive_count += 1
            continue
        acc_cfg = AdapterRegistry.parse_config_json(acc.drive_type, acc.config_json, acc.cookie)
        has_cookie = _has_real_115_web_cookie(acc_cfg, acc.cookie)
        rt_enabled = _parse_bool_flag(acc_cfg.get("life_realtime_enabled"), default=False)
        del_sync = _parse_bool_flag(acc_cfg.get("life_delete_sync_strm"), default=False)
        iv_sec = parse_realtime_interval_seconds(acc_cfg.get("life_realtime_interval_seconds"))
        cursor = load_115_life_cursor(int(acc.id)) or {}
        last_strm_ops = cursor.get("last_strm_ops") if isinstance(cursor.get("last_strm_ops"), dict) else {}
        cloud115_accounts.append(
            {
                "account_id": int(acc.id),
                "name": str(acc.name or f"115-{acc.id}"),
                "has_cookie": has_cookie,
                "life_realtime_enabled": rt_enabled,
                "life_realtime_interval_seconds": iv_sec,
                "life_delete_sync_strm": del_sync,
                "daemon_watched": int(acc.id) in watched_ids,
                "ready": bool(has_cookie and rt_enabled and del_sync),
                "last_removed_strm_count": int(last_strm_ops.get("removed") or 0),
                "last_updated_at": cursor.get("updated_at"),
            }
        )

    c115_total = len(cloud115_accounts)
    c115_ready = sum(1 for a in cloud115_accounts if a["ready"])
    if not strm_enabled:
        overall_ready = "off"
    elif (c115_total == 0 or c115_ready == c115_total) and strm_auto_refresh_media and media_servers_enabled > 0:
        overall_ready = "full"
    elif c115_ready > 0 or strm_auto_refresh_media:
        overall_ready = "partial"
    else:
        overall_ready = "off"

    return {
        "ok": True,
        "strm_enabled": strm_enabled,
        "strm_mode": strm_mode,
        "strm_auto_refresh_media": strm_auto_refresh_media,
        "media_servers_enabled_count": media_servers_enabled,
        "media_server_names": media_server_names,
        "file_manager_instant_sync": strm_enabled,
        "daemon_running": bool(daemon_stat.get("running")),
        "cloud115_total": c115_total,
        "cloud115_ready": c115_ready,
        "cloud115_accounts": cloud115_accounts,
        "other_drive_accounts_count": other_drive_count,
        "overall_ready": overall_ready,
        "capability_note": (
            "站内「文件管理 / 云盘回收站」删源对全部网盘 0 秒即时删除本地 .strm 与单版本空作品文件夹并局部刷新 Emby；"
            "在外部 115 App 删文件由生活事件实时守护（15–120 秒）自动同步清理；"
            "非 115 网盘在外部 App 删文件请配合定时增量同步或静态大库轻探针。"
        ),
    }


def quick_enable_strm_delete_sync(
    db: Session,
    *,
    enable_115_realtime: bool = True,
    enable_115_delete_sync: bool = True,
    interval_seconds: int = 30,
    enable_auto_refresh_media: bool = True,
    account_ids: list[int] | None = None,
    defer_wake: bool = False,
) -> dict[str, Any]:
    """一键配置「删源即时联动」：批量开启 115 生活事件实时守护 + 删除同步清理 STRM + Emby/Jellyfin 局部刷新。"""
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.services.dl302_settings import update_dl302_setting
    from app.services.drive_accounts import resolve_drive_account_config
    from app.services.lsdir_engine.life_115_daemon import (
        _has_real_115_web_cookie,
        life_115_realtime_daemon,
        parse_realtime_interval_seconds,
    )

    eff_interval = parse_realtime_interval_seconds(interval_seconds, default=30)
    scope_ids = {int(x) for x in (account_ids or []) if int(x) > 0}

    rows = list(
        db.scalars(
            select(DriveAccount).where(DriveAccount.enabled.is_(True), DriveAccount.drive_type == "115")
        ).all()
    )
    updated_accounts: list[str] = []
    skipped_no_cookie: list[str] = []
    for acc in rows:
        if scope_ids and int(acc.id) not in scope_ids:
            continue
        cfg = resolve_drive_account_config(acc)
        if not _has_real_115_web_cookie(cfg, acc.cookie):
            skipped_no_cookie.append(str(acc.name or f"115-{acc.id}"))
            continue
        cfg["life_realtime_enabled"] = bool(enable_115_realtime)
        cfg["life_delete_sync_strm"] = bool(enable_115_delete_sync)
        cfg["life_realtime_interval_seconds"] = eff_interval
        acc.config_json = json.dumps(cfg, ensure_ascii=False)
        updated_accounts.append(str(acc.name or f"115-{acc.id}"))

    update_dl302_setting(db, payload={"strm_auto_refresh_media": bool(enable_auto_refresh_media)})
    db.flush()

    # M-22: 精准清理变更账号适配器缓存；非 defer_wake 场景先 commit 落库再唤醒 115 实时守护防读到旧快照
    for acc_name in updated_accounts:
        try:
            AdapterFactory.clear_cache(drive_type="115", account_name=acc_name)
        except Exception as exc:
            logger.debug("clear adapter cache after quick enable skipped acc=%s err=%s", acc_name, exc)

    if not defer_wake:
        db.commit()
        try:
            life_115_realtime_daemon.notify_config_changed()
        except Exception as exc:
            logger.debug("wake 115 realtime daemon after quick enable skipped: %s", exc)

    status = get_strm_delete_sync_status(db)
    msg_parts: list[str] = []
    if updated_accounts:
        if enable_115_realtime and enable_115_delete_sync:
            msg_parts.append(f"已为 {len(updated_accounts)} 个 115 账号开启 {eff_interval}s 实时删源联动")
        else:
            msg_parts.append(f"已更新 {len(updated_accounts)} 个 115 账号删源联动开关")
    if enable_auto_refresh_media:
        msg_parts.append("已开启 Emby/Jellyfin 变动目录局部刷新")
    else:
        msg_parts.append("已关闭 Emby/Jellyfin 自动局部刷新")
    if skipped_no_cookie:
        msg_parts.append(f"跳过 {len(skipped_no_cookie)} 个未配网页 Cookie 的 115 账号")

    return {
        "ok": True,
        "updated_accounts": updated_accounts,
        "skipped_no_cookie": skipped_no_cookie,
        "message": "；".join(msg_parts) or "删源即时联动配置已更新",
        "status": status,
    }
