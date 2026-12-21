"""网盘账号草稿/实号统一运行时构造管线（v3.2.0 WP-2 · INV-41）。

核心硬防线（INV-41）：
- 将表单草稿预览（新增/编辑前浏览目录、验权）与已落库真实账号（探测/运行）的配置归一化、
  凭据校验、代理拼接与适配器构造收口至唯一入口 `build_account_runtime_context`。
- **绝对不变量**：仅当 `is_ephemeral_draft=True and account_id is None` 时才允许激活
  `ephemeral_preview_credential_guard()` 与哨兵账号名；任何已落库真实账号
  （`account_id is not None`）绝不激活该守卫，保证旋转 `refresh_token`/`__puus`/`SSON`
  100% 正常落库。
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import logging
from typing import Any, Iterator

from app.core.errors import ApiError, bad_request
from app.core.net_safety import is_masked_secret_placeholder, is_secret_key, normalize_account_proxy_url
from app.extensions.adapters.adapter_factory import AdapterFactory, iter_adapter_sessions
from app.extensions.runtime.adapter_credential_store import (
    ephemeral_preview_credential_guard,
    get_persist_success_seq,
)
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.drive_op import configure_session_pool

logger = logging.getLogger(__name__)

EPHEMERAL_DRAFT_ACCOUNT_SENTINEL = "__preview_browse__"

PREVIEW_STRIP_PATH_KEYS: tuple[str, ...] = (
    "default_transfer_dir",
    "default_library_root",
    "lsdir_cache_path",
    "strm_scan_path",
    "static_lsdir_cache_path",
    "strm_output_subdir",
    "302_path",
)

_NON_CREDENTIAL_PREVIEW_KEYS: frozenset[str] = frozenset(PREVIEW_STRIP_PATH_KEYS) | frozenset(
    {
        "proxy_url",
        "name",
        "priority",
        "dl2_weight",
        "dl2_max_qps",
        "dl2_daily_redirect_limit",
        "account_group",
        "account_role",
        "master_account_id",
        "master_playback_policy",
        "offload_mode",
        "replica_cache_dir",
        "replica_quota_gb",
        "storage_space",
        "pan123_transport",
        "quark_play_mode",
        "quark_download_api",
        "mount_whitelist",
        "transport_mode",
        "link_ttl_sec",
        "enabled",
        "is_default",
    }
)


_CREDENTIAL_PREVIEW_KEYS: frozenset[str] = frozenset(
    {
        "cookie",
        "cookies",
        "cookiejar",
        "web_cookie",
        "app_cookie",
        "refresh_token",
        "refreshToken",
        "access_token",
        "accessToken",
        "open_refresh_token",
        "open_access_token",
        "tv_refresh_token",
        "tv_access_token",
        "query_token",
        "token",
        "auth_token",
        "authorization",
        "Authorization",
        "password",
        "username",
        "user_name",
        "phone",
        "mobile",
        "ssoncookie",
        "SSON",
        "BDUSS",
        "STOKEN",
        "UID",
        "CID",
        "SEID",
        "KID",
        "sessionKey",
        "sessionSecret",
        "session_key",
        "session_secret",
        "client_secret",
        "open_client_secret",
        "app_secret",
        "api_key",
        "base_url",
        "server_url",
    }
)


def _is_credential_preview_key(key: str) -> bool:
    clean = str(key or "").strip()
    if not clean or clean in _NON_CREDENTIAL_PREVIEW_KEYS:
        return False
    if clean in _CREDENTIAL_PREVIEW_KEYS or clean.lower() in {k.lower() for k in _CREDENTIAL_PREVIEW_KEYS}:
        return True
    return is_secret_key(clean)


def has_unsaved_credential_override(
    drive_type: str,
    *,
    config: dict[str, Any] | None = None,
    cookie: str | None = None,
    existing_config_json: str | None = None,
    existing_cookie: str | None = None,
) -> bool:
    """判断编辑态目录预览是否携带了相对 DB 存量尚未保存的新凭据草稿。

    Phase 4-3 (A-06): 采用正向凭据键白名单 + `is_secret_key` 判定，避免任何非凭据选项
    （如 `use_open_api`/`family_id`/`device_id`/`drive_id`/`quark_intranet_transport`/
    `guangya_transport`/`pan123_ephemeral_play_mode`/`client_type`/`device_name`/`user_id`）
    误把已落库真实账号降级为草稿守卫而丢弃旋转后的 `refresh_token`。
    """
    if cookie is not None:
        raw_c = str(cookie).strip()
        if raw_c and not is_masked_secret_placeholder(raw_c) and raw_c != str(existing_cookie or "").strip():
            return True
    if not isinstance(config, dict) or not config:
        return False
    persisted = AdapterRegistry.parse_config_json(str(drive_type or "").strip(), existing_config_json, existing_cookie)
    for k, v in config.items():
        key = str(k or "").strip()
        if not _is_credential_preview_key(key):
            continue
        if v is None:
            continue
        val_str = str(v).strip()
        if not val_str or is_masked_secret_placeholder(val_str):
            continue
        prev_str = str(persisted.get(key) or "").strip()
        if val_str != prev_str:
            return True
    return False


@dataclass(frozen=True)
class AccountRuntimeContext:
    drive_type: str
    account_id: int | None
    account_name: str
    runtime_config: dict[str, Any]
    runtime_cookie: str
    resolved_config: dict[str, Any]
    proxy_url: str
    is_ephemeral_draft: bool
    use_ephemeral_guard: bool
    adapter_class: type[Any]


def strip_path_keys_from_dict(config: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(config, dict):
        return None
    cleaned = {k: v for k, v in config.items() if str(k) not in PREVIEW_STRIP_PATH_KEYS}
    for strip_k in PREVIEW_STRIP_PATH_KEYS:
        cleaned[strip_k] = ""
    return cleaned


def build_account_runtime_context(
    drive_type: str,
    *,
    config: dict[str, Any] | None = None,
    cookie: str | None = None,
    account_id: int | None = None,
    account_name: str | None = None,
    existing_config_json: str | None = None,
    existing_cookie: str | None = None,
    strip_path_keys: bool = False,
    require_web_cookie_for_quark_uc: bool = False,
    is_ephemeral_draft: bool = False,
    normalize_payload_fn: Any = None,
) -> AccountRuntimeContext:
    """统一归一化账号配置、校验凭据/代理并构造运行时上下文。

    INV-41 硬约束：
    - `use_ephemeral_guard = bool(is_ephemeral_draft) and (account_id is None)`
    - 若 `account_id is not None`（已落库实号），强制关闭草稿凭据守卫并使用真实账号名，
      确保任何旋转令牌（`refresh_token` / `__puus` / `SSON`）均正常持久化。
    """
    dt = str(drive_type or "").strip()
    adapter_class = AdapterFactory.get_adapter_class(dt)
    if adapter_class is None:
        raise bad_request("DRIVE_TYPE_INVALID", "不支持的驱动类型")

    eff_config: dict[str, Any] | None = config
    if strip_path_keys:
        if isinstance(config, dict):
            eff_config = strip_path_keys_from_dict(config)
        elif cookie is None and (existing_config_json is not None or existing_cookie is not None):
            eff_config = {strip_k: "" for strip_k in PREVIEW_STRIP_PATH_KEYS}

    if normalize_payload_fn is not None:
        try:
            runtime_config, runtime_cookie = normalize_payload_fn(
                dt,
                eff_config,
                cookie,
                current_config_json=existing_config_json,
                current_cookie=existing_cookie,
            )
        except ApiError as exc:
            if (
                require_web_cookie_for_quark_uc
                and exc.code == "DRIVE_ACCOUNT_CONFIG_REQUIRED"
                and dt.lower() in {"quark", "uc"}
                and isinstance(eff_config, dict)
                and not str(eff_config.get("cookie") or "").strip()
                and any(
                    str(eff_config.get(k) or "").strip()
                    for k in ("refresh_token", "access_token", "query_token", "tv_refresh_token", "tv_access_token")
                )
            ):
                raise bad_request(
                    "DRIVE_ACCOUNT_COOKIE_MISSING",
                    "夸克 / UC 浏览目录需要网页 Cookie（仅 TV 扫码凭据无法列目录），请先完成网页扫码或填写 Cookie 后再选目录",
                ) from exc
            raise
    else:
        parsed_existing = AdapterRegistry.parse_config_json(dt, existing_config_json, existing_cookie)
        merged = dict(parsed_existing)
        if isinstance(eff_config, dict):
            for k, v in eff_config.items():
                if v is not None:
                    merged[k] = v
        if cookie is not None and str(cookie).strip():
            merged.update(AdapterRegistry.deserialize_cookie(dt, str(cookie)))
        runtime_config = AdapterRegistry.normalize_config(dt, merged)
        runtime_cookie = AdapterRegistry.serialize_config(dt, runtime_config) or (cookie or existing_cookie or "")

    if require_web_cookie_for_quark_uc and dt.lower() in {"quark", "uc"} and not str(runtime_config.get("cookie") or "").strip():
        raise bad_request(
            "DRIVE_ACCOUNT_COOKIE_MISSING",
            "夸克 / UC 浏览目录需要网页 Cookie（仅 TV 扫码凭据无法列目录），请先完成网页扫码或填写 Cookie 后再选目录",
        )

    resolved_cfg = adapter_class.resolve_runtime_config(config=runtime_config, cookie=runtime_cookie)
    raw_proxy = str((resolved_cfg or {}).get("proxy_url") or "").strip()
    norm_proxy = normalize_account_proxy_url(raw_proxy) if raw_proxy else ""

    # INV-41 铁律：仅未落库纯草稿（is_ephemeral_draft=True 且 account_id is None）允许激活守卫
    eff_account_id = int(account_id) if account_id is not None else None
    use_ephemeral_guard = bool(is_ephemeral_draft) and (eff_account_id is None)
    if use_ephemeral_guard:
        eff_account_name = EPHEMERAL_DRAFT_ACCOUNT_SENTINEL
    else:
        eff_account_name = str(account_name or "").strip()

    return AccountRuntimeContext(
        drive_type=dt,
        account_id=eff_account_id,
        account_name=eff_account_name,
        runtime_config=runtime_config,
        runtime_cookie=runtime_cookie,
        resolved_config=resolved_cfg if isinstance(resolved_cfg, dict) else dict(runtime_config),
        proxy_url=norm_proxy,
        is_ephemeral_draft=bool(is_ephemeral_draft),
        use_ephemeral_guard=use_ephemeral_guard,
        adapter_class=adapter_class,
    )


def close_adapter_sessions(adapter: Any) -> None:
    for sess_obj in iter_adapter_sessions(adapter):
        close_fn = getattr(sess_obj, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception as exc:
                logger.debug("close adapter session skipped: %s", exc)


@contextmanager
def open_account_runtime_adapter(
    ctx: AccountRuntimeContext,
    *,
    use_factory: bool = False,
    close_on_exit: bool | None = None,
    pool_connections: int = 4,
    pool_maxsize: int = 8,
) -> Iterator[Any]:
    """根据 AccountRuntimeContext 构造适配器并在 INV-41 守卫边界内提供生命周期管理。"""
    guard_cm = ephemeral_preview_credential_guard() if ctx.use_ephemeral_guard else nullcontext()
    should_close = ctx.use_ephemeral_guard if close_on_exit is None else bool(close_on_exit)
    track_factory_evict = (not use_factory) and (not ctx.use_ephemeral_guard) and (ctx.account_id is not None)
    before_persist_seq = get_persist_success_seq() if track_factory_evict else 0
    adapter: Any = None
    with guard_cm:
        try:
            if use_factory and not ctx.use_ephemeral_guard:
                adapter = AdapterFactory.create_adapter(
                    ctx.drive_type,
                    ctx.runtime_cookie,
                    config=ctx.runtime_config,
                    account_name=ctx.account_name or None,
                )
            else:
                adapter = ctx.adapter_class(
                    cookie=ctx.runtime_cookie,
                    index=0,
                    config=ctx.resolved_config,
                    account_name=ctx.account_name or None,
                    no_login=False,
                )
                if ctx.account_name:
                    setattr(adapter, "account_name", ctx.account_name)
                    if hasattr(adapter, "_account_name"):
                        setattr(adapter, "_account_name", ctx.account_name)
                for sess_obj in iter_adapter_sessions(adapter):
                    if hasattr(sess_obj, "mount"):
                        configure_session_pool(
                            sess_obj,
                            pool_connections=pool_connections,
                            pool_maxsize=pool_maxsize,
                        )
                        if ctx.proxy_url:
                            sess_obj.trust_env = False
                            sess_obj.proxies = {"http": ctx.proxy_url, "https": ctx.proxy_url}
            yield adapter
        finally:
            if should_close and adapter is not None:
                close_adapter_sessions(adapter)
            if track_factory_evict and get_persist_success_seq() != before_persist_seq:
                # M-04 / INV-41: 非 Factory 真实账号旋转凭据落库后，精准驱逐 AdapterFactory 常驻旧实例缓存
                AdapterFactory.clear_cache(
                    drive_type=ctx.drive_type,
                    account_name=ctx.account_name or None,
                )
