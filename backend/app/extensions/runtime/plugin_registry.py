from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models.plugin_definition import PluginDefinition
from app.services.custom_plugins import (
    CUSTOM_SOURCE_TYPE,
    get_custom_plugins_dir,
    load_custom_plugin_module,
    resolve_plugin_class,
    run_custom_plugin_safely,
)
from app.services.plugin_triggers import extract_plugin_class_metadata


class PluginRegistry:
    def __init__(self, db: Session):
        self.db = db

    @staticmethod
    def _definition_snapshot(definition: PluginDefinition) -> dict[str, Any]:
        return {
            "id": int(getattr(definition, "id", 0) or 0),
            "plugin_key": str(getattr(definition, "plugin_key", "") or ""),
            "module_name": str(getattr(definition, "module_name", "") or ""),
            "source_type": str(getattr(definition, "source_type", "") or ""),
            "version": str(getattr(definition, "version", "") or "") or None,
            "installed": bool(getattr(definition, "installed", False)),
        }

    @staticmethod
    def _config_snapshot(config: Any) -> dict[str, Any]:
        return {
            "id": int(getattr(config, "id", 0) or 0),
            "enabled": bool(getattr(config, "enabled", False)),
            "priority": int(getattr(config, "priority", 0) or 0),
            "runtime_status": str(getattr(config, "runtime_status", "") or "") or None,
            "last_error": str(getattr(config, "last_error", "") or "") or None,
            "last_checked_at": getattr(config, "last_checked_at", None),
        }

    def load_active_plugins(self, *, trigger_type: str = "cas") -> list[dict[str, Any]]:
        rows = (
            self.db.execute(
                select(PluginDefinition)
                .options(selectinload(PluginDefinition.config))
                .where(PluginDefinition.installed.is_(True))
                .order_by(PluginDefinition.plugin_key.asc())
            )
            .scalars()
            .all()
        )
        items: list[dict[str, Any]] = []
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for definition in rows:
            config = definition.config
            if config is None or not config.enabled:
                continue
            try:
                if definition.source_type == CUSTOM_SOURCE_TYPE:
                    plugin_path = get_custom_plugins_dir('cas', create=False) / f'{definition.module_name}.py'
                    if not plugin_path.exists():
                        raise FileNotFoundError(f'自定义插件文件不存在：{plugin_path.name}')
                    module = load_custom_plugin_module('cas', definition.module_name, plugin_path)
                else:
                    module = __import__(f'app.extensions.plugins.{definition.module_name}', fromlist=['*'])
                plugin_class = resolve_plugin_class(module, definition.module_name)
                if plugin_class is None:
                    raise AttributeError(f'插件模块 {definition.module_name} 缺少主类定义')
                declared_trigger, _cat, _dc = extract_plugin_class_metadata(
                    plugin_class, plugin_key=definition.plugin_key, default_trigger="cas"
                )
                if declared_trigger != trigger_type:
                    continue
                payload = json.loads(config.config_json) if config.config_json else {}
                if definition.source_type == CUSTOM_SOURCE_TYPE:
                    ok_init, plugin = run_custom_plugin_safely(
                        definition.plugin_key,
                        "__init__",
                        lambda cls=plugin_class, kw=payload: cls(**kw),
                        timeout_sec=10.0,
                    )
                    if not ok_init or plugin is None:
                        raise RuntimeError("自定义插件初始化失败、超时或已触发自动熔断")
                else:
                    plugin = plugin_class(**payload)
                config.runtime_status = 'active' if getattr(plugin, 'is_active', False) else 'inactive'
                config.last_error = None
                config.last_checked_at = now
                items.append(
                    {
                        'definition': self._definition_snapshot(definition),
                        'config': self._config_snapshot(config),
                        'instance': plugin,
                    }
                )
            except Exception as exc:
                config.runtime_status = 'error'
                config.last_error = str(exc)
                config.last_checked_at = now
        return sorted(items, key=lambda item: int((item.get('config') or {}).get('priority') or 0))
