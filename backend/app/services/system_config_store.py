"""P5 (Batch D2): 统一 SystemConfig 强类型配置仓（TypedConfigStore）。

职责：
1. 统一封装 `system_configs` 表的读取、校验、敏感字段加密（enc:v1:）与前端掩码展示；
2. 严守 AGENTS.md §8 #5（反“伪绿/伪空”）：
   - 行不存在或空值 -> 返回 `model_cls()` 默认实例；
   - JSON 损坏、校验失败或密文解密失败 -> 记录带 `config_key` 的明确 WARNING，
     `strict=True` 时显式抛出 `ConfigCorruptedError`，严禁静默把解密失败伪装成未配置；
3. 100% 保持底层 `config_key` 与 JSON 字段名兼容既有存量数据与 `backup_restore.py`。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.crypto import (
    _UndecryptableSentinel,
    decrypt_secret,
    encrypt_secret,
    is_encrypted,
    verify_encrypted_secret,
)
from app.models.system_config import SystemConfig

logger = logging.getLogger(__name__)

TModel = TypeVar("TModel", bound=BaseModel)


class ConfigCorruptedError(RuntimeError):
    """系统配置损坏或密文无法解密时抛出的显式异常（strict=True）。"""

    def __init__(self, config_key: str, reason: str) -> None:
        self.config_key = str(config_key or "")
        self.reason = str(reason or "配置损坏")
        super().__init__(f"系统配置 [{self.config_key}] 读取失败：{self.reason}")


def read_config_raw(db: Session, key: str, *, strict: bool = False) -> Any | None:
    """安全读取并解析 SystemConfig 原始 JSON（兼容 dict/list，拦截整列解密失败与坏 JSON）。"""
    row = db.execute(select(SystemConfig).where(SystemConfig.config_key == key)).scalars().first()
    if row is None:
        return None
    raw = row.config_json
    if isinstance(raw, _UndecryptableSentinel):
        reason = getattr(raw, "crypto_error", "") or "整列密文与当前主密钥不匹配"
        logger.warning("系统配置 [%s] 整列解密失败：%s", key, reason)
        if strict:
            raise ConfigCorruptedError(key, reason)
        return None
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return json.loads(str(raw))
    except (ValueError, TypeError) as exc:
        logger.warning("系统配置 [%s] JSON 解析失败：%s", key, exc)
        if strict:
            raise ConfigCorruptedError(key, f"JSON 解析失败: {exc}") from exc
        return None


def write_config_raw(
    db: Session,
    key: str,
    payload: Any,
    *,
    commit: bool = False,
) -> None:
    """统一 upsert SystemConfig 原始 JSON。"""
    encoded = json.dumps(payload, ensure_ascii=False)
    row = db.execute(select(SystemConfig).where(SystemConfig.config_key == key)).scalars().first()
    if row is None:
        db.add(SystemConfig(config_key=key, config_json=encoded))
    else:
        row.config_json = encoded
    db.flush()
    if commit:
        db.commit()


class TypedConfigStore(Generic[TModel]):
    """基于 Pydantic Model 的 SystemConfig 强类型配置仓。"""

    def __init__(
        self,
        key: str,
        model_cls: type[TModel],
        *,
        secret_fields: tuple[str, ...] = (),
        description: str = "",
    ) -> None:
        self.key = str(key or "").strip()
        if not self.key:
            raise ValueError("TypedConfigStore key 不能为空")
        self.model_cls = model_cls
        self.secret_fields = tuple(str(f).strip() for f in (secret_fields or ()) if str(f).strip())
        self.description = str(description or "")

    def load(self, db: Session, *, strict: bool = False) -> TModel:
        """读取并校验配置；行不存在返回默认值；损坏/解密失败记录 WARNING（strict=True 时抛 ConfigCorruptedError）。"""
        parsed = read_config_raw(db, self.key, strict=strict)
        if parsed is None:
            return self.model_cls()
        if not isinstance(parsed, dict):
            reason = f"期望 JSON 对象，实际为 {type(parsed).__name__}"
            logger.warning("系统配置 [%s] 类型异常：%s", self.key, reason)
            if strict:
                raise ConfigCorruptedError(self.key, reason)
            return self.model_cls()

        data = dict(parsed)
        for field_name in self.secret_fields:
            raw_val = data.get(field_name)
            if raw_val is None or raw_val == "":
                continue
            s_val = str(raw_val)
            if is_encrypted(s_val):
                state = verify_encrypted_secret(s_val)
                if state == "corrupted":
                    reason = f"敏感字段 {field_name} 密文解密失败（主密钥不匹配或密文损坏）"
                    logger.warning("系统配置 [%s] %s", self.key, reason)
                    if strict:
                        raise ConfigCorruptedError(self.key, reason)
                    data[field_name] = ""
                else:
                    decrypted = decrypt_secret(s_val, table="system_configs", field=f"{self.key}.{field_name}")
                    data[field_name] = decrypted if decrypted is not None else ""

        try:
            return self.model_cls.model_validate(data)
        except ValidationError as exc:
            logger.warning("系统配置 [%s] 校验失败：%s", self.key, exc)
            if strict:
                raise ConfigCorruptedError(self.key, f"字段校验失败: {exc}") from exc
            return self.model_cls()

    def save(
        self,
        db: Session,
        value: TModel | dict[str, Any],
        *,
        commit: bool = False,
    ) -> TModel:
        """校验 -> 加密 secret_fields（enc:v1:）-> upsert SystemConfig。"""
        model = value if isinstance(value, self.model_cls) else self.model_cls.model_validate(value or {})
        dumped = model.model_dump(mode="json")
        for field_name in self.secret_fields:
            raw_val = dumped.get(field_name)
            if raw_val is None or str(raw_val) == "":
                continue
            dumped[field_name] = encrypt_secret(str(raw_val))
        write_config_raw(db, self.key, dumped, commit=commit)
        return model

    def load_masked(self, db: Session, *, strict: bool = False) -> dict[str, Any]:
        """读取并对 secret_fields 统一掩码（***）+ 附加 has_<field>: bool，供前端安全展示。"""
        model = self.load(db, strict=strict)
        out = model.model_dump(mode="json")
        for field_name in self.secret_fields:
            raw_val = str(out.get(field_name) or "")
            has_val = bool(raw_val.strip())
            out[field_name] = "***" if has_val else ""
            out[f"has_{field_name}"] = has_val
        return out


__all__ = [
    "ConfigCorruptedError",
    "TypedConfigStore",
    "read_config_raw",
    "write_config_raw",
]
