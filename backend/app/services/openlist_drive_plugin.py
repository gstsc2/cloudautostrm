"""OpenList 边缘网盘驱动插件服务（Shell 层，经 core_client 桥接数据面，严禁直引 Core 模块）。

双轨门控（OL-INV-4 零打扰）：
- 环境变量 `ENABLE_OPENLIST_DRIVE_PLUGIN=1`（feature，暗发布总闸）；
- 「插件扩展 → 官方内建扩展模块」`openlist_drive` 卡片显式开关（未显式设置时，存量存在 openlist 账号即推导为已开启）。
"""
from __future__ import annotations

from app.services import pro_engine_bridge as _pro

import hashlib
import hmac
import ipaddress
import logging
import os
import posixpath
import threading
import time
from typing import Any, Sequence
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import is_masked_secret_placeholder, is_same_origin, merge_preserved_secrets
from app.core.playback_contract import _get_dl2_anchor_hmac_key
from app.core.settings import get_settings
from app.db.config_store import read_config_raw
from app.db.session import session_scope
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.adapters.openlist_adapter import (
    OpenListAdapter,
    normalize_openlist_whitelist,
    set_local_url_token_provider,
    validate_openlist_service_url,
)
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount

logger = logging.getLogger(__name__)

OPENLIST_PRO_MESSAGE = "OpenList 海外与边缘网盘属于 Pro 功能，请在设置中的授权与版本页面激活后使用"
OPENLIST_DRIVE_MODULE_KEY = "openlist_drive"
BUILTIN_EXTENSIONS_CONFIG_KEY = "builtin_extensions_config"
DAV_LOOP_PROBE_PREFIX = ".cloudautostrm-loop-probe-"
_NATIVE_MOUNT_HINTS = ("115", "quark", "夸克", "123", "aliyun", "阿里", "baidu", "百度", "189", "天翼", "139", "移动", "uc", "xunlei", "迅雷", "guangya", "光鸭")
_DEFAULT_LOCAL_PORTS = frozenset({8000, 8001, 5115, 5116, 8097})
SELF_LOOP_HINT = "检测到指向 cloudautostrm 自身的 WebDAV/302 地址，会导致无限套娃死锁，请填写外部独立的 OpenList 服务地址（通常为 :5244）"
_URL_TOKEN_CACHE: dict[str, Any] = {"value": "", "ts": 0.0}
_URL_TOKEN_LOCK = threading.Lock()
_URL_TOKEN_TTL_SEC = 30.0


def is_openlist_drive_feature_enabled() -> bool:
    return bool(get_settings().enable_openlist_drive_plugin)


def require_openlist_drive_feature_enabled() -> None:
    """未开启暗发布总闸时一律按「路由不存在」处理（路由固定注册，保 OpenAPI 输出确定性）。"""
    if not is_openlist_drive_feature_enabled():
        raise not_found("OPENLIST_DRIVE_PLUGIN_DISABLED", "OpenList 边缘网盘驱动未启用")


def _read_explicit_module_enabled(db: Session) -> bool | None:
    raw = read_config_raw(db, BUILTIN_EXTENSIONS_CONFIG_KEY)
    item = raw.get(OPENLIST_DRIVE_MODULE_KEY) if isinstance(raw, dict) else None
    if isinstance(item, dict) and isinstance(item.get("enabled"), bool):
        return bool(item["enabled"])
    return None


def infer_openlist_drive_module_enabled(db: Session) -> bool:
    """未显式设置时：存量已创建 drive_type == openlist 账号即推导为已开启（纯只读 SELECT）。"""
    return db.execute(select(DriveAccount.id).where(DriveAccount.drive_type == "openlist").limit(1)).first() is not None


