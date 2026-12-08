from __future__ import annotations
from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
import os
import threading
from typing import Any, Iterator

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.db.session import SessionLocal
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.services.drive_token_lock import acquire_token_lock_with_wait, release_token_lock


logger = logging.getLogger(__name__)

_persist_lock = threading.Lock()
_thread_state = threading.local()
_EPHEMERAL_PREVIEW_GUARD: ContextVar[bool] = ContextVar("ephemeral_preview_credential_guard", default=False)


@contextmanager
def ephemeral_preview_credential_guard() -> Iterator[None]:
    """在无落库预览（如 preview-browse）调用栈内彻底阻断一切适配器凭据落库与刷新锁回读。"""
    token = _EPHEMERAL_PREVIEW_GUARD.set(True)
    try:
        yield
    finally:
        _EPHEMERAL_PREVIEW_GUARD.reset(token)


def _held_refresh_account_ids() -> set[int]:
    held = getattr(_thread_state, "held_account_ids", None)
    if held is None:
        held = set()
        _thread_state.held_account_ids = held
    return held


def _merge_runtime_values(
    drive_type: str,
    config_json: str | None,
    cookie: str | None,
    runtime_config: dict[str, Any] | None,
) -> dict[str, Any]:

    current = AdapterRegistry.parse_config_json(drive_type, config_json, cookie)
    merged = dict(current)
    for key, value in (runtime_config or {}).items():
        if value is None and key in merged:
            continue
        if isinstance(value, str) and not value.strip() and isinstance(merged.get(key), str) and str(merged.get(key) or "").strip():
            continue
        merged[key] = value
    return AdapterRegistry.normalize_config(drive_type, merged)


def persist_adapter_runtime_config(
    drive_type: str,
    account_name: str | None,
    runtime_config: dict[str, Any] | str | None,
) -> bool:
    if _EPHEMERAL_PREVIEW_GUARD.get():
        return False
    dt = str(drive_type or "").strip()
    if not dt:
        return False
    if isinstance(runtime_config, str):
        payload = AdapterRegistry.deserialize_cookie(dt, runtime_config)
    elif isinstance(runtime_config, dict):
        payload = dict(runtime_config)
    else:
        return False
    if not payload:
        return False

    name = str(account_name or "").strip()
    if name.startswith("__preview_"):
        return False
    owner = f"cred:{os.getpid()}:{threading.get_ident()}"
    try:
        with _persist_lock, SessionLocal() as db:
            account = None
            if name:
                account = db.execute(
                    select(DriveAccount).where(DriveAccount.drive_type == dt, DriveAccount.name == name).limit(1)
                ).scalars().first()
                cand_count = 1 if account is not None else 0
            else:
                rows = db.execute(select(DriveAccount).where(DriveAccount.drive_type == dt).limit(2)).scalars().all()
                cand_count = len(rows)
                if cand_count == 1:
                    # 未提供账号名（如 cloud189 旧调用约定）时，仅在该类型只有一个账号时才可安全定位
                    account = rows[0]
            if account is None:
                logger.warning(
                    "[credential_store] 未定位到账号，跳过凭证落库 drive_type=%s account=%s candidates=%s",
                    dt,
                    name or "<空>",
                    cand_count,
                )
                return False

            already_held = int(account.id) in _held_refresh_account_ids()
            lock_acquired = False
            lock_table_available = True
            refresh_tok = str(payload.get("refresh_token") or payload.get("token") or "")[:255] or None
            if not already_held:
                try:
                    lock_acquired = acquire_token_lock_with_wait(
                        db,
                        account_id=int(account.id),
                        owner=owner,
                        refresh_token=refresh_tok,
                        ttl_seconds=20.0,
                        wait_seconds=2.0,
                    )
                    if lock_acquired:
                        db.commit()
                except OperationalError:
                    lock_table_available = False
                    db.rollback()
                except Exception as lock_exc:
                    lock_table_available = False
                    logger.debug("[credential_store] 令牌锁降级跳过 account_id=%s err=%s", account.id, lock_exc)

                if lock_table_available and not lock_acquired:
                    logger.warning(
                        "[credential_store] 账号令牌锁竞争超时，放弃本次覆盖落库 drive_type=%s account=%s",
                        dt,
                        account.name,
                    )
                    return False

            try:
                db.refresh(account)
                merged = _merge_runtime_values(dt, account.config_json, account.cookie, payload)
                account.config_json = json.dumps(merged, ensure_ascii=False)
                account.cookie = AdapterRegistry.serialize_config(dt, merged)
                db.commit()
                logger.info("[credential_store] 凭证已落库 drive_type=%s account=%s", dt, account.name)
                return True
            finally:
                if lock_acquired and not already_held:
                    try:
                        release_token_lock(db, account_id=int(account.id), owner=owner)
                        db.commit()
                    except Exception:
                        db.rollback()
    except Exception as exc:
        logger.warning(
            "[credential_store] 凭证落库失败 drive_type=%s account=%s err=%s",
            dt,
            name or "<空>",
            str(exc).strip() or type(exc).__name__,
        )
        return False


