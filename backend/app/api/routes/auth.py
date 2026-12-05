from __future__ import annotations

from collections import deque
import logging
import threading
import time

from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, load_user_roles_permissions
from app.core.errors import ApiError, forbidden, not_found
from app.core.net_safety import get_client_ip
from app.core.permissions import USER_WRITE
from app.core.security import hash_refresh_token
from app.core.settings import settings
from app.db.session import get_db, with_db_retry
from app.models.refresh_token import RefreshToken
from app.schemas.auth import LoginOut, MeOut, TokenOut
from app.schemas.system_settings import LoginBackgroundPublicOut
from app.services import audit
from app.services.login_background import get_public_login_background
from app.services.auth import (
    authenticate_user,
    clear_refresh_cookie,
    issue_tokens,
    refresh_access_token,
    revoke_refresh_token,
)


router = APIRouter()
logger = logging.getLogger(__name__)


def _copy_set_cookie_headers(src: Response, dst: Response) -> None:
    for key, value in src.raw_headers:
        if key.lower() == b"set-cookie":
            dst.raw_headers.append((key, value))

_LOGIN_RATE_LOCK = threading.Lock()
_LOGIN_FAILURES: dict[str, deque[float]] = {}
_LOGIN_USER_FAILURES: dict[str, deque[float]] = {}
_LOGIN_WINDOW_SECONDS = 300.0
_LOGIN_MAX_FAILURES = 10
_LOGIN_USER_MAX_FAILURES = 15


def _check_bucket_limit_locked(store: dict[str, deque[float]], key: str, limit: int, now: float) -> None:
    bucket = store.get(key)
    if not bucket:
        return
    while bucket and now - bucket[0] > _LOGIN_WINDOW_SECONDS:
        bucket.popleft()
    if len(bucket) >= limit:
        raise ApiError(
            code="AUTH_RATE_LIMITED",
            message="登录失败次数过多，请 5 分钟后再试",
            http_status=429,
        )


def _check_login_rate_limit(key: str, *, username_key: str | None = None) -> None:
    now = time.monotonic()
    with _LOGIN_RATE_LOCK:
        _check_bucket_limit_locked(_LOGIN_FAILURES, key, _LOGIN_MAX_FAILURES, now)
        if username_key:
            _check_bucket_limit_locked(_LOGIN_USER_FAILURES, username_key, _LOGIN_USER_MAX_FAILURES, now)


_LOGIN_FAILURES_MAX_KEYS = 2048


def _record_bucket_failure_locked(store: dict[str, deque[float]], key: str, now: float) -> None:
    if len(store) >= _LOGIN_FAILURES_MAX_KEYS and key not in store:
        expired_keys = [
            k for k, dq in list(store.items()) if not dq or (now - dq[-1] > _LOGIN_WINDOW_SECONDS)
        ]
        for k in expired_keys:
            store.pop(k, None)
        if len(store) >= _LOGIN_FAILURES_MAX_KEYS:
            oldest_key = min(store.items(), key=lambda kv: kv[1][-1] if kv[1] else 0.0)[0]
            store.pop(oldest_key, None)
    bucket = store.setdefault(key, deque())
    while bucket and now - bucket[0] > _LOGIN_WINDOW_SECONDS:
        bucket.popleft()
    bucket.append(now)


def _record_login_failure(key: str, *, username_key: str | None = None) -> None:
    now = time.monotonic()
    with _LOGIN_RATE_LOCK:
        _record_bucket_failure_locked(_LOGIN_FAILURES, key, now)
        if username_key:
            _record_bucket_failure_locked(_LOGIN_USER_FAILURES, username_key, now)


def _clear_login_failures(key: str, *, username_key: str | None = None) -> None:
    with _LOGIN_RATE_LOCK:
        _LOGIN_FAILURES.pop(key, None)
        if username_key:
            _LOGIN_USER_FAILURES.pop(username_key, None)


@router.get("/login-background", response_model=LoginBackgroundPublicOut)
def get_login_background(db: Session = Depends(get_db)) -> LoginBackgroundPublicOut:
    """登录页公开背景接口（免鉴权，默认返回缓存的豆瓣热门影视海报代理列表）。"""
    data = get_public_login_background(db)
    db.commit()
    return LoginBackgroundPublicOut(**data)