def get_openlist_drive_plugin_status(db: Session | None = None) -> dict[str, bool]:
    """恒返回状态结构；feature=0 时零 DB 读且双 False。"""
    if not is_openlist_drive_feature_enabled():
        return {"feature_enabled": False, "plugin_enabled": False}

    def _q(sdb: Session) -> bool:
        explicit = _read_explicit_module_enabled(sdb)
        return explicit if explicit is not None else infer_openlist_drive_module_enabled(sdb)

    enabled = False
    try:
        if db is not None:
            enabled = _q(db)
        else:
            with session_scope(auto_commit=False) as sdb:
                enabled = _q(sdb)
    except Exception as exc:
        logger.debug("get_openlist_drive_plugin_status read failed: %s", exc)
    return {"feature_enabled": True, "plugin_enabled": bool(enabled)}


def is_openlist_drive_plugin_active(db: Session | None = None) -> bool:
    st = get_openlist_drive_plugin_status(db=db)
    return bool(st["feature_enabled"] and st["plugin_enabled"] and _pro.enabled("openlist"))


def require_openlist_drive_plugin_active(db: Session | None = None) -> None:
    require_openlist_drive_feature_enabled()
    if not is_openlist_drive_plugin_active(db=db):
        raise not_found("OPENLIST_DRIVE_PLUGIN_DISABLED", "OpenList 边缘网盘驱动未启用，请先在插件扩展中开启")


def validate_drive_type_for_write(drive_type: str | None, db: Session | None = None) -> None:
    dt = str(drive_type or "").strip().lower()
    if dt == "openlist":
        if not _pro.enabled("openlist"):
            raise bad_request("DRIVE_TYPE_INVALID", OPENLIST_PRO_MESSAGE)
        if not is_openlist_drive_plugin_active(db=db):
            raise bad_request("DRIVE_TYPE_INVALID", "不支持的驱动类型")
        return
    if dt not in AdapterFactory.get_supported_types():
        raise bad_request("DRIVE_TYPE_INVALID", "不支持的驱动类型")


def is_openlist_account_dormant(drive_type: str | None, db: Session | None = None) -> bool:
    return str(drive_type or "").strip().lower() == "openlist" and not is_openlist_drive_plugin_active(db=db)


def _read_local_dl2_url_token(db: Session | None = None) -> str:
    from app.services.dl302_settings import parse_dl302_config_kv

    def _q(sdb: Session) -> str:
        row = sdb.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
        return str(parse_dl302_config_kv(row.config_kv if row else "").get("dl2_url_token") or "").strip()

    if db is not None:
        return _q(db)
    now = time.monotonic()
    with _URL_TOKEN_LOCK:
        if now - float(_URL_TOKEN_CACHE["ts"]) < _URL_TOKEN_TTL_SEC:
            return str(_URL_TOKEN_CACHE["value"])
    val = ""
    try:
        with session_scope(auto_commit=False) as sdb:
            val = _q(sdb)
    except Exception as exc:
        logger.debug("read local dl2_url_token fallback empty: %s", exc)
    with _URL_TOKEN_LOCK:
        _URL_TOKEN_CACHE.update(value=val, ts=now)
    return val


def reset_openlist_plugin_caches() -> None:
    """测试隔离：清理本机播放令牌短缓存。"""
    with _URL_TOKEN_LOCK:
        _URL_TOKEN_CACHE.update(value="", ts=0.0)


set_local_url_token_provider(_read_local_dl2_url_token)


def _local_service_ports() -> set[int]:
    ports = set(_DEFAULT_LOCAL_PORTS)
    for env_k in ("PORT", "DATAPLANE_LISTEN_PORT", "API_PORT"):
        raw_p = str(os.getenv(env_k) or "").strip()
        if raw_p.isdigit():
            ports.add(int(raw_p))
    return ports


