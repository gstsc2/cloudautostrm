"""v2.61.0 Batch A2: 纯数据库播放加速配置读写模块（零核心磁盘缓存 / 播放引擎依赖）。

使开源控制面在无核心边车（`absent` 态）下仍可正常读写与声明式备份/恢复 `playback_accel_config`；
`playback_accel.py` 保留 100% 兼容 re-export 并维护进程内 TTL 缓存。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.core.playback_contract import DEFAULT_ACCEL_CONFIG, normalize_accel_config
from app.services.system_config_store import read_config_raw, write_config_raw

ACCEL_CONFIG_KEY = "playback_accel_config"


def load_accel_config(db: Session) -> dict[str, Any]:
    """从 system_configs 读取并归一化播放加速配置（纯 DB，不依赖播放核心缓存）。"""
    raw = read_config_raw(db, ACCEL_CONFIG_KEY)
    parsed = raw if isinstance(raw, dict) else {}
    return normalize_accel_config(parsed, strict=False)


def save_accel_config(db: Session, patch: dict[str, Any]) -> dict[str, Any]:
    """合并并落库播放加速配置（commit=False，由调用方事务统一提交）。"""
    current = load_accel_config(db)
    merged = {**current, **{k: v for k, v in (patch or {}).items() if v is not None}}
    cfg = normalize_accel_config(merged, strict=False)
    write_config_raw(db, ACCEL_CONFIG_KEY, cfg, commit=False)
    return cfg


__all__ = [
    "ACCEL_CONFIG_KEY",
    "DEFAULT_ACCEL_CONFIG",
    "load_accel_config",
    "normalize_accel_config",
    "save_accel_config",
]