def make_config_saver(drive_type: str):
    def saver(value: dict[str, Any] | str, account_name: str | None = None) -> bool:
        return persist_adapter_runtime_config(drive_type, account_name, value)

    return saver


@contextmanager
def token_refresh_lock_context(
    drive_type: str,
    account_name: str | None = None,
    *,
    ttl_seconds: float = 30.0,
    wait_seconds: float = 5.0,
) -> Iterator[dict[str, Any] | None]:
    """v2.42.0 前置跨进程 OAuth 刷新锁（在发起上游刷新 HTTP 请求前加锁并回读最新 DB 凭据）。

    yield 值：
    - 若定位到账号且读取成功，返回当前 DB 最新解析后的 config dict（供适配器双检是否已被其他 worker 刷新）；
    - 若数据库不可用或未定位到账号，降级 yield None（不阻塞单测或离线场景）。
    """
    if _EPHEMERAL_PREVIEW_GUARD.get():
        yield None
        return
    dt = str(drive_type or "").strip()
    name = str(account_name or "").strip()
    if not dt or name.startswith("__preview_"):
        yield None
        return

    owner = f"refresh:{os.getpid()}:{threading.get_ident()}"
    account_id: int | None = None
    lock_acquired = False
    lock_table_available = True
    latest_cfg: dict[str, Any] | None = None

    try:
        with SessionLocal() as db:
            account = None
            if name:
                account = db.execute(
                    select(DriveAccount).where(DriveAccount.drive_type == dt, DriveAccount.name == name).limit(1)
                ).scalars().first()
            else:
                rows = db.execute(select(DriveAccount).where(DriveAccount.drive_type == dt).limit(2)).scalars().all()
                if len(rows) == 1:
                    account = rows[0]
            if account is not None:
                account_id = int(account.id)
                try:
                    lock_acquired = acquire_token_lock_with_wait(
                        db,
                        account_id=account_id,
                        owner=owner,
                        ttl_seconds=ttl_seconds,
                        wait_seconds=wait_seconds,
                    )
                    if lock_acquired:
                        db.commit()
                except OperationalError:
                    lock_table_available = False
                    db.rollback()
                except Exception as lock_exc:
                    lock_table_available = False
                    db.rollback()
                    logger.debug("[credential_store] 前置刷新锁降级 drive_type=%s err=%s", dt, lock_exc)
                # 持锁后（或超时后）先结束旧事务快照再回读最新 DB 凭据（双检：防止 MySQL MVCC 读回旧快照）
                db.rollback()
                db.expire_all()
                fresh = db.get(DriveAccount, account_id)
                if fresh is not None:
                    latest_cfg = AdapterRegistry.parse_config_json(dt, fresh.config_json, fresh.cookie)
                if lock_table_available and not lock_acquired:
                    logger.warning(
                        "[credential_store] 前置刷新锁竞争超时，禁止并发发起上游刷新 drive_type=%s account=%s",
                        dt,
                        account.name,
                    )
                    latest_cfg = {"__lock_timeout__": True, **(latest_cfg or {})}
    except Exception as exc:
        logger.debug("[credential_store] 前置刷新锁初始化降级 drive_type=%s err=%s", dt, exc)

    held_set = _held_refresh_account_ids()
    marked_held = False
    if lock_acquired and account_id is not None and account_id not in held_set:
        held_set.add(account_id)
        marked_held = True

    try:
        yield latest_cfg
    finally:
        if marked_held and account_id is not None:
            held_set.discard(account_id)
        if lock_acquired and account_id is not None:
            try:
                with SessionLocal() as rel_db:
                    release_token_lock(rel_db, account_id=account_id, owner=owner)
                    rel_db.commit()
            except Exception as rel_exc:
                logger.debug("[credential_store] 释放前置刷新锁异常 account_id=%s err=%s", account_id, rel_exc)


def install_adapter_config_savers() -> None:
    from app.extensions.adapters import (
        aliyun_adapter,
        cloud139_adapter,
        cloud189_adapter,
        guangya_adapter,
        pan123_adapter,
        xunlei_adapter,
    )

    xunlei_adapter.set_config_saver(make_config_saver("xunlei"))
    aliyun_adapter.set_config_saver(make_config_saver("aliyun"))
    cloud189_adapter.set_config_saver(make_config_saver("cloud189"))
    pan123_adapter.set_config_saver(make_config_saver("123pan"))
    guangya_adapter.set_config_saver(make_config_saver("guangya"))
    cloud139_adapter.set_config_saver(make_config_saver("cloud139"))
    logger.info("[credential_store] 已接入 token 落库回调: xunlei/aliyun/cloud189/123pan/guangya/cloud139")
