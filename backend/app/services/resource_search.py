from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from concurrent.futures import CancelledError
from contextlib import nullcontext
from datetime import datetime
from typing import Any, TYPE_CHECKING

from cachetools import TTLCache
import requests  # noqa: F401  测试与旧代码通过 rs.requests 打桩，保留导入
from sqlalchemy import or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, SessionTransactionOrigin

from app.core.errors import bad_request
from app.core.outbound import load_outbound_proxy_config
from app.services.resource_search_builtin import (
    clear_tg_web_dead_channels, normalize_builtin_server, probe_builtin_or_feed_provider_health, tg_web_metadata,
)
from app.db.session import engine, sqlite_session_holds_write_lock
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.resource_search_source import ResourceSearchSource
from app.services.outbound_probe_coordinator import (
    CircuitOpenError,
    NeutralProbeError,
    outbound_probe_coordinator,
)
from app.services.resource_search_dispatch import (
    DEFAULT_DEEP_SEARCH_DEADLINE_SEC,
    DEFAULT_SEARCH_DEADLINE_SEC,
    circuit_skip_result as _circuit_skip,
    dispatch_provider_search,
    extract_provider_failure_meta as _extract_provider_failure_meta,
    is_non_circuit_provider_error as _is_non_circuit_provider_error,
)
from app.services.resource_grouping import filter_cached_groups, group_suggestions
from app.services.drama_link_stability import run_search_providers
from app.services.resource_share_identity import (
    apply_suggestion_title_filter, dedupe_search_results, sanitize_share_url, score_and_annotate_suggestions,
)
from app.services.resource_search_providers import (  # noqa: F401  向后兼容再导出
    EXTERNAL_TIMEOUT,
    SUPPORTED_CLOUD_TYPES,
    CloudSaverClient,
    PanSouClient,
    ProviderResult,
    SearchProvider,
    _KNOWN_DRIVE_TYPES,
    _iso_to_cst,
    _log_debug,
    _normalize_drive_type,
    _pansou_cloud_type,
    _sanitize_provider_error,
    extract_net_search_items,
    get_provider,
    iter_providers,
    provider_keys,
    register_provider,
)


if TYPE_CHECKING:
    from app.services.subscription_discovery import SearchReport

logger = logging.getLogger(__name__)

# 搜索源 key 列表由插件注册表驱动，新增搜索源只需注册 SearchProvider 插件
SOURCE_KEYS = provider_keys()

# R2-51 / P2: 搜索结果 300s TTL 缓存 + 熔断统一收口至 outbound_probe_coordinator
_SUGGESTIONS_CACHE: TTLCache[tuple[Any, ...], tuple[list[dict[str, Any]], str | None, str]] = TTLCache(
    maxsize=256, ttl=300
)
_SUGGESTIONS_CACHE_LOCK = threading.Lock()
_CIRCUIT_FAIL_THRESHOLD = 3
_CIRCUIT_OPEN_SECONDS = 180.0
_SELF_HOSTED_PROVIDER_KEYS = {"cloudsaver", "pansou", "tg_user"}
_SELF_HOSTED_CIRCUIT_OPEN_SECONDS = 60.0
_LAST_HEALTH_SNAPSHOT: dict[str, Any] | None = None


class _SearchWaiter(threading.Event):
    """A local deadline or an upstream disconnect detaches only this caller."""

    def __init__(self, parent):
        super().__init__()
        self.parent = parent

    def is_set(self):
        return super().is_set() or (self.parent is not None and self.parent.is_set())


