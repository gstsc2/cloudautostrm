import logging
import os
from pathlib import Path
import secrets

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app.core.deps import load_user_roles_permissions
from app.core.errors import ApiError, forbidden
from app.core.net_safety import get_client_ip
from app.core.settings import settings
from app.db.session import get_db
from app.schemas.auth import LoginOut, MeOut
from app.schemas.setup import SetupAdminIn, SetupStatusOut
from app.services import audit
from app.services.auth import issue_tokens
from app.services.setup import create_initial_admin, is_initialized

router = APIRouter()
logger = logging.getLogger(__name__)

_LOOPBACK_IPS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _auto_setup_token_path() -> Path:
    return Path(settings.resolved_app_data_dir) / ".setup_token"


def _resolve_required_setup_token(request: Request | None = None) -> tuple[str, bool]:
    """R2-89: 防止未初始化窗口在局域网被抢注。

    优先级：
    1. 显式配置了 `SETUP_TOKEN`（环境变量或 settings）→ 强制要求匹配该令牌；
    2. `ALLOW_OPEN_SETUP=1` 或测试环境（`settings.environment == "test"`）→ 放行；
    3. 本机回环请求（127.0.0.1 / ::1）→ 允许直接初始化；
    4. 非回环远程请求且未配 `SETUP_TOKEN` → 自动生成并持久化一次性令牌至 `<data>/.setup_token` 并在容器日志打印，初始化成功后立即销毁。
    """
    explicit = str(os.getenv("SETUP_TOKEN") or settings.setup_token or "").strip()
    if explicit:
        return explicit, True
    allow_open = str(os.getenv("ALLOW_OPEN_SETUP", "") or "").strip().lower() in {"1", "true", "yes", "on"}
    if allow_open or settings.environment == "test" or os.environ.get("PYTEST_CURRENT_TEST"):
        return "", False
    if request is not None:
        has_proxy_header = any(
            str(request.headers.get(h) or "").strip()
            for h in ("x-forwarded-for", "x-real-ip", "forwarded")
        )
        peer_ip = str(getattr(getattr(request, "client", None), "host", "") or "").strip().lower()
        if not has_proxy_header and peer_ip in _LOOPBACK_IPS:
            return "", False
    tok_path = _auto_setup_token_path()
    try:
        if tok_path.exists() and tok_path.is_file():
            existing = tok_path.read_text(encoding="utf-8").strip()
            if len(existing) >= 16:
                return existing, True
    except OSError as exc:
        logger.debug("setup read auto token skipped path=%s: %s", tok_path, exc)
    generated = secrets.token_urlsafe(24)
    try:
        tok_path.parent.mkdir(parents=True, exist_ok=True)
        tok_path.write_text(generated, encoding="utf-8")
        try:
            os.chmod(tok_path, 0o600)
        except OSError as exc:
            logger.debug("setup chmod token file skipped path=%s: %s", tok_path, exc)
    except OSError as exc:
        logger.warning("写入一次性初始化令牌失败：%s", exc)
    logger.warning(
        "[SETUP_TOKEN] 系统尚未初始化，远程创建首个管理员需要提供初始化令牌（已写入 %s）：%s",
        tok_path,
        generated,
    )
    return generated, True


def _cleanup_auto_setup_token() -> None:
    tok_path = _auto_setup_token_path()
    try:
        if tok_path.exists():
            tok_path.unlink()
    except OSError as exc:
        logger.debug("setup cleanup token file skipped path=%s: %s", tok_path, exc)


@router.get("/status", response_model=SetupStatusOut)
def get_status(request: Request, db: Session = Depends(get_db)):
    inited = is_initialized(db)
    if inited:
        return SetupStatusOut(initialized=True, setup_token_required=False)
    _tok, required = _resolve_required_setup_token(request)
    return SetupStatusOut(initialized=False, setup_token_required=required)


@router.post("/admin", response_model=LoginOut)
def post_admin(request: Request, response: Response, payload: SetupAdminIn, db: Session = Depends(get_db)):
    if is_initialized(db):
        raise ApiError(code="SETUP_ALREADY_INITIALIZED", message="系统已初始化", http_status=409)

    expected_token, required = _resolve_required_setup_token(request)
    if required and expected_token:
        provided_token = str(request.headers.get("x-setup-token") or "").strip()
        if not provided_token or not secrets.compare_digest(provided_token, expected_token):
            raise forbidden(
                "SETUP_TOKEN_INVALID",
                "初始化令牌无效（请通过 X-Setup-Token 请求头提供 SETUP_TOKEN 或容器日志 / data/.setup_token 中的一次性令牌）",
            )

    email = payload.email or f"{payload.username}@local"
    try:
        user = create_initial_admin(db, username=payload.username, email=email, password=payload.password)
        db.flush()
    except (OperationalError, ProgrammingError):
        db.rollback()
        raise ApiError(code="DB_NOT_READY", message="数据库初始化中，请稍后重试", http_status=503)

    roles, permissions = load_user_roles_permissions(db, user.id)
    access_token = issue_tokens(db, user=user, permissions=permissions, request=request, response=response)

    audit.write_audit_log(
        db,
        actor_user_id=None,
        action="setup.init_admin",
        target_type="user",
        target_id=str(user.id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    _cleanup_auto_setup_token()
    from app.services import core_client

    core_client.invalidate_local_routing_policy_cache()
    core_client.push_runtime_snapshot_best_effort(db=db)

    return LoginOut(
        access_token=access_token,
        expires_in=settings.access_token_expires_seconds,
        user=MeOut(
            id=user.id,
            username=user.username,
            email=user.email,
            roles=roles,
            permissions=permissions,
        ),
    )
