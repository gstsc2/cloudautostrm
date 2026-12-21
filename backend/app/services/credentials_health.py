"""T8: 凭据健康巡检与安全密钥轮换服务。

红线：
- `GET /api/credentials/health` 汇总所有网盘账号的凭据年龄/验证时间/失败计数/302 缺 token 提示，以及 `secrets.json` 4 键状态；
- `POST /api/credentials/rotate/{key}` 仅允许轮换 `jwt_secret_key` / `refresh_token_pepper` / `internal_runtime_notify_token`；
- 严禁轮换 `credential_encryption_key`（返回 HTTP 400）；
- 轮换前强制执行 `include_secrets=True` 安全备份，备份失败立即中止，绝不修改 `secrets.json`。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import secrets
from typing import Any

from sqlalchemy import inspect as sa_inspect, select, text
from sqlalchemy.orm import Session

from app.core.crypto import encrypt_secret, verify_encrypted_secret
from app.core.errors import bad_request
from app.core.settings import secrets_file_path, settings
from app.models.audit_log import AuditLog
from app.models.drive_account import DriveAccount
from app.services import backup_restore, operation_logs
from app.services.dl302_settings import DL302_SUPPORTED_DRIVE_TYPES, inspect_dl302_account_capability
from app.services.drive_accounts import list_drive_accounts, resolve_drive_account_config

logger = logging.getLogger(__name__)

ROTATABLE_SECRET_KEYS: tuple[str, ...] = (
    "jwt_secret_key",
    "strm_signing_key",
    "refresh_token_pepper",
    "internal_runtime_notify_token",
)

ALL_SECRET_SPECS: tuple[tuple[str, str, bool], ...] = (
    ("jwt_secret_key", "JWT 访问令牌签名密钥", True),
    ("strm_signing_key", "STRM 播放锚点签名密钥（与登录 JWT 物理隔离）", True),
    ("refresh_token_pepper", "Refresh Token 哈希盐", True),
    ("internal_runtime_notify_token", "内部运行时回调令牌", True),
    ("credential_encryption_key", "网盘凭据 Fernet 加密主密钥（需走分阶段重加密）", False),
)


def _to_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    u = _to_utc(dt)
    return u.isoformat().replace("+00:00", "Z") if u else None


def _age_days(dt: datetime | None, now_utc: datetime) -> int | None:
    u = _to_utc(dt)
    if u is None:
        return None
    return max(0, int((now_utc - u).total_seconds() // 86400))


def _latest_credential_change_by_account(db: Session) -> dict[str, datetime]:
    rows = (
        db.execute(
            select(AuditLog)
            .where(AuditLog.target_type == "drive_account")
            .order_by(AuditLog.id.desc())
            .limit(500)
        )
        .scalars()
        .all()
    )
    out: dict[str, datetime] = {}
    for r in rows:
        tid = str(r.target_id or "").strip()
        if not tid or tid in out:
            continue
        act = str(r.action or "").lower()
        if any(k in act for k in ("create", "update", "cookie", "qrcode", "login", "credential", "token")):
            if r.created_at is not None:
                out[tid] = r.created_at
    return out


def _latest_secret_rotation_times(db: Session) -> dict[str, datetime]:
    rows = (
        db.execute(
            select(AuditLog)
            .where(AuditLog.action.like("credentials.rotate.%"))
            .order_by(AuditLog.id.desc())
            .limit(200)
        )
        .scalars()
        .all()
    )
    out: dict[str, datetime] = {}
    for r in rows:
        key = str(r.action or "").removeprefix("credentials.rotate.").strip()
        if key and key not in out and r.created_at is not None:
            out[key] = r.created_at
    return out


def _compute_expires_hint(
    *,
    drive_type: str,
    enabled: bool,
    runtime_status: str,
    age_days: int | None,
    probe_fail_count: int,
    token_missing_302: bool,
    has_credential: bool,
) -> str:
    if not enabled:
        return "账号已停用"
    if not has_credential:
        return "缺少凭据（需立即登录或填 Cookie）"
    if probe_fail_count >= 2 or runtime_status in {"error", "invalid", "expired", "inactive"}:
        return "凭据疑似已失效，请重新扫码或更新 Cookie"
    if token_missing_302:
        return "302 播放所需 Token/Cookie 不完整，建议补齐"
    if age_days is not None and age_days >= 60:
        return f"凭据已使用 {age_days} 天，建议抽检或择机刷新"
    if drive_type in {"cloud189", "uc", "quark"} and age_days is not None and age_days >= 30:
        return f"{drive_type} 凭据已使用 {age_days} 天，留意 Cookie 有效期"
    return "正常"


def get_credentials_health(db: Session) -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    acc_changes = _latest_credential_change_by_account(db)
    sec_rotations = _latest_secret_rotation_times(db)

    accounts_out: list[dict[str, Any]] = []
    for acc in list_drive_accounts(db):
        cfg = resolve_drive_account_config(acc)
        cookie_val = str(cfg.get("cookie") or getattr(acc, "cookie", "") or "").strip()
        token_val = str(
            cfg.get("refresh_token")
            or cfg.get("refreshToken")
            or cfg.get("access_token")
            or cfg.get("token")
            or ""
        ).strip()
        has_cred = bool(cookie_val or token_val)
        dt_str = str(getattr(acc, "drive_type", "") or "").strip().lower()

        token_missing_302 = False
        if bool(acc.enabled) and dt_str in DL302_SUPPORTED_DRIVE_TYPES:
            cap = inspect_dl302_account_capability(acc)
            if not bool(cap.get("supports_302", True)):
                token_missing_302 = True
            elif dt_str == "cloud189" and not str(cfg.get("refresh_token") or cfg.get("refreshToken") or "").strip():
                token_missing_302 = True

        changed_at = acc_changes.get(str(acc.id)) or getattr(acc, "updated_at", None) or getattr(acc, "created_at", None)
        age = _age_days(changed_at, now_utc)
        last_verified = getattr(acc, "last_checked_at", None)
        fail_cnt = int(getattr(acc, "probe_fail_count", 0) or 0)
        rstatus = str(getattr(acc, "runtime_status", "") or "unknown")
        hint = _compute_expires_hint(
            drive_type=dt_str,
            enabled=bool(acc.enabled),
            runtime_status=rstatus.lower(),
            age_days=age,
            probe_fail_count=fail_cnt,
            token_missing_302=token_missing_302,
            has_credential=has_cred,
        )
        accounts_out.append(
            {
                "id": int(acc.id),
                "name": acc.name,
                "drive_type": dt_str,
                "enabled": bool(acc.enabled),
                "runtime_status": rstatus,
                "has_credential": has_cred,
                "credential_age_days": age,
                "credential_updated_at": _iso(changed_at),
                "last_verified_at": _iso(last_verified),
                "probe_fail_count": fail_cnt,
                "last_error": getattr(acc, "last_error", None),
                "token_missing_302": token_missing_302,
                "expires_hint": hint,
            }
        )

    sec_path = secrets_file_path()
    raw_secrets: dict[str, str] = {}
    file_mtime: datetime | None = None
    if sec_path.exists():
        try:
            file_mtime = datetime.fromtimestamp(sec_path.stat().st_mtime, tz=timezone.utc)
            loaded = json.loads(sec_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw_secrets = {str(k): str(v) for k, v in loaded.items() if isinstance(k, str) and isinstance(v, str)}
        except Exception as exc:
            logger.warning("读取 secrets.json 失败: %s", exc)

    secrets_out: list[dict[str, Any]] = []
    for key, label, rotatable in ALL_SECRET_SPECS:
        val = str(raw_secrets.get(key) or getattr(settings, key, "") or "")
        rot_dt = sec_rotations.get(key) or file_mtime
        age = _age_days(rot_dt, now_utc)
        secrets_out.append(
            {
                "key": key,
                "label": label,
                "present": bool(val),
                "length": len(val),
                "rotatable": rotatable,
                "rotated_at": _iso(rot_dt),
                "age_days": age,
                "warning": (
                    "严禁在线轮换：该密钥用于解密全部网盘账号凭据，变更会导致既有凭据不可解。"
                    if not rotatable
                    else (
                        "轮换后所有在线会话将立即失效并需重新登录。"
                        if key == "jwt_secret_key"
                        else None
                    )
                ),
            }
        )

    enc_audit = audit_credential_encryption(db)

    return {
        "generated_at": _iso(now_utc),
        "secrets_file_exists": sec_path.exists(),
        "accounts": accounts_out,
        "secrets": secrets_out,
        "encryption_audit": enc_audit,
        "summary": {
            "accounts_total": len(accounts_out),
            "accounts_warning": sum(
                1
                for a in accounts_out
                if a["enabled"] and (not a["has_credential"] or a["probe_fail_count"] > 0 or a["token_missing_302"])
            ),
            "secrets_total": len(secrets_out),
            "secrets_present": sum(1 for s in secrets_out if s["present"]),
            "encrypted_fields": enc_audit["encrypted_ok"],
            "plaintext_fields": enc_audit["plaintext_count"],
            "corrupted_fields": enc_audit["corrupted_count"],
        },
    }


def _verify_precreated_backup_contains_secrets(filename: str) -> str:
    import zipfile

    fpath = backup_restore.validate_backup_filename(str(filename or "").strip())
    safe_name = fpath.name
    if not fpath.is_file():
        raise bad_request("CREDENTIAL_BACKUP_FAILED", f"指定的前置安全备份不存在：{safe_name}")
    try:
        with zipfile.ZipFile(fpath, "r") as zf:
            names = set(zf.namelist())
    except Exception as exc:
        raise bad_request("CREDENTIAL_BACKUP_FAILED", f"前置安全备份不是合法 ZIP：{exc}") from exc
    if "secrets.json" not in names:
        raise bad_request("CREDENTIAL_BACKUP_FAILED", f"前置安全备份未包含 secrets.json：{safe_name}")
    return safe_name


_SECRET_KEY_ENV_MAP: dict[str, str] = {
    "jwt_secret_key": "JWT_SECRET_KEY",
    "strm_signing_key": "STRM_SIGNING_KEY",
    "refresh_token_pepper": "REFRESH_TOKEN_PEPPER",
    "internal_runtime_notify_token": "INTERNAL_RUNTIME_NOTIFY_TOKEN",
    "credential_encryption_key": "CREDENTIAL_ENCRYPTION_KEY",
}


def _assert_key_not_env_pinned(key: str) -> None:
    env_name = _SECRET_KEY_ENV_MAP.get(key)
    if env_name and str(os.getenv(env_name) or "").strip():
        raise bad_request(
            "CREDENTIAL_KEY_ROTATION_FORBIDDEN",
            f"检测到容器环境变量 {env_name} 已固定该密钥，严禁执行在线轮换以免重启冲突或误退役旧钥；请先移除该环境变量后重试",
        )


def _evaluate_go_ack(ack: dict[str, Any] | None) -> tuple[bool, bool]:
    """Return `(go_synced, has_active_go_gateway)`."""
    from app.services import playback_sync

    if isinstance(ack, dict):
        ok = bool(ack.get("ok") is True and ack.get("applied", True) is not False)
        return ok, True
    return False, playback_sync.has_active_dataplane_gateway()


def _format_rotate_secret_message(
    clean_key: str,
    *,
    immediate_revoke_old: bool,
    grace_seconds: int,
    affected_strm_count: int,
    backup_filename: str | None,
) -> str:
    if clean_key == "jwt_secret_key":
        return "已成功轮换登录会话密钥（旧登录令牌立即失效；现有 STRM 播放签名不受影响）"
    if clean_key == "strm_signing_key":
        if immediate_revoke_old:
            return f"已立即吊销旧 STRM 播放签名密钥并切换新密钥（零宽限，影响约 {affected_strm_count} 条存量 STRM，请重新生成 STRM）"
        return f"已按先推验证后切签发完成 STRM 播放签名密钥轮换（旧签在 {max(60, int(grace_seconds)) // 3600} 小时宽限期内仅限验证）"
    return f"已成功轮换 {clean_key}（已自动生成前置备份 {backup_filename}）"


def _count_affected_strm_entries(db: Session) -> int:
    try:
        from sqlalchemy import func
        from app.models.strm_manifest_entry import StrmManifestEntry

        return int(db.execute(select(func.count()).select_from(StrmManifestEntry)).scalar() or 0)
    except Exception as exc:
        logger.debug("count affected strm entries skipped: %s", exc)
        return 0


def _validate_rotate_secret_request(key: str, confirm: bool) -> str:
    clean_key = str(key or "").strip()
    if clean_key == "credential_encryption_key":
        raise bad_request(
            "CREDENTIAL_KEY_ROTATION_FORBIDDEN",
            "禁止直接覆写 credential_encryption_key：请使用分阶段双钥重加密流程以免现有凭据无法解密",
        )
    if clean_key not in ROTATABLE_SECRET_KEYS:
        raise bad_request(
            "CREDENTIAL_KEY_ROTATION_FORBIDDEN",
            f"不支持轮换的密钥项：{clean_key}（仅允许 {', '.join(ROTATABLE_SECRET_KEYS)}）",
        )
    if not bool(confirm):
        raise bad_request(
            "CREDENTIAL_ROTATE_CONFIRM_REQUIRED",
            f"轮换 {clean_key} 属于高风险操作，必须显式传入 confirm=true",
        )
    _assert_key_not_env_pinned(clean_key)
    return clean_key


def rotate_secret_key(
    db: Session,
    key: str,
    *,
    confirm: bool = False,
    precreated_backup_filename: str | None = None,
    immediate_revoke_old: bool = False,
    grace_seconds: int = 7 * 86400,
    require_go_ack: bool = True,
) -> dict[str, Any]:
    """安全轮换指定密钥（强制前置含 secrets.json 备份 + Push-Before-Switch + 失败回滚）。"""
    import time
    from app.core.settings import _read_secrets_file, reload_secrets_into_settings, secrets_file_lock, write_secrets_atomic
    from app.services import core_client

    t0 = time.monotonic()
    clean_key = _validate_rotate_secret_request(key, confirm)

    # 1. 强制前置含 secrets.json 的安全备份（校验传入文件名真实存在且内含 secrets.json）
    if precreated_backup_filename:
        verified_name = _verify_precreated_backup_contains_secrets(precreated_backup_filename)
        backup_res = {"ok": True, "filename": verified_name, "files": ["secrets.json"]}
    else:
        try:
            tag = f"pre-rot-{clean_key[:8]}"
            backup_res = backup_restore.create_backup_snapshot(db, tag=tag, include_secrets=True)
            files = list(backup_res.get("files") or [])
            if not backup_res.get("ok") or "secrets.json" not in files:
                raise RuntimeError("前置备份未包含 secrets.json，已中止轮换")
            db.commit()
        except Exception as exc:
            logger.error("轮换密钥前自动备份失败 key=%s err=%s", clean_key, exc)
            raise bad_request("CREDENTIAL_BACKUP_FAILED", f"轮换前自动安全备份失败，已中止：{exc}") from exc

    sec_path = secrets_file_path()
    new_value = secrets.token_urlsafe(48)
    prev_disk_data: dict[str, str] | None = None
    prev_settings_snapshot = {
        "jwt_secret_key": settings.jwt_secret_key,
        "strm_signing_key": settings.strm_signing_key,
        "strm_signing_key_prev": settings.strm_signing_key_prev,
        "strm_signing_key_prev_expires_at": settings.strm_signing_key_prev_expires_at,
        "strm_signing_key_generation": settings.strm_signing_key_generation,
        "jwt_secret_key_generation": settings.jwt_secret_key_generation,
        "refresh_token_pepper": settings.refresh_token_pepper,
        "internal_runtime_notify_token": settings.internal_runtime_notify_token,
    }
    go_synced = False

    def _rollback_secrets() -> None:
        try:
            if prev_disk_data is not None:
                with secrets_file_lock(sec_path):
                    write_secrets_atomic(sec_path, prev_disk_data)
            for attr, val in prev_settings_snapshot.items():
                setattr(settings, attr, val)
            try:
                core_client.push_runtime_snapshot_best_effort(db=db)
            except Exception as push_exc:
                logger.debug("轮换回滚后回推 Go 快照略过: %s", push_exc)
        except Exception as rb_exc:
            logger.error("轮换失败回滚 secrets.json 异常: %s", rb_exc)

    try:
        with secrets_file_lock(sec_path):
            data = _read_secrets_file(sec_path, strict=True) if sec_path.exists() else {}
            prev_disk_data = dict(data)
            for k, _label, _rot in ALL_SECRET_SPECS:
                if not data.get(k):
                    existing_val = str(getattr(settings, k, "") or "")
                    if existing_val:
                        data[k] = existing_val

            old_value = str(data.get(clean_key) or getattr(settings, clean_key, "") or "")

            if clean_key == "strm_signing_key":
                next_gen = max(1, int(float(data.get("strm_signing_key_generation") or 1))) + 1
                if not immediate_revoke_old and old_value:
                    # Phase 4-3 (dot §1.3): Push-Before-Switch!
                    # Step 1: Publish new verification key alongside current signing key so Go accepts BOTH BEFORE switching signer!
                    settings.strm_signing_key_prev = new_value
                    settings.strm_signing_key_prev_expires_at = int(time.time()) + max(60, int(grace_seconds))
                    settings.strm_signing_key_generation = next_gen
                    ack = core_client.push_runtime_snapshot_best_effort(db=db)
                    go_synced, has_active_go = _evaluate_go_ack(ack)
                    if require_go_ack and has_active_go and not go_synced:
                        raise RuntimeError("Go 数据面未确认接收新旧双钥验证配置，已中止切换签发密钥")
                    data["strm_signing_key"] = new_value
                    data["strm_signing_key_prev"] = old_value
                    data["strm_signing_key_prev_expires_at"] = str(int(time.time()) + max(60, int(grace_seconds)))
                else:
                    # Suspected leak: immediately revoke old key with ZERO grace period!
                    data["strm_signing_key"] = new_value
                    data["strm_signing_key_prev"] = ""
                    data["strm_signing_key_prev_expires_at"] = "0"
                data["strm_signing_key_generation"] = str(next_gen)
            else:
                data[clean_key] = new_value
                if clean_key == "jwt_secret_key":
                    next_jwt_gen = max(1, int(float(data.get("jwt_secret_key_generation") or 1))) + 1
                    data["jwt_secret_key_generation"] = str(next_jwt_gen)

            write_secrets_atomic(sec_path, data)

        # Reload atomically into memory
        reload_secrets_into_settings(sec_path)

        # Immediately push fresh runtime snapshot to Go via core_client bridge (release SQLite write lock first!)
        final_ack = core_client.push_runtime_snapshot_best_effort(db=db)
        final_ok, final_has_go = _evaluate_go_ack(final_ack)
        if final_has_go:
            go_synced = final_ok
            if require_go_ack and not final_ok:
                raise RuntimeError("Go 数据面未确认应用新密钥快照，已自动回滚")

        operation_logs.write_operation_log(
            db,
            module="credentials",
            action="rotate",
            status="success",
            trigger="manual",
            target_type="secret",
            target_id=clean_key,
            target_name=clean_key,
            summary=f"已轮换密钥 {clean_key}（前置备份：{backup_res.get('filename')}）",
            detail={
                "key": clean_key,
                "backup_filename": backup_res.get("filename"),
                "new_length": len(new_value),
                "immediate_revoke_old": bool(immediate_revoke_old),
                "go_synced": go_synced,
            },
            duration_ms=int((time.monotonic() - t0) * 1000),
        )
        db.commit()
    except Exception as exc:
        _rollback_secrets()
        db.rollback()
        if hasattr(exc, "http_status"):
            raise
        raise bad_request("CREDENTIAL_BACKUP_FAILED", f"轮换密钥 {clean_key} 失败并已安全回滚：{exc}") from exc

    affected_strm_count = (
        _count_affected_strm_entries(db) if (clean_key == "strm_signing_key" and immediate_revoke_old) else 0
    )
    msg = _format_rotate_secret_message(
        clean_key,
        immediate_revoke_old=bool(immediate_revoke_old),
        grace_seconds=grace_seconds,
        affected_strm_count=affected_strm_count,
        backup_filename=backup_res.get("filename"),
    )

    return {
        "ok": True,
        "key": clean_key,
        "rotated_at": _iso(datetime.now(timezone.utc)),
        "new_length": len(new_value),
        "backup_filename": backup_res.get("filename"),
        "go_synced": go_synced,
        "immediate_revoke_old": bool(immediate_revoke_old),
        "affected_strm_count": affected_strm_count,
        "rebuild_strm_required": bool(clean_key == "strm_signing_key" and immediate_revoke_old),
        "relogin_required": clean_key in {"jwt_secret_key", "refresh_token_pepper"},
        "message": msg,
    }


def rotate_credential_encryption_key_staged(
    db: Session,
    *,
    confirm: bool = False,
    retire_old_key: bool = False,
    precreated_backup_filename: str | None = None,
) -> dict[str, Any]:
    """Phase 4-3 (dot §1.3 / P0-3): 凭据加密主密钥分阶段轮换（禁环境变量钉死、显式纯新钥重加密 + 独立纯 K2 全表核验后退役旧钥）。"""
    from cryptography.fernet import Fernet, InvalidToken, MultiFernet
    from app.core.crypto import ENC_PREFIX, _derive_fernet_key, is_encrypted
    from app.core.settings import _read_secrets_file, reload_secrets_into_settings, secrets_file_lock, write_secrets_atomic

    if not bool(confirm):
        raise bad_request("CREDENTIAL_ROTATE_CONFIRM_REQUIRED", "凭据主密钥重加密必须显式传入 confirm=true")
    _assert_key_not_env_pinned("credential_encryption_key")

    if precreated_backup_filename:
        backup_name = _verify_precreated_backup_contains_secrets(precreated_backup_filename)
    else:
        bres = backup_restore.create_backup_snapshot(db, tag="pre-reenc-key", include_secrets=True)
        if not bres.get("ok") or "secrets.json" not in (bres.get("files") or []):
            raise bad_request("CREDENTIAL_BACKUP_FAILED", "重加密前置安全备份失败，已中止")
        backup_name = str(bres["filename"])

    sec_path = secrets_file_path()
    new_enc_key = Fernet.generate_key().decode("ascii")
    new_fernet = Fernet(_derive_fernet_key(new_enc_key))
    prev_disk_data: dict[str, str] | None = None
    prev_enc = settings.credential_encryption_key
    prev_enc_old = settings.credential_encryption_key_prev

    try:
        # Stage 1: Write new primary key + keep old key in credential_encryption_key_prev (both decryptable)
        with secrets_file_lock(sec_path):
            data = _read_secrets_file(sec_path, strict=True) if sec_path.exists() else {}
            prev_disk_data = dict(data)
            old_key = str(data.get("credential_encryption_key") or settings.credential_encryption_key or "").strip()
            data["credential_encryption_key"] = new_enc_key
            if old_key:
                data["credential_encryption_key_prev"] = old_key
            write_secrets_atomic(sec_path, data)
        reload_secrets_into_settings(sec_path)

        decryptor = (
            MultiFernet([new_fernet, Fernet(_derive_fernet_key(old_key))])
            if old_key
            else new_fernet
        )

        # Stage 2: Batch re-encrypt every row across ALL EncryptedText storage specs strictly using NEW primary key K2
        reencrypted_fields = 0
        existing_tables = set(sa_inspect(db.connection()).get_table_names())
        for table_name, _label, pk_col, cols, _name_col, _jcols, _nn in _ENCRYPTED_STORAGE_SPECS:
            if table_name not in existing_tables:
                continue
            rows = db.execute(text(f"SELECT {pk_col}, {', '.join(cols)} FROM {table_name} ORDER BY {pk_col} ASC")).mappings().all()
            for row in rows:
                updates: dict[str, Any] = {}
                for col in cols:
                    raw_val = row.get(col)
                    if not raw_val or not isinstance(raw_val, str):
                        continue
                    if is_encrypted(raw_val):
                        token = raw_val[len(ENC_PREFIX) :]
                        plain = decryptor.decrypt(token.encode("ascii")).decode("utf-8")
                    else:
                        plain = raw_val
                    new_cipher = f"{ENC_PREFIX}{new_fernet.encrypt(plain.encode('utf-8')).decode('ascii')}"
                    updates[col] = new_cipher
                    reencrypted_fields += 1
                if updates:
                    set_sql = ", ".join(f"{c} = :val_{c}" for c in updates)
                    params = {f"val_{c}": v for c, v in updates.items()}
                    params["pk_val"] = row[pk_col]
                    db.execute(text(f"UPDATE {table_name} SET {set_sql} WHERE {pk_col} = :pk_val"), params)
        db.commit()

        # Stage 3: Optionally retire old key ONLY AFTER pure Fernet(K2) independently decrypts EVERY cell with 0 failures!
        if retire_old_key:
            pure_k2_failures = 0
            for table_name, _label, pk_col, cols, _name_col, _jcols, _nn in _ENCRYPTED_STORAGE_SPECS:
                if table_name not in existing_tables:
                    continue
                rows = db.execute(text(f"SELECT {pk_col}, {', '.join(cols)} FROM {table_name} ORDER BY {pk_col} ASC")).mappings().all()
                for row in rows:
                    for col in cols:
                        raw_val = row.get(col)
                        if not raw_val or not isinstance(raw_val, str):
                            continue
                        if not is_encrypted(raw_val):
                            pure_k2_failures += 1
                            continue
                        try:
                            new_fernet.decrypt(raw_val[len(ENC_PREFIX) :].encode("ascii"))
                        except (InvalidToken, ValueError, UnicodeError):
                            pure_k2_failures += 1
            if pure_k2_failures > 0:
                raise RuntimeError(f"独立新主钥（K2）全表核验发现 {pure_k2_failures} 项密文无法仅靠新钥解密，拒绝退役旧密钥")
            settings.credential_encryption_key_prev = ""
            post_audit = audit_credential_encryption(db)
            if post_audit["corrupted_count"] > 0 or not post_audit.get("inspect_ok", True):
                raise RuntimeError(f"新密钥核验发现 {post_audit['corrupted_count']} 项异常密文，拒绝退役旧密钥")
            with secrets_file_lock(sec_path):
                data2 = _read_secrets_file(sec_path, strict=True)
                data2["credential_encryption_key_prev"] = ""
                write_secrets_atomic(sec_path, data2)
            reload_secrets_into_settings(sec_path)
    except Exception as exc:
        db.rollback()
        if prev_disk_data is not None:
            with secrets_file_lock(sec_path):
                write_secrets_atomic(sec_path, prev_disk_data)
        settings.credential_encryption_key = prev_enc
        settings.credential_encryption_key_prev = prev_enc_old
        raise bad_request("CREDENTIAL_BACKUP_FAILED", f"分阶段凭据重加密失败并已安全回滚：{exc}") from exc

    return {
        "ok": True,
        "backup_filename": backup_name,
        "reencrypted_fields": reencrypted_fields,
        "old_key_retired": bool(retire_old_key),
        "note": "历史旧备份仍依赖轮换前的安全备份密钥方可解密，退役旧钥前请确认新备份已留存",
    }


def cleanup_legacy_drive_account_secrets(db: Session, *, dry_run: bool = False) -> dict[str, Any]:
    """v2.19.0 凭据硬化（第 24 条）+ v2.20 R2-139：支持 dry_run=True 只读预览，绝不修改数据库与 config_json。"""
    from app.extensions.runtime.adapter_registry import AdapterRegistry
    from app.services.drive_accounts import sanitize_drive_config_legacy_secrets

    accounts = list(db.scalars(select(DriveAccount).order_by(DriveAccount.id.asc())).all())
    cleaned_accounts = 0
    cleaned_fields_total = 0
    details: list[dict[str, Any]] = []

    for acc in accounts:
        raw_json = str(getattr(acc, "config_json", "") or "").strip()
        if not raw_json:
            continue
        try:
            cfg = json.loads(raw_json)
        except Exception as exc:
            logger.debug("解析账号 config_json 失败 account_id=%s err=%s", acc.id, exc)
            continue
        if not isinstance(cfg, dict):
            continue
        cleaned_cfg, removed = sanitize_drive_config_legacy_secrets(cfg)
        if not removed:
            continue
        if not dry_run:
            acc.config_json = json.dumps(cleaned_cfg, ensure_ascii=False)
            try:
                re_cookie = AdapterRegistry.serialize_config(acc.drive_type, cleaned_cfg)
                if re_cookie.strip():
                    acc.cookie = re_cookie
            except Exception as exc:
                logger.debug("清理历史凭据后重序列化 cookie 略过 account_id=%s err=%s", acc.id, exc)
        cleaned_accounts += 1
        cleaned_fields_total += len(removed)
        details.append(
            {
                "account_id": int(acc.id),
                "account_name": str(acc.name or ""),
                "drive_type": str(acc.drive_type or ""),
                "removed_fields": removed,
            }
        )

    if dry_run:
        summary = (
            f"历史明文凭据预演（dry_run）：扫描 {len(accounts)} 个账号，预计清理 {cleaned_accounts} 个账号共 {cleaned_fields_total} 项残留字段（未写入数据库）"
            if cleaned_accounts > 0
            else f"历史明文凭据预演（dry_run）：扫描 {len(accounts)} 个账号，未发现明文密码或掩码残渣"
        )
        return {
            "ok": True,
            "dry_run": True,
            "scanned": len(accounts),
            "cleaned_accounts": cleaned_accounts,
            "cleaned_fields": cleaned_fields_total,
            "details": details,
            "message": summary,
        }

    db.flush()
    summary = (
        f"历史明文凭据清理完成：扫描 {len(accounts)} 个账号，清理 {cleaned_accounts} 个账号共 {cleaned_fields_total} 项残留字段"
        if cleaned_accounts > 0
        else f"历史明文凭据检查完成：扫描 {len(accounts)} 个账号，未发现明文密码或掩码残渣"
    )
    try:
        operation_logs.write_operation_log(
            db,
            module="credentials",
            action="cleanup_legacy",
            status="success",
            trigger="manual",
            target_type="drive_accounts",
            target_id="all",
            target_name="drive_accounts.config_json",
            summary=summary,
            detail={
                "scanned": len(accounts),
                "cleaned_accounts": cleaned_accounts,
                "cleaned_fields": cleaned_fields_total,
                "details": details,
            },
        )
    except Exception as exc:
        logger.debug("写入历史凭据清理 oplog 失败: %s", exc)

    return {
        "ok": True,
        "dry_run": False,
        "scanned": len(accounts),
        "cleaned_accounts": cleaned_accounts,
        "cleaned_fields": cleaned_fields_total,
        "details": details,
        "message": summary,
    }


# ---------------------------------------------------------------- v2.34.0 / v2.35.1: 全表存量明文凭据审计、一键安全加密与坏密文清理

# (table_name, table_label, pk_col, cols, name_col, empty_json_cols, not_null_cols)
_ENCRYPTED_STORAGE_SPECS: tuple[
    tuple[str, str, str, tuple[str, ...], str | None, frozenset[str], frozenset[str]], ...
] = (
    ("drive_accounts", "网盘账号", "id", ("cookie", "config_json"), "name", frozenset(), frozenset({"cookie"})),
    ("external_media_targets", "外部媒体库", "id", ("token", "password", "secret", "api_key", "extra_config_json"), "name", frozenset({"extra_config_json"}), frozenset()),
    ("resource_search_sources", "资源搜索源", "id", ("config_json",), "key", frozenset({"config_json"}), frozenset({"config_json"})),
    ("hdhive_accounts", "HDHive 账号", "id", ("app_secret", "access_token", "refresh_token"), "name", frozenset(), frozenset()),
    ("subreq_channel_states", "求片通道配置", "id", ("config_json",), "channel", frozenset({"config_json"}), frozenset()),
    ("tmdb_settings", "TMDB 配置", "id", ("config_json",), None, frozenset({"config_json"}), frozenset()),
    ("notification_settings", "通知推送配置", "id", ("config_json",), None, frozenset({"config_json"}), frozenset()),
    ("openlist_settings", "OpenList 配置", "id", ("token",), None, frozenset(), frozenset()),
    ("plugin_configs", "转存插件配置", "id", ("config_json",), None, frozenset({"config_json"}), frozenset()),
    ("sync_plugin_configs", "同步插件配置", "id", ("config_json",), None, frozenset({"config_json"}), frozenset()),
    ("system_configs", "系统配置", "id", ("config_json",), "config_key", frozenset({"config_json"}), frozenset()),
    ("drive_account_token_locks", "网盘令牌刷新锁", "account_id", ("refresh_token",), "owner", frozenset(), frozenset()),
    ("edge_gateway_nodes", "边缘网关节点", "id", ("secret_encrypted", "prev_secret_encrypted"), "name", frozenset(), frozenset({"secret_encrypted"})),
)


def audit_credential_encryption(db: Session, *, include_all: bool = False) -> dict[str, Any]:
    """只读直查底层 SQL，统计凭据表的 Fernet 加密、存量明文与异常密文分布（绝不伪绿、绝不截断清理目标）。"""
    inspect_ok = True
    inspect_error = ""
    try:
        existing_tables = set(sa_inspect(db.connection()).get_table_names())
    except Exception as exc:
        logger.warning("audit_credential_encryption inspect tables failed: %s", exc)
        existing_tables = set()
        inspect_ok = False
        inspect_error = str(exc) or type(exc).__name__

    encrypted_ok = 0
    plaintext_items: list[dict[str, Any]] = []
    corrupted_items: list[dict[str, Any]] = []
    scanned_tables = 0

    for table_name, table_label, pk_col, cols, name_col, _json_cols, _nn_cols in _ENCRYPTED_STORAGE_SPECS:
        if table_name not in existing_tables:
            continue
        scanned_tables += 1
        select_cols = [pk_col, *cols]
        if name_col and name_col not in select_cols:
            select_cols.append(name_col)
        col_sql = ", ".join(select_cols)
        rows = db.execute(text(f"SELECT {col_sql} FROM {table_name} ORDER BY {pk_col} ASC")).mappings().all()
        for row in rows:
            row_id = int(row[pk_col])
            row_label = str(row.get(name_col) or f"#{row_id}") if name_col else f"#{row_id}"
            for col in cols:
                state = verify_encrypted_secret(row.get(col))
                if state == "empty":
                    continue
                if state == "encrypted_ok":
                    encrypted_ok += 1
                elif state == "plaintext":
                    plaintext_items.append(
                        {
                            "table": table_name,
                            "table_label": table_label,
                            "row_id": row_id,
                            "label": row_label,
                            "column": col,
                        }
                    )
                else:
                    corrupted_items.append(
                        {
                            "table": table_name,
                            "table_label": table_label,
                            "row_id": row_id,
                            "label": row_label,
                            "column": col,
                            "hint": "密文与当前 credential_encryption_key 不匹配，可一键清理重置或到对应设置页重新保存",
                        }
                    )

    return {
        "inspect_ok": inspect_ok,
        "inspect_error": inspect_error,
        "scanned_tables": scanned_tables,
        "encrypted_ok": encrypted_ok,
        "plaintext_count": len(plaintext_items),
        "corrupted_count": len(corrupted_items),
        "all_encrypted": inspect_ok and scanned_tables > 0 and len(plaintext_items) == 0 and len(corrupted_items) == 0,
        "plaintext_items": plaintext_items if include_all else plaintext_items[:100],
        "corrupted_items": corrupted_items if include_all else corrupted_items[:100],
    }


def encrypt_plaintext_credentials(
    db: Session,
    *,
    dry_run: bool = False,
    create_backup: bool = True,
    precreated_backup_filename: str | None = None,
) -> dict[str, Any]:
    """v2.34.0 / PM-19: 一键安全加密数据库中全部存量明文凭据（幂等、支持预建流式备份、真实记录耗时）。"""
    import time

    t0 = time.monotonic()
    before = audit_credential_encryption(db)
    if dry_run:
        msg = (
            f"明文凭据加密预演：发现 {before['plaintext_count']} 个存量明文字段、{before['corrupted_count']} 个异常密文字段（未写入数据库）"
            if before["plaintext_count"] > 0 or before["corrupted_count"] > 0
            else f"明文凭据加密预演：全部 {before['encrypted_ok']} 个凭据字段均已 Fernet 加密，无存量明文"
        )
        return {
            "ok": True,
            "dry_run": True,
            "backup_filename": None,
            "encrypted_fields": 0,
            "affected_rows": 0,
            "before": before,
            "after": before,
            "message": msg,
        }

    if before["plaintext_count"] == 0:
        return {
            "ok": True,
            "dry_run": False,
            "backup_filename": None,
            "encrypted_fields": 0,
            "affected_rows": 0,
            "before": before,
            "after": before,
            "message": (
                f"当前无存量明文凭据（已加密 {before['encrypted_ok']} 项"
                + (f"，另有 {before['corrupted_count']} 项异常密文可一键清理" if before["corrupted_count"] else "")
                + "）"
            ),
        }

    backup_filename: str | None = str(precreated_backup_filename or "").strip() or None
    if create_backup and not backup_filename:
        try:
            backup_res = backup_restore.create_backup_snapshot(db, tag="pre-enc-upgrade", include_secrets=True)
            files = list(backup_res.get("files") or [])
            if not backup_res.get("ok") or "secrets.json" not in files:
                raise RuntimeError("前置备份未包含 secrets.json，已中止加密升级")
            backup_filename = str(backup_res.get("filename") or "") or None
        except Exception as exc:
            logger.error("一键加密明文凭据前自动备份失败: %s", exc)
            raise bad_request("CREDENTIAL_BACKUP_FAILED", f"加密升级前自动安全备份失败，已中止：{exc}") from exc

    existing_tables = set(sa_inspect(db.connection()).get_table_names())
    encrypted_fields = 0
    affected_row_keys: set[tuple[str, int]] = set()

    for table_name, _label, pk_col, cols, _name_col, _json_cols, _nn_cols in _ENCRYPTED_STORAGE_SPECS:
        if table_name not in existing_tables:
            continue
        col_sql = ", ".join([pk_col, *cols])
        rows = db.execute(text(f"SELECT {col_sql} FROM {table_name} ORDER BY {pk_col} ASC")).mappings().all()
        for row in rows:
            row_id = int(row[pk_col])
            updates: dict[str, str] = {}
            for col in cols:
                raw_val = row.get(col)
                if verify_encrypted_secret(raw_val) == "plaintext":
                    enc_val = encrypt_secret(str(raw_val))
                    if enc_val and enc_val != raw_val:
                        updates[col] = enc_val
            if not updates:
                continue
            set_clause = ", ".join(f"{col} = :v_{col}" for col in updates)
            params: dict[str, Any] = {"row_id": row_id, **{f"v_{k}": v for k, v in updates.items()}}
            db.execute(text(f"UPDATE {table_name} SET {set_clause} WHERE {pk_col} = :row_id"), params)
            encrypted_fields += len(updates)
            affected_row_keys.add((table_name, row_id))

    db.flush()
    after = audit_credential_encryption(db)
    summary = (
        f"存量明文凭据加密完成：加密 {encrypted_fields} 个字段（涉及 {len(affected_row_keys)} 条记录）"
        + (f"，已自动生成前置备份 {backup_filename}" if backup_filename else "")
    )
    try:
        operation_logs.write_operation_log(
            db,
            module="credentials",
            action="encrypt_plaintext",
            status="success",
            trigger="manual",
            target_type="credentials",
            duration_ms=int((time.monotonic() - t0) * 1000),
            target_id="all",
            target_name="database_credentials",
            summary=summary,
            detail={
                "encrypted_fields": encrypted_fields,
                "affected_rows": len(affected_row_keys),
                "backup_filename": backup_filename,
                "remaining_plaintext": after["plaintext_count"],
                "corrupted_count": after["corrupted_count"],
            },
        )
    except Exception as exc:
        logger.debug("写入明文凭据加密 oplog 失败: %s", exc)

    return {
        "ok": True,
        "dry_run": False,
        "backup_filename": backup_filename,
        "encrypted_fields": encrypted_fields,
        "affected_rows": len(affected_row_keys),
        "before": before,
        "after": after,
        "message": summary,
    }


def cleanup_undecryptable_credentials(
    db: Session,
    *,
    dry_run: bool = True,
    create_backup: bool = True,
    targets: list[dict[str, Any]] | None = None,
    precreated_backup_filename: str | None = None,
) -> dict[str, Any]:
    """D-8 / PM-19 / Phase 4-3 (B-05): 扫描并安全重置全部无法解密的陈旧密文字段（突破 100 条截断盲区）。"""
    before = audit_credential_encryption(db, include_all=True)

    filter_keys: set[tuple[str, int, str]] | None = None
    if targets:
        filter_keys = set()
        for item in targets:
            if not isinstance(item, dict):
                continue
            tbl = str(item.get("table") or "").strip()
            col = str(item.get("column") or "").strip()
            try:
                rid = int(item.get("row_id"))
            except (TypeError, ValueError) as exc:
                logger.debug("cleanup_undecryptable_credentials skip invalid target row_id=%r: %s", item.get("row_id"), exc)
                continue
            if tbl and col:
                filter_keys.add((tbl, rid, col))

    matched_items = [
        item
        for item in before["corrupted_items"]
        if filter_keys is None or (item["table"], int(item["row_id"]), item["column"]) in filter_keys
    ]

    if dry_run:
        msg = (
            f"异常密文清理预演：发现 {len(matched_items)} 个无法解密的陈旧密文字段（未写入数据库）"
            if matched_items
            else "异常密文清理预演：未发现无法解密的异常密文字段"
        )
        return {
            "ok": True,
            "dry_run": True,
            "backup_filename": None,
            "cleaned_fields": 0,
            "affected_rows": 0,
            "matched_items": matched_items,
            "cleaned_items": [],
            "before": before,
            "after": before,
            "message": msg,
        }

    if not matched_items:
        return {
            "ok": True,
            "dry_run": False,
            "backup_filename": None,
            "cleaned_fields": 0,
            "affected_rows": 0,
            "matched_items": [],
            "cleaned_items": [],
            "before": before,
            "after": before,
            "message": "当前无无法解密的异常密文字段，无需清理",
        }

    backup_filename: str | None = str(precreated_backup_filename or "").strip() or None
    if create_backup and not backup_filename:
        try:
            backup_res = backup_restore.create_backup_snapshot(db, tag="pre-clean-corrupt", include_secrets=True)
            files = list(backup_res.get("files") or [])
            if not backup_res.get("ok") or "secrets.json" not in files:
                raise RuntimeError("前置备份未包含 secrets.json，已中止异常密文清理")
            backup_filename = str(backup_res.get("filename") or "") or None
        except Exception as exc:
            logger.error("异常密文清理前自动备份失败: %s", exc)
            raise bad_request("CREDENTIAL_BACKUP_FAILED", f"异常密文清理前自动安全备份失败，已中止：{exc}") from exc

    existing_tables = set(sa_inspect(db.connection()).get_table_names())
    cleaned_fields = 0
    affected_row_keys: set[tuple[str, int]] = set()
    cleaned_items: list[dict[str, Any]] = []

    for table_name, table_label, pk_col, cols, name_col, empty_json_cols, not_null_cols in _ENCRYPTED_STORAGE_SPECS:
        if table_name not in existing_tables:
            continue
        select_cols = [pk_col, *cols]
        if name_col and name_col not in select_cols:
            select_cols.append(name_col)
        col_sql = ", ".join(select_cols)
        rows = db.execute(text(f"SELECT {col_sql} FROM {table_name} ORDER BY {pk_col} ASC")).mappings().all()
        for row in rows:
            row_id = int(row[pk_col])
            row_label = str(row.get(name_col) or f"#{row_id}") if name_col else f"#{row_id}"
            updates: dict[str, str | None] = {}
            for col in cols:
                if filter_keys is not None and (table_name, row_id, col) not in filter_keys:
                    continue
                if verify_encrypted_secret(row.get(col)) != "corrupted":
                    continue
                if col in empty_json_cols:
                    updates[col] = encrypt_secret("{}")
                elif col in not_null_cols:
                    updates[col] = ""
                else:
                    updates[col] = None
                cleaned_items.append(
                    {
                        "table": table_name,
                        "table_label": table_label,
                        "row_id": row_id,
                        "label": row_label,
                        "column": col,
                        "reset_to": "encrypted_empty_json"
                        if col in empty_json_cols
                        else ("empty_string" if col in not_null_cols else "null"),
                    }
                )
            if not updates:
                continue
            set_clause = ", ".join(f"{col} = :v_{col}" for col in updates)
            params: dict[str, Any] = {"row_id": row_id, **{f"v_{k}": v for k, v in updates.items()}}
            db.execute(text(f"UPDATE {table_name} SET {set_clause} WHERE {pk_col} = :row_id"), params)
            cleaned_fields += len(updates)
            affected_row_keys.add((table_name, row_id))

    db.flush()
    after = audit_credential_encryption(db)
    summary = (
        f"异常密文清理完成：已安全重置 {cleaned_fields} 个坏密文字段（涉及 {len(affected_row_keys)} 条记录）"
        + (f"，前置备份 {backup_filename}" if backup_filename else "")
    )
    try:
        operation_logs.write_operation_log(
            db,
            module="credentials",
            action="cleanup_undecryptable",
            status="success",
            trigger="manual",
            target_type="credentials",
            target_id="corrupted",
            target_name="database_credentials",
            summary=summary,
            detail={
                "cleaned_fields": cleaned_fields,
                "affected_rows": len(affected_row_keys),
                "backup_filename": backup_filename,
                "cleaned_items": cleaned_items,
                "remaining_corrupted": after["corrupted_count"],
            },
        )
    except Exception as exc:
        logger.debug("写入异常密文清理 oplog 失败: %s", exc)

    return {
        "ok": True,
        "dry_run": False,
        "backup_filename": backup_filename,
        "cleaned_fields": cleaned_fields,
        "affected_rows": len(affected_row_keys),
        "matched_items": matched_items,
        "cleaned_items": cleaned_items,
        "before": before,
        "after": after,
        "message": summary,
    }