class _SearchProbeFailure(RuntimeError):
    """内部探测失败包装异常：携带 ProviderResult / status_code / retry_after_seconds 供协调器记账。"""

    def __init__(
        self,
        result: ProviderResult,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(str(result.error or "search provider failed"))
        self.result = result
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


def clear_suggestions_cache() -> None:
    from app.services.resource_search_health import clear_health_cache

    global _LAST_HEALTH_SNAPSHOT
    clear_health_cache()
    _LAST_HEALTH_SNAPSHOT = None
    with _SUGGESTIONS_CACHE_LOCK:
        _SUGGESTIONS_CACHE.clear()


def reset_search_circuit_breakers() -> None:
    for k in provider_keys():
        outbound_probe_coordinator.reset_source(k)
    for k in _SELF_HOSTED_PROVIDER_KEYS:
        outbound_probe_coordinator.reset_source(k)


def get_last_health_snapshot() -> dict[str, Any] | None:
    return _LAST_HEALTH_SNAPSHOT


def _loads(value: str) -> dict[str, Any]:
    try:
        obj = json.loads(value or "")
        return obj if isinstance(obj, dict) else {}
    except Exception as exc:
        logger.debug("resource_search _loads json failed: %s", exc)
        return {}


def _dumps(value: dict[str, Any]) -> str:
    return json.dumps(value or {}, ensure_ascii=False)


def ensure_default_sources(db: Session, *, persist=True) -> dict[str, ResourceSearchSource]:
    try:
        existing = {r.key: r for r in db.execute(select(ResourceSearchSource)).scalars().all()}
    except OperationalError as e:
        if "no such table: resource_search_sources" not in str(e):
            raise
        ResourceSearchSource.__table__.create(bind=engine, checkfirst=True)
        existing = {r.key: r for r in db.execute(select(ResourceSearchSource)).scalars().all()}
    setup_tx = None
    if persist and db.get_bind().dialect.name == "sqlite":
        tx = db.get_transaction()
        if (tx is not None and tx.origin is SessionTransactionOrigin.AUTOBEGIN
                and not (db.new or db.dirty or db.deleted or db.in_nested_transaction())
                and not sqlite_session_holds_write_lock(db)):
            setup_tx = tx
    for provider in iter_providers():
        key = provider.key
        if key in existing:
            continue
        default_cfg: dict[str, Any] = {}
        if key == "juying":
            default_cfg["server"] = "https://www.jying.top"
        elif key == "re0":
            default_cfg["server"] = "https://re0.me"
        elif key == "tg_user":
            default_cfg["server"] = "monitored"
        row = ResourceSearchSource(key=key, enabled=bool(provider.default_enabled), config_json=_dumps(default_cfg))
        if persist:
            db.add(row)
            db.flush()
            if setup_tx is not None:
                db.info["resource_source_setup_tx"] = setup_tx
        existing[key] = row
    return existing


_MASKED_SECRET_VALUES = frozenset({"***", "******", "••••••••", "********"})


def _is_secret_mask(value: str) -> bool:
    from app.core.net_safety import is_masked_secret_placeholder

    s = str(value or "").strip()
    return (not s) or (s in _MASKED_SECRET_VALUES) or is_masked_secret_placeholder(s)


def _source_configured(key: str, cfg: dict[str, Any], db: Session | None = None) -> bool:
    server = str(cfg.get("server") or "").strip()
    token = str(cfg.get("token") or "").strip()
    username = str(cfg.get("username") or "").strip()
    password = str(cfg.get("password") or "").strip()
    if key == "cloudsaver":
        return bool(server and (token or (username and password)))
    if key == "juying":
        return bool((server or "https://www.jying.top") and token)
    if key == "re0":
        return bool((server or "https://re0.me") and token)
    if key == "torznab":
        return bool(server and token)
    if key == "tg_user":
        from app.services.telegram_user_monitor import is_user_monitor_logged_in

        return is_user_monitor_logged_in(db)
    if key in ("net", "tg_web", "mikan"):
        return True
    return bool(server)


def _resolve_source_drive_scopes_meta(provider: SearchProvider, cfg: dict[str, Any]) -> tuple[list[str], list[str], str]:
    """D-27: 显式区分 `default`（未配置，回落默认作用域）与 `explicit`（用户显式保存，含显式清空 []=不限）。"""
    defaults = [
        dt for dt in _normalize_drive_types(list(getattr(provider, "default_drive_scopes", ()) or ())) if dt in _KNOWN_DRIVE_TYPES
    ]
    if "drive_scopes" in cfg and isinstance(cfg.get("drive_scopes"), list):
        scopes = [dt for dt in _normalize_drive_types(cfg.get("drive_scopes") or []) if dt in _KNOWN_DRIVE_TYPES]
        return scopes, defaults, "explicit"
    return defaults, defaults, "default"


def _resolve_source_drive_scopes(provider: SearchProvider, cfg: dict[str, Any]) -> list[str]:
    """解析搜索源的适用网盘/能力范围（空列表表示不限，适用于全部网盘）。"""
    scopes, _defaults, _src = _resolve_source_drive_scopes_meta(provider, cfg)
    return scopes


def list_sources(db: Session) -> list[dict[str, Any]]:
    rows = ensure_default_sources(db, persist=False)
    out: list[dict[str, Any]] = []
    for provider in iter_providers():
        row = rows[provider.key]
        cfg = _loads(row.config_json or "")
        token_set = bool(str(cfg.get("token") or "").strip())
        password_set = bool(str(cfg.get("password") or "").strip())
        eff_scopes, default_scopes, scope_source = _resolve_source_drive_scopes_meta(provider, cfg)
        item: dict[str, Any] = {
            "key": row.key,
            "enabled": bool(row.enabled),
            "configured": _source_configured(row.key, cfg, db=db),
            "token_configured": token_set,
            "password_configured": password_set,
            "checkin_enabled": (
                bool(row.enabled) and bool(cfg.get("checkin_enabled", True))
                if row.key in ("juying", "re0")
                else bool(cfg.get("checkin_enabled", False))
            ),
            "checkin_is_gambler": bool(cfg.get("checkin_is_gambler", False)),
            "checkin_auth_paused": bool(cfg.get("checkin_auth_paused", False)),
            "checkin_backoff_until": str(cfg.get("checkin_backoff_until") or "").strip() or None,
            "last_checkin_at": str(cfg.get("last_checkin_at") or "").strip() or None,
            "last_checkin_result": str(cfg.get("last_checkin_result") or "").strip() or None,
            "drive_scopes": eff_scopes,
            "default_drive_scopes": default_scopes,
            "drive_scopes_source": scope_source,
            "server": None,
            "username": None,
            "password": None,
            "token": None,
        }
        for f in provider.public_fields:
            if f in provider.secret_fields:
                continue
            item[f] = cfg.get(f) or None
        if row.key == "juying" and not item.get("server"):
            item["server"] = "https://www.jying.top"
        elif row.key == "re0" and not item.get("server"):
            item["server"] = "https://re0.me"
        elif row.key == "tg_web":
            item.update(tg_web_metadata(item.get("server"), load_outbound_proxy_config(db)))
        elif row.key == "tg_user":
            if not item.get("server"):
                item["server"] = "monitored"
            try:
                from app.services.telegram_user_monitor import telegram_user_monitor_manager

                tg_st = telegram_user_monitor_manager.get_status(db)
                item["tg_monitored_chats_count"] = int(tg_st.get("monitored_count") or 0)
                item["tg_monitor_connected"] = bool(tg_st.get("connected"))
                item["tg_monitor_running"] = bool(tg_st.get("running"))
            except Exception as exc:
                logger.debug("read tg_user status meta skipped err=%s", exc)
        # 敏感字段一律脱敏，绝不将 JWT / API Key / 密码明文返给前端
        for sf in provider.secret_fields:
            if str(cfg.get(sf) or "").strip():
                item[sf] = "***"
        out.append(item)
    return out


def update_source(db: Session, key: str, payload: dict[str, Any]) -> ResourceSearchSource:
    key = str(key or "").strip()
    provider = get_provider(key)
    if provider is None:
        raise bad_request("RESOURCE_SEARCH_SOURCE_INVALID", "不支持的搜索源")

    rows = ensure_default_sources(db)
    row = rows[key]
    cfg = _loads(row.config_json or "")

    if "enabled" in payload and payload["enabled"] is not None:
        row.enabled = bool(payload["enabled"])

    if "checkin_enabled" in payload and payload["checkin_enabled"] is not None:
        cfg["checkin_enabled"] = bool(payload["checkin_enabled"])

    # v2.37.12: 聚影 / RE0 主开关关闭时联动关闭每日自动签到，避免停用后仍持续请求触发风控/401
    if key in ("juying", "re0") and not bool(row.enabled):
        cfg["checkin_enabled"] = False

    if "checkin_is_gambler" in payload and payload["checkin_is_gambler"] is not None:
        cfg["checkin_is_gambler"] = bool(payload["checkin_is_gambler"])

    if bool(payload.get("reset_drive_scopes")):
        cfg.pop("drive_scopes", None)
    elif "drive_scopes" in payload and payload["drive_scopes"] is not None:
        raw_scopes = payload["drive_scopes"]
        if isinstance(raw_scopes, (list, tuple, str)):
            cfg["drive_scopes"] = [dt for dt in _normalize_drive_types(list(raw_scopes) if isinstance(raw_scopes, tuple) else raw_scopes) if dt in _KNOWN_DRIVE_TYPES]
        else:
            cfg["drive_scopes"] = []

    from app.core.net_safety import is_same_origin, validate_outbound_url

    non_secret_changed = False
    origin_changed = False
    for f in provider.config_fields:
        if f in provider.secret_fields:
            continue
        if f in payload:
            old_val = str(cfg.get(f) or "").strip()
            cleaned = str(payload[f] or "").strip()
            if f in ("server", "rss_url") and cleaned:
                if key in ("net", "tg_web", "mikan"):
                    cleaned = normalize_builtin_server(key, cleaned)
                elif key == "tg_user":
                    norm_scope = cleaned.lower()
                    if norm_scope not in {"monitored", "all"}:
                        raise bad_request("RESOURCE_SEARCH_SOURCE_INVALID", "tg_user 搜索范围仅支持 monitored（已选监控频道）或 all（全部对话）")
                    cleaned = norm_scope
                elif key == "magnet_rss":
                    feed_urls = [
                        u.strip()
                        for u in cleaned.replace(",", "\n").replace(";", "\n").splitlines()
                        if u.strip()
                    ]
                    if not feed_urls:
                        raise bad_request("RESOURCE_SEARCH_SOURCE_INVALID", f"{key} RSS 地址不能为空")
                    for fu in feed_urls:
                        try:
                            validate_outbound_url(fu.replace("{q}", "1080p"))
                        except ValueError as exc:
                            raise bad_request("RESOURCE_SEARCH_SOURCE_INVALID", f"{key} 站点地址不合法：{exc}") from exc
                    if provider.secret_fields:
                        old_feeds = [
                            u.strip()
                            for u in old_val.replace(",", "\n").replace(";", "\n").splitlines()
                            if u.strip()
                        ]
                        if not old_feeds or any(not any(is_same_origin(nf, of) for of in old_feeds) for nf in feed_urls):
                            origin_changed = True
                else:
                    try:
                        resolve_dns_val: bool | None = None
                        if key in ("juying", "re0"):
                            from app.core.subscription_http import needs_local_dns
                            from app.services.resource_search_providers import _resolve_re0_proxies, resolve_juying_proxies

                            ob_cfg = load_outbound_proxy_config(db)
                            proxies = (
                                resolve_juying_proxies(cleaned, override_cfg=ob_cfg)
                                if key == "juying"
                                else _resolve_re0_proxies(cleaned, override_cfg=ob_cfg)
                            )
                            resolve_dns_val = needs_local_dns(cleaned, proxies)
                        cleaned = validate_outbound_url(cleaned, resolve_dns=resolve_dns_val).rstrip("/")
                    except ValueError as exc:
                        raise bad_request("RESOURCE_SEARCH_SOURCE_INVALID", f"{key} 站点地址不合法：{exc}") from exc
                if provider.secret_fields and key not in ("magnet_rss", "tg_user"):
                    if not old_val or not is_same_origin(cleaned, old_val):
                        origin_changed = True
            if cleaned:
                cfg[f] = cleaned
            else:
                cfg.pop(f, None)
                # Phase 4-3 (D-03): 清空站点地址时同步清空旧密钥，封堵“先清空再改新主机”两步绕过
                if f in ("server", "rss_url") and provider.secret_fields and key != "tg_user":
                    for sf in provider.secret_fields:
                        if sf not in payload or not str(payload.get(sf) or "").strip() or _is_secret_mask(str(payload.get(sf) or "")):
                            cfg.pop(sf, None)
            if old_val != cleaned:
                non_secret_changed = True

    if origin_changed:
        for sf in provider.secret_fields:
            existing_secret = str(cfg.get(sf) or "").strip()
            if not existing_secret:
                continue
            incoming_raw = payload.get(sf) if sf in payload else None
            incoming_str = "" if incoming_raw is None else str(incoming_raw).strip()
            if sf not in payload or not incoming_str or _is_secret_mask(incoming_str):
                raise bad_request(
                    "RESOURCE_SEARCH_SOURCE_INVALID",
                    f"更换 {key} 站点地址时必须重新填写认证凭据（安全策略禁止将已保存密钥发往其他主机）",
                )

    had_token = bool(str(cfg.get("token") or "").strip())
    token_newly_set = False
    secret_changed = False
    for f in provider.secret_fields:
        if f in payload and payload[f] is not None:
            secret = str(payload[f] or "")
            if not _is_secret_mask(secret):
                old_sec = str(cfg.get(f) or "").strip()
                cfg[f] = secret.strip()
                if old_sec != cfg[f]:
                    secret_changed = True
                if f == "token" and not had_token and cfg[f]:
                    token_newly_set = True

    # 凭据或模式字段变更（含清空 X-App-Id / 更新 API Key）或重新开启签到时，解除 401 自动暂停与退避冷却
    if secret_changed or non_secret_changed or payload.get("checkin_enabled") is True:
        _clear_checkin_failure_state(cfg)

    # 首次填入聚影/RE0 凭据且未显式关闭时，自动启用，避免用户填完 Key 以为未生效
    if token_newly_set and key in ("juying", "re0") and payload.get("enabled") is None:
        row.enabled = True

    row.config_json = _dumps(cfg)
    db.flush()
    if key == "tg_web":
        clear_tg_web_dead_channels()
    clear_suggestions_cache()
    return row


def _normalize_source_keys(sources: list[str] | str | None) -> set[str] | None:
    """归一化渠道过滤参数；返回 None 表示不过滤（全部启用的搜索源）。"""
    if sources is None:
        return None
    if isinstance(sources, str):
        parts = [x.strip() for x in sources.split(",")]
    else:
        parts = [str(x or "").strip() for x in sources]
    keys = {x.lower() for x in parts if x}
    keys = {x for x in keys if get_provider(x) is not None}
    return keys or None


def _normalize_drive_types(values: list[str] | str | None) -> list[str]:
    """归一化网盘类型集合（保序去重）。"""
    if values is None:
        return []
    if isinstance(values, str):
        parts = [x.strip() for x in values.split(",")]
    else:
        parts = [str(x or "").strip() for x in values]
    out: list[str] = []
    for p in parts:
        dt = _normalize_drive_type(p)
        if dt and dt not in out:
            out.append(dt)
    return out


def _active_accounts():
    return (DriveAccount.enabled.is_(True), or_(
        DriveAccount.runtime_status == "active", DriveAccount.runtime_status.is_(None),
        DriveAccount.runtime_status == "",
    ))


def list_available_drive_types(db: Session) -> list[str]:
    """当前可用（enabled 且 runtime_status 非异常）的网盘账号类型集合。"""
    raw = db.scalars(select(DriveAccount.drive_type).where(*_active_accounts()))
    return sorted({dt for dt in (_normalize_drive_type(x) for x in raw) if dt})


def _list_active_accounts_by_drive_type(db: Session) -> tuple[dict[str, dict[str, Any]], list[dict[str, str]]]:
    """读取每个网盘的首选活跃账号和支持离线磁力的账号。"""
    rows = db.scalars(select(DriveAccount).where(*_active_accounts()).order_by(
        DriveAccount.priority.asc(), DriveAccount.is_default.desc(), DriveAccount.id.asc(),
    ))
    from app.services.drama_source_reputation import is_sub_player_account

    by_type: dict[str, dict[str, Any]] = {}
    offline_targets: list[dict[str, str]] = []
    for acc in rows:
        if is_sub_player_account(acc):
            continue
        dt = _normalize_drive_type(acc.drive_type)
        if not dt:
            continue
        if dt not in by_type:
            by_type[dt] = {
                "id": int(acc.id),
                "name": str(acc.name or ""),
                "drive_type": dt,
                "priority": int(getattr(acc, "priority", 100) or 100),
                "is_default": bool(acc.is_default),
            }
        adapter_cls = AdapterFactory.ADAPTER_MAP.get(dt)
        if adapter_cls is not None and bool(getattr(adapter_cls, "supports_offline", False)):
            offline_targets.append({"account_name": str(acc.name or ""), "drive_type": dt})
    return by_type, offline_targets


def _check_cancel(event):
    if event is not None and event.is_set():
        raise CancelledError()


def _resolve_search_drives(
    dt_filter: str | None, drive_types: list[str] | str | None,
    enabled_drive_types: list[str], offline_targets: list[dict[str, str]],
) -> tuple[list[str], set[str]]:
    """Include magnet searches when the requested drives support offline downloads."""
    requested_types = _normalize_drive_types(drive_types)
    if dt_filter:
        search_drive_types = [dt_filter]
    elif requested_types:
        valid_req = [x for x in requested_types if x in enabled_drive_types or (x == "magnet" and bool(offline_targets))]
        search_drive_types = valid_req or list(enabled_drive_types)
    else:
        search_drive_types = list(enabled_drive_types)

    offline_drive_types = {str(t.get("drive_type") or "") for t in offline_targets if t.get("drive_type")}
    effective_target_drives: set[str] = set(search_drive_types)
    requested = {dt_filter} if dt_filter else set(requested_types)
    if offline_targets and (not requested or "magnet" in requested or requested & offline_drive_types):
        effective_target_drives.add("magnet")
    return search_drive_types, effective_target_drives


def _item_drive(item: dict[str, Any]) -> str | None:
    hint = _normalize_drive_type(str(item.get("drive_type") or item.get("type") or ""))
    return hint if hint in _KNOWN_DRIVE_TYPES else AdapterRegistry.detect_drive_type(item["shareurl"])


def _collect_provider_results(
    outcomes: list[tuple[int, tuple[str, ProviderResult] | None, Exception | None]],
    keyword: str,
    source_report: SearchReport | None,
) -> tuple[list[dict[str, Any]], dict[str, str], list[str]]:
    search_results: list[dict[str, Any]] = []
    new_tokens: dict[str, str] = {}
    provider_errors_by_source: dict[str, str] = {}
    for _idx, val, fut_exc in outcomes:
        if fut_exc is not None or val is None:
            if source_report is not None:
                source_report.failed = True
            logger.debug("资源搜索并发任务异常跳过: %s", fut_exc)
            continue
        key, result = val
        provider = get_provider(key)
        if source_report is not None:
            source_report.observe(result)
        if result.error:
            label = provider.display_name if provider else key
            # R2-62: 同一来源合并归并，仅保留干净人话短句；技术细节仅打 debug/warning 日志
            clean_err = str(result.error).strip()
            entry_err = clean_err if clean_err.startswith(label) else f"{label} 失败（{clean_err}）"
            provider_errors_by_source.setdefault(label, entry_err)
            logger.warning("资源搜索源异常 source=%s keyword=%s error_class=%s err=%s", key, keyword, result.error_class or "", clean_err)
            if result.detail_debug:
                logger.debug("资源搜索源调试详情 source=%s %s", key, result.detail_debug)
        if result.new_token:
            new_tokens[key] = str(result.new_token)
        for item in result.items:
            if not isinstance(item, dict):
                continue
            item = dict(item)
            if item.get("shareurl"):
                item["shareurl"] = sanitize_share_url(item.get("shareurl"))
            item.setdefault("source", provider.display_name if provider else key)
            item["source_key"] = key
            search_results.append(item)

    provider_errors = list(provider_errors_by_source.values())
    results = dedupe_search_results(search_results)
    return results, new_tokens, provider_errors


def _filter_suggestions_by_drive(
    results: list[dict[str, Any]], *, enabled_drive_types: list[str], allowed_drive_types: set[str],
    offline_targets: list[dict[str, str]], effective_target_drives: set[str],
) -> tuple[list[dict[str, Any]], int, int]:
    filtered: list[dict[str, Any]] = []
    removed_by_accounts = 0
    removed_by_drive_type = 0
    for item in results:
        url = str(item.get("shareurl") or "").strip()
        if not url:
            continue
        # R2-61: 优先复用上游已归一化 type（如 baidupan → baidu）做预过滤，再回退 URL 识别
        dt = _item_drive(item)
        # F-067: 存在支持离线的活跃账号且本次搜索包含离线磁力能力时，保留磁力链接并标注 requires_offline + offline_targets
        if dt == "magnet" and offline_targets and "magnet" in effective_target_drives:
            item["drive_type"] = "magnet"
            item["requires_offline"] = True
            item["offline_targets"] = list(offline_targets)
            item["taskname"] = item.get("taskname") if item.get("taskname") else item.get("content", "")
            filtered.append(item)
            continue
        if not dt or str(dt) not in enabled_drive_types:
            removed_by_accounts += 1
            continue
        if str(dt) not in allowed_drive_types:
            removed_by_drive_type += 1
            continue
        name = item.get("taskname") if item.get("taskname") else item.get("content", "")
        item["taskname"] = name
        item["drive_type"] = str(dt)
        filtered.append(item)
    return filtered, removed_by_accounts, removed_by_drive_type


def fetch_task_suggestions(
    db: Session | None,
    keyword: str,
    deep: int,
    *,
    filter_invalid: bool = True,
    drive_type: str | None = None,
    drive_types: list[str] | str | None = None,
    sources: list[str] | str | None = None,
    refresh: bool = False,
    force: bool = False,
    tmdb_id: int | None = None,
    media_type: str | None = None,
    season: int | None = None,
    session_factory: Any = None,
    persist_tokens: bool = True,
    cancel_event: threading.Event | None = None,
    deadline_sec: float | None = None,
    timeout_sec: float | None = None,
    source_report: SearchReport | None = None,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """聚合多渠道资源搜索（含 R2-51 缓存与熔断、F-066 同内容优先级聚合、F-067 磁力离线保留；支持 db=None 零连接出网）。"""
    budgets = [float(x) for x in (deadline_sec, timeout_sec) if x is not None]
    default_budget = DEFAULT_DEEP_SEARCH_DEADLINE_SEC if (deep or 0) > 0 else DEFAULT_SEARCH_DEADLINE_SEC
    eff_budget = max(0.0, min(budgets)) if budgets else default_budget
    search_start = time.monotonic()
    deadline = search_start + eff_budget
    keyword = str(keyword or "").strip()
    if len(keyword) < 2:
        return ([], False, None)
    deep = deep or 0
    dt_filter = _normalize_drive_type(drive_type)
    source_filter = _normalize_source_keys(sources)
    from app.db.session import SessionLocal as _DefaultSL
    from app.services.organize_records_query import DRIVE_TYPE_LABELS

    labels = {**DRIVE_TYPE_LABELS, "openlist": "OpenList 边缘网盘", "magnet": "磁力链接", "123": "123云盘"}
    # A worker factory always owns its collectors, including late token writes.
    if session_factory is not None:
        db = None
    _open_db = (lambda: nullcontext(db)) if db is not None else (session_factory or _DefaultSL)
    with _open_db() as _rdb, _rdb.no_autoflush:
        outbound_cfg = load_outbound_proxy_config(_rdb)
        accounts_by_type, offline_targets = _list_active_accounts_by_drive_type(_rdb)
        _rrows = ensure_default_sources(_rdb, persist=False)
        enabled_map = {p.key: bool(_rrows[p.key].enabled) for p in iter_providers()}
        configs = {p.key: _loads(_rrows[p.key].config_json or "") for p in iter_providers()}
    enabled_drive_types = sorted(accounts_by_type.keys())
    if not enabled_drive_types:
        if source_report is not None:
            source_report.account_unavailable = True
        return ([], False, "没有可用的网盘账号，请先启用账号并检查登录状态")
    if dt_filter == "magnet":
        if not offline_targets:
            if source_report is not None:
                source_report.account_unavailable = True
            return ([], False, "没有支持离线磁力的可用网盘账号（如 115）")
    elif dt_filter and dt_filter not in enabled_drive_types:
        if source_report is not None:
            source_report.account_unavailable = True
        return ([], False, f"指定网盘类型没有可用账号：{labels.get(dt_filter, '所选网盘')}")

    search_drive_types, effective_target_drives = _resolve_search_drives(
        dt_filter, drive_types, enabled_drive_types, offline_targets,
    )
    allowed_drive_types = set(search_drive_types)

    candidate_providers = [
        p for p in iter_providers() if enabled_map.get(p.key) and (source_filter is None or p.key in source_filter)
    ]
    active_providers: list[SearchProvider] = []
    skipped_by_scope: list[str] = []
    explicit_skipped_by_scope: list[str] = []
    force_bypass_scopes = bool(force)
    for p in candidate_providers:
        scopes = _resolve_source_drive_scopes(p, configs.get(p.key) or {})
        if not force_bypass_scopes and scopes and not (set(scopes) & effective_target_drives):
            label = f"{p.display_name}（仅适用 {'、'.join(labels.get(d, '其他网盘') for d in scopes)}）"
            skipped_by_scope.append(label)
            if source_filter is not None and p.key in source_filter:
                explicit_skipped_by_scope.append(label)
            continue
        active_providers.append(p)

    tmdb_id_val = int(tmdb_id) if (tmdb_id is not None and int(tmdb_id) > 0) else None
    media_type_val = str(media_type or "").strip().lower() or None
    season_val = int(season) if (season is not None and int(season) > 0) else None
    priority_sig = tuple((dt, meta["priority"], meta["name"]) for dt, meta in sorted(accounts_by_type.items()))
    cache_key = (
        keyword.lower(), int(deep), tuple(sorted(effective_target_drives)),
        tuple(p.key for p in active_providers), priority_sig, bool(filter_invalid),
        force_bypass_scopes, tmdb_id_val, media_type_val, season_val,
    )
    if source_report is not None:
        source_report.active_count = len(active_providers)
        source_report.scope_skipped = bool(skipped_by_scope and not active_providers)
    if not refresh and int(deep) == 0:
        with _SUGGESTIONS_CACHE_LOCK:
            hit = _SUGGESTIONS_CACHE.get(cache_key)
        if hit is not None:
            if source_report is not None:
                source_report.succeeded_count = len(active_providers)
            cached_items, cached_msg, cached_hhmm = hit
            suffix = f"（缓存 {cached_hhmm}）"
            msg_out = f"{cached_msg} {suffix}".strip() if cached_msg else f"命中缓存 {suffix}"
            if filter_invalid:
                with _open_db() as cache_db:
                    return filter_cached_groups(cache_db, cached_items), False, msg_out
            return ([dict(x) for x in cached_items], False, msg_out)

    _log_debug("[suggestions] request", {"keyword": keyword, "deep": deep, "drive_type": dt_filter, "search_drive_types": search_drive_types, "effective_target_drives": sorted(effective_target_drives), "sources": sorted(source_filter) if source_filter else None, "skipped_by_scope": skipped_by_scope})

    started = {}
    # Detach this caller's waiters on early return. Other callers of the same
    # single-flight search retain their original deadline and cancellation.
    interactive = deep == 0 and len(active_providers) > 1 and source_report is None
    local_stop = _SearchWaiter(cancel_event) if interactive else None

    def _usable_items(items):
        # Do not shorten a search for duplicates, unavailable drives or
        # unrelated titles. Annotate copies, as another caller may share them.
        candidates = []
        for item in items:
            if not isinstance(item, dict) or not item.get("shareurl"):
                continue
            url = sanitize_share_url(item["shareurl"])
            if url and _item_drive(item) in effective_target_drives:
                candidates.append(dict(item, shareurl=url))
        candidates = dedupe_search_results(candidates)
        if len(candidates) < 10:
            return []
        for item in candidates:
            item["taskname"] = item.get("taskname") or item.get("content", "")
        return apply_suggestion_title_filter(
            candidates, open_db=_open_db, keyword=keyword, tmdb_id=tmdb_id_val,
            media_type=media_type_val, message=None,
        )[0]

    def _run_provider(provider: SearchProvider) -> tuple[str, ProviderResult]:
        return dispatch_provider_search(
            provider,
            keyword=keyword,
            deep=deep,
            dt_filter=dt_filter,
            effective_target_drives=effective_target_drives,
            force_bypass_scopes=force_bypass_scopes,
            force=force,
            tmdb_id_val=tmdb_id_val,
            media_type_val=media_type_val,
            season_val=season_val,
            cfg=configs[provider.key],
            outbound_cfg=outbound_cfg,
            deadline=deadline,
            default_budget=default_budget,
            eff_budget=eff_budget,
            cancel_event=local_stop or cancel_event,
            started=started,
            circuit_fail_threshold=_CIRCUIT_FAIL_THRESHOLD,
            probe_failure_cls=_SearchProbeFailure,
        )

    outcomes = []
    invalid = set()
    partial = metrics_changed = False
    if source_report is not None and not active_providers:
        return [], False, "搜索源异常：没有启用的可用渠道"
    if active_providers:
        # Release flushed source setup writes without committing unrelated caller work.
        if db is not None and sqlite_session_holds_write_lock(db):
            tx = db.get_transaction()
            if (tx is db.info.get("resource_source_setup_tx") and not db.in_nested_transaction()
                    and not (db.new or db.dirty or db.deleted or tx._deleted)
                    and all(state.class_ is ResourceSearchSource for state in (*tx._new, *tx._dirty))):
                db.commit()
        outcomes, partial, metrics_changed, invalid = run_search_providers(
            _open_db, active_providers, _run_provider, started, deadline, own_session=db is None,
            persist=persist_tokens, cancel_event=cancel_event, deep=deep, interactive=interactive,
            search_start=search_start, usable=_usable_items,
            local_stop=local_stop,
        )

    results, new_tokens, provider_errors = _collect_provider_results(outcomes, keyword, source_report)

    token_updated = False
    if persist_tokens and new_tokens and time.monotonic() < deadline and not (cancel_event and cancel_event.is_set()):
        with _open_db() as _wdb:
            _wrows = ensure_default_sources(_wdb)
            for key, token in new_tokens.items():
                cfg = configs.get(key) or {}
                cfg["token"] = token
                _wrows[key].config_json = _dumps(cfg)
            if db is not None:
                _wdb.flush()
            else:
                _wdb.commit()
            token_updated = True

    filtered, removed_by_accounts, removed_by_drive_type = _filter_suggestions_by_drive(
        results, enabled_drive_types=enabled_drive_types, allowed_drive_types=allowed_drive_types,
        offline_targets=offline_targets, effective_target_drives=effective_target_drives,
    )

    message = None
    msg_parts: list[str] = []
    if source_filter:
        names = [p.display_name for p in iter_providers() if p.key in source_filter]
        if names:
            msg_parts.append(f"已限定搜索渠道：{'、'.join(names)}")
    if dt_filter:
        dt_label = labels.get(dt_filter, "所选网盘")
        msg_parts.append(f"已限定网盘类型：{dt_label}")
    if explicit_skipped_by_scope:
        msg_parts.append(
            f"您指定的渠道受适用网盘限制已跳过：{'、'.join(explicit_skipped_by_scope)}（如需强制尝试请传 force=true）"
        )
    elif skipped_by_scope and not active_providers:
        msg_parts.append(f"已按适用网盘跳过：{'、'.join(skipped_by_scope)}")
    # R2-61: 透明汇报因缺少对应网盘账号而被过滤的条数，不静默消失
    if removed_by_accounts > 0:
        msg_parts.append(f"已过滤 {removed_by_accounts} 条（无对应网盘账号）")
    if removed_by_drive_type > 0:
        msg_parts.append(f"已按网盘类型过滤 {removed_by_drive_type} 条")
    # R2-37 / R2-62: 将去重收敛后的搜索源异常摘要暴露给前端（控长 <= 180 字）
    if provider_errors:
        err_summary = "；".join(sorted(provider_errors, key=lambda s: "出站代理" not in s))
        if len(err_summary) > 160:
            err_summary = err_summary[:157].rstrip() + "..."
        msg_parts.append("搜索源异常：" + err_summary)
    if msg_parts:
        message = "; ".join(msg_parts)

    if filter_invalid and invalid:
        invalid.intersection_update(x["shareurl"] for x in filtered)
        if invalid:
            filtered = [x for x in filtered if x["shareurl"] not in invalid]
            extra = f"已过滤失效链接：{len(invalid)}"
            message = f"{message}; {extra}" if message else extra

    filtered, message = apply_suggestion_title_filter(
        filtered, open_db=_open_db, keyword=keyword, tmdb_id=tmdb_id_val, media_type=media_type_val, message=message,
    )
    score_and_annotate_suggestions(filtered, target_season=season_val)
    grouped = group_suggestions(filtered, accounts_by_type, offline_targets=offline_targets)

    if partial:
        if source_report is not None:
            source_report.timed_out = True
        early = any(isinstance(exc, NeutralProbeError) for _, _, exc in outcomes)
        hint = "部分渠道仍在搜索，先显示已有结果" if early else "部分搜索源超时"
        message = f"{message}；{hint}" if message else hint
    elif not provider_errors and not (cancel_event and cancel_event.is_set()):
        hhmm = datetime.now().strftime("%H:%M")
        with _SUGGESTIONS_CACHE_LOCK:
            _SUGGESTIONS_CACHE[cache_key] = ([dict(x) for x in grouped], message, hhmm)

    return (grouped, token_updated or (metrics_changed and db is not None), message)


def _attach_circuit_fields(entry: dict[str, Any], source_key: str) -> None:
    st = outbound_probe_coordinator.get_source_status(source_key)
    entry["circuit_state"] = st["state"]
    entry["cooldown_remaining_s"] = st["cooldown_remaining_s"]
    entry["consecutive_failures"] = st["consecutive_failures"]
    entry["cooldown_reason"] = st["cooldown_reason"]


def _probe_retry_after(resp: Any) -> float:
    hdrs = getattr(resp, "headers", None)
    if hdrs and hasattr(hdrs, "get"):
        raw = hdrs.get("Retry-After") or hdrs.get("retry-after")
        if raw is not None:
            try:
                return max(1.0, float(str(raw).strip()))
            except (TypeError, ValueError):
                return 60.0
    return 60.0


def probe_resource_search_health(db: Session | None, *, force: bool = False, cancel_event=None) -> dict[str, Any]:
    """R2-37 / P2 / US-P1-07: 有界并发逐源探活（默认快速跳过冷却源，传 force=True 触发半开恢复试探，严禁伪绿与洗白熔断）。"""
    from app.services.resource_search_health import probe_resource_search_health_impl

    global _LAST_HEALTH_SNAPSHOT
    snapshot = probe_resource_search_health_impl(
        db,
        force=force,
        cancel_event=cancel_event,
        ensure_default_sources_fn=lambda session: ensure_default_sources(session, persist=False),
        loads_fn=_loads,
        circuit_fail_threshold=_CIRCUIT_FAIL_THRESHOLD,
        probe_failure_cls=_SearchProbeFailure,
    )
    _LAST_HEALTH_SNAPSHOT = snapshot
    return snapshot


def test_tg_user_search_for_api(
    *,
    keyword: str,
    limit: int = 15,
    scope: str | None = None,
    cancel_event=None,
) -> dict[str, Any]:
    """v2.50.0 (UX-08): 供设置页测试 TG 个人号频道关键词检索的独立短会话封装（不持 FastAPI Depends(get_db) 跨 MTProto I/O）。"""
    import time as _t
    from app.db.session import SessionLocal
    from app.services.telegram_user_monitor import search_user_messages

    t0 = _t.monotonic()
    eff_scope = str(scope or "").strip().lower()
    if not eff_scope:
        with SessionLocal() as db:
            sources = list_sources(db)
            tg_src = next((s for s in sources if str(s.get("key") or "") == "tg_user"), None)
            eff_scope = str((tg_src or {}).get("server") or "monitored").strip().lower()
    _check_cancel(cancel_event)
    res = search_user_messages(None, keyword=keyword, limit=max(1, min(int(limit or 15), 50)),
                               scope=eff_scope or "monitored")
    return {
        "ok": bool(res.get("ok")),
        "error": res.get("error"),
        "keyword": keyword,
        "scope": res.get("scope") or eff_scope or "monitored",
        "searched_chats": int(res.get("searched_chats") or 0),
        "truncated_chats": int(res.get("truncated_chats") or 0),
        "reused_session": bool(res.get("reused_session")),
        "count": len(res.get("items") or []),
        "items": (res.get("items") or [])[:10],
        "latency_ms": int((_t.monotonic() - t0) * 1000),
    }


def verify_task_suggestions(
    db: Session,
    shareurls: list[str],
    *,
    account_name: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """分批核验分享，未完成或超时单独计为未知。"""
    from app.schemas.task_browse import SharePreviewBatchIn
    from app.services.share_preview_batch import preview_share_batch
    from app.services.share_preview_outcome import is_preview_usable_for_binding, preview_link_status

    urls = [str(x or "").strip() for x in (shareurls or [])]
    urls = list(dict.fromkeys(x for x in urls if x))
    if not urls:
        return ({"items": [], "total": 0, "valid": 0, "invalid": 0, "unknown": 0}, False)

    changed = False
    items: list[dict[str, Any]] = []
    # preview_share_batch 单次最多 50 条，超出时分批串行
    for i in range(0, len(urls), 50):
        batch = urls[i : i + 50]
        out, batch_changed = preview_share_batch(db, SharePreviewBatchIn(shareurls=batch, account_name=account_name))
        changed = changed or batch_changed
        for row in out.items:
            latest = row.latest_video.model_dump() if hasattr(row.latest_video, "model_dump") else row.latest_video
            size = int(latest.get("size") or 0) if latest else 0
            items.append(
                {
                    "shareurl": row.shareurl,
                    "drive_type": row.drive_type,
                    "ok": is_preview_usable_for_binding(row), "status": preview_link_status(row),
                    "message": row.message,
                    "pdir_fid": row.pdir_fid or row.resolved_pdir_fid or None,
                    "max_file_size": size or None,
                    "latest_video": latest,
                    "is_largest": False,
                }
            )

    max_size = max((int(x.get("max_file_size") or 0) for x in items), default=0)
    if max_size > 0:
        for x in items:
            x["is_largest"] = int(x.get("max_file_size") or 0) == max_size

    valid = sum(1 for x in items if x["ok"])
    invalid = sum(x["status"] == "invalid" for x in items)
    return dict(items=items, total=len(items), valid=valid, invalid=invalid, unknown=len(items) - valid - invalid), changed


def _safe_resp_json(resp: Any, raw_text: str = "") -> dict[str, Any]:
    text = raw_text if raw_text else str(getattr(resp, "text", "") or "")
    if not text.strip().startswith("{"):
        return {}
    try:
        parsed = resp.json()
        return parsed if isinstance(parsed, dict) else {}
    except Exception as exc:
        logger.debug("resource_search response json parse skipped: %s", exc)
        return {}


def _clear_checkin_failure_state(cfg: dict[str, Any]) -> None:
    """清除签到 401 自动暂停与指数退避状态。"""
    for k in (
        "checkin_auth_paused",
        "checkin_auth_error_at",
        "checkin_backoff_until",
        "checkin_consecutive_failures",
    ):
        cfg.pop(k, None)


def _record_checkin_failure_state(
    cfg: dict[str, Any],
    *,
    now_utc: datetime,
    now_iso: str,
    auth_error: bool,
) -> None:
    """记录签到失败状态：401/403 凭据错误立即暂停自动签到；其他错误按指数退避（30m -> 24h）。"""
    from datetime import timedelta

    fails = int(cfg.get("checkin_consecutive_failures") or 0) + 1
    cfg["checkin_consecutive_failures"] = fails
    if auth_error:
        cfg["checkin_auth_paused"] = True
        cfg["checkin_auth_error_at"] = now_iso
        cfg.pop("checkin_backoff_until", None)
    else:
        backoff_minutes = min(24 * 60, 30 * (2 ** (fails - 1)))
        cfg["checkin_backoff_until"] = (now_utc + timedelta(minutes=backoff_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _checkin_schedule_skip_reason(cfg: dict[str, Any], now_utc: datetime) -> dict[str, Any] | None:
    """检查定时签到是否因 401 暂停或指数退避窗口而应跳过。"""
    from datetime import timezone as _tz

    if bool(cfg.get("checkin_auth_paused")):
        return {
            "skipped": True,
            "reason": "auth_paused_wait_credential_update",
            "auth_error_at": cfg.get("checkin_auth_error_at"),
        }
    until_raw = str(cfg.get("checkin_backoff_until") or "").strip()
    if until_raw:
        try:
            until_dt = datetime.strptime(until_raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_tz.utc)
            if now_utc < until_dt:
                return {
                    "skipped": True,
                    "reason": "backoff_active",
                    "backoff_until": until_raw,
                }
        except ValueError:
            cfg.pop("checkin_backoff_until", None)
    return None


def _juying_auth_context(db: Session) -> tuple[ResourceSearchSource, dict[str, Any], str, dict[str, str], bool]:
    from app.core.net_safety import validate_outbound_url

    rows = ensure_default_sources(db)
    row = rows["juying"]
    cfg = _loads(row.config_json or "")
    raw_server = str(cfg.get("server") or "https://www.jying.top").strip().rstrip("/") or "https://www.jying.top"
    server = validate_outbound_url(raw_server).rstrip("/")
    api_key = str(cfg.get("token") or "").strip()
    app_id = str(cfg.get("username") or "").strip()
    is_dev = bool(app_id)
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; cloudautostrm/2.36)",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if is_dev:
        headers["X-App-Id"] = app_id
        headers["X-App-Key"] = api_key
    elif api_key:
        headers["X-API-Key"] = api_key
    return row, cfg, server, headers, is_dev


def get_juying_checkin_stats(db: Session) -> dict[str, Any]:
    """查询聚影（jying.top）官方签到状态（个人 X-API-Key 或开发者模式）。"""
    try:
        _row, cfg, server, headers, is_dev = _juying_auth_context(db)
    except ValueError as exc:
        return {"ok": False, "source_key": "juying", "message": f"聚影地址不合法：{exc}"}
    if not str(cfg.get("token") or "").strip():
        return {"ok": False, "source_key": "juying", "message": "未配置聚影 API Key"}

    url = f"{server}/api/dev/checkin/stats/" if is_dev else f"{server}/api/key/v1/checkin/stats/"
    from app.services.resource_search_providers import resolve_juying_proxies

    try:
        resp = requests.get(url, headers=headers, proxies=resolve_juying_proxies(server), timeout=15, allow_redirects=False)
        body = resp.json() if resp.text.strip().startswith("{") else {}
        if resp.status_code in (401, 403):
            return {"ok": False, "source_key": "juying", "message": "聚影 API Key 无效或已撤销"}
        if resp.status_code >= 400:
            msg = str(body.get("message") or f"HTTP {resp.status_code}")
            return {"ok": False, "source_key": "juying", "message": f"获取签到状态失败：{msg}"}
        checked = bool(body.get("checked_today"))
        days = body.get("my_total_days")
        return {
            "ok": True,
            "source_key": "juying",
            "checked_today": checked,
            "points_awarded": int(body.get("reward_points") or 0),
            "my_total_days": int(days) if days is not None else None,
            "today": str(body.get("today") or "") or None,
            "next_reset_at": str(body.get("next_reset_at") or "") or None,
            "message": f"今日{'已签到' if checked else '未签到'}（累计 {days if days is not None else '-'} 天）",
        }
    except Exception as exc:
        return {"ok": False, "source_key": "juying", "message": f"获取签到状态失败：{type(exc).__name__}: {exc}"[:300]}


def checkin_juying_source(db: Session, *, trigger: str = "manual") -> dict[str, Any]:
    """执行聚影（jying.top）每日签到并记录最近签到时间与结果。"""
    from datetime import timezone as _tz
    from zoneinfo import ZoneInfo

    try:
        row, cfg, server, headers, is_dev = _juying_auth_context(db)
    except ValueError as exc:
        return {"ok": False, "source_key": "juying", "message": f"聚影地址不合法：{exc}"}
    if not str(cfg.get("token") or "").strip():
        return {"ok": False, "source_key": "juying", "message": "未配置聚影 API Key，请先在「资源搜索 → 聚影」填入 X-API-Key"}

    url = f"{server}/api/dev/checkin/do/" if is_dev else f"{server}/api/key/v1/checkin/do/"
    now_utc = datetime.now(_tz.utc)
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    today_cn = now_utc.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")

    ok = False
    checked_today = False
    auth_error = False
    points_awarded = 0
    my_total_days: int | None = None
    today_str: str | None = today_cn
    next_reset_at: str | None = None
    message = ""

    from app.services.resource_search_providers import resolve_juying_proxies

    try:
        resp = requests.post(url, headers=headers, json={}, proxies=resolve_juying_proxies(server), timeout=15, allow_redirects=False)
        body = _safe_resp_json(resp)
        raw_msg = str(body.get("message") or "").strip()
        if resp.status_code in (401, 403):
            auth_error = True
            if is_dev:
                message = "聚影开发者凭据（X-App-Id + X-App-Key）无效或已撤销；如使用个人 X-API-Key 请清空 X-App-Id 后保存重试（定时签到已自动暂停，更新凭据后恢复）"
            else:
                message = "聚影 API Key 无效或已撤销（定时签到已自动暂停，更新凭据后恢复）"
        elif resp.status_code < 400 and str(body.get("status") or "").lower() in ("success", "ok", ""):
            ok = True
            checked_today = bool(body.get("checked_today", True))
            points_awarded = int(body.get("points_awarded") or 0)
            if body.get("my_total_days") is not None:
                my_total_days = int(body["my_total_days"])
            today_str = str(body.get("today") or today_cn)
            next_reset_at = str(body.get("next_reset_at") or "") or None
            message = raw_msg or (f"签到成功！获得 {points_awarded} 积分" if points_awarded else "签到成功")
        elif "已签到" in raw_msg or body.get("checked_today") is True or str(body.get("code") or "").lower() in ("already_checked_in", "already_checked"):
            ok = True
            checked_today = True
            if body.get("my_total_days") is not None:
                my_total_days = int(body["my_total_days"])
            today_str = str(body.get("today") or today_cn)
            next_reset_at = str(body.get("next_reset_at") or "") or None
            message = raw_msg or "今日已签到"
        else:
            message = raw_msg or f"聚影签到失败（HTTP {resp.status_code}）"
    except Exception as exc:
        message = f"聚影签到请求失败：{type(exc).__name__}: {exc}"[:300]

    cfg["last_checkin_at"] = now_iso
    cfg["last_checkin_result"] = message[:500]
    if ok and checked_today:
        cfg["last_checkin_date"] = today_str or today_cn
        _clear_checkin_failure_state(cfg)
    elif ok:
        _clear_checkin_failure_state(cfg)
    else:
        _record_checkin_failure_state(cfg, now_utc=now_utc, now_iso=now_iso, auth_error=auth_error)
    row.config_json = _dumps(cfg)
    db.flush()

    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="resource_search",
            action="checkin",
            status="success" if ok else "failed",
            trigger=trigger,
            target_type="resource_search_source",
            target_id="juying",
            target_name="聚影（jying.top）",
            summary=f"聚影每日签到：{message[:200]}",
        )
    except Exception as log_exc:
        logger.debug("juying checkin operation log skipped: %s", log_exc)

    return {
        "ok": ok,
        "source_key": "juying",
        "checked_today": checked_today,
        "points_awarded": points_awarded,
        "my_total_days": my_total_days,
        "today": today_str,
        "next_reset_at": next_reset_at,
        "message": message,
    }


def execute_re0_checkin_request(
    base_url: str,
    *,
    credential: str,
    next_action: str = "",
    is_gambler: bool = False,
) -> dict[str, Any]:
    """执行 RE0 / HDHive（re0.me）每日签到请求（绝不绕过 Cloudflare Turnstile）。

    支持两种模式：
    1. 浏览器 Cookie + Next.js Server Action 模式（签到 ID 留空或失效时自动查找）；
    2. OpenAPI / 兼容代理网关模式（`credential` 为 API Key / Bearer Token，调用 `/api/v1/user/checkin`）。
    """
    from app.core.net_safety import scrub_sensitive_text, validate_outbound_url
    from app.services.re0_checkin import execute_cookie_checkin
    from app.services.resource_search_providers import (
        _resolve_re0_proxies,
        is_cloudflare_challenge_response,
        looks_like_cookie_header,
    )

    try:
        safe_base = validate_outbound_url(base_url or "https://re0.me").rstrip("/")
    except ValueError as exc:
        return {"ok": False, "checked_today": False, "points_awarded": 0, "message": f"RE0 地址不合法：{exc}"}

    cred = str(credential or "").strip()
    if not cred:
        return {"ok": False, "checked_today": False, "points_awarded": 0, "message": "缺少 RE0 Cookie 或 API Key，无法签到"}

    proxies = _resolve_re0_proxies(safe_base)
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

    if looks_like_cookie_header(cred):
        return execute_cookie_checkin(safe_base, cred, str(next_action or "").strip(), is_gambler, ua, proxies)

    # OpenAPI / 第三方兼容网关模式（Bearer / X-API-Key -> /api/v1/user/checkin）
    headers = {
        "User-Agent": ua,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {cred}",
        "X-API-Key": cred,
    }
    if next_action:
        headers["X-Client-Id"] = str(next_action).strip()
    try:
        resp = requests.post(
            f"{safe_base}/api/v1/user/checkin",
            headers=headers,
            json={"is_gambler": bool(is_gambler)},
            proxies=proxies,
            timeout=15,
            allow_redirects=False,
        )
    except Exception as exc:
        return {"ok": False, "checked_today": False, "points_awarded": 0, "message": f"RE0/HDHive 签到请求失败：{type(exc).__name__}"}

    if is_cloudflare_challenge_response(resp):
        return {
            "ok": False,
            "checked_today": False,
            "points_awarded": 0,
            "message": "RE0 (re0.me) 触发 Cloudflare 安全验证，请检查代理或使用兼容开放网关",
        }
    raw_text = str(getattr(resp, "text", "") or "")
    if not raw_text and getattr(resp, "content", None):
        raw_text = bytes(resp.content).decode("utf-8", errors="ignore")
    body = _safe_resp_json(resp, raw_text)
    status_code = int(getattr(resp, "status_code", 200) or 200)
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    raw_msg = str(body.get("message") or data.get("message") or "").strip()
    if status_code >= 400:
        raw_msg = raw_msg or raw_text[:4096]
    raw_msg = scrub_sensitive_text(raw_msg.replace(cred, "***"))
    if status_code in (401, 403):
        return {"ok": False, "checked_today": False, "points_awarded": 0, "auth_error": True, "message": raw_msg or "RE0/HDHive API 凭据无效或无权访问"}
    if status_code >= 400:
        if "已签到" in raw_msg or "已经签到过" in raw_msg:
            return {"ok": True, "checked_today": True, "points_awarded": 0, "message": raw_msg}
        return {"ok": False, "checked_today": False, "points_awarded": 0, "message": raw_msg or f"签到失败（HTTP {status_code}）"}
    ok = bool(body.get("success", True) if isinstance(body, dict) else True)
    pts_val = data.get("points_awarded") if data.get("points_awarded") is not None else data.get("points")
    return {
        "ok": ok,
        "checked_today": ok,
        "points_awarded": int(pts_val) if isinstance(pts_val, (int, float)) else 0,
        "points": int(data["points"]) if isinstance(data.get("points"), (int, float)) else None,
        "message": raw_msg or ("签到成功" if ok else "签到失败"),
    }


def checkin_re0_source(db: Session, *, trigger: str = "manual", is_gambler: bool | None = None) -> dict[str, Any]:
    """执行 RE0（re0.me）每日签到（支持普通签到 / 赌狗签到）并记录最近签到结果。"""
    from datetime import timezone as _tz
    from zoneinfo import ZoneInfo

    rows = ensure_default_sources(db)
    row = rows["re0"]
    cfg = _loads(row.config_json or "")
    server = str(cfg.get("server") or "https://re0.me").strip().rstrip("/") or "https://re0.me"
    cred = str(cfg.get("token") or "").strip()
    action_id = str(cfg.get("username") or "").strip()
    gambler_flag = bool(cfg.get("checkin_is_gambler", False)) if is_gambler is None else bool(is_gambler)

    now_utc = datetime.now(_tz.utc)
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    today_cn = now_utc.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")

    res = execute_re0_checkin_request(server, credential=cred, next_action=action_id, is_gambler=gambler_flag)
    ok = bool(res.get("ok"))
    if ok and res.get("discovered_next_action"):
        cfg["username"] = res["discovered_next_action"]
    checked_today = bool(res.get("checked_today"))
    auth_error = bool(res.get("auth_error"))
    msg = str(res.get("message") or "")
    if auth_error:
        msg += "（定时签到已自动暂停，更新凭据后恢复）"

    cfg["last_checkin_at"] = now_iso
    cfg["last_checkin_result"] = msg[:500]
    if ok and checked_today:
        cfg["last_checkin_date"] = today_cn
        _clear_checkin_failure_state(cfg)
    elif ok:
        _clear_checkin_failure_state(cfg)
    else:
        _record_checkin_failure_state(cfg, now_utc=now_utc, now_iso=now_iso, auth_error=auth_error)
    row.config_json = _dumps(cfg)
    db.flush()

    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="resource_search",
            action="checkin",
            status="success" if ok else "failed",
            trigger=trigger,
            target_type="resource_search_source",
            target_id="re0",
            target_name="RE0 / 影巢 (re0.me)",
            summary=f"RE0 {'赌狗' if gambler_flag else '每日'}签到：{msg[:200]}",
        )
    except Exception as log_exc:
        logger.debug("re0 checkin operation log skipped: %s", log_exc)

    return {
        "ok": ok,
        "source_key": "re0",
        "checked_today": checked_today,
        "points_awarded": int(res.get("points_awarded") or 0),
        "my_total_days": None,
        "today": today_cn,
        "next_reset_at": None,
        "message": msg,
    }


def run_due_site_checkins(db: Session) -> dict[str, Any]:
    """每日定时站点签到总入口：聚影（jying.top）+ RE0（re0.me）+ HDHive 账号表。"""
    from datetime import timezone as _tz
    from zoneinfo import ZoneInfo
    from app.services import hdhive as hdhive_service

    now_utc = datetime.now(_tz.utc)
    today_cn = now_utc.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
    juying_result: dict[str, Any] = {"skipped": True}
    re0_result: dict[str, Any] = {"skipped": True}

    rows = ensure_default_sources(db)
    j_row = rows.get("juying")
    if j_row is not None:
        if not bool(j_row.enabled):
            juying_result = {"skipped": True, "reason": "source_disabled"}
        else:
            j_cfg = _loads(j_row.config_json or "")
            has_token = bool(str(j_cfg.get("token") or "").strip())
            checkin_on = bool(j_cfg.get("checkin_enabled", True))
            already_done = str(j_cfg.get("last_checkin_date") or "").strip() == today_cn
            skip_state = _checkin_schedule_skip_reason(j_cfg, now_utc)
            if skip_state is not None:
                juying_result = skip_state
            elif has_token and checkin_on and not already_done:
                juying_result = checkin_juying_source(db, trigger="scheduler")

    r_row = rows.get("re0")
    if r_row is not None:
        if not bool(r_row.enabled):
            re0_result = {"skipped": True, "reason": "source_disabled"}
        else:
            r_cfg = _loads(r_row.config_json or "")
            has_token = bool(str(r_cfg.get("token") or "").strip())
            checkin_on = bool(r_cfg.get("checkin_enabled", True))
            already_done = str(r_cfg.get("last_checkin_date") or "").strip() == today_cn
            skip_state = _checkin_schedule_skip_reason(r_cfg, now_utc)
            if skip_state is not None:
                re0_result = skip_state
            elif has_token and checkin_on and not already_done:
                re0_result = checkin_re0_source(db, trigger="scheduler")

    hdhive_result = hdhive_service.run_due_hdhive_checkins(db)
    db.commit()
    return {"juying": juying_result, "re0": re0_result, "hdhive": hdhive_result}