@router.post("/login", response_model=LoginOut)
def login(
    request: Request,
    response: Response,
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    client_ip = get_client_ip(request) or "unknown"
    norm_username = (form_data.username or "").strip().lower()
    rate_key = f"{norm_username}@{client_ip}"
    _check_login_rate_limit(rate_key, username_key=norm_username or None)
    try:
        user = authenticate_user(db, form_data.username, form_data.password)
    except ApiError:
        _record_login_failure(rate_key, username_key=norm_username or None)
        try:
            def _write_fail_audit() -> None:
                audit.write_audit_log(
                    db,
                    actor_user_id=None,
                    action="auth.login",
                    ip=client_ip,
                    user_agent=request.headers.get("user-agent"),
                    success=False,
                    detail=f"username={(form_data.username or '').strip()[:64]}",
                )
                db.commit()

            with_db_retry(db, _write_fail_audit, attempts=4, base_delay=0.2, module="auth", action="login_fail_audit")
        except Exception as audit_exc:
            logger.warning("auth.login 失败审计写库受阻，保留原 401 响应: %s", audit_exc)
        raise

    _clear_login_failures(rate_key, username_key=norm_username or None)
    roles, permissions = load_user_roles_permissions(db, user.id)
    user_id = int(user.id)
    username = str(user.username)
    user_email = user.email

    def _commit_login() -> tuple[str, Response]:
        tmp_resp = Response()
        fresh_user = db.get(type(user), user_id) or user
        token = issue_tokens(db, user=fresh_user, permissions=permissions, request=request, response=tmp_resp)
        audit.write_audit_log(
            db,
            actor_user_id=user_id,
            action="auth.login",
            ip=client_ip,
            user_agent=request.headers.get("user-agent"),
            success=True,
        )
        db.commit()
        return token, tmp_resp

    access_token, cookie_resp = with_db_retry(
        db,
        _commit_login,
        attempts=5,
        base_delay=0.25,
        module="auth",
        action="login",
    )
    _copy_set_cookie_headers(cookie_resp, response)

    return LoginOut(
        access_token=access_token,
        expires_in=settings.access_token_expires_seconds,
        user=MeOut(
            id=user_id,
            username=username,
            email=user_email,
            roles=roles,
            permissions=permissions,
        ),
    )


@router.post("/refresh", response_model=TokenOut)
def refresh(request: Request, response: Response, db: Session = Depends(get_db)):
    def _commit_refresh() -> tuple[str, Response]:
        tmp_resp = Response()
        user, token = refresh_access_token(db, request=request, response=tmp_resp)
        audit.write_audit_log(
            db,
            actor_user_id=user.id,
            action="auth.refresh",
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
        )
        db.commit()
        return token, tmp_resp

    access_token, cookie_resp = with_db_retry(
        db,
        _commit_refresh,
        attempts=5,
        base_delay=0.25,
        module="auth",
        action="refresh",
    )
    _copy_set_cookie_headers(cookie_resp, response)

    return TokenOut(access_token=access_token, expires_in=settings.access_token_expires_seconds)


@router.post("/logout")
def logout(request: Request, response: Response, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    revoke_refresh_token(db, request=request)
    clear_refresh_cookie(response)

    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="auth.logout",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()

    return {"ok": True}


@router.get("/me", response_model=MeOut)
def me(current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    roles, permissions = load_user_roles_permissions(db, current.user.id)
    return MeOut(
        id=current.user.id,
        username=current.user.username,
        email=current.user.email,
        roles=roles,
        permissions=permissions,
    )


@router.get("/sessions")
def list_sessions(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """F-048: 列出当前用户的活跃登录会话（仅返回元数据，严禁暴露 token_hash）。"""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    current_cookie = request.cookies.get(settings.refresh_token_cookie_name)
    current_hash = hash_refresh_token(current_cookie) if current_cookie else None
    rows = list(
        db.scalars(
            select(RefreshToken)
            .where(RefreshToken.user_id == current.user.id, RefreshToken.revoked_at.is_(None))
            .order_by(RefreshToken.id.desc())
            .limit(50)
        ).all()
    )
    items = []
    for r in rows:
        exp = r.expires_at.replace(tzinfo=None) if r.expires_at and r.expires_at.tzinfo else r.expires_at
        if exp and exp < now:
            continue
        items.append(
            {
                "id": r.id,
                "ip": r.ip,
                "user_agent": r.user_agent,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "last_used_at": r.last_used_at.isoformat() if r.last_used_at else None,
                "expires_at": r.expires_at.isoformat() if r.expires_at else None,
                "is_current": bool(current_hash and r.token_hash == current_hash),
            }
        )
    return {"total": len(items), "items": items}


@router.delete("/sessions/{token_id:int}")
def revoke_session(
    token_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """F-048: 踢下线指定登录会话（本人或具备 user:write 的管理员）。"""
    row = db.get(RefreshToken, int(token_id))
    if row is None:
        raise not_found("SESSION_NOT_FOUND", "会话不存在")
    if row.user_id != current.user.id and USER_WRITE not in set(current.permissions):
        raise forbidden("SESSION_FORBIDDEN", "无权注销其他用户的会话")
    row.revoked_at = datetime.now(timezone.utc).replace(tzinfo=None)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="auth.session.revoke",
        target_type="refresh_token",
        target_id=str(row.id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return {"ok": True, "revoked_id": row.id}


@router.post("/sessions/revoke-others")
def revoke_other_sessions(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """F-048: 一键注销除当前会话外的全部其他设备会话。"""
    current_cookie = request.cookies.get(settings.refresh_token_cookie_name)
    current_hash = hash_refresh_token(current_cookie) if current_cookie else None
    rows = list(
        db.scalars(
            select(RefreshToken).where(
                RefreshToken.user_id == current.user.id,
                RefreshToken.revoked_at.is_(None),
            )
        ).all()
    )
    revoked = 0
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for r in rows:
        if current_hash and r.token_hash == current_hash:
            continue
        r.revoked_at = now
        revoked += 1
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="auth.session.revoke_others",
        target_type="user",
        target_id=str(current.user.id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"revoked={revoked}",
    )
    db.commit()
    return {"ok": True, "revoked": revoked}