def assert_openlist_url_not_self(base_url: str) -> None:
    """OL-INV-1 第一层：指向本机/局域网 cloudautostrm Web/数据面端口一律拒绝。"""
    parsed = urlsplit(str(base_url or ""))
    host = str(parsed.hostname or "").strip().lower().strip("[]")
    if not host:
        return
    port = parsed.port or (443 if str(parsed.scheme).lower() == "https" else 80)
    is_local = host in {"localhost", "host.docker.internal"} or host.endswith(".local")
    try:
        ip = ipaddress.ip_address(host)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        is_local = is_local or ip.is_loopback or ip.is_private or ip.is_unspecified
    except ValueError as exc:
        logger.debug("openlist base_url host is not literal ip host=%s: %s", host, exc)
    if is_local and port in _local_service_ports():
        raise bad_request("OPENLIST_SELF_MOUNT_LOOP", SELF_LOOP_HINT)


def assert_openlist_library_root_not_root(config: dict[str, Any] | None) -> None:
    """OL-INV-4：openlist 账号严禁把 OpenList 聚合根 `/` 设为媒体库根目录。"""
    if not isinstance(config, dict) or "default_library_root" not in config:
        return
    raw = str(config.get("default_library_root") or "").strip()
    if raw and ("/" + raw.strip("/")) == "/":
        raise bad_request("OPENLIST_ROOT_FORBIDDEN", "OpenList 账号禁止绑定聚合根目录 /，请选择具体挂载子目录（如 /pikpak/影视）")



def notify_openlist_plugin_state_changed(*, enabled: bool) -> None:
    """开关切换后淘汰 openlist 适配器实例缓存、Python dl2 / Go 数据面 LinkCache 并推送最新快照。"""
    _ = enabled
    AdapterFactory.clear_cache(drive_type="openlist")
    try:
        from app.services import core_client

        core_client.evict_drive_playback_cache("openlist", push_snapshot=True)
    except Exception as exc:
        logger.debug("notify_openlist_plugin_state_changed dataplane sync skipped: %s", exc)


