"""T8: 凭据健康与安全密钥轮换 REST API（挂载于 `/api/credentials`）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.deps import (
    CurrentUser,
    get_current_user,
    get_current_user_scoped,
    require_permissions,
    require_permissions_scoped,
)
from app.core.errors import bad_request
from app.core.net_safety import get_client_ip
from app.core.permissions import AUDIT_READ, USER_WRITE
from app.db.session import get_db, session_scope
from app.services import audit, backup_restore, credentials_health


def _create_pre_op_secret_backup(tag: str, err_prefix: str) -> str:
    """PM-19: 在脱离请求长 get_db 的独立短事务中生成含 secrets.json 的流式快速前置备份。"""
    try:
        with session_scope(auto_commit=False) as bdb:
            backup_res = backup_restore.create_backup_snapshot(bdb, tag=tag, include_secrets=True)
        files = list(backup_res.get("files") or [])
        filename = str(backup_res.get("filename") or "").strip()
        if not backup_res.get("ok") or "secrets.json" not in files or not filename:
            raise RuntimeError("前置备份未包含 secrets.json，已中止操作")
        return filename
    except Exception as exc:
        raise bad_request("CREDENTIAL_BACKUP_FAILED", f"{err_prefix}：{exc}") from exc

router = APIRouter()


class CredentialRotateIn(BaseModel):
    confirm: bool = False
    immediate_revoke_old: bool = False
    grace_seconds: int | None = None
    require_go_ack: bool | None = None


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


@router.post("/rotate/{key}", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_rotate_credential_key(
    key: str,
    request: Request,
    payload: CredentialRotateIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    """T8 / PM-19: 轮换允许的密钥（脱离长 get_db：先验参 -> 独立流式备份 -> 短事务轮换与审计）。"""
    confirm = bool(payload.confirm) if payload is not None else False
    immediate_revoke_old = bool(payload.immediate_revoke_old) if payload is not None else False
    grace_seconds = int(payload.grace_seconds) if (payload is not None and payload.grace_seconds is not None) else 7 * 86400
    require_go_ack = bool(payload.require_go_ack) if (payload is not None and payload.require_go_ack is not None) else True
    clean_key = str(key or "").strip()
    pre_backup: str | None = None
    if confirm and clean_key in credentials_health.ROTATABLE_SECRET_KEYS:
        pre_backup = _create_pre_op_secret_backup(f"pre-rot-{clean_key[:8]}", "轮换前自动安全备份失败，已中止")

    def _run_rotate(db: Session) -> dict[str, Any]:
        res_inner = credentials_health.rotate_secret_key(
            db,
            key,
            confirm=confirm,
            precreated_backup_filename=pre_backup,
            immediate_revoke_old=immediate_revoke_old,
            grace_seconds=grace_seconds,
            require_go_ack=require_go_ack,
        )
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action=f"credentials.rotate.{key}",
            target_type="secret",
            target_id=key,
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail=f"backup={res_inner.get('backup_filename')}",
        )
        db.commit()
        return res_inner

    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    override_get_db = overrides.get(get_db)
    if callable(override_get_db):
        gen = override_get_db()
        ov_db = next(gen)
        try:
            res = _run_rotate(ov_db)
        finally:
            next(gen, None)
    else:
        with session_scope(auto_commit=False) as db:
            res = _run_rotate(db)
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


@router.post("/encrypt-plaintext", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_encrypt_plaintext_credentials(
    request: Request,
    payload: CredentialEncryptPlaintextIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    """v2.34.0 / PM-19: 一键加密存量明文凭据（脱离长 get_db：预检 -> 流式快速备份 -> 短事务写库）。"""
    dry_run = bool(payload.dry_run) if payload is not None else False
    create_backup = bool(payload.create_backup) if payload is not None else True
    pre_backup: str | None = None
    if not dry_run and create_backup:
        with session_scope(auto_commit=False) as rdb:
            need_enc = int(credentials_health.audit_credential_encryption(rdb).get("plaintext_count") or 0) > 0
        if need_enc:
            pre_backup = _create_pre_op_secret_backup("pre-enc-upgrade", "加密升级前自动安全备份失败，已中止")
    with session_scope(auto_commit=False) as db:
        res = credentials_health.encrypt_plaintext_credentials(
            db,
            dry_run=dry_run,
            create_backup=create_backup,
            precreated_backup_filename=pre_backup,
        )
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


@router.post("/cleanup-undecryptable", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def post_cleanup_undecryptable_credentials(
    request: Request,
    payload: CredentialCleanupUndecryptableIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    """D-8 / PM-19: 清理异常密文字段（脱离长 get_db：预检 -> 流式快速备份 -> 短事务写库）。"""
    dry_run = bool(payload.dry_run) if payload is not None else True
    create_backup = bool(payload.create_backup) if payload is not None else True
    targets = [t.model_dump() for t in payload.targets] if (payload is not None and payload.targets) else None
    pre_backup: str | None = None
    if not dry_run and create_backup:
        with session_scope(auto_commit=False) as rdb:
            need_clean = int(credentials_health.audit_credential_encryption(rdb).get("corrupted_count") or 0) > 0
        if need_clean:
            pre_backup = _create_pre_op_secret_backup("pre-clean-corrupt", "异常密文清理前自动安全备份失败，已中止")
    with session_scope(auto_commit=False) as db:
        res = credentials_health.cleanup_undecryptable_credentials(
            db,
            dry_run=dry_run,
            create_backup=create_backup,
            targets=targets,
            precreated_backup_filename=pre_backup,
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
