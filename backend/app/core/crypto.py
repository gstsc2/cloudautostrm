"""业务凭据落库透明加解密模块（Fernet AES-128-CBC + HMAC-SHA256）。

设计要点：
- 主密钥来源优先级：环境变量 `CREDENTIAL_ENCRYPTION_KEY` > `backend/data/secrets.json` 中的 `credential_encryption_key`（首次启动自动生成，0600 权限）。
- 密文统一带 `enc:v1:` 前缀：
  - 写入时幂等加密（空值或已加密值不重复加密）；
  - 读取时向后兼容存量明文（不带 `enc:v1:` 前缀的旧记录原样透传，下次写入自动升级为密文）。
- SQLAlchemy `EncryptedText` TypeDecorator 可直接挂在模型 `Text` 列上实现全链路透明加解密。
- `drive_accounts` 全盘加密：`v2.33.0` 移除内置 Go `/app/dl302` 后默认对全部 10 大网盘开启落库加密（`DRIVE_CREDENTIALS_ENCRYPT_ALL` 默认 `1`），读取侧仍透明兼容历史明文行。
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import Text, event
from sqlalchemy.types import TypeDecorator

logger = logging.getLogger(__name__)

ENC_PREFIX = "enc:v1:"
DL302_SHARED_DRIVE_TYPES = frozenset({"115", "cloud189", "cloud139", "quark", "uc", "guangya"})


def _derive_fernet_key(raw_secret: str) -> bytes:
    """将任意密钥字符串规范化为合法 32-byte urlsafe base64 Fernet 密钥。"""
    s = str(raw_secret or "").strip()
    if not s:
        raise RuntimeError("credential_encryption_key 为空")
    raw_bytes = s.encode("utf-8")
    try:
        decoded = base64.urlsafe_b64decode(raw_bytes)
        if len(decoded) == 32:
            # 已经是标准 Fernet key
            Fernet(raw_bytes)
            return raw_bytes
    except Exception as _exc:
        logger.debug("handled exception at core/crypto.py:42: %s", _exc)
    # 非标准 Fernet 字符串时使用 SHA-256 派生稳定 32 字节密钥
    return base64.urlsafe_b64encode(hashlib.sha256(raw_bytes).digest())


def _get_fernet() -> Fernet:
    """获取主写入 Fernet 实例（Phase 4-3 B-04 / P0-3：以 settings 运行时权威密钥为准，空密钥严格 fail-closed）。"""
    from app.core.settings import settings

    runtime_key = str(getattr(settings, "credential_encryption_key", "") or "").strip()
    env_key = str(os.getenv("CREDENTIAL_ENCRYPTION_KEY") or "").strip()
    raw_key = runtime_key or env_key
    if not raw_key:
        raise RuntimeError("credential_encryption_key 未初始化，拒绝降级使用硬编码或 JWT 密钥")
    return Fernet(_derive_fernet_key(raw_key))


def _get_decrypt_fernet() -> Fernet | MultiFernet:
    """获取解密器：支持凭据密钥分阶段轮换期间同时解密新旧密钥，写入始终只用新密钥。"""
    from app.core.settings import settings

    primary = _get_fernet()
    prev_raw = str(getattr(settings, "credential_encryption_key_prev", "") or "").strip()
    if prev_raw:
        return MultiFernet([primary, Fernet(_derive_fernet_key(prev_raw))])
    return primary


def _looks_like_fernet_ciphertext(text: str) -> bool:
    if not text.startswith(ENC_PREFIX):
        return False
    token = text[len(ENC_PREFIX) :]
    if len(token) < 60:
        return False
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
    except (ValueError, UnicodeError) as exc:
        logger.debug("_looks_like_fernet_ciphertext decode skipped: %s", exc)
        return False
    return len(raw) >= 57 and raw[0] == 0x80


def is_encrypted(value: str | None) -> bool:
    return isinstance(value, str) and value.startswith(ENC_PREFIX)


def verify_encrypted_secret(value: str | None) -> str:
    """只读检测原始落库值状态：empty / plaintext / encrypted_ok / corrupted（绝不打印或返回明文）。"""
    if value is None:
        return "empty"
    text = str(value)
    if text == "":
        return "empty"
    if not text.startswith(ENC_PREFIX):
        return "plaintext"
    token = text[len(ENC_PREFIX) :]
    try:
        _get_decrypt_fernet().decrypt(token.encode("ascii"))
        return "encrypted_ok"
    except (InvalidToken, ValueError, UnicodeError):
        return "corrupted"
    except Exception as exc:
        logger.debug("verify_encrypted_secret unexpected error: %s", exc)
        return "corrupted"


def encrypt_secret(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value)
    if text == "" or _looks_like_fernet_ciphertext(text):
        return text
    token = _get_fernet().encrypt(text.encode("utf-8")).decode("ascii")
    return f"{ENC_PREFIX}{token}"


def _cipher_hint(token: str) -> str:
    """生成不含明文的密文安全指纹（前 6 位 + 长度），便于运维精准定位坏密文。"""
    t = str(token or "")
    if not t:
        return "empty(len=0)"
    prefix = t[:6]
    return f"{prefix}...(len={len(t)})"


class UndecryptableSentinel(str):
    """等价于空字符串 ''，额外携带解密失败上下文，供 ORM load/refresh 钩子补报 table/field/row_id。"""

    crypto_table: str
    crypto_field: str
    crypto_key_hint: str
    crypto_error: str

    def __new__(
        cls,
        *,
        table: str = "",
        field: str = "",
        key_hint: str = "",
        error: str = "",
    ) -> UndecryptableSentinel:
        obj = super().__new__(cls, "")
        obj.crypto_table = table
        obj.crypto_field = field
        obj.crypto_key_hint = key_hint
        obj.crypto_error = error
        return obj


_UndecryptableSentinel = UndecryptableSentinel


def _log_decrypt_failure(
    *,
    table: str = "",
    field: str = "",
    row_id: Any = None,
    label: str = "",
    key_hint: str = "",
    error: str = "",
) -> None:
    target_parts: list[str] = []
    if table and field:
        target_parts.append(f"{table}.{field}")
    elif table:
        target_parts.append(table)
    elif field:
        target_parts.append(field)
    if row_id is not None:
        target_parts.append(f"id={row_id}")
    if label:
        target_parts.append(f"label={label}")
    target_desc = " ".join(target_parts) if target_parts else "unknown"
    reason = error or "主密钥与密文不匹配"
    logger.error(
        "凭据解密失败 [%s] key_hint=%s：%s，请核对 secrets.json 或 CREDENTIAL_ENCRYPTION_KEY",
        target_desc,
        key_hint or "-",
        reason,
        extra={
            "table": table or None,
            "field": field or None,
            "row_id": row_id,
            "label": label or None,
            "key_hint": key_hint or None,
        },
    )


def decrypt_secret(
    value: str | None,
    *,
    table: str = "",
    field: str = "",
    row_id: Any = None,
    label: str = "",
    defer_orm_log: bool = False,
) -> str | None:
    if value is None:
        return None
    text = str(value)
    if not text.startswith(ENC_PREFIX):
        return text
    token = text[len(ENC_PREFIX) :]
    try:
        return _get_decrypt_fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken:
        hint = _cipher_hint(token)
        if defer_orm_log:
            return _UndecryptableSentinel(
                table=table,
                field=field,
                key_hint=hint,
                error="主密钥与密文不匹配",
            )
        _log_decrypt_failure(
            table=table,
            field=field,
            row_id=row_id,
            label=label,
            key_hint=hint,
            error="主密钥与密文不匹配",
        )
        return ""
    except Exception as exc:
        hint = _cipher_hint(token)
        err_msg = f"解密异常({type(exc).__name__}: {exc})"
        if defer_orm_log:
            return _UndecryptableSentinel(
                table=table,
                field=field,
                key_hint=hint,
                error=err_msg,
            )
        _log_decrypt_failure(
            table=table,
            field=field,
            row_id=row_id,
            label=label,
            key_hint=hint,
            error=err_msg,
        )
        return ""


def should_encrypt_drive_credentials(drive_type: str | None) -> bool:
    """v2.33.0: Go dl302 已彻底移除，默认对全部 10 大网盘落库凭据开启 Fernet 加密（兼容读取存量明文）。"""
    encrypt_all = str(os.getenv("DRIVE_CREDENTIALS_ENCRYPT_ALL", "1") or "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if encrypt_all:
        return True
    normalized = str(drive_type or "").strip().lower()
    if not normalized:
        return False
    return normalized not in DL302_SHARED_DRIVE_TYPES


class EncryptedText(TypeDecorator):
    """透明落库加密的 Text 字段类型：写库自动 Fernet 加密，读库自动解密并兼容旧明文。"""

    impl = Text
    cache_ok = True

    def __init__(self, table: str = "", field: str = "") -> None:
        super().__init__()
        self.table = str(table or "")
        self.field = str(field or "")

    def process_bind_param(self, value: Any, dialect: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, UndecryptableSentinel):
            raise ValueError(
                f"拒绝把解密失败占位值写回 {self.table}.{self.field}，防止覆盖尚可恢复的密文"
            )
        return encrypt_secret(str(value))

    def process_result_value(self, value: Any, dialect: Any) -> str | None:
        if value is None:
            return None
        return decrypt_secret(
            str(value),
            table=self.table,
            field=self.field,
            defer_orm_log=bool(self.table),
        )


def _flush_orm_decrypt_sentinels(target: Any, *_args: Any) -> None:
    """ORM load/refresh 钩子：将 _UndecryptableSentinel 替换为普通 '' 并补报完整 table/field/row_id/label。"""
    state_dict = getattr(target, "__dict__", None)
    if not isinstance(state_dict, dict):
        return
    sentinel_keys = [k for k, v in state_dict.items() if type(v) is _UndecryptableSentinel]
    if not sentinel_keys:
        return
    row_id = state_dict.get("id")
    if row_id is None:
        row_id = state_dict.get("account_id")
    label_raw = (
        state_dict.get("config_key")
        or state_dict.get("name")
        or state_dict.get("channel")
        or ""
    )
    label = str(label_raw or "")
    default_table = str(getattr(target, "__tablename__", "") or "")
    for attr in sentinel_keys:
        sentinel = state_dict[attr]
        state_dict[attr] = ""
        _log_decrypt_failure(
            table=sentinel.crypto_table or default_table,
            field=sentinel.crypto_field or attr,
            row_id=row_id,
            label=label,
            key_hint=sentinel.crypto_key_hint,
            error=sentinel.crypto_error,
        )


def attach_orm_decrypt_audit(base_cls: Any) -> None:
    """挂接 DeclarativeBase 的 load/refresh 事件，实现 D-8 精准表/字段/记录 ID 解密失败定位。"""
    event.listen(base_cls, "load", _flush_orm_decrypt_sentinels, propagate=True)
    event.listen(base_cls, "refresh", _flush_orm_decrypt_sentinels, propagate=True)
