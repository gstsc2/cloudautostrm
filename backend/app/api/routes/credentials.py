"""T8: 凭据健康与安全密钥轮换 REST API（挂载于 `/api/credentials`）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import get_client_ip
from app.core.permissions import AUDIT_READ, USER_WRITE
from app.db.session import get_db
from app.services import audit, credentials_health

router = APIRouter()


class CredentialRotateIn(BaseModel):
    confirm: bool = False


class CredentialCleanupLegacyIn(BaseModel):
    dry_run: bool = False


class CredentialEncryptPlaintextIn(BaseModel):
    dry_run: bool = False
    create_backup: bool = True


class CredentialCleanupTargetIn(BaseModel):
    table: str
    row_id: int
    column: str


class CredentialCleanupUndecryptableIn(BaseModel):
    dry_run: bool = True
    create_backup: bool = True
    targets: list[CredentialCleanupTargetIn] | None = None


@router.get("/health", dependencies=[Depends(require_permissions(AUDIT_READ))])
def get_credentials_health_api(
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """T8: 返回各网盘账号凭据年龄/验证状态与 secrets.json 4 键健康状态。"""
    return credentials_health.get_credentials_health(db)


@router.post("/rotate/{key}", dependencies=[Depends(require_permissions(USER_WRITE))])
def post_rotate_credential_key(
    key: str,
    request: Request,
    payload: CredentialRotateIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """T8: 轮换允许的密钥（严禁轮换 credential_encryption_key，强制前置含 secrets 备份与 confirm=true）。"""
    confirm = bool(payload.confirm) if payload is not None else False
    res = credentials_health.rotate_secret_key(db, key, confirm=confirm)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=f"credentials.rotate.{key}",
        target_type="secret",
        target_id=key,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"backup={res.get('backup_filename')}",
    )
    db.commit()
    return res


@router.post("/cleanup-legacy", dependencies=[Depends(require_permissions(USER_WRITE))])
def post_cleanup_legacy_credentials(
    request: Request,
    payload: CredentialCleanupLegacyIn | None = Body(default=None),
    dry_run: bool | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """v2.19.0 凭据硬化（第 24 条）+ v2.20 R2-139：支持 dry_run=true 只读预检，不落库改写。"""
    effective_dry_run = bool(payload.dry_run) if payload is not None else bool(dry_run)
    res = credentials_health.cleanup_legacy_drive_account_secrets(db, dry_run=effective_dry_run)
    if not effective_dry_run:
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="credentials.cleanup_legacy",
            target_type="drive_accounts",
            target_id="all",
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail=f"cleaned_accounts={res.get('cleaned_accounts')} cleaned_fields={res.get('cleaned_fields')}",
        )
        db.commit()
    return res


@router.get("/encryption-audit", dependencies=[Depends(require_permissions(AUDIT_READ))])
def get_credential_encryption_audit(db: Session = Depends(get_db)) -> dict[str, Any]:
    """v2.34.0 / v2.35.1: 只读审计数据库 12 张凭据表的 Fernet 静态加密、存量明文与异常密文状态。"""
    return credentials_health.audit_credential_encryption(db)


@router.post("/encrypt-plaintext", dependencies=[Depends(require_permissions(USER_WRITE))])
def post_encrypt_plaintext_credentials(
    request: Request,
    payload: CredentialEncryptPlaintextIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """v2.34.0: 一键将数据库中全部存量明文凭据升级为 Fernet 密文（默认前置含密钥安全备份）。"""
    dry_run = bool(payload.dry_run) if payload is not None else False
    create_backup = bool(payload.create_backup) if payload is not None else True
    res = credentials_health.encrypt_plaintext_credentials(db, dry_run=dry_run, create_backup=create_backup)
    if not dry_run and int(res.get("encrypted_fields") or 0) > 0:
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="credentials.encrypt_plaintext",
            target_type="credentials",
            target_id="all",
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail=f"encrypted_fields={res.get('encrypted_fields')} backup={res.get('backup_filename')}",
        )
        db.commit()
    return res


@router.post("/cleanup-undecryptable", dependencies=[Depends(require_permissions(USER_WRITE))])
def post_cleanup_undecryptable_credentials(
    request: Request,
    payload: CredentialCleanupUndecryptableIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """D-8: 扫描并安全重置当前主密钥无法解密的陈旧密文字段（默认 dry_run=true，真实清理前置含密钥备份）。"""
    dry_run = bool(payload.dry_run) if payload is not None else True
    create_backup = bool(payload.create_backup) if payload is not None else True
    targets = [t.model_dump() for t in payload.targets] if (payload is not None and payload.targets) else None
    res = credentials_health.cleanup_undecryptable_credentials(
        db,
        dry_run=dry_run,
        create_backup=create_backup,
        targets=targets,
    )
    if not dry_run and int(res.get("cleaned_fields") or 0) > 0:
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="credentials.cleanup_undecryptable",
            target_type="credentials",
            target_id="corrupted",
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail=f"cleaned_fields={res.get('cleaned_fields')} backup={res.get('backup_filename')}",
        )
        db.commit()
    return res
