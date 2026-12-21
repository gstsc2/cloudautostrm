"""v2.45.0: 内置只读 WebDAV（/dav/）多子账号与防爆破鉴权管理（零数据库迁移）。

安全边界：
1. 与系统管理员登录账号完全隔离，仅授予只读 WebDAV 访问权，绝不放行任何 `/api/` 管理接口；
2. 密码仅以 bcrypt 哈希（`app.core.security.hash_password`）落库，API 永不返回明文或哈希；
3. 内存短缓存（60s）已验证凭据的 SHA-256 摘要，避免 Infuse/VidHub/Kodi 并发扫库时重复 bcrypt 耗尽 NAS CPU；
4. 任何账号编辑、停用、改密、删除操作立即清空对应缓存；Basic Auth 失败接入 IP 级滑动窗口限流防爆破。
"""

from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import logging
import re
import threading
import time
from typing import Any
import uuid

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from app.services.routing_v2.lifecycle import publish_after_commit

from app.core.errors import bad_request, conflict, not_found
from app.core.security import hash_password, verify_password
from app.services.system_config_store import TypedConfigStore

logger = logging.getLogger(__name__)

WEBDAV_CONFIG_KEY = "webdav_server_config"
_USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{2,64}$")
_AUTH_CACHE_TTL_SECONDS = 60.0


class WebDavAccountRecord(BaseModel):
    id: str
    username: str
    password_hash: str
    enabled: bool = True
    allowed_roots: list[str] = Field(default_factory=list)
    allow_proxy_fallback: bool | None = None
    note: str = ""
    created_at: str = ""
    updated_at: str = ""


class WebDavServerConfig(BaseModel):
    enabled: bool = False
    public_base_url: str = ""
    default_allow_proxy_fallback: bool = False
    max_auth_failures_per_minute: int = Field(default=12, ge=3, le=120)
    accounts: list[WebDavAccountRecord] = Field(default_factory=list)


_WEBDAV_STORE = TypedConfigStore(
    WEBDAV_CONFIG_KEY,
    WebDavServerConfig,
    description="内置只读 WebDAV 服务与多子账号配置",
)


@dataclass(frozen=True)
class AuthenticatedWebDavAccount:
    id: str
    username: str
    allowed_roots: tuple[str, ...]
    allow_proxy_fallback: bool


_AUTH_VERIFIED_CACHE_MAXSIZE = 1024
_AUTH_FAILURES_MAXSIZE = 4096

