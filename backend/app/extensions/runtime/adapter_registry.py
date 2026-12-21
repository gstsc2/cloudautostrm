from __future__ import annotations

import json
import logging
from typing import Any

from app.extensions.adapters.adapter_factory import AdapterFactory

logger = logging.getLogger(__name__)


class AdapterRegistry:
    _DL302_LEGACY_PATH_DRIVE_TYPES = {"115", "cloud189", "cloud139", "quark", "uc", "guangya"}
    _DL302_CACHE_PATH_KEY = "lsdir_cache_path"
    _DL302_LEGACY_CACHE_PATH_KEYS = ("302_path", "302Path")

    @staticmethod
    def _adapter_class(drive_type: str):
        return AdapterFactory.get_adapter_class(drive_type, include_plugins=True)

    @classmethod
    def get_drive_type_meta(cls, drive_type: str) -> dict[str, Any]:
        adapter_class = cls._adapter_class(drive_type)
        if adapter_class is None:
            return {
                "code": drive_type,
                "drive_name": drive_type,
                "class_name": "",
                "config_format": "raw",
                "default_config": {"cookie": ""},
                "config_fields": [],
                "supports_sign_in": False,
                "sign_in_note": "",
            }
        return {
            "code": drive_type,
            "class_name": adapter_class.__name__,
            **adapter_class.get_config_meta(),
        }

    @staticmethod
    def supported_drive_types(*, include_openlist_plugin: bool = False) -> list[dict[str, Any]]:
        keys = list(AdapterFactory.ADAPTER_MAP.keys())
        if include_openlist_plugin and "openlist" in AdapterFactory.PLUGIN_ADAPTER_MAP:
            keys.append("openlist")
        return [AdapterRegistry.get_drive_type_meta(key) for key in keys]

    @staticmethod
    def detect_drive_type(url: str) -> str | None:
        return AdapterFactory.get_drive_type_by_url(url)

    _NON_CREDENTIAL_CONFIG_KEYS = {
        "lsdir_cache_path",
        "static_lsdir_cache_path",
        "strm_scan_path",
        "strm_output_subdir",
        "302_path",
        "302Path",
        "cas_root_dir",
        "family_id",
        "familyId",
        "scan_concurrency",
        "scan_rps",
        "recycle_password",
        "default_transfer_dir",
        "default_library_root",
        "dl2_weight",
        "proxy_url",
        "dl2_max_qps",
        "dl2_daily_redirect_limit",
        "account_group",
        "base_url",
        "mount_whitelist",
        "transport_mode",
        "link_ttl_sec",
        "seed_max_file_size_gb",
        "seed_min_free_gb",
        "daily_share_limit",
        "always_proxy",
    }
    _ALT_CREDENTIAL_KEYS = (
        "refresh_token",
        "access_token",
        "query_token",
        "token",
        "ssoncookie",
        "cookiejar",
        "password",
    )

    @classmethod
    def _looks_like_alt_kv_cookie(cls, raw_cookie: str, config: dict[str, Any], primary_key: str) -> bool:
        first_chunk = raw_cookie.split(";", 1)[0].strip()
        if "=" not in first_chunk:
            return False
        first_key = first_chunk.split("=", 1)[0].strip()
        if not first_key or first_key == primary_key:
            return False
        return first_key in config or first_key in cls._ALT_CREDENTIAL_KEYS

    @classmethod
    def deserialize_cookie(cls, drive_type: str, cookie: str | None) -> dict[str, Any]:
        meta = cls.get_drive_type_meta(drive_type)
        config = dict(meta.get("default_config", {}) or {})
        raw_cookie = str(cookie or "").strip()
        if not raw_cookie:
            return config
        primary_key = cls._primary_config_key(meta)
        if meta.get("config_format") == "kv" or cls._looks_like_alt_kv_cookie(raw_cookie, config, primary_key):
            parsed: dict[str, Any] = {}
            for chunk in raw_cookie.split(";"):
                chunk = chunk.strip()
                if not chunk or "=" not in chunk:
                    continue
                key, value = chunk.split("=", 1)
                parsed[key.strip()] = value.strip()
            for key, default_value in config.items():
                if key not in parsed:
                    continue
                if isinstance(default_value, bool):
                    config[key] = str(parsed[key]).strip().lower() in ("1", "true", "yes", "on")
                elif isinstance(default_value, int) and not isinstance(default_value, bool):
                    try:
                        config[key] = int(parsed[key])
                    except ValueError:
                        config[key] = parsed[key]
                else:
                    config[key] = parsed[key]
            for key, value in parsed.items():
                if key not in config:
                    config[key] = value
            return config
        config[primary_key] = raw_cookie
        return config

    @classmethod
    def merge_cookie_into_existing(
        cls,
        drive_type: str,
        cookie: str,
        existing_config: dict[str, Any] | None,
        secret_keys: set[str] | frozenset[str],
    ) -> dict[str, Any]:
        """Rotate credentials from a top-level cookie string while preserving non-credential keys (e.g. always_proxy)."""
        deserialized = cls.deserialize_cookie(drive_type, cookie)
        if not existing_config:
            return deserialized
        default_cfg = dict(cls.get_drive_type_meta(drive_type).get("default_config", {}) or {})
        merged = dict(existing_config)
        for dk, dv in deserialized.items():
            if dk in secret_keys or dk not in existing_config or dv != default_cfg.get(dk):
                merged[dk] = dv
        return cls.normalize_config(drive_type, merged)

    @classmethod
    def normalize_config(cls, drive_type: str, config: dict[str, Any] | None) -> dict[str, Any]:
        meta = cls.get_drive_type_meta(drive_type)
        result = dict(meta.get("default_config", {}) or {})
        source_keys = set((config or {}).keys())
        for key, value in (config or {}).items():
            result[key] = value
        return cls._normalize_legacy_dl302_aliases(drive_type, result, source_keys)

    @classmethod
    def _normalize_legacy_dl302_aliases(
        cls,
        drive_type: str,
        config: dict[str, Any],
        source_keys: set[str] | None = None,
    ) -> dict[str, Any]:
        normalized_drive_type = str(drive_type or "").strip().lower()
        if normalized_drive_type not in cls._DL302_LEGACY_PATH_DRIVE_TYPES:
            return config

        result = dict(config or {})
        explicit_keys = source_keys or set()
        if cls._DL302_CACHE_PATH_KEY in explicit_keys:
            cache_path = result.get(cls._DL302_CACHE_PATH_KEY)
        else:
            cache_path = None
            for legacy_key in cls._DL302_LEGACY_CACHE_PATH_KEYS:
                if legacy_key in explicit_keys:
                    cache_path = result.get(legacy_key)
                    break
            if cache_path is not None:
                result[cls._DL302_CACHE_PATH_KEY] = cache_path

        for legacy_key in cls._DL302_LEGACY_CACHE_PATH_KEYS:
            result.pop(legacy_key, None)
        return result

    @staticmethod
    def retention_days(config: dict[str, Any], key: str, default: int = 30) -> int:
        # Preserve the distinction between an omitted key and JSON null.
        value = config[key] if key in config else default
        if type(value) is str and value.isascii() and value.isdecimal() and len(value) <= 3:
            value = int(value)
        if type(value) is not int or not 1 <= value <= 365:
            raise ValueError(f"{key} 保留天数须为 1 到 365 的整数，已停止自动清理")
        return value

    @classmethod
    def parse_config_json(cls, drive_type: str, config_json: str | None, cookie: str | None = None) -> dict[str, Any]:
        if config_json:
            try:
                payload = json.loads(config_json)
                if isinstance(payload, dict):
                    return cls.normalize_config(drive_type, payload)
            except json.JSONDecodeError as exc:
                logger.debug("parse_config_json decode failed drive_type=%s: %s", drive_type, exc)
        return cls.deserialize_cookie(drive_type, cookie)

    @classmethod
    def _has_alt_credentials(cls, meta: dict[str, Any], payload: dict[str, Any], primary_key: str) -> bool:
        secret_keys = {
            str(f.get("key") or "")
            for f in (meta.get("config_fields") or [])
            if f.get("secret") and str(f.get("key") or "") not in cls._NON_CREDENTIAL_CONFIG_KEYS
        }
        candidate_keys = (set(cls._ALT_CREDENTIAL_KEYS) | secret_keys) - {primary_key}
        return any(cls._keep_value(payload.get(key)) for key in candidate_keys if key in payload)

    @classmethod
    def serialize_config(cls, drive_type: str, config: dict[str, Any] | None) -> str:
        meta = cls.get_drive_type_meta(drive_type)
        payload = cls.normalize_config(drive_type, config)
        if meta.get("config_format") == "kv":
            parts: list[str] = []
            for key, value in payload.items():
                if key in cls._NON_CREDENTIAL_CONFIG_KEYS:
                    continue
                if not cls._keep_value(value):
                    continue
                parts.append(f"{key}={str(value).strip() if not isinstance(value, bool) else str(value)}")
            return ";".join(parts)
        primary_key = cls._primary_config_key(meta)
        primary_value = str(payload.get(primary_key, "") or "").strip()
        if primary_value:
            return primary_value
        if cls._has_alt_credentials(meta, payload, primary_key):
            parts = []
            for key, value in payload.items():
                if key == primary_key or key in cls._NON_CREDENTIAL_CONFIG_KEYS:
                    continue
                if not cls._keep_value(value):
                    continue
                parts.append(f"{key}={str(value).strip() if not isinstance(value, bool) else str(value)}")
            return ";".join(parts)
        return ""

    @staticmethod
    def _primary_config_key(meta: dict[str, Any]) -> str:
        fields = meta.get("config_fields") or []
        if fields and fields[0].get("key"):
            return str(fields[0]["key"])
        defaults = meta.get("default_config") or {}
        if defaults:
            return next(iter(defaults.keys()))
        return "cookie"

    @staticmethod
    def _keep_value(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and not isinstance(value, bool):
            return True
        return str(value or "").strip() != ""
