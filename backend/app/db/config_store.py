"""底层 SystemConfig 原始 JSON 读写原语（位于 app/db 层，供 core 与 services 共用，消除 core -> services 反向依赖）。"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.crypto import UndecryptableSentinel
from app.models.system_config import SystemConfig

logger = logging.getLogger(__name__)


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
    if isinstance(raw, UndecryptableSentinel):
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


__all__ = [
    "ConfigCorruptedError",
    "read_config_raw",
    "write_config_raw",
]
