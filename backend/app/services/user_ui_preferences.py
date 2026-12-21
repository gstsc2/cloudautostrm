"""v3.3.2 (UX-INV-4): 单用户单行 UI 偏好持久化服务。

设计红线：
1. 键名固定 `user_ui_preferences:{user_id}`（<= 30 字符，适配 SystemConfig.config_key String(64) 唯一索引）；
2. `GET` 纯只读查询（严禁调 `get_or_create_system_config` 触发隐式 INSERT/flush），20 线程并发首次加载零写锁；
3. `PATCH` 强类型白名单（extra="forbid"）+ 浅合并后 UTF-8 明文硬限 <= 8,192 B（Fernet 密文 ~11 KiB << MySQL TEXT 64 KiB）；
4. 单用户首次并发创建走 `begin_nested()` + `IntegrityError` 捕获重试一次；
5. 不进入声明式备份白名单（防跨实例导入 user_id 串号），删用户时联动清理。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import delete as sa_delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.models.system_config import SystemConfig
from app.schemas.system_settings import UserUiPreferencesOut

logger = logging.getLogger(__name__)

UI_PREFERENCES_KEY_PREFIX = "user_ui_preferences:"
MAX_UI_PREFERENCES_BYTES = 8192

_ALLOWED_FIELDS = frozenset(UserUiPreferencesOut.model_fields.keys())


def ui_preferences_config_key(user_id: int) -> str:
    return f"{UI_PREFERENCES_KEY_PREFIX}{int(user_id)}"


def _parse_prefs_row(row: SystemConfig | None) -> dict[str, Any]:
    defaults = UserUiPreferencesOut().model_dump()
    if row is None:
        return defaults
    raw_text = getattr(row, "config_json", None) or ""
    if not raw_text:
        return defaults
    try:
        parsed = json.loads(raw_text)
    except (TypeError, ValueError) as exc:
        logger.warning("user_ui_preferences 解析失败，回退默认值 key=%s err=%s", getattr(row, "config_key", ""), exc)
        return defaults
    if not isinstance(parsed, dict):
        return defaults
    filtered = {k: v for k, v in parsed.items() if k in _ALLOWED_FIELDS}
    try:
        return UserUiPreferencesOut(**{**defaults, **filtered}).model_dump()
    except Exception as exc:
        logger.warning("user_ui_preferences 字段校验失败，回退默认值 key=%s err=%s", getattr(row, "config_key", ""), exc)
        return defaults


_VALID_DRAMA_SAVEPATH_MODES = frozenset({"transfer", "library"})


def _serialize_and_validate(merged: dict[str, Any]) -> tuple[dict[str, Any], str]:
    raw_mode = merged.get("drama_savepath_mode")
    if raw_mode is not None:
        cleaned_mode = str(raw_mode).strip().lower()
        if not cleaned_mode:
            merged = {**merged, "drama_savepath_mode": None}
        elif cleaned_mode not in _VALID_DRAMA_SAVEPATH_MODES:
            raise bad_request("VALIDATION_ERROR", "追剧默认保存路径偏好仅支持 transfer（转存目录）或 library（直达媒体库）")
        else:
            merged = {**merged, "drama_savepath_mode": cleaned_mode}
    try:
        validated = UserUiPreferencesOut(**merged).model_dump()
    except Exception as exc:
        raise bad_request("VALIDATION_ERROR", f"界面偏好参数无效：{exc}") from exc
    raw = json.dumps(validated, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) > MAX_UI_PREFERENCES_BYTES:
        raise bad_request(
            "VALIDATION_ERROR",
            f"界面偏好配置体积超出 {MAX_UI_PREFERENCES_BYTES} 字节上限，请精简布局或筛选偏好",
        )
    return validated, raw


def get_user_ui_preferences(db: Session, *, user_id: int) -> dict[str, Any]:
    """纯只读查询单用户 UI 偏好（未命中直接返回默认值，零 INSERT / 零写锁）。"""
    key = ui_preferences_config_key(user_id)
    row = db.execute(select(SystemConfig).where(SystemConfig.config_key == key).limit(1)).scalars().first()
    return _parse_prefs_row(row)


def update_user_ui_preferences(db: Session, *, user_id: int, patch: dict[str, Any]) -> dict[str, Any]:
    """浅合并并持久化单用户 UI 偏好（支持首建并发 savepoint 重试与 8 KiB 硬限）。"""
    key = ui_preferences_config_key(user_id)
    clean_patch = {k: v for k, v in (patch or {}).items() if k in _ALLOWED_FIELDS}
    row = db.execute(select(SystemConfig).where(SystemConfig.config_key == key).limit(1)).scalars().first()
    current = _parse_prefs_row(row)
    validated, raw = _serialize_and_validate({**current, **clean_patch})

    if row is not None:
        row.config_json = raw
        db.flush()
        return validated

    try:
        with db.begin_nested():
            item = SystemConfig(config_key=key, config_json=raw)
            db.add(item)
            db.flush()
        return validated
    except IntegrityError:
        existing = db.execute(select(SystemConfig).where(SystemConfig.config_key == key).limit(1)).scalars().first()
        if existing is None:
            raise
        retry_current = _parse_prefs_row(existing)
        retry_validated, retry_raw = _serialize_and_validate({**retry_current, **clean_patch})
        existing.config_json = retry_raw
        db.flush()
        return retry_validated


def delete_user_ui_preferences(db: Session, *, user_id: int) -> None:
    """删除用户时联动清理该用户的 UI 偏好记录。"""
    key = ui_preferences_config_key(user_id)
    db.execute(sa_delete(SystemConfig).where(SystemConfig.config_key == key))