def guard_openlist_account_payload(drive_type: str, config: dict[str, Any] | None, existing_config: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """INV-59 / INV-60: 必须在 merge_preserved_secrets 前拦截跨源窃密并校验 URL 与白名单。"""
    if str(drive_type or "").strip().lower() != "openlist":
        return config, existing_config
    require_openlist_drive_feature_enabled()
    eff_existing = dict(existing_config or {})
    if not isinstance(config, dict):
        return config, eff_existing
    eff_config = dict(config)
    if eff_config.get("allow_root_scan") not in (None, False):
        raise bad_request("OPENLIST_ROOT_FORBIDDEN", "OpenList 账号禁止开启聚合根全量扫描，请点选具体挂载子目录")
    eff_config.pop("allow_root_scan", None)
    eff_existing.pop("allow_root_scan", None)
    assert_openlist_library_root_not_root(eff_config)
    old_url = str(eff_existing.get("base_url") or "").strip()
    new_url = str(eff_config.get("base_url") or "").strip()
    if new_url:
        try:
            eff_config["base_url"] = validate_openlist_service_url(new_url)
        except ValueError as exc:
            raise bad_request("OPENLIST_SELF_MOUNT_LOOP" if "回环" in str(exc) else "VALIDATION_ERROR", str(exc)) from exc
        assert_openlist_url_not_self(str(eff_config["base_url"]))
    if eff_config.get("base_url") and old_url and not is_same_origin(old_url, str(eff_config["base_url"])):
        # OL-INV-3: 跨源改 URL 强制清空旧密钥，未同步提交新凭据直接拒绝
        for secret_k in ("token", "password"):
            eff_existing[secret_k] = ""
            if is_masked_secret_placeholder(eff_config.get(secret_k)):
                eff_config[secret_k] = ""
        has_new_cred = bool(str(eff_config.get("token") or "").strip()) or bool(
            str(eff_config.get("username") or eff_existing.get("username") or "").strip() and str(eff_config.get("password") or "").strip()
        )
        if not has_new_cred:
            raise bad_request("OPENLIST_CROSS_ORIGIN_TOKEN_REQUIRED", "更换为不同源的 OpenList 地址时必须重新填写令牌或账密，旧凭据已清空")
    if "mount_whitelist" in eff_config:
        raw_wl = eff_config.get("mount_whitelist", eff_existing.get("mount_whitelist", []))
        try:
            eff_config["mount_whitelist"] = normalize_openlist_whitelist(raw_wl, allow_root_scan=False)
        except ValueError as exc:
            raise bad_request("OPENLIST_ROOT_FORBIDDEN" if "根目录" in str(exc) else "VALIDATION_ERROR", str(exc)) from exc
    if "transport_mode" in eff_config:
        mode = str(eff_config.get("transport_mode") or "auto").strip().lower()
        if mode not in ("auto", "redirect_302", "proxy_stream"):
            raise bad_request("VALIDATION_ERROR", "传输模式仅支持 auto / redirect_302 / proxy_stream")
        eff_config["transport_mode"] = mode
    if "link_ttl_sec" in eff_config and eff_config.get("link_ttl_sec") not in (None, ""):
        raw_ttl = eff_config.get("link_ttl_sec")
        if isinstance(raw_ttl, bool) or not str(raw_ttl).strip().isdigit() or not 60 <= int(str(raw_ttl).strip()) <= 7200:
            raise bad_request("VALIDATION_ERROR", "直链缓存时长 link_ttl_sec 范围必须为 60–7200 秒")
        eff_config["link_ttl_sec"] = int(str(raw_ttl).strip())
    return eff_config, eff_existing


def build_dav_loop_probe_name(anchor_hmac_key_hex: str, *, now_ts: int | None = None) -> str:
    """生成与 Go /dav/ 共享的 15 秒窗口零 UDS HMAC 自挂载回环探针文件名。"""
    ts = int(now_ts if now_ts is not None else time.time())
    sig = hmac.new(bytes.fromhex(anchor_hmac_key_hex), f"dav-loop-probe:{ts}".encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    return f"{DAV_LOOP_PROBE_PREFIX}{ts}-{sig}"


def _read_anchor_hmac_key_hex(db: Session | None = None) -> str:
    try:
        url_token = _read_local_dl2_url_token(db)
    except Exception as exc:
        logger.debug("read anchor hmac url_token fallback: %s", exc)
        url_token = ""
    return _get_dl2_anchor_hmac_key(url_token).hex()


def collect_openlist_probe_mount_paths(config: dict[str, Any]) -> list[str]:
    """收集账号生效的全部白名单挂载路径（allow_root_scan=True 时包含 '/'）。"""
    allow_root = bool(config.get("allow_root_scan", False))
    try:
        wl = normalize_openlist_whitelist(config.get("mount_whitelist"), allow_root_scan=allow_root)
    except ValueError:
        wl = []
    paths: list[str] = list(wl)
    if allow_root and "/" not in paths:
        paths.insert(0, "/")
    return paths


def probe_openlist_dav_self_mount_loop(
    adapter: OpenListAdapter,
    mount_paths: Sequence[str],
    *,
    anchor_hmac_key_hex: str = "",
    timeout: float | tuple[float, float] = (1.5, 4.0),
) -> dict[str, str]:
    """零 Admin 权限 `/dav/` 穿透探针：检测目标挂载是否回指本实例 WebDAV（即便 OpenList 剥离自定义头）。"""
    paths = [str(mp or "").strip() for mp in (mount_paths or ()) if str(mp or "").strip()]
    if not paths:
        return {}
    results = {}
    probe_name = build_dav_loop_probe_name(anchor_hmac_key_hex or _read_anchor_hmac_key_hex())
    tok = adapter._active_token()
    if not tok and adapter._can_password_login():
        tok = adapter._refresh_jwt_single_flight("")
    for mp in paths:
        target = posixpath.join(mp, probe_name)
        try:
            status, payload = adapter._post_raw("/api/fs/get", {"path": target, "password": ""}, token=tok, timeout=timeout)
            api_code = int(payload.get("code") or 0) if str(payload.get("code") or "").lstrip("-").isdigit() else 0
            if (status == 401 or api_code == 401) and adapter._can_password_login():
                tok = adapter._refresh_jwt_single_flight(tok)
                if tok:
                    status, payload = adapter._post_raw("/api/fs/get", {"path": target, "password": ""}, token=tok, timeout=timeout)
                    api_code = int(payload.get("code") or 0) if str(payload.get("code") or "").lstrip("-").isdigit() else 0
        except Exception as exc:
            results[mp] = "failed"
            logger.warning("OpenList probe failed path=%s error=%s", mp, type(exc).__name__)
            continue
        msg_low = str(payload.get("message") or "").lower()
        is_loop = (
            status == 508
            or api_code == 508
            or (status == 200 and api_code == 200 and isinstance(payload.get("data"), dict))
            or ("508" in msg_low and "loop" in msg_low)
        )
        if status == 404 or api_code == 404 or (status == 200 and "not found" in msg_low):
            results[mp] = "verified"
        elif status >= 500 or api_code >= 500:
            results[mp] = "failed"
        else:
            results[mp] = "unverified"
        if is_loop:
            raise bad_request("OPENLIST_SELF_MOUNT_LOOP", f"安全限制：检测到 OpenList 挂载路径 {mp} 回指本实例 WebDAV。{SELF_LOOP_HINT}")
    return results


def validate_openlist_account_before_save(
    drive_type: str | None,
    config: dict[str, Any] | None,
    *,
    existing_config: dict[str, Any] | None = None,
    db: Session | None = None,
) -> None:
    """INV-59: 保存/更新 openlist 账号前对全部配置白名单（含 allow_root_scan='/'）执行 /dav/ 自挂载回环穿透探针。"""
    if str(drive_type or "").strip().lower() != "openlist":
        return
    eff_cfg, eff_existing = guard_openlist_account_payload("openlist", config, dict(existing_config or {}))
    merged = dict(eff_existing)
    if isinstance(eff_cfg, dict):
        merged.update(eff_cfg)
    merged = merge_preserved_secrets(merged, eff_existing, explicit_secret_keys=("token", "password"))
    base_url = str(merged.get("base_url") or "").strip()
    mount_paths = collect_openlist_probe_mount_paths(merged)
    if not base_url or not mount_paths:
        return
    adapter = OpenListAdapter(config=merged)
    try:
        probe_openlist_dav_self_mount_loop(adapter, mount_paths, anchor_hmac_key_hex=_read_anchor_hmac_key_hex(db), timeout=(1.0, 3.0))
    finally:
        adapter.session.close()


def verify_openlist_probe_no_dav_loop(adapter: Any, runtime_config: dict[str, Any]) -> None:
    """INV-59: 账号探活通过 init() 后二次对全部生效白名单路径执行 /dav/ 自挂载穿透探针。"""
    if not isinstance(adapter, OpenListAdapter):
        return
    mount_paths = collect_openlist_probe_mount_paths(runtime_config)
    if mount_paths:
        probe_openlist_dav_self_mount_loop(adapter, mount_paths)


_MAX_MOUNT_PAGES = 4096


def _discover_mounts(adapter, *, metadata=None):
    mounts = {}
    page, consumed, seen = 1, 0, set()
    while True:
        res = adapter._api_post("/api/fs/list", {"path": "/", "page": page, "per_page": 200, "refresh": False}, timeout=10.0)
        data = res.get("data") or {}
        items = data.get("content") if isinstance(data, dict) else None
        if int(res.get("code") or 0) != 200 or not isinstance(items, list):
            raise bad_request("OPENLIST_URL_INVALID", "无法获取 OpenList 挂载目录列表")
        total = int(data.get("total") or 0)
        if not items:
            if total > consumed:
                raise bad_request("OPENLIST_URL_INVALID", "OpenList 挂载列表分页不完整")
            break
        signature = tuple(sorted(str(i.get("name")) for i in items if isinstance(i, dict)))
        if signature in seen:
            raise bad_request("OPENLIST_URL_INVALID", "OpenList 挂载列表分页重复")
        seen.add(signature)
        for raw in items:
            if not isinstance(raw, dict) or not raw.get("is_dir"):
                continue
            name = str(raw.get("name") or "").strip()
            if not name or name in {".", ".."} or "/" in name or "\\" in name:
                continue
            mounts[name] = dict(path="/" + name, name=name,
                native_drive_hint=any(tok in name.lower() for tok in _NATIVE_MOUNT_HINTS))
        consumed += len(items)
        if total > 0 and consumed >= total:
            break
        if page >= _MAX_MOUNT_PAGES or consumed >= 500_000:
            if metadata is None:
                raise bad_request("OPENLIST_URL_INVALID", "OpenList 挂载目录超出分页上限")
            metadata.update(partial=True, truncated=True)
            break
        page += 1
    statuses = probe_openlist_dav_self_mount_loop(adapter, [m["path"] for m in mounts.values()])
    for mount in mounts.values():
        mount["probe_status"] = statuses[mount["path"]]
    return list(mounts.values())


def list_openlist_mounts(*, base_url: str = "", token: str = "", username: str = "", password: str = "", account_id: int | None = None) -> dict[str, Any]:
    require_openlist_drive_plugin_active()
    saved_cfg: dict[str, Any] = {}
    if account_id is not None and int(account_id) > 0:
        with session_scope(auto_commit=False) as sdb:
            acc = sdb.get(DriveAccount, int(account_id))
            if acc is not None and str(acc.drive_type or "").lower() == "openlist":
                saved_cfg = AdapterRegistry.parse_config_json("openlist", acc.config_json, acc.cookie)
    draft_url = str(base_url or "").strip() or str(saved_cfg.get("base_url") or "").strip()
    if not draft_url:
        raise bad_request("VALIDATION_ERROR", "请先填写 OpenList 服务地址")
    try:
        safe_url = validate_openlist_service_url(draft_url)
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", str(exc)) from exc
    same_origin = bool(saved_cfg.get("base_url")) and is_same_origin(str(saved_cfg["base_url"]), safe_url)
    eff_tok = "" if is_masked_secret_placeholder(token) else str(token or "").strip()
    if not eff_tok and same_origin and (not token or is_masked_secret_placeholder(token)):
        eff_tok = str(saved_cfg.get("token") or "").strip()
    eff_user = str(username or "").strip() or (str(saved_cfg.get("username") or "").strip() if same_origin else "")
    eff_pass = "" if is_masked_secret_placeholder(password) else str(password or "").strip()
    if not eff_pass and same_origin and (not password or is_masked_secret_placeholder(password)):
        eff_pass = str(saved_cfg.get("password") or "").strip()
    adapter = OpenListAdapter(config={"base_url": safe_url, "token": eff_tok, "username": eff_user, "password": eff_pass, "allow_root_scan": True})
    try:
        metadata = dict(partial=False, truncated=False)
        mounts = _discover_mounts(adapter, metadata=metadata)
        return {"ok": True, "base_url": safe_url, "mounts": mounts, **metadata}
    finally:
        adapter.session.close()


def derive_allowed_lan_origins(db: Session) -> list[str]:
    return _pro.call("openlist", "derive_allowed_lan_origins", [], db)


def collect_openlist_protected_account_names(db: Session) -> set[str]:
    """INV-56: 无论 Flag/插件开关，无条件保护所有存量 openlist 账号的 .strm 归属目录。"""
    names: set[str] = set()
    for acc in db.execute(select(DriveAccount).where(DriveAccount.drive_type == "openlist")).scalars().all():
        nm = str(getattr(acc, "name", "") or "").strip()
        if nm: names.add(nm)
    return names


def active_strm_drive_types(base_types: tuple[str, ...], db: Session | None = None) -> tuple[str, ...]:
    return base_types + ("openlist",) if is_openlist_drive_plugin_active(db=db) else base_types
