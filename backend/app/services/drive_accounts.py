from __future__ import annotations

from app.services.drive_account_writeback import (
    AuthCompletion, DriveAccountSnapshot, DriveAccountProbeOutcome, current_account, merge_refresh,
    _credentials_changed, _drive_secret_keys,
)
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.core.errors import ApiError, bad_request, conflict, forbidden, not_found
from app.db.session import SessionLocal, session_scope
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.adapters.drive_auth import DriveAuthRequired
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.adapter_credential_store import collect_account_refresh, credential_callback_generation
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_source import MonitorSource
from app.models.subscriptions import DoubanSubscription, MoviePilotSubscription
from app.models.task import Task
from app.services.routing_v2.lifecycle import track_account_changes, hard_state_changed
from app.services.drive_account_auth_sessions import create_auth_session
from app.services.drive_account_roles import demote_detached_sub_masters, extract_account_role_fields, prepare_atomic_master_promotion
from app.services.playback_sync import clear_account_error_cooldown_on_probe_ok
from app.services.openlist_drive_plugin import guard_openlist_account_payload, is_openlist_account_dormant, is_openlist_drive_plugin_active, validate_drive_type_for_write, validate_openlist_account_before_save, verify_openlist_probe_no_dav_loop

logger = logging.getLogger(__name__)

ACCOUNT_NAME_REFS: list[tuple[type, str, str]] = [
    (MonitorSource, "account_name", "监控源"),
    (Task, "account_name", "追剧任务"),
    (DoubanSubscription, "target_account_name", "豆瓣订阅"),
    (MoviePilotSubscription, "target_account_name", "MoviePilot 订阅"),
]


def account_sort_key(acc: Any) -> tuple[int, int, int]:
    """F-066: 统一账号排序键（priority 越小越优先，同优先级 default 优先，最后按 id 稳定序）。"""
    return (
        int(getattr(acc, "priority", 100) or 100),
        0 if bool(getattr(acc, "is_default", False)) else 1,
        int(getattr(acc, "id", 0) or 0),
    )


def _validate_priority(raw: Any, *, default: int = 100) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool):
        raise bad_request("DRIVE_ACCOUNT_PRIORITY_INVALID", "账号优先级必须为 1–999 的整数")
    try:
        val = int(raw)
    except Exception:
        raise bad_request("DRIVE_ACCOUNT_PRIORITY_INVALID", "账号优先级必须为 1–999 的整数")
    if val < 1 or val > 999:
        raise bad_request("DRIVE_ACCOUNT_PRIORITY_INVALID", "账号优先级范围必须为 1–999")
    return val


def count_account_references(db: Session, name: str, *, account_id: int | None = None) -> dict[str, int]:
    """R2-49 / v2.42.0: 统计全仓按名称或 ID 引用该网盘账号的配置数量（含监控整理任务与同步任务）。"""
    clean_name = str(name or "").strip()
    counts: dict[str, int] = {}
    if not clean_name:
        for _, _, label in ACCOUNT_NAME_REFS:
            counts[label] = 0
    else:
        for model, col, label in ACCOUNT_NAME_REFS:
            n = db.execute(select(func.count()).select_from(model).where(getattr(model, col) == clean_name)).scalar()
            counts[label] = int(n or 0)
        # 监控整理任务通过 MonitorSource.source_id 间接绑定账号
        from app.models.monitor_organize_task import MonitorOrganizeTask

        src_ids = list(
            db.execute(select(MonitorSource.id).where(MonitorSource.account_name == clean_name)).scalars().all()
        )
        if src_ids:
            mt_cnt = db.execute(
                select(func.count())
                .select_from(MonitorOrganizeTask)
                .where(MonitorOrganizeTask.source_id.in_(src_ids))
            ).scalar()
            counts["监控整理任务"] = int(mt_cnt or 0)
        else:
            counts["监控整理任务"] = 0

    if account_id is not None:
        from sqlalchemy import or_
        from app.models.sync_task import SyncTask

        st_cnt = db.execute(select(func.count()).select_from(SyncTask).where(or_(SyncTask.source_account_id == int(account_id), SyncTask.target_account_id == int(account_id)))).scalar()
        counts["云盘同步任务"] = int(st_cnt or 0)
        from app.services.drive_account_roles import list_bound_sub_players
        counts["绑定播放子号"] = len(list_bound_sub_players(db, int(account_id)))
    return counts


def _rename_account_references(db: Session, old_name: str, new_name: str) -> dict[str, int]:
    """R2-49: 同事务联动更新所有按名称引用该账号的配置表。"""
    moved: dict[str, int] = {}
    for model, col, label in ACCOUNT_NAME_REFS:
        res = db.execute(update(model).where(getattr(model, col) == old_name).values({col: new_name}))
        cnt = int(res.rowcount or 0)
        if cnt > 0:
            moved[label] = cnt

    # v2.40.0: 级联更新 Task.extra_json.preferred_accounts 中的账号名
    try:
        pref_updated = 0
        for t in db.execute(select(Task).where(Task.extra_json.is_not(None))).scalars().all():
            raw = str(t.extra_json or "").strip()
            if old_name not in raw:
                continue
            try:
                ex = json.loads(raw)
            except Exception as exc:
                logger.debug("cascade rename parse task extra_json skipped: %s", exc)
                continue
            if not isinstance(ex, dict) or not isinstance(ex.get("preferred_accounts"), list):
                continue
            new_list = [new_name if str(x or "").strip() == old_name else x for x in ex["preferred_accounts"]]
            if new_list != ex["preferred_accounts"]:
                ex["preferred_accounts"] = new_list
                t.extra_json = json.dumps(ex, ensure_ascii=False)
                pref_updated += 1
        if pref_updated > 0:
            moved["追剧多账号优先级"] = pref_updated
    except Exception as exc:
        logger.debug("cascade rename preferred_accounts skipped: %s", exc)
    return moved


def resolve_account_for_drive_type(db: Session, drive_type: str) -> DriveAccount | None:
    """F-066: 按 priority 升序、is_default 降序、id 升序选出该网盘类型最优先的可用账号。"""
    dt = str(drive_type or "").strip().lower()
    if not dt:
        return None
    rows = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.drive_type == dt, DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.priority.asc(), DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .all()
    )
    from app.services.drive_account_roles import get_account_role, is_non_ingest_role
    non_sub = [r for r in rows if not is_non_ingest_role(get_account_role(r))]
    pool = non_sub or rows
    active_rows = [r for r in pool if str(r.runtime_status or "").strip().lower() in ("", "active")]
    return active_rows[0] if active_rows else (pool[0] if pool else None)

BEIJING_TZ = ZoneInfo('Asia/Shanghai')