_LOCK = threading.RLock()
_AUTH_FAILURES: dict[str, deque[float]] = {}
_AUTH_VERIFIED_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_ACCESS_TELEMETRY: dict[str, dict[str, Any]] = {}


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_allowed_roots(raw_roots: list[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_roots or []:
        text = str(raw or "").strip().replace("\\", "/")
        if not text or text == "/":
            continue
        parts = [p for p in text.split("/") if p and p not in {".", ".."}]
        if not parts:
            continue
        norm = "/" + "/".join(parts)
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _normalize_public_base_url(raw: object) -> str:
    text = str(raw or "").strip().rstrip("/")
    if not text:
        return ""
    if not text.lower().startswith(("http://", "https://")):
        raise bad_request("WEBDAV_CONFIG_INVALID", "公网访问基址必须以 http:// 或 https:// 开头")
    return text


def _invalidate_auth_cache(username: str | None = None) -> None:
    with _LOCK:
        if username is None:
            _AUTH_VERIFIED_CACHE.clear()
            return
        uname = str(username).strip().lower()
        for key in list(_AUTH_VERIFIED_CACHE.keys()):
            if key[0] == uname:
                _AUTH_VERIFIED_CACHE.pop(key, None)


def reset_webdav_runtime_state() -> None:
    """测试辅助：清空内存鉴权缓存、限流窗口与访问统计。"""
    with _LOCK:
        _AUTH_FAILURES.clear()
        _AUTH_USER_FAILURES.clear()
        _AUTH_VERIFIED_CACHE.clear()
        _ACCESS_TELEMETRY.clear()


def _serialize_account_public(acc: WebDavAccountRecord, *, default_proxy_fallback: bool) -> dict[str, Any]:
    with _LOCK:
        tele = dict(_ACCESS_TELEMETRY.get(acc.id) or {})
    effective_proxy = (
        bool(default_proxy_fallback)
        if acc.allow_proxy_fallback is None
        else bool(acc.allow_proxy_fallback)
    )
    return {
        "id": acc.id,
        "username": acc.username,
        "enabled": bool(acc.enabled),
        "allowed_roots": list(acc.allowed_roots or []),
        "allow_proxy_fallback": acc.allow_proxy_fallback,
        "effective_allow_proxy_fallback": effective_proxy,
        "note": acc.note,
        "created_at": acc.created_at,
        "updated_at": acc.updated_at,
        "last_access_at": tele.get("last_access_at"),
        "last_client_ua": tele.get("last_client_ua"),
        "request_count": int(tele.get("request_count") or 0),
    }


def load_webdav_config_model(db: Session) -> WebDavServerConfig:
    return _WEBDAV_STORE.load(db, strict=False)


def build_webdav_proxy_templates(cfg: WebDavServerConfig) -> dict[str, Any]:
    base = cfg.public_base_url or "https://dav.example.com"
    host = re.sub(r"^https?://", "", base).split("/", 1)[0]
    dav_url = f"{base}/dav/"
    lucky_guide = (
        "# Lucky Web 服务反向代理（最小权限：仅放行 /dav/，彻底封死 /api/ 与管理台）\n"
        f"# 1. 前端域名：{host}（开启 HTTPS/TLS）\n"
        "# 2. 子规则 A（顺序 1 · 放行只读 WebDAV）：\n"
        "#    - 前端路径匹配：/dav\n"
        "#    - 后端地址：http://192.168.x.x:5116\n"
        "#    - 关闭响应缓冲（避免流式播放卡顿），透传 Authorization / Depth / Range / User-Agent\n"
        "# 3. 子规则 B（顺序 2 · 默认兜底拦截）：\n"
        "#    - 前端路径匹配：/\n"
        "#    - 规则类型：自定义返回 404（绝不把管理后台暴露到公网）\n"
        f"# 4. 客户端填写 WebDAV 地址：{dav_url}\n"
    )
    frp_nginx = (
        "# 云服务器 FRP + Nginx 最小权限中转配置（仅暴露 /dav/，建议关闭非 302 流式回退保护云服务器带宽）\n"
        "# --- 本地 frpc.toml ---\n"
        "[[proxies]]\n"
        'name = "cloudautostrm-dav"\n'
        'type = "tcp"\n'
        'localIP = "127.0.0.1"\n'
        "localPort = 5116\n"
        "remotePort = 15116\n\n"
        "# --- 云服务器 Nginx ---\n"
        "server {\n"
        "    listen 443 ssl http2;\n"
        f"    server_name {host};\n"
        "    # ssl_certificate / ssl_certificate_key ...\n\n"
        "    location ^~ /dav {\n"
        "        proxy_pass http://127.0.0.1:15116;\n"
        "        proxy_http_version 1.1;\n"
        "        proxy_buffering off;\n"
        "        proxy_request_buffering off;\n"
        "        proxy_set_header Host $http_host;\n"
        "        proxy_set_header X-Real-IP $remote_addr;\n"
        "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
        "        proxy_set_header X-Forwarded-Proto $scheme;\n"
        "    }\n\n"
        "    location / {\n"
        "        return 404;\n"
        "    }\n"
        "}\n"
    )
    return {
        "dav_endpoint": dav_url,
        "lucky_template": lucky_guide,
        "frp_nginx_template": frp_nginx,
    }


def get_webdav_config_public(db: Session) -> dict[str, Any]:
    cfg = load_webdav_config_model(db)
    return {
        "enabled": bool(cfg.enabled),
        "public_base_url": cfg.public_base_url,
        "default_allow_proxy_fallback": bool(cfg.default_allow_proxy_fallback),
        "max_auth_failures_per_minute": int(cfg.max_auth_failures_per_minute),
        "accounts": [
            _serialize_account_public(acc, default_proxy_fallback=cfg.default_allow_proxy_fallback)
            for acc in cfg.accounts
        ],
        "templates": build_webdav_proxy_templates(cfg),
    }


def save_webdav_global_config(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    cfg = load_webdav_config_model(db)
    if "enabled" in payload:
        cfg.enabled = bool(payload["enabled"])
    if "public_base_url" in payload:
        cfg.public_base_url = _normalize_public_base_url(payload["public_base_url"])
    if "default_allow_proxy_fallback" in payload:
        cfg.default_allow_proxy_fallback = bool(payload["default_allow_proxy_fallback"])
    if "max_auth_failures_per_minute" in payload:
        val = int(payload["max_auth_failures_per_minute"] or 12)
        if val < 3 or val > 120:
            raise bad_request("WEBDAV_CONFIG_INVALID", "每分钟失败限流阈值需在 3 ~ 120 之间")
        cfg.max_auth_failures_per_minute = val
    publish_after_commit(db)
    _invalidate_auth_cache()
    _WEBDAV_STORE.save(db, cfg, commit=True)
    return get_webdav_config_public(db)


def create_webdav_account(
    db: Session,
    *,
    username: str,
    password: str,
    enabled: bool = True,
    allowed_roots: list[str] | None = None,
    allow_proxy_fallback: bool | None = None,
    note: str = "",
) -> dict[str, Any]:
    uname = str(username or "").strip()
    if not _USERNAME_RE.match(uname):
        raise bad_request("WEBDAV_USERNAME_INVALID", "WebDAV 用户名需为 2~64 位字母、数字、点、下划线或连字符")
    pwd = str(password or "")
    if len(pwd) < 6 or len(pwd) > 128:
        raise bad_request("WEBDAV_PASSWORD_INVALID", "WebDAV 密码长度需在 6~128 位之间")

    cfg = load_webdav_config_model(db)
    if any(acc.username.lower() == uname.lower() for acc in cfg.accounts):
        raise conflict("WEBDAV_ACCOUNT_EXISTS", f"WebDAV 子账号「{uname}」已存在")

    now = _now_utc_iso()
    rec = WebDavAccountRecord(
        id=uuid.uuid4().hex[:12],
        username=uname,
        password_hash=hash_password(pwd),
        enabled=bool(enabled),
        allowed_roots=_normalize_allowed_roots(allowed_roots),
        allow_proxy_fallback=allow_proxy_fallback,
        note=str(note or "").strip()[:200],
        created_at=now,
        updated_at=now,
    )
    cfg.accounts.append(rec)
    publish_after_commit(db)
    _invalidate_auth_cache(uname)
    _WEBDAV_STORE.save(db, cfg, commit=True)
    return _serialize_account_public(rec, default_proxy_fallback=cfg.default_allow_proxy_fallback)


def update_webdav_account(
    db: Session,
    account_id: str,
    *,
    username: str | None = None,
    password: str | None = None,
    enabled: bool | None = None,
    allowed_roots: list[str] | None = None,
    allow_proxy_fallback: bool | None = None,
    clear_proxy_fallback_override: bool = False,
    note: str | None = None,
) -> dict[str, Any]:
    cfg = load_webdav_config_model(db)
    target = next((acc for acc in cfg.accounts if acc.id == account_id), None)
    if target is None:
        raise not_found("WEBDAV_ACCOUNT_NOT_FOUND", "WebDAV 子账号不存在")

    old_username = target.username
    if username is not None:
        uname = str(username or "").strip()
        if not _USERNAME_RE.match(uname):
            raise bad_request("WEBDAV_USERNAME_INVALID", "WebDAV 用户名需为 2~64 位字母、数字、点、下划线或连字符")
        if any(acc.id != target.id and acc.username.lower() == uname.lower() for acc in cfg.accounts):
            raise conflict("WEBDAV_ACCOUNT_EXISTS", f"WebDAV 子账号「{uname}」已存在")
        target.username = uname
    if password is not None and str(password) != "":
        pwd = str(password)
        if len(pwd) < 6 or len(pwd) > 128:
            raise bad_request("WEBDAV_PASSWORD_INVALID", "WebDAV 密码长度需在 6~128 位之间")
        target.password_hash = hash_password(pwd)
    if enabled is not None:
        target.enabled = bool(enabled)
    if allowed_roots is not None:
        target.allowed_roots = _normalize_allowed_roots(allowed_roots)
    if clear_proxy_fallback_override:
        target.allow_proxy_fallback = None
    elif allow_proxy_fallback is not None:
        target.allow_proxy_fallback = bool(allow_proxy_fallback)
    if note is not None:
        target.note = str(note or "").strip()[:200]
    target.updated_at = _now_utc_iso()

    publish_after_commit(db)
    _invalidate_auth_cache(old_username)
    _invalidate_auth_cache(target.username)
    _WEBDAV_STORE.save(db, cfg, commit=True)
    return _serialize_account_public(target, default_proxy_fallback=cfg.default_allow_proxy_fallback)


def delete_webdav_account(db: Session, account_id: str) -> dict[str, Any]:
    cfg = load_webdav_config_model(db)
    idx = next((i for i, acc in enumerate(cfg.accounts) if acc.id == account_id), None)
    if idx is None:
        raise not_found("WEBDAV_ACCOUNT_NOT_FOUND", "WebDAV 子账号不存在")
    removed = cfg.accounts.pop(idx)
    publish_after_commit(db)
    _invalidate_auth_cache(removed.username)
    _WEBDAV_STORE.save(db, cfg, commit=True)
    with _LOCK:
        _ACCESS_TELEMETRY.pop(removed.id, None)
    return {"deleted": True, "id": removed.id, "username": removed.username}


def _prune_auth_verified_cache_locked(now: float) -> None:
    expired_keys = [k for k, (exp, _) in _AUTH_VERIFIED_CACHE.items() if exp <= now]
    for k in expired_keys:
        _AUTH_VERIFIED_CACHE.pop(k, None)
    while len(_AUTH_VERIFIED_CACHE) > _AUTH_VERIFIED_CACHE_MAXSIZE:
        oldest_key = next(iter(_AUTH_VERIFIED_CACHE))
        _AUTH_VERIFIED_CACHE.pop(oldest_key, None)


_AUTH_USER_FAILURES: dict[str, deque[float]] = {}


def _prune_auth_map_locked(store: dict[str, deque[float]], now: float) -> None:
    stale_keys = [k for k, q in store.items() if (not q) or (now - q[-1]) > 60.0]
    for k in stale_keys:
        store.pop(k, None)
    while len(store) > _AUTH_FAILURES_MAXSIZE:
        oldest_key = next(iter(store))
        store.pop(oldest_key, None)


def _prune_auth_failures_locked(now: float) -> None:
    _prune_auth_map_locked(_AUTH_FAILURES, now)
    _prune_auth_map_locked(_AUTH_USER_FAILURES, now)


def _is_bucket_rate_limited(store: dict[str, deque[float]], key: str, limit: int) -> bool:
    now = time.monotonic()
    with _LOCK:
        q = store.get(key)
        if not q:
            if key in store:
                store.pop(key, None)
            return False
        while q and (now - q[0]) > 60.0:
            q.popleft()
        if not q:
            store.pop(key, None)
            return False
        return len(q) >= max(3, int(limit or 12))


def _record_bucket_failure(store: dict[str, deque[float]], key: str) -> None:
    now = time.monotonic()
    with _LOCK:
        q = store.get(key)
        if q is None:
            q = deque()
            store[key] = q
        while q and (now - q[0]) > 60.0:
            q.popleft()
        q.append(now)
        if len(store) > _AUTH_FAILURES_MAXSIZE:
            _prune_auth_map_locked(store, now)


def _is_ip_rate_limited(client_ip: str, limit: int) -> bool:
    return _is_bucket_rate_limited(_AUTH_FAILURES, client_ip, limit)


def _is_user_rate_limited(username_norm: str, limit: int) -> bool:
    if not username_norm:
        return False
    return _is_bucket_rate_limited(_AUTH_USER_FAILURES, username_norm, limit)


def _record_auth_failure(client_ip: str, *, username_norm: str | None = None) -> None:
    _record_bucket_failure(_AUTH_FAILURES, client_ip)
    if username_norm:
        _record_bucket_failure(_AUTH_USER_FAILURES, username_norm)


def _record_access_telemetry(account_id: str, client_ip: str, user_agent: str) -> None:
    with _LOCK:
        item = _ACCESS_TELEMETRY.setdefault(account_id, {"request_count": 0})
        item["last_access_at"] = _now_utc_iso()
        item["last_client_ip"] = str(client_ip or "")[:64]
        item["last_client_ua"] = str(user_agent or "")[:200]
        item["request_count"] = int(item.get("request_count") or 0) + 1


def authenticate_webdav_basic(
    db: Session,
    auth_header: str | None,
    *,
    client_ip: str,
    user_agent: str = "",
) -> tuple[AuthenticatedWebDavAccount | None, str]:
    """校验 WebDAV HTTP Basic Auth（含 IP 级防爆破限流与短时内存缓存）。"""
    cfg = load_webdav_config_model(db)
    if not bool(cfg.enabled):
        return None, "disabled"

    ip_key = str(client_ip or "unknown").strip() or "unknown"
    if _is_ip_rate_limited(ip_key, cfg.max_auth_failures_per_minute):
        return None, "rate_limited"

    raw_header = str(auth_header or "").strip()
    if not raw_header.lower().startswith("basic "):
        return None, "missing_auth"

    try:
        decoded = base64.b64decode(raw_header[6:].strip(), validate=True).decode("utf-8")
        if ":" not in decoded:
            raise ValueError("missing colon")
        uname, pwd = decoded.split(":", 1)
    except Exception as exc:
        logger.debug("WebDAV Basic Auth 解码失败 ip=%s err=%s", ip_key, exc)
        _record_auth_failure(ip_key)
        return None, "invalid_credentials"

    uname_norm = uname.strip().lower()
    if _is_user_rate_limited(uname_norm, cfg.max_auth_failures_per_minute):
        return None, "rate_limited"
    target = next((acc for acc in cfg.accounts if acc.username.lower() == uname_norm), None)
    if target is None:
        _record_auth_failure(ip_key, username_norm=uname_norm)
        return None, "invalid_credentials"
    if not bool(target.enabled):
        _record_auth_failure(ip_key, username_norm=uname_norm)
        return None, "account_disabled"

    pwd_digest = hashlib.sha256(f"{target.id}:{pwd}".encode("utf-8")).hexdigest()
    cache_key = (uname_norm, pwd_digest)
    now = time.monotonic()
    verified = False
    with _LOCK:
        cached = _AUTH_VERIFIED_CACHE.get(cache_key)
        if cached is not None:
            if cached[0] > now and cached[1] == target.password_hash:
                verified = True
            elif cached[0] <= now:
                _AUTH_VERIFIED_CACHE.pop(cache_key, None)

    if not verified:
        if not verify_password(pwd, target.password_hash):
            _record_auth_failure(ip_key, username_norm=uname_norm)
            return None, "invalid_credentials"
        with _LOCK:
            _AUTH_VERIFIED_CACHE.pop(cache_key, None)
            _AUTH_VERIFIED_CACHE[cache_key] = (now + _AUTH_CACHE_TTL_SECONDS, target.password_hash)
            if len(_AUTH_VERIFIED_CACHE) > _AUTH_VERIFIED_CACHE_MAXSIZE:
                _prune_auth_verified_cache_locked(now)
    with _LOCK:
        _AUTH_USER_FAILURES.pop(uname_norm, None)

    _record_access_telemetry(target.id, ip_key, user_agent)
    eff_proxy = (
        bool(cfg.default_allow_proxy_fallback)
        if target.allow_proxy_fallback is None
        else bool(target.allow_proxy_fallback)
    )
    return (
        AuthenticatedWebDavAccount(
            id=target.id,
            username=target.username,
            allowed_roots=tuple(target.allowed_roots or ()),
            allow_proxy_fallback=eff_proxy,
        ),
        "ok",
    )
