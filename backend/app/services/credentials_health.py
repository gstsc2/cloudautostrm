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
    "refresh_token_pepper",
    "internal_runtime_notify_token",
)

ALL_SECRET_SPECS: tuple[tuple[str, str, bool], ...] = (
    ("jwt_secret_key", "JWT 访问令牌签名密钥", True),
    ("refresh_token_pepper", "Refresh Token 哈希盐", True),
    ("internal_runtime_notify_token", "内部运行时回调令牌", True),
    ("credential_encryption_key", "网盘凭据 Fernet 加密主密钥（不可轮换）", False),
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


def rotate_secret_key(
    db: Session,
    key: str,
    *,
    confirm: bool = False,
) -> dict[str, Any]:
    """安全轮换指定密钥（强制前置 include_secrets 备份 + 严禁轮换 credential_encryption_key）。"""
    clean_key = str(key or "").strip()
    if clean_key == "credential_encryption_key":
        raise bad_request(
            "CREDENTIAL_KEY_ROTATION_FORBIDDEN",
            "禁止轮换 credential_encryption_key：变更该主密钥会导致数据库中所有已加密网盘凭据无法解密",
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

    # 1. 强制前置含 secrets.json 的安全备份，备份失败直接中止
    try:
        tag = f"pre-rot-{clean_key[:8]}"
        backup_res = backup_restore.create_backup_snapshot(db, tag=tag, include_secrets=True)
        files = list(backup_res.get("files") or [])
        if not backup_res.get("ok") or "secrets.json" not in files:
            raise RuntimeError("前置备份未包含 secrets.json，已中止轮换")
    except Exception as exc:
        logger.error("轮换密钥前自动备份失败 key=%s err=%s", clean_key, exc)
        raise bad_request("CREDENTIAL_BACKUP_FAILED", f"轮换前自动安全备份失败，已中止：{exc}") from exc

    # 2. 生成新密钥并原子写入 secrets.json
    sec_path = secrets_file_path()
    data: dict[str, str] = {}
    if sec_path.exists():
        loaded = json.loads(sec_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = {str(k): str(v) for k, v in loaded.items() if isinstance(k, str) and isinstance(v, str)}
    new_value = secrets.token_urlsafe(48)
    data[clean_key] = new_value
    # 保证其余 3 键原样存在
    for k, _label, _rot in ALL_SECRET_SPECS:
        if not data.get(k):
            existing_val = str(getattr(settings, k, "") or "")
            if existing_val:
                data[k] = existing_val

    tmp = sec_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except Exception as chmod_exc:
        logger.debug("chmod secrets tmp skipped: %s", chmod_exc)
    tmp.replace(sec_path)

    # 3. 立即热更新内存中的 settings，使旧 JWT / pepper / notify token 即刻失效
    setattr(settings, clean_key, new_value)

    try:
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
            detail={"key": clean_key, "backup_filename": backup_res.get("filename"), "new_length": len(new_value)},
        )
    except Exception as exc:
        logger.debug("write credentials rotate oplog failed: %s", exc)

    return {
        "ok": True,
        "key": clean_key,
        "rotated_at": _iso(datetime.now(timezone.utc)),
        "new_length": len(new_value),
        "backup_filename": backup_res.get("filename"),
        "relogin_required": clean_key in {"jwt_secret_key", "refresh_token_pepper"},
        "message": (
            f"已成功轮换 {clean_key}，旧登录令牌已立即失效，请重新登录"
            if clean_key == "jwt_secret_key"
            else f"已成功轮换 {clean_key}（已自动生成前置备份 {backup_res.get('filename')}）"
        ),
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
    ("external_media_targets", "外部媒体库", "id", ("token", "password", "secret", "api_key"), "name", frozenset(), frozenset()),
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


def audit_credential_encryption(db: Session) -> dict[str, Any]:
    """只读直查底层 SQL，统计 12 张凭据表的 Fernet 加密、存量明文与异常密文分布（绝不暴露明文）。"""
    try:
        existing_tables = set(sa_inspect(db.connection()).get_table_names())
    except Exception as exc:
        logger.debug("audit_credential_encryption inspect tables failed: %s", exc)
        existing_tables = set()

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
        "scanned_tables": scanned_tables,
        "encrypted_ok": encrypted_ok,
        "plaintext_count": len(plaintext_items),
        "corrupted_count": len(corrupted_items),
        "all_encrypted": len(plaintext_items) == 0 and len(corrupted_items) == 0,
        "plaintext_items": plaintext_items[:100],
        "corrupted_items": corrupted_items[:100],
    }


def encrypt_plaintext_credentials(
    db: Session,
    *,
    dry_run: bool = False,
    create_backup: bool = True,
) -> dict[str, Any]:
    """v2.34.0: 一键安全加密数据库中全部存量明文凭据（幂等、跳过已加密/异常密文、默认强制前置含密钥备份）。"""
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

    backup_filename: str | None = None
    if create_backup:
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
) -> dict[str, Any]:
    """D-8: 扫描并安全重置当前主密钥无法解密的陈旧密文字段（绝不触碰正常密文与明文，默认前置含密钥备份）。"""
    before = audit_credential_encryption(db)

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

    backup_filename: str | None = None
    if create_backup:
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