def utc_naive_now() -> datetime:
    """当前 UTC 时间（naive），供经 normalize_api_datetime 输出的时间字段写入。

    库内时间列的统一语义是「UTC naive」（与 server_default=func.now() 在 SQLite 下一致），
    normalize_api_datetime 也是按这个语义把 naive 值当 UTC 再转北京时间。
    若此处写 datetime.now()（本地 naive），会被误当成 UTC 而多加一个时区偏移（东八区 +8h）。
    SQLite 读回时会丢弃 tzinfo，因此不能靠写入 aware 时间规避。
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)

# 探测连续失败达到该次数才禁用账号
PROBE_FAIL_DISABLE_THRESHOLD = 3

# 可重试的网络/服务端抖动特征：这类失败不代表凭证失效，不应首次就把账号降级
TRANSIENT_PROBE_ERROR_PATTERNS = (
    "timeout",
    "timed out",
    "connection aborted",
    "connection reset",
    "connection refused",
    "connectionerror",
    "connectionreseterror",
    "max retries exceeded",
    "failed to establish a new connection",
    "temporary failure in name resolution",
    "name or service not known",
    "nodename nor servname",
    "remote end closed connection",
    "bad gateway",
    "service unavailable",
    "gateway time-out",
    "gateway timeout",
    "internal server error",
    "too many requests",
    "ssl",
    "proxyerror",
    "read timed out",
    "连接超时",
    "请求超时",
    "网络异常",
    "网络错误",
    "服务器错误",
    "稍后重试",
    "过于频繁",
    "请求频繁",
)

# 凭证失效特征：即使包含网络关键词也必须立即标记异常，避免遮蔽真实的登录失效
AUTH_PROBE_ERROR_PATTERNS = (
    "unauthenticated",
    "unauthorized",
    "forbidden",
    "invalid token",
    "token expired",
    "refreshtokenexpired",
    "accesstokeninvalid",
    "未登录",
    "登录已过期",
    "登录失效",
    "登录过期",
    "cookie失效",
    "cookie 失效",
    "cookie已过期",
    "认证失败",
    "重新登录",
    "密码错误",
    "账号或密码",
)


def is_transient_probe_error(exc: BaseException) -> bool:
    """判定探测异常是否属于可恢复的网络/服务端抖动。

    适配器常将底层错误包成 RuntimeError，因此同时看异常类型与文本特征；
    一旦命中凭证失效特征则不归为网络问题，以免真实登录失效被延迟发现。
    """
    text = f"{type(exc).__name__}: {exc}".lower()
    if any(token in text for token in AUTH_PROBE_ERROR_PATTERNS):
        return False
    try:
        import requests

        if isinstance(
            exc,
            (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.SSLError,
                requests.exceptions.ProxyError,
                requests.exceptions.ChunkedEncodingError,
            ),
        ):
            return True
        if isinstance(exc, requests.exceptions.HTTPError):
            status = int(getattr(getattr(exc, "response", None), "status_code", 0) or 0)
            if status in (408, 429) or 500 <= status <= 599:
                return True
    except Exception as exc:
        logger.debug("probe error status inspect skipped: %s", exc)
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    return any(token in text for token in TRANSIENT_PROBE_ERROR_PATTERNS)



def list_drive_accounts(db: Session) -> list[DriveAccount]:
    return (
        db.execute(
            select(DriveAccount).order_by(
                DriveAccount.priority.asc(),
                DriveAccount.is_default.desc(),
                DriveAccount.id.asc(),
            )
        )
        .scalars()
        .all()
    )


def get_drive_account(db: Session, account_id: int) -> DriveAccount:
    account = db.get(DriveAccount, account_id)
    if account is None:
        raise not_found('DRIVE_ACCOUNT_NOT_FOUND', '网盘账号不存在')
    return account


def drive_account_list_status(db, accounts):
    from app.services.drive_account_lsdir_cache import get_all_drive_accounts_lsdir_cache_stats_batch
    from app.services.routing_v2.authority import drive_account_runtime

    ids = [int(a.id) for a in accounts]
    return get_all_drive_accounts_lsdir_cache_stats_batch(db, ids), drive_account_runtime(db, ids)


def clear_drive_account_cooldown(db: Session, account_id: int):
    from app.services import core_client, playback_sync

    get_drive_account(db, account_id)
    if core_client.get_core_mode() == "external":
        return core_client.routing_rpc("POST", f"accounts/{account_id}/clear-cooldown")
    core_client.require_inprocess("解除播放冷却")
    playback_sync.clear_router_cooldown(db, account_id, clear_share=True)
    db.commit()
    return {"ok": True, "account_id": account_id, "cleared": True}


def _enforce_standard_single_account_per_drive(db: Session, drive_type: str) -> None:
    dt = str(drive_type or "").strip().lower()
    if not dt or dt == "openlist":
        return
    from app.services import pro_engine_bridge
    if pro_engine_bridge.is_pro_active():
        return
    existing = db.scalar(select(func.count(DriveAccount.id)).where(func.lower(DriveAccount.drive_type) == dt))
    if int(existing or 0) >= 1:
        raise forbidden(
            "LICENSE_PRO_REQUIRED",
            f"标准版每个网盘最多添加 1 个账号（当前已存在 {dt} 账号）；如需同网盘多账号分流与并发，请在『设置 → 授权与版本』激活 Pro 授权",
        )


def create_drive_account(db: Session, *, actor_user_id: int | None = None, **payload) -> DriveAccount:
    started = time.monotonic()
    validate_drive_type_for_write(payload['drive_type'], db)
    validate_openlist_account_before_save(payload['drive_type'], payload.get('config'), db=db)
    _enforce_standard_single_account_per_drive(db, payload['drive_type'])
    exists = db.execute(select(DriveAccount.id).where(DriveAccount.name == payload['name'])).first()
    if exists:
        raise bad_request('DRIVE_ACCOUNT_EXISTS', '网盘账号名称已存在')
    priority = _validate_priority(payload.get('priority'), default=100)
    track_account_changes(db)
    promoted: DriveAccount | None = None
    try:
        with db.begin_nested():
            raw_cfg, promoted = prepare_atomic_master_promotion(
                db, promote_master_account_id=payload.get('promote_master_account_id'),
                drive_type=payload['drive_type'], config=payload.get('config'),
            )
            config, cookie = _normalize_account_payload(payload['drive_type'], raw_cfg, payload.get('cookie'), db=db)
            account = DriveAccount(
                name=payload['name'], drive_type=payload['drive_type'], cookie=cookie,
                enabled=payload.get('enabled', True), is_default=payload.get('is_default', False),
                priority=priority, capacity_warning_threshold=payload.get('capacity_warning_threshold', 85),
            )
            account.config_json = json.dumps(config, ensure_ascii=False)
            db.add(account)
            db.flush()
    except BaseException:
        if promoted is not None:
            db.expire(promoted)
        raise
    if account.is_default:
        _apply_default(db, account)
    _write_drive_account_oplog(
        db, action="create", started=started, actor_user_id=actor_user_id, status="success",
        account_id=int(account.id), account_name=account.name,
        drive_type=account.drive_type, stage="create", config=config,
        extra={"enabled": bool(account.enabled), "is_default": bool(account.is_default), "priority": priority},
    )
    return account


def update_drive_account(db: Session, account_id: int, *, actor_user_id: int | None = None,
                         credentials_before_auth: dict | None = None, **payload) -> DriveAccount:
    started = time.monotonic()
    account = get_drive_account(db, account_id)
    if str(account.drive_type or "").strip().lower() == "openlist":
        validate_drive_type_for_write("openlist", db)
        if 'config' in payload or 'cookie' in payload:
            validate_openlist_account_before_save("openlist", payload.get('config'), existing_config=AdapterRegistry.parse_config_json("openlist", account.config_json, account.cookie), db=db)
    track_account_changes(db)
    if 'config' in payload or 'cookie' in payload:
        from app.services.token_refresh_guard import lock_credential_account

        account = lock_credential_account(db, account_id)
        if account is None:
            raise not_found('DRIVE_ACCOUNT_NOT_FOUND', '网盘账号不存在')
    old_name = str(account.name or "")
    new_name = str(payload.get("name") or "").strip() if payload.get("name") is not None else old_name
    if new_name and new_name != old_name:
        dup = db.execute(
            select(DriveAccount.id).where(DriveAccount.name == new_name, DriveAccount.id != account.id)
        ).first()
        if dup:
            raise bad_request('DRIVE_ACCOUNT_EXISTS', '网盘账号名称已存在')
    if "priority" in payload and payload["priority"] is not None:
        payload["priority"] = _validate_priority(payload["priority"], default=int(getattr(account, "priority", 100) or 100))
    toggled = payload.get("enabled") is not None and account.enabled != payload["enabled"]
    toggled |= payload.get("runtime_status") is not None and hard_state_changed(account, payload["runtime_status"])
    for key, value in payload.items():
        if key in {'cookie', 'config', 'credential_epoch'}:
            continue
        if value is not None:
            setattr(account, key, value)
    if 'config' in payload or 'cookie' in payload:
        old_cfg = resolve_drive_account_config(account)
        prior_credentials = old_cfg if credentials_before_auth is None else credentials_before_auth
        with db.begin_nested():
            config, cookie = _normalize_account_payload(account.drive_type, payload.get('config'), payload.get('cookie'), current_config_json=account.config_json, current_cookie=account.cookie, db=db, account_id=int(account.id))
            creds_changed = _credentials_changed(account.drive_type, prior_credentials, config)
            if toggled or creds_changed:
                account.bump_credential_epoch()
            if creds_changed:
                from app.services.token_refresh_guard import reset_replaced_credentials

                reset_replaced_credentials(db, account, prior_credentials, config)
            account.config_json, account.cookie = json.dumps(config, ensure_ascii=False), cookie
            demote_detached_sub_masters(db, old_cfg, config)
            db.flush()
    elif toggled:
        account.bump_credential_epoch()
    refs_updated: dict[str, int] = {}
    extra: dict[str, Any] = {"changed_fields": sorted(k for k, v in payload.items() if v is not None)}
    if new_name and new_name != old_name:
        refs_updated = _rename_account_references(db, old_name, new_name)
        extra.update(before=old_name, after=new_name, refs=refs_updated)
    setattr(account, "_refs_updated", refs_updated)
    db.flush()
    if payload.get("is_default"):
        _apply_default(db, account)
        extra["is_default"] = True
    _write_drive_account_oplog(
        db, action="update", status="success", stage="update",
        account_id=int(account.id), account_name=account.name, drive_type=account.drive_type,
        config=resolve_drive_account_config(account),
        extra=extra, started=started, actor_user_id=actor_user_id,
    )
    return account


def set_drive_account_enabled(db: Session, account_id: int, enabled: bool) -> DriveAccount:
    account = get_drive_account(db, account_id)
    track_account_changes(db)
    if account.enabled != enabled:
        account.bump_credential_epoch()
        account.enabled = enabled
    _write_drive_account_oplog(
        db, action="set_status", status="success", stage="status",
        account_id=int(account.id), account_name=account.name, drive_type=account.drive_type,
        extra={"enabled": bool(enabled), "label": "启用账号" if enabled else "禁用账号"},
    )
    return account


def _apply_default(db: Session, account: DriveAccount) -> None:
    for item in db.scalars(select(DriveAccount).where(DriveAccount.drive_type == account.drive_type)):
        item.is_default = item.id == account.id


def set_default_drive_account(db: Session, account_id: int) -> DriveAccount:
    account = get_drive_account(db, account_id)
    _apply_default(db, account)
    _write_drive_account_oplog(
        db, action="set_default", status="success", stage="default",
        account_id=int(account.id), account_name=account.name, drive_type=account.drive_type,
        extra={"drive_type": account.drive_type},
    )
    return account


def delete_drive_account(
    db: Session, account_id: int, *, force: bool = False, demote_sub_players: bool = False,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    """R2-49 / v2.42.0 / v3.1.0: 删除账号前检查全表引用与绑定子号；force=True 时级联停用关联任务并降级子号。"""
    started = time.monotonic()
    from sqlalchemy import or_
    from app.models.drive_account_token_lock import DriveAccountTokenLock
    from app.models.monitor_organize_task import MonitorOrganizeTask
    from app.models.strm_sync_state import StrmSyncState
    from app.models.sync_task import SyncTask
    from app.services.drive_account_roles import guard_delete_master_account

    track_account_changes(db)
    account = get_drive_account(db, account_id)
    demoted_sub_players = guard_delete_master_account(db, account, force=force, demote_sub_players=demote_sub_players)
    refs = count_account_references(db, account.name, account_id=int(account.id))
    non_sub_refs = {k: v for k, v in refs.items() if k != "绑定播放子号"}
    total_refs = sum(non_sub_refs.values())
    if total_refs > 0 and not force:
        non_zero = {k: v for k, v in non_sub_refs.items() if v > 0}
        raise conflict("DRIVE_ACCOUNT_IN_USE", f"账号「{account.name}」仍被 {total_refs} 处配置引用，请先解除引用或勾选强制停用后删除", detail=json.dumps(non_zero, ensure_ascii=False))
    disabled: dict[str, int] = {}
    if force and total_refs > 0:
        for model, col, label in ACCOUNT_NAME_REFS:
            if hasattr(model, "enabled"):
                res = db.execute(
                    update(model)
                    .where(getattr(model, col) == account.name, model.enabled.is_(True))
                    .values(enabled=False)
                )
                cnt = int(res.rowcount or 0)
                if cnt > 0:
                    disabled[label] = cnt
        # 级联停用绑定到该账号监控源的监控整理任务
        src_ids = list(
            db.execute(select(MonitorSource.id).where(MonitorSource.account_name == account.name)).scalars().all()
        )
        if src_ids:
            mt_res = db.execute(
                update(MonitorOrganizeTask)
                .where(MonitorOrganizeTask.source_id.in_(src_ids), MonitorOrganizeTask.enabled.is_(True))
                .values(enabled=False)
            )
            mt_cnt = int(mt_res.rowcount or 0)
            if mt_cnt > 0:
                disabled["监控整理任务"] = mt_cnt
        # 级联停用绑定该账号 ID 的云盘同步任务
        st_res = db.execute(
            update(SyncTask)
            .where(
                or_(SyncTask.source_account_id == int(account_id), SyncTask.target_account_id == int(account_id)),
                SyncTask.enabled.is_(True),
            )
            .values(enabled=False)
        )
        st_cnt = int(st_res.rowcount or 0)
        if st_cnt > 0:
            disabled["云盘同步任务"] = st_cnt

    # 清理该账号独占的运行态表（lsdir 缓存 / STRM 同步水位 / Token 锁 / 统一副本账本）
    db.execute(delete(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == account_id))
    db.execute(delete(StrmSyncState).where(StrmSyncState.account_id == account_id))
    db.execute(delete(DriveAccountTokenLock).where(DriveAccountTokenLock.account_id == account_id))
    import importlib.util as _importlib_util

    if _importlib_util.find_spec("app.models.media_replica") is not None:
        from app.models.media_replica import MediaReplica

        db.execute(
            delete(MediaReplica).where(
                or_(
                    MediaReplica.origin_account_id == int(account_id),
                    MediaReplica.replica_account_id == int(account_id),
                )
            )
        )
    acc_id_int, acc_name_str, acc_drive_str = int(account.id), str(account.name or ""), str(account.drive_type or "")
    old_del_cfg = resolve_drive_account_config(account)
    account.bump_credential_epoch()
    db.delete(account)
    demote_detached_sub_masters(db, old_del_cfg, None, exclude_sub_account_id=acc_id_int)
    from app.services import core_client

    core_client.run_after_commit(
        db,
        lambda aid=acc_id_int, aname=acc_name_str, adrive=acc_drive_str: core_client.notify_cas_account_deleted(
            aid,
            account_name=aname,
            drive_type=adrive,
        ),
    )
    _write_drive_account_oplog(
        db, action="delete", status="success", account_id=acc_id_int, account_name=acc_name_str,
        drive_type=acc_drive_str, stage="delete", started=started, actor_user_id=actor_user_id,
        extra={"force": bool(force), "demote_sub_players": bool(demote_sub_players),
               "refs": refs, "disabled": disabled, "disabled_refs": disabled},
    )
    return {"ok": True, "refs": refs, "disabled": disabled, "demoted_sub_players": demoted_sub_players}


def probe_drive_account(db: Session, account_id: int, *, initiator_user_id: int | str | None = None) -> DriveAccount:
    _rollback_clean_session_transaction(db)
    with SessionLocal() as rdb:
        snapshot = _load_drive_account_snapshot(rdb, account_id)
    if is_openlist_account_dormant(snapshot.drive_type): return get_drive_account(db, account_id)
    runtime_config = AdapterRegistry.parse_config_json(snapshot.drive_type, snapshot.config_json, snapshot.cookie)
    # The adapter commits rotations under its token lease. A later profile response
    # must never replay those values after another worker has rotated them again.
    outcome = (_probe_drive_account_snapshot(snapshot) if initiator_user_id is None else
               _probe_drive_account_snapshot(snapshot, initiator_user_id=initiator_user_id))
    with SessionLocal() as wdb:
        account = current_account(wdb, snapshot)
        if account is None:
            logger.info("Discarded superseded probe account=%s", account_id)
            db.expire_all()
            return get_drive_account(db, account_id)
        was_enabled = bool(account.enabled)
        if (was_enabled and not outcome.enabled) or hard_state_changed(account, outcome.runtime_status):
            track_account_changes(wdb)
            account.bump_credential_epoch()
        _apply_probe_outcome(account, outcome, db=wdb)
        probe_ok = account.runtime_status == "active" and account.probe_fail_count == 0
        needs_login = account.runtime_status == "reauth_required"
        _write_drive_account_oplog(
            wdb, action="probe", status="success" if probe_ok else "failed",
            account_id=snapshot.id, account_name=snapshot.name, drive_type=snapshot.drive_type, stage="probe",
            trigger="api", error_class="" if probe_ok else "ProbeFailed",
            error_message=account.last_error, config=runtime_config,
            summary_override=f"{snapshot.name} 仍需重新登录" if needs_login else None,
            extra={"runtime_status": account.runtime_status, "probe_fail_count": account.probe_fail_count},
        )
        # U.4: 连续探测失败触发自动禁用时，落一条明确的 auto_disable 运行日志
        if was_enabled and not bool(outcome.enabled):
            _write_drive_account_oplog(
                wdb, action="auto_disable", status="failed", account_id=snapshot.id, account_name=snapshot.name,
                drive_type=snapshot.drive_type, stage="probe", trigger="auto", error_class="AutoDisabled",
                error_message=f"连续探测失败 {outcome.probe_fail_count} 次，账号已自动禁用：{outcome.last_error or '驱动初始化失败'}",
                config=runtime_config, extra={"probe_fail_count": outcome.probe_fail_count},
            )
        wdb.commit()
    if probe_ok:
        clear_account_error_cooldown_on_probe_ok(account_id=snapshot.id, drive_type=snapshot.drive_type, account_name=snapshot.name)
    db.expire_all()
    return get_drive_account(db, account_id)


def _unsupported_signin_message(drive_type: str | None) -> str:
    meta = AdapterRegistry.get_drive_type_meta(str(drive_type or "").strip().lower())
    drive_label = str(meta.get("drive_name") or drive_type or "该网盘").strip()
    return (
        f"当前网盘（{drive_label}）不支持签到；"
        "仅天翼云盘、移动云盘、百度网盘、夸克网盘（需手机 App 参数）支持签到"
    )


def sign_in_drive_account(db: Session, account_id: int, *, trigger: str = "api") -> dict[str, Any]:
    with SessionLocal() as rdb:
        snapshot = _load_drive_account_snapshot(rdb, account_id)
    if not AdapterFactory.supports_sign_in(snapshot.drive_type):
        raise bad_request("DRIVE_SIGNIN_UNSUPPORTED", _unsupported_signin_message(snapshot.drive_type))
    auth = AuthCompletion(snapshot)
    runtime_config = dict(auth.credentials_before_auth)
    runtime_cookie = AdapterRegistry.serialize_config(snapshot.drive_type, runtime_config)

    def _log_signin(status: str, message: str, *, error_class: str = "", extra: dict[str, Any] | None = None) -> None:
        status_label = "成功" if status == "success" else ("已跳过" if status == "skipped" else "失败")
        with SessionLocal() as ldb:
            _write_drive_account_oplog(
                ldb, action="sign_in", status=status, account_id=snapshot.id, account_name=snapshot.name,
                drive_type=snapshot.drive_type, stage="sign_in", trigger=trigger, error_class=error_class,
                error_message=message if status != "success" else None,
                summary_override=f"[{snapshot.drive_type}] {snapshot.name} 签到{status_label}：{message[:160]}",
                config=runtime_config, extra=extra,
            )
            ldb.commit()

    def _flush_signin_refresh(extra_snapshot: dict[str, Any] | None = None) -> None:
        merged_snap = {**(extra_snapshot or {}), **refreshed}
        if not merged_snap:
            return
        with SessionLocal() as wdb:
            acc_row = current_account(wdb, snapshot)
            if acc_row is not None and auth.matches(acc_row):
                merge_refresh(wdb, acc_row, merged_snap)
                wdb.commit()
        db.expire_all()

    with auth.callbacks(), collect_account_refresh(snapshot.drive_type, snapshot.name) as refreshed:
        adapter = AdapterFactory.create_adapter(snapshot.drive_type, runtime_cookie, config=runtime_config,
                                                account_name=snapshot.name, generation=(snapshot.id, snapshot.credential_epoch))
        if adapter is None:
            _flush_signin_refresh()
            _log_signin("failed", "驱动实例创建失败", error_class="AdapterCreateFailed")
            raise bad_request("DRIVE_SIGNIN_FAILED", "驱动实例创建失败")
        try:
            result = adapter.sign_in()
        except Exception as exc:
            _flush_signin_refresh()
            _log_signin("failed", str(exc) or "签到调用异常", error_class=type(exc).__name__)
            raise bad_request("DRIVE_SIGNIN_FAILED", f"签到异常：{exc}") from exc
    if not isinstance(result, dict) or not result.get("supported"):
        _flush_signin_refresh()
        _log_signin("skipped", "该网盘暂不支持签到", error_class="Unsupported")
        raise bad_request("DRIVE_SIGNIN_UNSUPPORTED", "该网盘暂不支持签到")
    if not result.get("ok", True):
        _flush_signin_refresh()
        err_msg = str(result.get("message") or "签到失败")
        _log_signin("failed", err_msg, error_class="SignInFailed", extra={"reward": result.get("reward"), "raw_summary": (result.get("raw") or {}).get("summary_message") if isinstance(result.get("raw"), dict) else None})
        raise bad_request("DRIVE_SIGNIN_FAILED", err_msg, detail=str(result.get("reward") or err_msg))
    _flush_signin_refresh(adapter.export_runtime_config() or {})
    raw_summary = (result.get("raw") or {}).get("summary_message") if isinstance(result.get("raw"), dict) else None
    ok_msg = str(raw_summary or result.get("message") or "签到成功")
    _log_signin("success", ok_msg, extra={"reward": result.get("reward"), "message": result.get("message")})
    return result


def list_cloud189_families(db: Session, account_id: int) -> list[dict[str, Any]]:
    """使用 Python 原生 Cloud189Adapter.list_families() 获取天翼云盘家庭云列表。"""
    account = get_drive_account(db, account_id)
    if str(getattr(account, "drive_type", "") or "").strip().lower() != "cloud189":
        raise bad_request("DRIVE_TYPE_INVALID", "仅天翼云盘账号支持获取家庭云列表")
    try:
        cfg = resolve_drive_account_config(account)
        cookie_str = AdapterRegistry.serialize_config(account.drive_type, cfg)
        adapter = AdapterFactory.create_adapter("cloud189", cookie=cookie_str, config=cfg, account_name=account.name)
        if adapter is not None and hasattr(adapter, "list_families"):
            return adapter.list_families()
        raise RuntimeError("cloud189 adapter missing list_families")
    except ApiError:
        raise
    except Exception as exc:
        raise bad_request("CLOUD189_FAMILY_LIST_FAILED", f"获取家庭云列表失败: {exc}")


def _rollback_clean_session_transaction(db: Session) -> None:
    try:
        if db.new or db.dirty or db.deleted:
            return
        if db.in_transaction():
            db.rollback()
    except Exception as exc:
        logger.debug("safe rollback skipped: %s", exc)
        return


def supported_drive_types() -> list[dict[str, str]]:
    return AdapterRegistry.supported_drive_types(include_openlist_plugin=is_openlist_drive_plugin_active())


def resolve_drive_account_config(account: DriveAccount) -> dict:
    return AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)


def resolve_drive_account_profile(account: DriveAccount) -> dict[str, Any]:
    from app.services.seeding_guardrails import capacity_profile
    return capacity_profile(account.profile_json)


def merge_runtime_account_config(account: DriveAccount, runtime_config: dict[str, Any] | None) -> dict[str, Any]:
    return merge_runtime_account_config_values(account.drive_type, account.config_json, account.cookie, runtime_config)


def extract_capacity_metrics(profile: dict[str, Any]) -> tuple[int | None, int | None, float | None]:
    used_value = profile.get('used_space')
    total_value = profile.get('total_space')
    try:
        used_space = int(used_value) if used_value is not None else None
    except (TypeError, ValueError):
        used_space = None
    try:
        total_space = int(total_value) if total_value is not None else None
    except (TypeError, ValueError):
        total_space = None

    usage_ratio: float | None = None
    if used_space is not None and total_space and total_space > 0:
        usage_ratio = round(used_space / total_space, 4)
    return used_space, total_space, usage_ratio


_DRIVE_ACTION_LABELS: dict[str, str] = {
    "probe": "连通探测",
    "sign_in": "账号签到",
    "create": "新增账号",
    "update": "更新配置",
    "set_status": "启停状态",
    "set_default": "设为默认",
    "delete": "删除账号",
    "auto_disable": "连续失败自动禁用",
    "refresh_cache": "目录缓存刷新",
    "dl2_cooldown": "302 播放冷却",
}


def _write_drive_account_oplog(
    db: Session,
    *,
    action: str,
    status: str,
    account_id: int | None = None,
    account_name: str | None = None,
    drive_type: str | None = None,
    stage: str = "init",
    trigger: str = "api",
    error_class: str | None = None,
    error_message: str | None = None,
    summary_override: str | None = None,
    config: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
    started: float | None = None,
    actor_user_id: int | None = None,
) -> None:
    """F-063: 统一写入脱敏的 drive_account 运行日志，成功与失败均留痕。"""
    try:
        from app.core.net_safety import scrub_account_log_detail, scrub_sensitive_text
        from app.services import operation_logs

        secret_keys = _drive_secret_keys(str(drive_type or ""))
        cfg = config if isinstance(config, dict) else {}
        config_keys = sorted(str(k) for k in cfg.keys())
        cred_lens = {
            str(k): len(str(v or ""))
            for k, v in cfg.items()
            if (str(k) in secret_keys or any(t in str(k).lower() for t in ("cookie", "sson", "token", "password", "secret")))
            and str(v or "")
        }
        detail: dict[str, Any] = {
            "drive_type": str(drive_type or ""),
            "account_id": int(account_id) if account_id is not None else None,
            "account_name": str(account_name or ""),
            "stage": stage,
            "trigger": trigger,
            "error_class": str(error_class or ""),
            "error_message": scrub_sensitive_text(error_message, max_len=240),
            "config_keys": config_keys,
            "credential_lens": cred_lens,
        }
        if actor_user_id is not None:
            detail["actor_user_id"] = actor_user_id
        if extra:
            detail.update(extra)
        clean_detail = scrub_account_log_detail(detail)
        if summary_override:
            summary = scrub_sensitive_text(summary_override, max_len=500)
        else:
            act_label = _DRIVE_ACTION_LABELS.get(action, action)
            st_label = {"success": "成功", "failed": "失败", "skipped": "跳过"}.get(status, status)
            summary = f"[{drive_type or 'drive'}] {account_name or ('#' + str(account_id or 0))} {act_label}{st_label}"
            if extra and action == "set_status" and "label" in extra:
                summary = f"[{drive_type or 'drive'}] {account_name or ('#' + str(account_id or 0))} {extra['label']}"
            if error_message:
                summary = f"{summary}：{scrub_sensitive_text(error_message, max_len=160)}"
        operation_logs.write_operation_log(
            db,
            module="drive_account",
            action=action,
            status=status,
            trigger=trigger,
            target_type="drive_account",
            target_id=str(account_id or ""),
            target_name=str(account_name or drive_type or ""),
            summary=summary[:500],
            detail=clean_detail,
            duration_ms=int((time.monotonic() - started) * 1000) if started is not None else 0,
            error_message=scrub_sensitive_text(error_message, max_len=500) if status != "success" and error_message else None,
        )
    except Exception as exc:
        logger.debug("write drive_account oplog failed action=%s account_id=%s err=%s", action, account_id, exc)


def write_drive_account_log(
    *,
    action: str,
    status: str,
    account_id: int | None = None,
    account_name: str | None = None,
    drive_type: str | None = None,
    stage: str = "runtime",
    trigger: str = "api",
    error_class: str | None = None,
    error_message: str | None = None,
    summary_override: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """独立短会话写入一条脱敏网盘账号日志，供缓存刷新/302 冷却等异步流程调用。"""
    try:
        with session_scope(writer_module="drive_account", writer_action=action) as ldb:
            _write_drive_account_oplog(
                ldb,
                action=action,
                status=status,
                account_id=account_id,
                account_name=account_name,
                drive_type=drive_type,
                stage=stage,
                trigger=trigger,
                error_class=error_class,
                error_message=error_message,
                summary_override=summary_override,
                extra=extra,
            )
    except Exception as exc:
        logger.debug("write_drive_account_log failed action=%s err=%s", action, exc)


def mask_drive_account_config(drive_type: str, config: dict[str, Any] | None) -> dict[str, Any]:
    from app.core.net_safety import mask_dict_secrets

    return mask_dict_secrets(config or {}, explicit_secret_keys=_drive_secret_keys(drive_type))


def serialize_drive_account(account: DriveAccount, *, db: Session | None = None, runtime_map=None) -> dict[str, Any]:
    from app.services.seeding_guardrails import capacity_unknown
    from app.core.playback_contract import mask_proxy_url, normalize_account_proxy_url
    from app.services.account_selector import compute_free_ratio, get_account_runtime_state
    from app.services.playback_sync import playback_account_limits
    from app.services.routing_v2.authority import drive_account_runtime

    profile = resolve_drive_account_profile(account)
    used_space, total_space, usage_ratio = extract_capacity_metrics(profile)
    config = resolve_drive_account_config(account)
    rt_state = get_account_runtime_state(account.name)
    free_ratio = compute_free_ratio(used_space, total_space) if (used_space is not None and total_space and total_space > 0) else None

    account_group = str(config.get("account_group") or "").strip()[:48]
    raw_proxy = normalize_account_proxy_url(config.get("proxy_url"))
    if runtime_map is None:
        runtime_map = drive_account_runtime(db, [account.id])
    return {
        'id': account.id, 'name': account.name, 'drive_type': account.drive_type,
        **runtime_map.get(account.id, {}),
        'capacity_unknown': capacity_unknown(profile),
        'supports_sign_in': AdapterFactory.supports_sign_in(account.drive_type),
        'config': mask_drive_account_config(account.drive_type, config), 'profile': profile,
        'enabled': account.enabled, 'is_default': account.is_default,
        'priority': int(getattr(account, 'priority', 100) or 100),
        'capacity_warning_threshold': account.capacity_warning_threshold,
        'refs_updated': getattr(account, '_refs_updated', None) or None,
        'used_space': used_space, 'total_space': total_space, 'usage_ratio': usage_ratio, 'free_ratio': free_ratio,
        'inflight': int(rt_state.get('inflight') or 0), 'cooldown_until': rt_state.get('cooldown_until'),
        'consecutive_failures': int(rt_state.get('consecutive_failures') or 0),
        'runtime_status': account.runtime_status, 'probe_fail_count': int(getattr(account, "probe_fail_count", 0) or 0),
        'last_checked_at': normalize_api_datetime(account.last_checked_at), 'profile_updated_at': normalize_api_datetime(account.last_checked_at),
        'last_error': account.last_error, 'account_group': account_group,
        **playback_account_limits(config),
        'has_proxy': bool(raw_proxy), 'proxy_url_masked': mask_proxy_url(raw_proxy) if raw_proxy else "",
        **extract_account_role_fields(config),
        'created_at': normalize_api_datetime(account.created_at), 'updated_at': normalize_api_datetime(account.updated_at),
    }


def refresh_drive_account_profiles(db: Session, *, owner_user_id: int | str | None = None) -> list[DriveAccount]:
    with SessionLocal() as rdb:
        account_ids = list(rdb.scalars(select(DriveAccount.id).order_by(
            DriveAccount.priority.asc(), DriveAccount.is_default.desc(), DriveAccount.id.asc(),
        )))
    for account_id in account_ids:
        probe_drive_account(db, account_id, initiator_user_id=owner_user_id)
    db.expire_all()
    return list_drive_accounts(db)


_BULK_PROBE_LOCK = threading.Lock()
_BULK_PROBE_STATE: dict[str, Any] = {
    "running": False,
    "job_id": None,
    "total": 0,
    "done": 0,
    "ok": 0,
    "failed": 0,
    "current_account": "",
    "started_at": None,
    "finished_at": None,
    "message": "",
}


def get_bulk_drive_probe_status() -> dict[str, Any]:
    with _BULK_PROBE_LOCK:
        return dict(_BULK_PROBE_STATE)


def submit_bulk_drive_probe_job(account_ids: list[int] | None = None, *, owner_user_id: int | str | None = None) -> dict[str, Any]:
    """v2.54.0: 后台异步批量探测网盘账号健康度与容量，彻底消除 30-50 个账号同步刷新撞 504 超时。"""
    from app.services.background_jobs import background_job_manager

    with _BULK_PROBE_LOCK:
        if _BULK_PROBE_STATE["running"]:
            return {"ok": True, "already_running": True, **dict(_BULK_PROBE_STATE)}

    with SessionLocal() as rdb:
        stmt = select(DriveAccount.id, DriveAccount.name).order_by(
            DriveAccount.priority.asc(),
            DriveAccount.is_default.desc(),
            DriveAccount.id.asc(),
        )
        if account_ids:
            clean_ids = [int(i) for i in dict.fromkeys(account_ids) if int(i) > 0]
            stmt = stmt.where(DriveAccount.id.in_(clean_ids))
        targets = [(int(r[0]), str(r[1] or "")) for r in rdb.execute(stmt).all()]

    if not targets:
        return {
            "ok": True,
            "already_running": False,
            "running": False,
            "job_id": None,
            "total": 0,
            "done": 0,
            "ok_count": 0,
            "failed": 0,
            "message": "没有可探测的网盘账号",
        }

    started_iso = normalize_api_datetime(utc_naive_now())
    with _BULK_PROBE_LOCK:
        # B-04: 跨 DB 查库释放锁后必须二次判重，防并发 TOCTOU 竞态
        if _BULK_PROBE_STATE["running"]:
            return {"ok": True, "already_running": True, **dict(_BULK_PROBE_STATE)}
        _BULK_PROBE_STATE.update(
            {
                "running": True,
                "job_id": None,
                "total": len(targets),
                "done": 0,
                "ok": 0,
                "failed": 0,
                "current_account": targets[0][1],
                "started_at": started_iso,
                "finished_at": None,
                "message": f"正在异步探测 {len(targets)} 个网盘账号...",
            }
        )

    def _runner(job_ctx: Any) -> dict[str, Any]:
        ok_cnt = 0
        fail_cnt = 0
        summary = ""
        try:
            for idx, (aid, aname) in enumerate(targets, start=1):
                if getattr(job_ctx, "cancel_event", None) is not None and job_ctx.cancel_event.is_set():
                    break
                with _BULK_PROBE_LOCK:
                    _BULK_PROBE_STATE["current_account"] = aname or f"#{aid}"
                    _BULK_PROBE_STATE["message"] = f"正在探测 [{idx}/{len(targets)}] {aname or f'#{aid}'}"
                if hasattr(job_ctx, "update"):
                    job_ctx.update(stage="probing", done=idx, total=len(targets), message=f"探测 {aname}")
                try:
                    with SessionLocal() as pdb:
                        acc = probe_drive_account(pdb, aid, initiator_user_id=owner_user_id)
                        pdb.commit()
                        if str(getattr(acc, "runtime_status", "") or "").lower() == "active":
                            ok_cnt += 1
                        else:
                            fail_cnt += 1
                except Exception as exc:
                    fail_cnt += 1
                    logger.warning("bulk drive probe failed account_id=%s err=%s", aid, exc)
                with _BULK_PROBE_LOCK:
                    _BULK_PROBE_STATE["done"] = idx
                    _BULK_PROBE_STATE["ok"] = ok_cnt
                    _BULK_PROBE_STATE["failed"] = fail_cnt
            summary = f"批量探测完成：共 {len(targets)} 个账号，在线 {ok_cnt} 个，异常 {fail_cnt} 个"
            return {"ok": True, "total": len(targets), "ok_count": ok_cnt, "failed": fail_cnt, "message": summary}
        except Exception as exc:
            summary = f"批量探测异常中断：{str(exc)[:160]}"
            logger.warning("bulk drive probe runner crashed: %s", exc)
            raise
        finally:
            fin_iso = normalize_api_datetime(utc_naive_now())
            with _BULK_PROBE_LOCK:
                _BULK_PROBE_STATE.update(
                    {
                        "running": False,
                        "current_account": "",
                        "finished_at": fin_iso,
                        "message": summary or _BULK_PROBE_STATE.get("message") or "批量探测已结束",
                    }
                )

    try:
        handle = background_job_manager.submit(
            "drive_probe",
            _runner,
            name=f"批量探测 {len(targets)} 个网盘账号",
            dedup_key="bulk_drive_probe",
        )
    except Exception as exc:
        fin_iso = normalize_api_datetime(utc_naive_now())
        with _BULK_PROBE_LOCK:
            _BULK_PROBE_STATE.update(
                {
                    "running": False,
                    "job_id": None,
                    "current_account": "",
                    "finished_at": fin_iso,
                    "message": f"提交批量探测任务失败：{str(exc)[:160]}",
                }
            )
        raise

    job_id = handle.get("job_id") if isinstance(handle, dict) else getattr(handle, "job_id", None)
    with _BULK_PROBE_LOCK:
        _BULK_PROBE_STATE["job_id"] = job_id
        snap = dict(_BULK_PROBE_STATE)
    return {"ok": True, "already_running": False, **snap}


def batch_update_drive_accounts(
    db: Session, *, account_ids: list[int], action: str, priority: int | None = None,
    expected_revision: str | None = None, expected_policy_revision: int | None = None,
    dl2_weight: int | None = None, dl2_max_qps: float | None = None, dl2_daily_redirect_limit: int | None = None,
    account_group: str | None = None, proxy_url: str | None = None, clear_proxy: bool = False, force_delete: bool = False,
    account_role: str | None = None, master_account_id: int | None = None, master_playback_policy: str | None = None,
    offload_mode: str | None = None, replica_cache_dir: str | None = None, replica_quota_gb: int | None = None, storage_space: str | None = None,
) -> dict[str, Any]:
    """v2.54.0: 数十个网盘账号批量运维（批量启停 / 批量调权重限额分组与代理 / 批量删除）。"""
    from app.core.net_safety import validate_account_proxy_url

    act = str(action or "").strip().lower()
    if act not in {"enable", "disable", "update_routing", "delete"}:
        raise bad_request("VALIDATION_ERROR", f"不支持的批量操作类型：{action}")

    clean_ids = [int(i) for i in dict.fromkeys(account_ids) if int(i) > 0]
    updated_ids: list[int] = []
    skipped: list[dict[str, Any]] = []
    touched_accounts: list[tuple[int, str, str]] = []
    evict_accounts: list[dict[str, Any]] = []
    from app.services.drive_account_roles import apply_batch_role_updates, extract_account_role_fields

    norm_p = ""
    if act == "update_routing" and proxy_url is not None and str(proxy_url).strip():
        try:
            norm_p = validate_account_proxy_url(proxy_url, resolve_dns=True)
        except ValueError as exc:
            raise bad_request("VALIDATION_ERROR", f"独立出口代理地址不合法：{exc}") from exc

    if act == "update_routing":
        from app.services.routing_v2.workbench import lock_topology
        lock_topology(db, expected_revision, expected_policy_revision)
    track_account_changes(db)
    for aid in clean_ids:
        acc = db.get(DriveAccount, aid)
        if acc is None:
            skipped.append({"account_id": aid, "reason": "账号不存在"})
            continue
        dt = str(acc.drive_type or "")
        aname = str(acc.name or "")
        if act in {"enable", "disable"}:
            set_drive_account_enabled(db, aid, act == "enable")
            updated_ids.append(aid)
            touched_accounts.append((aid, dt, aname))
        elif act == "update_routing":
            cfg = resolve_drive_account_config(acc)
            old_cfg = dict(cfg)
            old_mid = extract_account_role_fields(cfg).get("master_account_id")
            if priority is not None:
                acc.priority = _validate_priority(priority, default=int(acc.priority or 100))
            if dl2_weight is not None:
                cfg["dl2_weight"] = max(0, min(100, int(dl2_weight)))
            if dl2_max_qps is not None:
                cfg["dl2_max_qps"] = round(max(0.0, min(50.0, float(dl2_max_qps))), 2)
            if dl2_daily_redirect_limit is not None:
                cfg["dl2_daily_redirect_limit"] = max(0, min(1_000_000, int(dl2_daily_redirect_limit)))
            if account_group is not None:
                cfg["account_group"] = str(account_group or "").strip()[:48]
            if clear_proxy:
                cfg.pop("proxy_url", None)
            elif proxy_url is not None and norm_p:
                cfg["proxy_url"] = norm_p
            apply_batch_role_updates(db, acc, cfg, account_role=account_role, master_account_id=master_account_id, master_playback_policy=master_playback_policy, offload_mode=offload_mode, replica_cache_dir=replica_cache_dir, replica_quota_gb=replica_quota_gb, storage_space=storage_space)
            new_mid = extract_account_role_fields(cfg).get("master_account_id")
            for mid in (old_mid, new_mid):
                if mid and int(mid) > 0:
                    evict_accounts.append({"account_id": int(mid), "drive_type": dt})
            acc.config_json = json.dumps(cfg, ensure_ascii=False)
            evict_accounts.extend({"account_id": int(did), "drive_type": dt} for did, _ in demote_detached_sub_masters(db, old_cfg, cfg))
            updated_ids.append(aid)
            touched_accounts.append((aid, dt, aname))
        elif act == "delete":
            from app.core.net_safety import mask_secrets, scrub_sensitive_text

            old_mid = extract_account_role_fields(resolve_drive_account_config(acc)).get("master_account_id")
            try:
                with db.begin_nested():
                    del_res = delete_drive_account(db, aid, force=force_delete)
                if old_mid and int(old_mid) > 0:
                    evict_accounts.append({"account_id": int(old_mid), "drive_type": dt})
                for dem in (del_res.get("demoted_sub_players") or []) if isinstance(del_res, dict) else []:
                    if isinstance(dem, dict) and int(dem.get("account_id") or 0) > 0:
                        evict_accounts.append({"account_id": int(dem["account_id"]), "drive_type": str(dem.get("drive_type") or dt), "account_name": str(dem.get("account_name") or "")})
                updated_ids.append(aid)
                touched_accounts.append((aid, dt, aname))
            except Exception as del_exc:
                safe_del_reason = mask_secrets(scrub_sensitive_text(str(del_exc), max_len=160)) or type(del_exc).__name__
                skipped.append({"account_id": aid, "name": aname, "reason": safe_del_reason})
    db.flush()
    return {
        "ok": True,
        "action": act,
        "updated_count": len(updated_ids),
        "updated_ids": updated_ids,
        "skipped": skipped,
        "touched_accounts": touched_accounts,
        "evict_accounts": evict_accounts,
    }


def batch_import_drive_accounts(
    db: Session,
    *,
    items: list[dict[str, Any]],
    skip_existing: bool = True,
) -> dict[str, Any]:
    """v2.54.0: 批量导入多个网盘账号（适合快速录入数十个 115 / 123 账号；M-25 支持顶层 cookie 合并、逐项保存点隔离与错误脱敏）。"""
    from app.core.net_safety import mask_secrets, scrub_sensitive_text, validate_account_proxy_url

    supported = set(AdapterFactory.get_supported_types())
    created_ids: list[int] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    track_account_changes(db)
    for idx, raw in enumerate(items, start=1):
        name = str(raw.get("name") or "").strip()
        dt = str(raw.get("drive_type") or "").strip()
        if not name or not dt:
            errors.append({"index": idx, "name": name, "reason": "名称或网盘类型为空"})
            continue
        if dt not in supported:
            errors.append({"index": idx, "name": name, "reason": f"不支持的网盘类型: {dt}"})
            continue
        exists = db.execute(select(DriveAccount.id).where(DriveAccount.name == name)).first()
        if exists:
            if skip_existing:
                skipped.append({"index": idx, "name": name, "reason": "同名账号已存在"})
            else:
                errors.append({"index": idx, "name": name, "reason": "同名账号已存在"})
            continue
        raw_cookie = str(raw.get("cookie") or "").strip()
        raw_cfg = raw.get("config")
        cfg: dict[str, Any] | None = dict(raw_cfg) if isinstance(raw_cfg, dict) and raw_cfg else None
        if raw_cookie and cfg is not None:
            # M-25 / P1-R11: 先反序列化顶层 cookie 再叠加 config，跳过 cfg 内空串 "cookie": "" 防止覆盖有效 cookie
            merged_from_cookie = AdapterRegistry.deserialize_cookie(dt, raw_cookie)
            for ck, cv in cfg.items():
                if ck == "cookie" and not str(cv or "").strip():
                    continue
                merged_from_cookie[ck] = cv
            cfg = merged_from_cookie
        if cfg and cfg.get("proxy_url"):
            try:
                cfg["proxy_url"] = validate_account_proxy_url(str(cfg.get("proxy_url")), resolve_dns=True)
            except ValueError as exc:
                safe_reason = mask_secrets(scrub_sensitive_text(str(exc), max_len=160))
                errors.append({"index": idx, "name": name, "reason": f"独立代理地址不合法：{safe_reason}"})
                continue
        try:
            with db.begin_nested():
                acc = create_drive_account(
                    db,
                    name=name,
                    drive_type=dt,
                    cookie=raw_cookie or None,
                    config=cfg,
                    enabled=bool(raw.get("enabled", True)),
                    is_default=False,
                    priority=int(raw.get("priority") or 100),
                    capacity_warning_threshold=int(raw.get("capacity_warning_threshold") or 85),
                )
            created_ids.append(int(acc.id))
        except Exception as exc:
            safe_err = mask_secrets(scrub_sensitive_text(str(exc), max_len=160))
            errors.append({"index": idx, "name": name, "reason": safe_err})
    db.flush()
    return {
        "ok": True,
        "created_count": len(created_ids),
        "created_ids": created_ids,
        "skipped": skipped,
        "errors": errors,
    }


def build_capacity_overview(db: Session) -> dict[str, Any]:
    accounts = [serialize_drive_account(item) for item in list_drive_accounts(db)]
    total_used_space = 0
    total_capacity = 0
    capacity_account_count = 0
    warning_accounts: list[dict[str, Any]] = []
    unsupported_accounts: list[dict[str, Any]] = []

    for item in accounts:
        usage_ratio = item['usage_ratio']
        total_space = item['total_space']
        used_space = item['used_space']
        threshold = item['capacity_warning_threshold']
        if used_space is not None and total_space is not None and total_space > 0:
            total_used_space += used_space
            total_capacity += total_space
            capacity_account_count += 1
            if usage_ratio is not None and usage_ratio >= threshold / 100:
                warning_accounts.append(item)
        else:
            unsupported_accounts.append(item)

    warning_accounts.sort(key=lambda item: (item['usage_ratio'] is None, -(item['usage_ratio'] or 0), item['name']))
    usage_ratio = round(total_used_space / total_capacity, 4) if total_capacity > 0 else None

    return {
        'summary': {
            'account_count': len(accounts),
            'enabled_account_count': sum(1 for item in accounts if item['enabled']),
            'capacity_account_count': capacity_account_count,
            'warning_account_count': len(warning_accounts),
            'total_used_space': total_used_space or None,
            'total_space': total_capacity or None,
            'usage_ratio': usage_ratio,
        },
        'accounts': accounts,
        'warning_accounts': warning_accounts,
        'unsupported_accounts': unsupported_accounts,
        'updated_at': max((item['profile_updated_at'] for item in accounts if item['profile_updated_at']), default=None),
    }


def _build_account_profile(adapter: Any, account: DriveAccount) -> dict[str, Any] | None:
    profile = adapter.get_account_config()
    if not isinstance(profile, dict):
        return None
    profile.setdefault('drive_type', account.drive_type)
    profile.setdefault('drive_name', account.drive_type)
    profile.setdefault('nickname', '')
    profile.setdefault('username', '')
    profile.setdefault('used_space', None)
    profile.setdefault('total_space', None)
    profile.setdefault('raw', None)
    return profile


def merge_runtime_account_config_values(
    drive_type: str,
    config_json: str | None,
    cookie: str | None,
    runtime_config: dict[str, Any] | None,
) -> dict[str, Any]:
    current = AdapterRegistry.parse_config_json(drive_type, config_json, cookie)
    merged = dict(current)
    if isinstance(runtime_config, dict):
        for key, value in runtime_config.items():
            if value is None and key in merged:
                continue
            if isinstance(value, str) and not value.strip() and isinstance(merged.get(key), str) and str(merged.get(key) or "").strip():
                continue
            merged[key] = value
    return AdapterRegistry.normalize_config(drive_type, merged)


def _load_drive_account_snapshot(db: Session, account_id: int) -> DriveAccountSnapshot:
    account = get_drive_account(db, account_id)
    return DriveAccountSnapshot(
        id=int(account.id),
        name=str(account.name or ""),
        drive_type=str(account.drive_type or ""),
        config_json=account.config_json,
        cookie=account.cookie,
        enabled=bool(account.enabled),
        runtime_status=account.runtime_status, updated_at=account.updated_at, last_checked_at=account.last_checked_at,
        probe_fail_count=int(getattr(account, "probe_fail_count", 0) or 0),
        credential_epoch=int(getattr(account, "credential_epoch", 0) or 0),
    )


def _probe_drive_account_snapshot(snapshot: DriveAccountSnapshot, *, initiator_user_id=None) -> DriveAccountProbeOutcome:
    from app.services.drive_account_runtime_context import (
        build_account_runtime_context,
        has_unsaved_credential_override,
        open_account_runtime_adapter,
    )

    ctx = build_account_runtime_context(
        snapshot.drive_type,
        account_id=snapshot.id,
        account_name=snapshot.name,
        existing_config_json=snapshot.config_json,
        existing_cookie=snapshot.cookie,
        is_ephemeral_draft=False,
    )
    runtime_config = ctx.runtime_config
    cookie_value = ctx.runtime_cookie if ctx.runtime_cookie else snapshot.cookie
    last_checked_at = utc_naive_now()
    adapter: Any = None
    ok = False
    runtime_status = "error"
    last_error: str | None = "驱动实例创建失败"
    raw_exc: Exception | None = None
    config_json_value = snapshot.config_json
    profile_json_value: str | None = None
    transient_failure = False

    with credential_callback_generation(snapshot), open_account_runtime_adapter(ctx, use_factory=True, close_on_exit=False) as adapter:
        if adapter is not None:
            try:
                ok = adapter.init()
                if ok and snapshot.drive_type == "openlist":
                    try: verify_openlist_probe_no_dav_loop(adapter, runtime_config)
                    except ApiError as loop_exc: ok, adapter.last_init_error = False, loop_exc.message
                runtime_status = "active" if ok else "inactive"
                adapter_err = str(getattr(adapter, "last_init_error", "") or "").strip()
                if adapter_err:
                    from app.core.net_safety import scrub_sensitive_text

                    adapter_err = scrub_sensitive_text(adapter_err, max_len=240)
                last_error = None if ok else (adapter_err or "驱动初始化失败")
                if ok:
                    config_snapshot = merge_runtime_account_config_values(
                        snapshot.drive_type,
                        snapshot.config_json,
                        snapshot.cookie,
                        adapter.export_runtime_config(),
                    )
                    if snapshot.drive_type == "cloud189":
                        refresh_token = str(config_snapshot.get("refresh_token") or config_snapshot.get("refreshToken") or "").strip()
                        if not refresh_token:
                            last_error = "dl302: 缺少 access_token/refresh_token，302/CAS 播放不可用，请重新登录"
                    config_snapshot, _ = sanitize_drive_config_legacy_secrets(
                        config_snapshot,
                        strip_password_when_token_present=True,
                    )
                    config_json_value = json.dumps(config_snapshot, ensure_ascii=False)
                    cookie_value = AdapterRegistry.serialize_config(snapshot.drive_type, config_snapshot)
                    profile = _build_account_profile(adapter, snapshot)
                    if profile is not None:
                        profile_json_value = json.dumps(profile, ensure_ascii=False)
            except DriveAuthRequired as exc:
                if not initiator_user_id:
                    raise ApiError(code="DRIVE_ACCOUNT_AUTH_REQUIRED", message="请登录后手动完成二次认证", http_status=409) from exc
                session = create_auth_session(
                    account_id=snapshot.id, initiator_user_id=initiator_user_id,
                    drive_type=snapshot.drive_type, method=exc.method,
                    adapter=exc.adapter or adapter, payload=exc.payload,
                )
                raise ApiError(
                    code="DRIVE_ACCOUNT_AUTH_REQUIRED",
                    message=exc.message or "需要二次认证",
                    http_status=409,
                    detail=json.dumps(
                        {
                            "account_id": snapshot.id,
                            "drive_type": snapshot.drive_type,
                            "method": exc.method,
                            "session_id": session.session_id,
                            "payload": exc.payload,
                        },
                        ensure_ascii=False,
                    ),
                )
            except Exception as exc:
                from app.core.net_safety import humanize_adapter_error

                raw_exc = exc
                ok = False
                runtime_status = "error"
                last_error = humanize_adapter_error(exc)
                transient_failure = is_transient_probe_error(exc)

    if ok:
        probe_fail_count = 0
        enabled = snapshot.enabled
    else:
        try:
            from app.core.net_safety import scrub_sensitive_text
            from app.extensions.runtime.drive_op import (
                DriveErrorKind,
                classify_drive_error,
                infer_adapter_channel,
            )
            from app.services.lsdir_engine.cliff_guard import record_and_alert_protocol_drift

            classified_probe = classify_drive_error(raw_exc or last_error or "", drive_type=snapshot.drive_type)
            if classified_probe.kind == DriveErrorKind.PROTOCOL_DRIFT:
                channel = infer_adapter_channel(adapter, runtime_config)
                health_key = str(getattr(adapter, "_rate_limit_key", "") or f"probe:{snapshot.id}:{snapshot.drive_type}")
                record_and_alert_protocol_drift(
                    account_key=health_key,
                    drive_type=snapshot.drive_type,
                    channel=channel,
                    account_name=snapshot.name,
                    path="/",
                    reason=f"probe:{scrub_sensitive_text(last_error or 'protocol_drift', max_len=200)}",
                )
        except Exception as drift_exc:
            logger.debug("probe protocol_drift hook skipped account_id=%s err=%s", snapshot.id, type(drift_exc).__name__)
        probe_fail_count = int(snapshot.probe_fail_count or 0) + 1
        enabled = snapshot.enabled and probe_fail_count < PROBE_FAIL_DISABLE_THRESHOLD
        # 网络/服务端抖动在未达禁用阈值前不降级状态：
        # runtime_status 非 active 会让账号在任务选号、资源搜索、lsdir 扫描等处被直接过滤，
        # 等同于首次报错就不可用，与「累计 3 次才禁用」的预期不一致。
        if transient_failure and probe_fail_count < PROBE_FAIL_DISABLE_THRESHOLD:
            runtime_status = str(snapshot.runtime_status or "") or runtime_status
            last_error = (
                f"网络或接口暂时异常（第 {probe_fail_count}/{PROBE_FAIL_DISABLE_THRESHOLD} 次，未禁用）：{last_error}"
            )

    from app.core.net_safety import scrub_sensitive_text
    from app.services.routing_v2.playback_errors import classify
    return DriveAccountProbeOutcome(
        reason_code="" if ok else classify(raw_exc or last_error),
        runtime_status=runtime_status,
        last_error=scrub_sensitive_text(last_error, max_len=240) if last_error else None,
        config_json=config_json_value,
        cookie=cookie_value,
        profile_json=profile_json_value,
        probe_fail_count=probe_fail_count,
        enabled=enabled,
        last_checked_at=last_checked_at,
    )


def _apply_probe_outcome(account: DriveAccount, outcome: DriveAccountProbeOutcome, *, db: Session | None = None) -> None:
    from app.services.token_refresh_guard import should_preserve_reauth_on_probe

    account.last_checked_at = outcome.last_checked_at
    preserve_reauth, reauth_reason = should_preserve_reauth_on_probe(account, db)
    account.runtime_status = "reauth_required" if preserve_reauth else outcome.runtime_status
    account.last_error = (reauth_reason or account.last_error) if preserve_reauth else outcome.last_error
    account.probe_fail_count = int(outcome.probe_fail_count or 0)
    if not outcome.enabled:
        account.enabled = False
    if outcome.profile_json is not None:
        account.profile_json = outcome.profile_json


def normalize_api_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(BEIJING_TZ)


_LEGACY_TOKEN_KEYS = ("ssoncookie", "cookie", "cookiejar", "refresh_token", "access_token", "SSON")
_LEGACY_PASSWORD_KEYS = ("password", "passWord", "passwd")


def sanitize_drive_config_legacy_secrets(
    config: dict[str, Any],
    *,
    strip_password_when_token_present: bool = True,
) -> tuple[dict[str, Any], list[str]]:
    """v2.19.0 凭据硬化（第 24 条）：清理 config_json 里的掩码残渣（如 xxxx****yyyy）以及拿到 token 后残留的明文 password。"""
    from app.core.net_safety import is_masked_secret_placeholder

    cleaned = dict(config or {})
    removed_fields: list[str] = []

    # 1. 清除任何形如 "e3ad****282f" 的脱敏掩码残渣
    for k in list(cleaned.keys()):
        val = cleaned.get(k)
        if isinstance(val, str) and val.strip() and is_masked_secret_placeholder(val):
            cleaned[k] = ""
            removed_fields.append(f"{k}(masked_residue)")

    # 2. 若已具备有效 token/cookie 且开启清理开关，清空残留明文 password
    if strip_password_when_token_present:
        has_live_token = any(
            isinstance(cleaned.get(tk), str) and bool(str(cleaned.get(tk) or "").strip())
            for tk in _LEGACY_TOKEN_KEYS
        )
        if has_live_token:
            for pk in _LEGACY_PASSWORD_KEYS:
                if pk in cleaned and str(cleaned.get(pk) or "").strip():
                    cleaned[pk] = ""
                    removed_fields.append(f"{pk}(legacy_plaintext)")

    return cleaned, removed_fields


def _normalize_account_payload(
    drive_type: str, config: dict | None, cookie: str | None, *,
    current_config_json: str | None = None, current_cookie: str | None = None,
    db: Session | None = None, account_id: int | None = None,
) -> tuple[dict, str]:
    from app.core.net_safety import is_masked_secret_placeholder, merge_preserved_secrets

    existing_config: dict[str, Any] = {}
    if current_config_json is not None or current_cookie is not None:
        existing_config = AdapterRegistry.parse_config_json(drive_type, current_config_json, current_cookie)
    config, existing_config = guard_openlist_account_payload(drive_type, config, existing_config)
    if config is not None:
        # R2-46: 真正按键合并——未提交的键一律从 existing_config 继承，显式传 "" 才清空，传 **** 保留原密文
        merged_incoming: dict[str, Any] = dict(existing_config) if existing_config else {}
        for k, v in config.items():
            merged_incoming[k] = v
        incoming = merge_preserved_secrets(merged_incoming, existing_config, explicit_secret_keys=_drive_secret_keys(drive_type))
        normalized_config = AdapterRegistry.normalize_config(drive_type, incoming)
    elif cookie is not None:
        if is_masked_secret_placeholder(cookie) and existing_config:
            normalized_config = existing_config
        else:
            normalized_config = AdapterRegistry.merge_cookie_into_existing(drive_type, cookie, existing_config, _drive_secret_keys(drive_type))
    elif current_config_json is not None or current_cookie is not None:
        normalized_config = existing_config
    else:
        raise bad_request('DRIVE_ACCOUNT_CONFIG_REQUIRED', '请填写网盘账号登录参数')
    normalized_config, _ = sanitize_drive_config_legacy_secrets(
        normalized_config,
        strip_password_when_token_present=False,
    )
    if "proxy_url" in normalized_config:
        raw_proxy = str(normalized_config.get("proxy_url") or "").strip()
        if not raw_proxy:
            normalized_config["proxy_url"] = ""
        else:
            from app.core.net_safety import validate_account_proxy_url

            try:
                normalized_config["proxy_url"] = validate_account_proxy_url(raw_proxy, resolve_dns=True)
            except ValueError as exc:
                raise bad_request("VALIDATION_ERROR", f"独立出口代理地址不合法：{exc}") from exc
    runtime_cookie = AdapterRegistry.serialize_config(drive_type, normalized_config)
    if not runtime_cookie.strip():
        raise bad_request('DRIVE_ACCOUNT_CONFIG_REQUIRED', '请填写网盘账号登录参数')
    # F-110 死线①：校验多同步根目录不得互相包含
    from app.services.dl302_settings import normalize_account_posix_paths, validate_non_overlapping_sync_roots

    for root_key in ("lsdir_cache_path", "strm_scan_path"):
        raw_roots = normalized_config.get(root_key)
        if raw_roots is None or raw_roots == "" or raw_roots == []:
            continue
        parsed_roots = normalize_account_posix_paths(raw_roots)
        try:
            validated_roots = validate_non_overlapping_sync_roots(parsed_roots)
        except ValueError as exc:
            raise bad_request("DRIVE_SYNC_ROOTS_OVERLAP", str(exc)) from exc
        # R2-158 写入侧：多根目录一律落成逗号分隔字符串（kv 型驱动会把 list 存成 Python repr）
        if not validated_roots:
            normalized_config[root_key] = ""
        elif len(validated_roots) == 1:
            normalized_config[root_key] = validated_roots[0]
        else:
            normalized_config[root_key] = ",".join(validated_roots)

    # v2.41.3: 网盘账号级「默认转存目录」与「默认媒体库根目录」（零 DB 迁移，存于 config_json）
    for dir_key, dir_label in (
        ("default_transfer_dir", "默认转存目录"),
        ("default_library_root", "默认媒体库根目录"),
    ):
        if dir_key not in normalized_config:
            continue
        raw_dir = str(normalized_config.get(dir_key) or "").strip()
        if not raw_dir:
            normalized_config[dir_key] = ""
            continue
        norm_dir = raw_dir.replace("\\", "/")
        if re.match(r"^[A-Za-z]:/", norm_dir):
            raise bad_request("VALIDATION_ERROR", f"{dir_label}应为网盘内路径（如 /转存目录），请勿填写本地盘符路径")
        while "//" in norm_dir:
            norm_dir = norm_dir.replace("//", "/")
        if not norm_dir.startswith("/"):
            norm_dir = "/" + norm_dir
        normalized_config[dir_key] = norm_dir.rstrip("/") or "/"

    # v2.45.8: 网盘账号级「本地 STRM 输出子目录」（可选相对路径，如 video 或 123/video，留空维持全局布局）
    if "strm_output_subdir" in normalized_config:
        from app.services.dl302_settings import validate_strm_output_subdir

        try:
            normalized_config["strm_output_subdir"] = validate_strm_output_subdir(normalized_config.get("strm_output_subdir"))
        except ValueError as exc:
            raise bad_request("VALIDATION_ERROR", str(exc)) from exc
    from app.services.drive_account_roles import normalize_and_validate_role_config
    normalize_and_validate_role_config(db, drive_type=drive_type, config=normalized_config, account_id=account_id)
    if drive_type == "115":
        from app.core.cloud115_identity import physical_115_fields
        fields = physical_115_fields(runtime_cookie, normalized_config)
        normalized_config["identity_key"] = fields["identity_key"]
    return normalized_config, runtime_cookie


from app.services.drive_account_runtime_context import PREVIEW_STRIP_PATH_KEYS as _RUNTIME_STRIP_PATH_KEYS

_PREVIEW_BROWSE_STRIP_PATH_KEYS = set(_RUNTIME_STRIP_PATH_KEYS)
_PREVIEW_BROWSE_MAX_ITEMS = 500
_PREVIEW_BROWSE_ACCOUNT_SENTINEL = "__preview_browse_ephemeral__"


def _close_ephemeral_adapter_sessions(adapter: Any) -> None:
    from app.extensions.adapters.adapter_factory import iter_adapter_sessions

    for sess_obj in iter_adapter_sessions(adapter):
        if hasattr(sess_obj, "close"):
            try:
                sess_obj.close()
            except Exception as exc:
                logger.debug("close ephemeral preview adapter session skipped: %s", exc)


def _strip_path_keys_from_config_json(raw_json: str | None) -> str | None:
    if raw_json is None:
        return None
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError) as exc:
        logger.debug("strip path keys ignore invalid existing_config_json: %s", exc)
        return raw_json
    if not isinstance(parsed, dict):
        return raw_json
    cleaned = {k: v for k, v in parsed.items() if str(k) not in _PREVIEW_BROWSE_STRIP_PATH_KEYS}
    return json.dumps(cleaned, ensure_ascii=False)


def _normalize_preview_cloud_path(raw_path: str | None) -> str:
    raw_text = str(raw_path or "")
    if re.search(r"[\x00-\x1f\x7f]", raw_text):
        raise bad_request("VALIDATION_ERROR", "目录路径不合法，不可包含控制字符")
    text = raw_text.strip().replace("\\", "/")
    if not text or text == "/":
        return "/"
    if re.match(r"^[A-Za-z]:", text):
        raise bad_request("VALIDATION_ERROR", "目录路径应为云盘内路径（如 /媒体库），请勿填写本地盘符路径")
    while "//" in text:
        text = text.replace("//", "/")
    if not text.startswith("/"):
        text = "/" + text
    parts = [seg for seg in text.split("/") if seg]
    if any(seg in (".", "..") for seg in parts):
        raise bad_request("VALIDATION_ERROR", "目录路径不合法，禁止包含 . 或 .. 相对段")
    return "/" + "/".join(parts) if parts else "/"


def _build_preview_breadcrumbs(norm_path: str) -> list[dict[str, str]]:
    out = [{"name": "根目录", "path": "/"}]
    if norm_path == "/":
        return out
    acc = ""
    for seg in [s for s in norm_path.split("/") if s]:
        acc += f"/{seg}"
        out.append({"name": seg, "path": acc})
    return out


def _extract_preview_lsdir_error(raw_resp: Any) -> str | None:
    if not isinstance(raw_resp, dict):
        return None
    code = raw_resp.get("code")
    status = raw_resp.get("status")
    msg = str(raw_resp.get("message") or raw_resp.get("msg") or raw_resp.get("error") or "").strip()
    if code is not None and code not in (0, "0", 200, "200"):
        return f"code={code} {msg}".strip()
    if status is not None and status not in (True, 200, "200", "ok"):
        return f"status={status} {msg}".strip()
    return None


def preview_browse_drive_account_dirs(
    *,
    drive_type: str,
    config: dict[str, Any] | None = None,
    cookie: str | None = None,
    account_id: int | None = None,
    path: str = "/",
) -> dict[str, Any]:
    """新建/编辑账号保存前，通过统一运行时上下文列一级云盘目录（草稿隔离凭据守卫，实号绝不阻断令牌旋转落库）。"""
    from app.core.net_safety import humanize_adapter_error, scrub_sensitive_text
    from app.extensions.runtime.drive_op import PRIORITY_INTERACTIVE, drive_op_priority
    from app.services.drive_account_runtime_context import (
        build_account_runtime_context,
        has_unsaved_credential_override,
        open_account_runtime_adapter,
    )
    from app.services.drive_browse import _bool_is_dir, _pick_fid, _pick_name
    from app.services.lsdir_engine.profiles import get_drive_scan_profile
    from app.services.monitor_organize import applier

    dt = str(drive_type or "").strip()
    validate_drive_type_for_write(dt)

    norm_path = _normalize_preview_cloud_path(path)

    existing_config_json: str | None = None
    existing_cookie: str | None = None
    existing_account_name: str | None = None
    if account_id is not None:
        with session_scope() as rdb:
            acc = rdb.get(DriveAccount, int(account_id))
            if acc is None:
                raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
            if str(acc.drive_type or "").strip() != dt:
                raise bad_request("DRIVE_TYPE_INVALID", "账号网盘类型与预览参数不一致")
            existing_config_json = _strip_path_keys_from_config_json(acc.config_json)
            existing_cookie = acc.cookie
            existing_account_name = str(acc.name or "").strip() or None

    # Phase 4-3 (A-06 / INV-41):
    # - 仅当未落库新建（account_id is None）或编辑态填写了新的未保存凭据草稿时才开启草稿守卫；
    # - 开启草稿守卫时绝不把已落库真实账号的 existing_config_json / existing_cookie 合并进守卫上下文，
    #   防止在 ephemeral_preview_credential_guard() 内消耗真实账号的单次 refresh_token。
    is_draft_preview = (account_id is None) or has_unsaved_credential_override(
        dt, config=config, cookie=cookie, existing_config_json=existing_config_json, existing_cookie=existing_cookie,
    )
    ctx = build_account_runtime_context(
        dt,
        config=config,
        cookie=cookie,
        account_id=(None if is_draft_preview else account_id),
        account_name=(None if is_draft_preview else existing_account_name),
        existing_config_json=(None if is_draft_preview else existing_config_json),
        existing_cookie=(None if is_draft_preview else existing_cookie),
        strip_path_keys=True,
        require_web_cookie_for_quark_uc=True,
        is_ephemeral_draft=is_draft_preview,
        normalize_payload_fn=_normalize_account_payload,
    )

    with open_account_runtime_adapter(ctx, use_factory=False, close_on_exit=True) as adapter:
        try:
            ok = adapter.init()
        except DriveAuthRequired as exc:
            safe_auth_msg = scrub_sensitive_text(
                exc.message or "当前登录凭据需要二次认证，完成后才可浏览目录",
                max_len=160,
            )
            raise bad_request("DRIVE_ACCOUNT_PROBE_FAILED", safe_auth_msg) from exc
        except ApiError:
            raise
        except Exception as exc:
            raise bad_request("DRIVE_ACCOUNT_PROBE_FAILED", f"网盘登录校验失败：{humanize_adapter_error(exc)}") from exc
        if not ok:
            raw_err_msg = str(getattr(adapter, "last_init_error", "") or "").strip() or "网盘登录校验失败，请检查 Cookie/凭据是否有效"
            raise bad_request("DRIVE_ACCOUNT_PROBE_FAILED", scrub_sensitive_text(raw_err_msg, max_len=160))

        prof = get_drive_scan_profile(dt)
        try:
            with drive_op_priority(PRIORITY_INTERACTIVE):
                if norm_path == "/":
                    dir_fid = prof.root_fid or "0"
                elif prof.dir_id_mode == "path":
                    dir_fid = norm_path
                else:
                    dir_fid = applier.resolve_fid_with_fallback(adapter, norm_path)
                if not dir_fid:
                    raise not_found("FILE_MANAGER_PATH_NOT_FOUND", f"云盘目录不存在：{norm_path}")
                raw_resp = adapter.ls_dir(dir_fid, max_items=_PREVIEW_BROWSE_MAX_ITEMS) or {}
        except ApiError:
            raise
        except Exception as exc:
            raise bad_request("DRIVE_ACCOUNT_PROBE_FAILED", f"读取云盘目录失败：{humanize_adapter_error(exc)}") from exc

        err_text = _extract_preview_lsdir_error(raw_resp)
        if err_text:
            if norm_path != "/" and (
                "code=-9" in err_text
                or "不存在" in err_text
                or "not found" in err_text.lower()
                or "not exist" in err_text.lower()
            ):
                raise not_found("FILE_MANAGER_PATH_NOT_FOUND", f"云盘目录不存在：{norm_path}")
            raise bad_request("DRIVE_ACCOUNT_PROBE_FAILED", f"读取云盘目录失败：{scrub_sensitive_text(err_text, max_len=160)}")

        raw_list = ((raw_resp.get("data") or {}).get("list") or []) if isinstance(raw_resp, dict) else []
        truncated = len(raw_list) >= _PREVIEW_BROWSE_MAX_ITEMS
        items: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        for entry in raw_list:
            if not isinstance(entry, dict) or not _bool_is_dir(entry):
                continue
            name = _pick_name(entry).strip().strip("/")
            if not name or name in (".", ".."):
                continue
            child_path = f"/{name}" if norm_path == "/" else f"{norm_path}/{name}"
            if child_path in seen_paths:
                continue
            seen_paths.add(child_path)
            items.append(
                {
                    "fid": _pick_fid(entry),
                    "name": name,
                    "path": child_path,
                    "is_dir": True,
                }
            )
        items.sort(key=lambda x: x["name"].lower())
        return {
            "path": norm_path,
            "breadcrumbs": _build_preview_breadcrumbs(norm_path),
            "items": items,
            "truncated": truncated,
        }


def log_drive_cache_refresh_result(
    account_id: int,
    result: dict[str, Any],
    *,
    source: str = "api",
    bind: Any = None,
) -> None:
    """P1: 在独立短事务中记录网盘目录缓存刷新日志（消除路由层裸 SessionLocal）。"""
    from app.db.session import session_scope

    try:
        with session_scope(bind=bind, auto_commit=False) as ldb:
            acc = ldb.get(DriveAccount, int(account_id))
            acc_name = str(acc.name) if acc is not None else f"#{account_id}"
            acc_type = str(acc.drive_type) if acc is not None else "drive"
        queued = bool(result.get("queued") or result.get("static_queued"))
        reason = str(result.get("reason") or result.get("static_skipped_reason") or "")
        write_drive_account_log(
            action="refresh_cache",
            status="success" if queued else "skipped",
            account_id=int(account_id),
            account_name=acc_name,
            drive_type=acc_type,
            stage="lsdir_cache",
            trigger=str(source or "api")[:32],
            summary_override=(
                f"[{acc_type}] {acc_name} 目录缓存刷新已入队（目录：{result.get('base_path') or '-'}）"
                if queued
                else f"[{acc_type}] {acc_name} 目录缓存刷新已跳过：{reason or '无需重建'}"
            ),
            extra={
                "source": source,
                "base_path": result.get("base_path"),
                "cleared": result.get("cleared"),
                "queued": result.get("queued"),
                "static_queued": result.get("static_queued"),
                "reason": reason,
            },
        )
    except Exception as exc:
        logger.debug("log lsdir cache rebuild skipped account_id=%s err=%s", account_id, exc)
