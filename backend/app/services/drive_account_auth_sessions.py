from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from threading import Lock
from typing import Any


@dataclass
class DriveAccountAuthSession:
    session_id: str
    initiator_user_id: int | str | None
    account_id: int
    drive_type: str
    method: str
    adapter: Any
    payload: dict[str, Any]
    expires_at: float
    last_checked_at: float = 0.0
    poll_lock: Lock = field(default_factory=Lock, repr=False)


_LOCK = Lock()
_SESSIONS: dict[str, DriveAccountAuthSession] = {}
logger = logging.getLogger(__name__)


def _cleanup_session_adapter(session: DriveAccountAuthSession) -> None:
    adapter = session.adapter
    if isinstance(adapter, dict):
        event = adapter.get("cancel_event")
        listener = adapter.get("_listener") or adapter.get("listener")
    else:
        event = getattr(adapter, "cancel_event", None)
        listener = getattr(adapter, "_listener", None) or getattr(adapter, "listener", None)
    for target, method in ((event, "set"), (listener, "close")):
        try:
            action = getattr(target, method, None)
            if callable(action):
                action()
        except Exception as exc:
            logger.warning("认证会话清理失败 drive=%s action=%s error=%s", session.drive_type, method, type(exc).__name__)


def _purge_expired_locked(now: float) -> list[DriveAccountAuthSession]:
    # 只在锁内摘除会话，释放连接时不占用全局会话锁。
    expired = [key for key, session in _SESSIONS.items() if session.expires_at <= now]
    return [_SESSIONS.pop(key) for key in expired]


def create_auth_session(
    *,
    initiator_user_id: int | str | None,
    account_id: int,
    drive_type: str,
    method: str,
    adapter: Any,
    payload: dict[str, Any],
    ttl_seconds: int = 600,
) -> DriveAccountAuthSession:
    now = time.time()
    session_id = uuid.uuid4().hex
    session = DriveAccountAuthSession(
        session_id=session_id,
        initiator_user_id=initiator_user_id,
        account_id=account_id,
        drive_type=drive_type,
        method=method,
        adapter=adapter,
        payload=dict(payload or {}),
        expires_at=now + ttl_seconds,
    )
    with _LOCK:
        retired = _purge_expired_locked(now)
        for key, old in list(_SESSIONS.items()):
            if (old.initiator_user_id, old.account_id, old.drive_type, old.method) == (
                initiator_user_id, account_id, drive_type, method
            ):
                retired.append(_SESSIONS.pop(key))
        _SESSIONS[session_id] = session
    for old in retired:
        _cleanup_session_adapter(old)
    return session


def get_auth_session(session_id: str, *, initiator_user_id: int | str | None) -> DriveAccountAuthSession | None:
    """Only the initiating principal can resume a challenge, including after a method change."""
    now = time.time()
    with _LOCK:
        retired = _purge_expired_locked(now)
        session = _SESSIONS.get(session_id)
    for old in retired:
        _cleanup_session_adapter(old)
    if session is None or not initiator_user_id or session.initiator_user_id != initiator_user_id:
        return None
    return session


def delete_auth_session(session_id: str, *, initiator_user_id: int | str | None) -> None:
    with _LOCK:
        retired = _purge_expired_locked(time.time())
        session = _SESSIONS.get(session_id)
        if session and initiator_user_id and session.initiator_user_id == initiator_user_id:
            retired.append(_SESSIONS.pop(session_id))
    for old in retired:
        _cleanup_session_adapter(old)
