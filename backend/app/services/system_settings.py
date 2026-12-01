from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.system_config import SystemConfig


logger = logging.getLogger(__name__)

SAVE_RULE_CONFIG_KEY = "save_rules"
MONITOR_ORGANIZE_CONFIG_KEY = "monitor_organize"


def _load_json(payload: str | None) -> dict[str, Any]:
    if not payload:
        return {}
    try:
        data = json.loads(payload)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def get_or_create_system_config(db: Session, *, config_key: str) -> SystemConfig:
    item = db.execute(select(SystemConfig).where(SystemConfig.config_key == str(config_key)).limit(1)).scalars().first()
    if item is not None:
        return item
    item = SystemConfig(config_key=str(config_key), config_json=json.dumps({}, ensure_ascii=False))
    db.add(item)
    db.flush()
    return item


def load_save_rule_config(item: SystemConfig) -> dict[str, object]:
    raw = _load_json(item.config_json)
    return {
        "enable_skip_transferred_history": bool(raw.get("enable_skip_transferred_history") or False),
    }


def get_save_rule_runtime_config(db: Session) -> dict[str, object]:
    item = get_or_create_system_config(db, config_key=SAVE_RULE_CONFIG_KEY)
    return load_save_rule_config(item)


def update_save_rule_config(db: Session, *, payload: dict[str, Any]) -> SystemConfig:
    item = get_or_create_system_config(db, config_key=SAVE_RULE_CONFIG_KEY)
    raw = _load_json(item.config_json)
    if "enable_skip_transferred_history" in payload and payload.get("enable_skip_transferred_history") is not None:
        raw["enable_skip_transferred_history"] = bool(payload.get("enable_skip_transferred_history"))
    item.config_json = json.dumps(raw, ensure_ascii=False)
    db.flush()
    return item


def _monitor_organize_payload(db: Session) -> tuple[Any, dict[str, Any]]:
    item = get_or_create_system_config(db, config_key=MONITOR_ORGANIZE_CONFIG_KEY)
    return item, _load_json(item.config_json)


def get_variety_episode_mode(db: Session) -> str:
    """F-149：读取综艺集号策略。DB 配置 > 环境变量 > 默认（per_period）。"""
    from app.services.monitor_organize.episode_seq import (
        DEFAULT_VARIETY_EPISODE_MODE,
        normalize_variety_mode,
    )

    _item, raw = _monitor_organize_payload(db)
    stored = raw.get("variety_episode_mode")
    if stored:
        return normalize_variety_mode(stored)
    try:
        from app.core.settings import settings

        return normalize_variety_mode(getattr(settings, "monitor_variety_episode_mode", ""))
    except Exception as exc:  # 读环境变量失败不影响整理，回落默认
        logger.warning("读取 MONITOR_VARIETY_EPISODE_MODE 失败，使用默认值：%s", exc)
        return DEFAULT_VARIETY_EPISODE_MODE


def get_variety_episode_mode_with_source(db: Session) -> tuple[str, str]:
    """返回 (mode, source)，source ∈ {db, env, default}，供接口回显用。"""
    from app.services.monitor_organize.episode_seq import (
        DEFAULT_VARIETY_EPISODE_MODE,
        normalize_variety_mode,
    )

    _item, raw = _monitor_organize_payload(db)
    if raw.get("variety_episode_mode"):
        return normalize_variety_mode(raw.get("variety_episode_mode")), "db"
    try:
        from app.core.settings import settings

        env_value = str(getattr(settings, "monitor_variety_episode_mode", "") or "").strip()
    except Exception as exc:
        logger.warning("读取 MONITOR_VARIETY_EPISODE_MODE 失败：%s", exc)
        env_value = ""
    if env_value:
        return normalize_variety_mode(env_value), "env"
    return DEFAULT_VARIETY_EPISODE_MODE, "default"


def update_variety_episode_mode(db: Session, *, mode: str) -> str:
    """写入综艺集号策略（非法值抛 ValueError，由路由层翻成 400）。"""
    from app.services.monitor_organize.episode_seq import VARIETY_EPISODE_MODES, normalize_variety_mode

    text = str(mode or "").strip().lower()
    if text not in VARIETY_EPISODE_MODES:
        raise ValueError(f"不支持的集号策略：{mode}（可选 {'/'.join(VARIETY_EPISODE_MODES)}）")
    item, raw = _monitor_organize_payload(db)
    raw["variety_episode_mode"] = normalize_variety_mode(text)
    item.config_json = json.dumps(raw, ensure_ascii=False)
    db.flush()
    return raw["variety_episode_mode"]
