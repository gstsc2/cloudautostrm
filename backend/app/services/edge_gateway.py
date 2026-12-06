"""External Edge Protocol v1：中立开放边缘网关节点管理、HMAC 防重放鉴权、直链解析与失效 Webhook 推送服务。"""

from __future__ import annotations

import base64
from collections import OrderedDict
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import quote, urljoin, urlsplit

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_secret, encrypt_secret, verify_encrypted_secret
from app.core.errors import ApiError, bad_request, forbidden, not_found, unauthorized
from app.core.net_safety import (
    _is_trusted_proxy,
    get_client_ip,
    is_same_origin,
    scrub_sensitive_text,
    validate_outbound_url,
)
from app.core.outbound import build_proxies, load_outbound_proxy_config
from app.db.session import session_scope
from app.models.drive_account import DriveAccount
from app.models.edge_gateway_node import EdgeGatewayNode
from app.services.dl2_redirect import (
    DL2_DRIVE_SPECS,
    DL2_DRIVE_TYPE_TO_KEY,
    DL2_SUPPORTED,
    get_dl2_cache_ttl,
    get_dl2_playback_options,
    is_dl2_enabled,
    normalize_dl2_path,
    resolve_effective_quark_quality,
    resolve_for_redirect,
    resolve_for_redirect_in_fresh_session,
    sanitize_dl2_anchor_param,
    verify_dl2_anchor,
)
from app.services.dl2_redirect_parts.primitives import Dl2DisabledError

logger = logging.getLogger(__name__)

EDGE_PROTOCOL_VERSION = "edge-v1"
VALID_EDGE_SCOPES: frozenset[str] = frozenset({"redirect_only", "stream_headers"})

_PAIR_CODE_TTL_SEC = 600.0
_PAIR_CODE_MAX_ENTRIES = 128
_PAIR_LOCK = threading.Lock()
_PAIR_CODES: OrderedDict[str, dict[str, Any]] = OrderedDict()

_NONCE_RE = re.compile(r"^[A-Za-z0-9._-]{16,64}$")
_SIG_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TS_WINDOW_SEC = 60.0
_NONCE_TTL_SEC = 120.0
_NONCE_MAX_ENTRIES = 16384
_NONCE_LOCK = threading.Lock()
_NONCE_CACHE: OrderedDict[tuple[str, str], float] = OrderedDict()

_LAST_SEEN_TOUCH_TTL_SEC = 30.0
_LAST_SEEN_LOCK = threading.Lock()
_LAST_SEEN_TOUCHED: OrderedDict[str, float] = OrderedDict()

_WEBHOOK_PRESENCE_TTL_SEC = 5.0
_WEBHOOK_PRESENCE_EMPTY_TTL_SEC = 1.0
_WEBHOOK_PRESENCE_LOCK = threading.Lock()
_WEBHOOK_PRESENCE_CACHE: tuple[float, bool] = (0.0, False)

_TELEMETRY_LOCK = threading.Lock()
_TELEMETRY: dict[str, Any] = {
    "webhooks_sent": 0,
    "webhooks_failed": 0,
    "last_webhook_at": None,
    "last_webhook_error": None,
    "resolves_total": 0,
    "resolves_failed": 0,
    "auth_failures": 0,
    "last_resolve_at": None,
}

_SENSITIVE_REDIRECT_HEADERS: tuple[str, ...] = (
    "X-Edge-Node",
    "X-Edge-Ts",
    "X-Edge-Nonce",
    "X-Edge-Sig",
    "Cookie",
    "Authorization",
    "Referer",
)


def reset_edge_gateway_state() -> None:
    """仅供单元测试重置进程内边缘网关状态（配对码、Nonce 缓存、遥测计数）。"""
    global _WEBHOOK_PRESENCE_CACHE
    with _PAIR_LOCK:
        _PAIR_CODES.clear()
    with _NONCE_LOCK:
        _NONCE_CACHE.clear()
    with _LAST_SEEN_LOCK:
        _LAST_SEEN_TOUCHED.clear()
    with _WEBHOOK_PRESENCE_LOCK:
        _WEBHOOK_PRESENCE_CACHE = (0.0, False)
    with _TELEMETRY_LOCK:
        _TELEMETRY["webhooks_sent"] = 0
        _TELEMETRY["webhooks_failed"] = 0
        _TELEMETRY["last_webhook_at"] = None
        _TELEMETRY["last_webhook_error"] = None
        _TELEMETRY["resolves_total"] = 0
        _TELEMETRY["resolves_failed"] = 0
        _TELEMETRY["auth_failures"] = 0
        _TELEMETRY["last_resolve_at"] = None


def invalidate_edge_node_cache() -> None:
    """节点 CRUD 变更后立即失效本进程 Webhook 存在性短缓存。"""
    global _WEBHOOK_PRESENCE_CACHE
    with _WEBHOOK_PRESENCE_LOCK:
        _WEBHOOK_PRESENCE_CACHE = (0.0, False)


def snapshot_edge_gateway_telemetry() -> dict[str, Any]:
    """供 `/api/diagnostics/status` 输出边缘网关遥测快照。"""
    with _TELEMETRY_LOCK:
        snap = dict(_TELEMETRY)
    with _PAIR_LOCK:
        now = time.monotonic()
        _prune_pair_codes_locked(now)
        snap["active_pair_codes"] = len(_PAIR_CODES)
    with _NONCE_LOCK:
        snap["nonce_cache_size"] = len(_NONCE_CACHE)
    return snap


def merge_edge_gateway_telemetry(
    local_snap: dict[str, Any],
    remote_snap: dict[str, Any] | None,
) -> dict[str, Any]:
    """双进程模式（:8000 控制面 + :8001 播放面）聚合两进程边缘网关遥测，避免 /api/diagnostics/status 漏计解析与鉴权计数。"""
    if not isinstance(remote_snap, dict) or not remote_snap:
        return dict(local_snap)
    merged = dict(local_snap)
    for key in (
        "webhooks_sent",
        "webhooks_failed",
        "resolves_total",
        "resolves_failed",
        "auth_failures",
        "active_pair_codes",
        "nonce_cache_size",
    ):
        merged[key] = int(local_snap.get(key) or 0) + int(remote_snap.get(key) or 0)

    local_wh_at = str(local_snap.get("last_webhook_at") or "").strip()
    remote_wh_at = str(remote_snap.get("last_webhook_at") or "").strip()
    if remote_wh_at and (not local_wh_at or remote_wh_at >= local_wh_at):
        merged["last_webhook_at"] = remote_wh_at
        if remote_snap.get("last_webhook_error"):
            merged["last_webhook_error"] = remote_snap.get("last_webhook_error")
    elif local_wh_at:
        merged["last_webhook_at"] = local_wh_at
    if not merged.get("last_webhook_error") and remote_snap.get("last_webhook_error"):
        merged["last_webhook_error"] = remote_snap.get("last_webhook_error")

    local_res_at = str(local_snap.get("last_resolve_at") or "").strip()
    remote_res_at = str(remote_snap.get("last_resolve_at") or "").strip()
    if remote_res_at and (not local_res_at or remote_res_at >= local_res_at):
        merged["last_resolve_at"] = remote_res_at
    elif local_res_at:
        merged["last_resolve_at"] = local_res_at
    return merged


def _record_telemetry_auth_failure() -> None:
    with _TELEMETRY_LOCK:
        _TELEMETRY["auth_failures"] = int(_TELEMETRY["auth_failures"]) + 1


def _record_telemetry_resolve(*, ok: bool) -> None:
    now_iso = _utc_now_iso()
    with _TELEMETRY_LOCK:
        _TELEMETRY["resolves_total"] = int(_TELEMETRY["resolves_total"]) + 1
        if not ok:
            _TELEMETRY["resolves_failed"] = int(_TELEMETRY["resolves_failed"]) + 1
        _TELEMETRY["last_resolve_at"] = now_iso


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_scope(raw: str | None) -> str:
    scope = str(raw or "redirect_only").strip()
    if scope not in VALID_EDGE_SCOPES:
        raise bad_request("EDGE_INVALID_SCOPE", "授权作用域仅支持 redirect_only 或 stream_headers")
    return scope


def _validate_webhook_url(raw: str | None) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if len(text) > 512:
        raise bad_request("EDGE_INVALID_WEBHOOK_URL", "Webhook 地址长度不能超过 512 字符")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise bad_request("EDGE_INVALID_WEBHOOK_URL", "Webhook 地址包含非法控制字符")
    try:
        validate_outbound_url(text)
    except ValueError as exc:
        raise bad_request("EDGE_INVALID_WEBHOOK_URL", str(exc)) from exc
    return text


def _validate_allowed_cidrs(raw: str | None) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    parts = [seg.strip() for seg in text.split(",") if seg.strip()]
    if not parts:
        return None
    for part in parts:
        try:
            ipaddress.ip_network(part, strict=False)
        except ValueError as exc:
            raise bad_request("EDGE_INVALID_CIDRS", f"CIDR 网段格式无效 ({part}): {exc}") from exc
    normalized = ", ".join(parts)
    if len(normalized) > 512:
        raise bad_request("EDGE_INVALID_CIDRS", "CIDR 列表总长度不能超过 512 字符")
    return normalized


def _is_ip_in_allowed_cidrs(client_ip: str | None, allowed_cidrs: str | None) -> bool:
    raw_cidrs = str(allowed_cidrs or "").strip()
    if not raw_cidrs:
        return True
    raw_ip = str(client_ip or "").strip()
    if not raw_ip:
        return False
    try:
        addr = ipaddress.ip_address(raw_ip)
    except ValueError as exc:
        logger.debug("edge gateway invalid caller ip=%r err=%s", raw_ip, exc)
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    for seg in raw_cidrs.split(","):
        item = seg.strip()
        if not item:
            continue
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError as exc:
            logger.debug("edge gateway ignore malformed stored cidr=%r err=%s", item, exc)
            continue
        if addr.version == net.version and addr in net:
            return True
        if addr.version == 4 and net.version == 6:
            try:
                mapped = ipaddress.IPv6Address(f"::ffff:{addr}")
                if mapped in net:
                    return True
            except ValueError as exc:
                logger.debug("edge gateway mapped ipv6 check skipped ip=%s err=%s", addr, exc)
    return False


def _decrypt_node_secret_fail_closed(node: EdgeGatewayNode) -> str:
    sec_status = verify_encrypted_secret(node.secret_encrypted)
    if sec_status in ("empty", "corrupted"):
        logger.error(
            "edge gateway secret unavailable fail-closed node_id=%s id=%s status=%s",
            node.node_id,
            node.id,
            sec_status,
        )
        raise ApiError(
            code="EDGE_SECRET_UNAVAILABLE",
            message="边缘网关节点密钥不可用或解密失败",
            http_status=500,
        )
    plain = decrypt_secret(
        node.secret_encrypted,
        table="edge_gateway_nodes",
        field="secret_encrypted",
        row_id=node.id,
        label=node.name,
    )
    if not plain:
        raise ApiError(
            code="EDGE_SECRET_UNAVAILABLE",
            message="边缘网关节点密钥不可用或解密失败",
            http_status=500,
        )
    return str(plain)


def serialize_edge_node(node: EdgeGatewayNode) -> dict[str, Any]:
    sec_status = verify_encrypted_secret(node.secret_encrypted)
    return {
        "id": int(node.id),
        "node_id": str(node.node_id),
        "name": str(node.name),
        "scope": str(node.scope or "redirect_only"),
        "invalidate_webhook_url": node.invalidate_webhook_url,
        "allowed_cidrs": node.allowed_cidrs,
        "enabled": bool(node.enabled),
        "has_secret": sec_status == "encrypted_ok",
        "secret_status": sec_status,
        "last_seen_at": _iso_utc(node.last_seen_at),
        "last_ip": node.last_ip,
        "created_at": _iso_utc(node.created_at) or _utc_now_iso(),
        "updated_at": _iso_utc(node.updated_at) or _utc_now_iso(),
    }


def derive_or_validate_origin_url(request: Any, explicit_origin: str | None) -> str:
    raw = str(explicit_origin or "").strip()
    if raw:
        if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
            raise bad_request("EDGE_INVALID_ORIGIN_URL", "origin_url 包含非法控制或空白字符")
        parsed = urlsplit(raw)
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or "@" in parsed.netloc
            or parsed.query
            or parsed.fragment
        ):
            raise bad_request("EDGE_INVALID_ORIGIN_URL", "origin_url 必须是合法的 http:// 或 https:// 基址")
        return raw.rstrip("/")

    base_parsed = urlsplit(str(getattr(request, "base_url", "") or "http://localhost"))
    proto = (base_parsed.scheme or "http").lower()
    host = base_parsed.netloc or "localhost"
    peer_ip = str(getattr(getattr(request, "client", None), "host", "") or "").strip()
    if peer_ip and _is_trusted_proxy(peer_ip):
        headers = getattr(request, "headers", None) or {}
        xf_proto = str(headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        if xf_proto in {"http", "https"}:
            proto = xf_proto
        xf_host = str(headers.get("x-forwarded-host") or "").split(",")[0].strip()
        if xf_host and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c in "/\\@?#" for c in xf_host):
            try:
                hp = urlsplit(f"{proto}://{xf_host}")
                if hp.hostname:
                    host = xf_host
            except ValueError as exc:
                logger.debug("edge pair ignore invalid X-Forwarded-Host=%r err=%s", xf_host, exc)
    return f"{proto}://{host}".rstrip("/")


def _prune_pair_codes_locked(now_mono: float) -> None:
    expired = [k for k, v in _PAIR_CODES.items() if now_mono >= float(v.get("expires_at") or 0.0)]
    for k in expired:
        _PAIR_CODES.pop(k, None)


def create_edge_pairing(
    *,
    origin_url: str,
    scope: str = "redirect_only",
) -> dict[str, Any]:
    eff_scope = _validate_scope(scope)
    clean_origin = str(origin_url or "").strip().rstrip("/")
    pair_code = f"cas_pair_{secrets.token_urlsafe(24)}"
    now_mono = time.monotonic()
    exp_mono = now_mono + _PAIR_CODE_TTL_SEC

    with _PAIR_LOCK:
        _prune_pair_codes_locked(now_mono)
        while len(_PAIR_CODES) >= _PAIR_CODE_MAX_ENTRIES:
            _PAIR_CODES.popitem(last=False)
        _PAIR_CODES[pair_code] = {
            "scope": eff_scope,
            "created_at": now_mono,
            "expires_at": exp_mono,
        }

    token_payload = json.dumps(
        {
            "protocol": EDGE_PROTOCOL_VERSION,
            "origin_url": clean_origin,
            "pair_code": pair_code,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )
    pairing_token = base64.b64encode(token_payload.encode("utf-8")).decode("ascii")
    expires_at_iso = datetime.fromtimestamp(time.time() + _PAIR_CODE_TTL_SEC, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "ok": True,
        "protocol": EDGE_PROTOCOL_VERSION,
        "pair_code": pair_code,
        "origin_url": clean_origin,
        "scope": eff_scope,
        "pairing_token": pairing_token,
        "expires_in": int(_PAIR_CODE_TTL_SEC),
        "expires_at": expires_at_iso,
    }


def register_edge_node_with_pair_code(
    db: Session,
    *,
    pair_code: str,
    node_name: str,
    invalidate_webhook_url: str | None = None,
    allowed_cidrs: str | None = None,
) -> dict[str, Any]:
    clean_name = str(node_name or "").strip()
    if not clean_name or len(clean_name) > 128:
        raise bad_request("VALIDATION_ERROR", "节点名称不能为空且长度不能超过 128 字符")
    clean_webhook = _validate_webhook_url(invalidate_webhook_url)
    clean_cidrs = _validate_allowed_cidrs(allowed_cidrs)

    code_key = str(pair_code or "").strip()
    now_mono = time.monotonic()
    with _PAIR_LOCK:
        _prune_pair_codes_locked(now_mono)
        record = _PAIR_CODES.pop(code_key, None)

    if record is None or now_mono >= float(record.get("expires_at") or 0.0):
        raise bad_request("EDGE_PAIR_CODE_INVALID", "配对码无效、已过期或已被使用")

    eff_scope = str(record.get("scope") or "redirect_only")
    if eff_scope not in VALID_EDGE_SCOPES:
        eff_scope = "redirect_only"

    node_id = f"edge_{secrets.token_hex(12)}"
    raw_secret = secrets.token_hex(32)
    encrypted = encrypt_secret(raw_secret) or ""

    node = EdgeGatewayNode(
        node_id=node_id,
        name=clean_name,
        secret_encrypted=encrypted,
        scope=eff_scope,
        invalidate_webhook_url=clean_webhook,
        allowed_cidrs=clean_cidrs,
        enabled=True,
    )
    db.add(node)
    db.commit()
    db.refresh(node)
    invalidate_edge_node_cache()

    return {
        "ok": True,
        "protocol": EDGE_PROTOCOL_VERSION,
        "node_id": node.node_id,
        "node_secret": raw_secret,
        "name": node.name,
        "scope": node.scope,
        "enabled": bool(node.enabled),
        "created_at": _iso_utc(node.created_at) or _utc_now_iso(),
    }


def list_edge_nodes(db: Session) -> dict[str, Any]:
    rows = list(db.execute(select(EdgeGatewayNode).order_by(EdgeGatewayNode.id.asc())).scalars().all())
    items = [serialize_edge_node(row) for row in rows]
    return {"items": items, "total": len(items)}


def get_edge_node_by_id(db: Session, node_id: str) -> EdgeGatewayNode:
    clean_id = str(node_id or "").strip()
    row = db.execute(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == clean_id)).scalar_one_or_none()
    if row is None:
        raise not_found("EDGE_NODE_NOT_FOUND", "指定的边缘网关节点不存在")
    return row


def create_edge_node(
    db: Session,
    *,
    name: str,
    scope: str = "redirect_only",
    invalidate_webhook_url: str | None = None,
    allowed_cidrs: str | None = None,
    enabled: bool = True,
) -> tuple[EdgeGatewayNode, dict[str, Any]]:
    clean_name = str(name or "").strip()
    if not clean_name or len(clean_name) > 128:
        raise bad_request("VALIDATION_ERROR", "节点名称不能为空且长度不能超过 128 字符")
    eff_scope = _validate_scope(scope)
    clean_webhook = _validate_webhook_url(invalidate_webhook_url)
    clean_cidrs = _validate_allowed_cidrs(allowed_cidrs)

    node_id = f"edge_{secrets.token_hex(12)}"
    raw_secret = secrets.token_hex(32)
    encrypted = encrypt_secret(raw_secret) or ""

    node = EdgeGatewayNode(
        node_id=node_id,
        name=clean_name,
        secret_encrypted=encrypted,
        scope=eff_scope,
        invalidate_webhook_url=clean_webhook,
        allowed_cidrs=clean_cidrs,
        enabled=bool(enabled),
    )
    db.add(node)
    db.flush()
    db.refresh(node)
    invalidate_edge_node_cache()
    out = serialize_edge_node(node)
    out["ok"] = True
    out["node_secret"] = raw_secret
    return node, out


def update_edge_node(
    db: Session,
    node_id: str,
    *,
    updates: dict[str, Any],
) -> tuple[EdgeGatewayNode, dict[str, Any]]:
    node = get_edge_node_by_id(db, node_id)
    if "name" in updates and updates["name"] is not None:
        clean_name = str(updates["name"]).strip()
        if not clean_name or len(clean_name) > 128:
            raise bad_request("VALIDATION_ERROR", "节点名称不能为空且长度不能超过 128 字符")
        node.name = clean_name
    if "scope" in updates and updates["scope"] is not None:
        node.scope = _validate_scope(updates["scope"])
    if "invalidate_webhook_url" in updates:
        node.invalidate_webhook_url = _validate_webhook_url(updates["invalidate_webhook_url"])
    if "allowed_cidrs" in updates:
        node.allowed_cidrs = _validate_allowed_cidrs(updates["allowed_cidrs"])
    if "enabled" in updates and updates["enabled"] is not None:
        node.enabled = bool(updates["enabled"])
    db.flush()
    db.refresh(node)
    invalidate_edge_node_cache()
    return node, serialize_edge_node(node)


def rotate_edge_node_secret(db: Session, node_id: str) -> tuple[EdgeGatewayNode, dict[str, Any]]:
    node = get_edge_node_by_id(db, node_id)
    raw_secret = secrets.token_hex(32)
    node.secret_encrypted = encrypt_secret(raw_secret) or ""
    db.flush()
    db.refresh(node)
    invalidate_edge_node_cache()
    rotated_at = _utc_now_iso()
    return node, {
        "ok": True,
        "node_id": node.node_id,
        "node_secret": raw_secret,
        "rotated_at": rotated_at,
    }


def delete_edge_node(db: Session, node_id: str) -> str:
    node = get_edge_node_by_id(db, node_id)
    name = str(node.name or "")
    db.delete(node)
    db.flush()
    invalidate_edge_node_cache()
    return name


def _prune_nonces_locked(now_mono: float) -> None:
    while _NONCE_CACHE:
        first_key, exp = next(iter(_NONCE_CACHE.items()))
        if now_mono < exp:
            break
        _NONCE_CACHE.pop(first_key, None)


def _touch_last_seen_if_needed(
    db: Session,
    node: EdgeGatewayNode,
    caller_ip: str | None,
    *,
    auto_commit: bool,
) -> None:
    node_id = str(node.node_id)
    ip_val = (str(caller_ip or "").strip())[:64] or None
    now_mono = time.monotonic()

    need_db = node.last_seen_at is None or (node.last_ip or None) != ip_val
    if not need_db:
        with _LAST_SEEN_LOCK:
            last_t = _LAST_SEEN_TOUCHED.get(node_id, 0.0)
            if last_t <= 0.0 or (now_mono - last_t) >= _LAST_SEEN_TOUCH_TTL_SEC:
                need_db = True

    if not need_db:
        return

    node.last_seen_at = datetime.now(timezone.utc)
    node.last_ip = ip_val
    if auto_commit:
        db.commit()
    else:
        db.flush()

    with _LAST_SEEN_LOCK:
        _LAST_SEEN_TOUCHED[node_id] = now_mono
        _LAST_SEEN_TOUCHED.move_to_end(node_id)
        while len(_LAST_SEEN_TOUCHED) > 1024:
            _LAST_SEEN_TOUCHED.popitem(last=False)


def _authenticate_edge_request_sync(
    *,
    method: str,
    url_path: str,
    node_id: str,
    ts_str: str,
    nonce: str,
    sig: str,
    caller_ip: str | None,
    raw_body: bytes,
    db: Session | None,
    db_engine: Any,
) -> tuple[str, str]:
    """执行 Step 1 (Nonce 预检) -> Step 2 (节点/CIDR/密钥/HMAC 校验 + 节流更新 last_seen) -> Step 3 (原子 Nonce 提交)。

    返回 (node_id, node_scope)。
    """
    if not node_id or not ts_str or not nonce or not sig:
        _record_telemetry_auth_failure()
        raise unauthorized("EDGE_AUTH_INVALID", "缺少必要的边缘网关认证请求头")

    try:
        ts_val = int(ts_str)
    except ValueError as exc:
        _record_telemetry_auth_failure()
        raise unauthorized("EDGE_AUTH_INVALID", "X-Edge-Ts 时间戳格式无效") from exc

    if abs(time.time() - float(ts_val)) > _TS_WINDOW_SEC:
        _record_telemetry_auth_failure()
        raise unauthorized("EDGE_AUTH_INVALID", "请求时间戳超出 ±60s 允许窗口")

    if not _NONCE_RE.match(nonce):
        _record_telemetry_auth_failure()
        raise unauthorized("EDGE_AUTH_INVALID", "X-Edge-Nonce 格式无效")

    if not _SIG_HEX_RE.match(sig):
        _record_telemetry_auth_failure()
        raise unauthorized("EDGE_AUTH_INVALID", "X-Edge-Sig 格式无效")

    nonce_key = (node_id, nonce)
    now_mono = time.monotonic()

    # Step 1: 锁内前置快速拦截重放 Nonce
    with _NONCE_LOCK:
        _prune_nonces_locked(now_mono)
        if nonce_key in _NONCE_CACHE:
            _record_telemetry_auth_failure()
            raise unauthorized("EDGE_AUTH_INVALID", "检测到重放请求（Nonce 已被使用）")

    # Step 2: 查节点、启用态、CIDR 与 HMAC（短事务用完即关，绝不把长会话带到上游网络 I/O）
    def _verify_with_session(sdb: Session, *, auto_commit: bool) -> tuple[str, str]:
        node = sdb.execute(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == node_id)).scalar_one_or_none()
        if node is None:
            _record_telemetry_auth_failure()
            raise unauthorized("EDGE_AUTH_INVALID", "边缘网关节点不存在或签名无效")
        if not bool(node.enabled):
            _record_telemetry_auth_failure()
            raise forbidden("EDGE_NODE_DISABLED", "该边缘网关节点已停用")
        if not _is_ip_in_allowed_cidrs(caller_ip, node.allowed_cidrs):
            _record_telemetry_auth_failure()
            raise forbidden("EDGE_IP_FORBIDDEN", "请求来源 IP 不在节点允许的 CIDR 白名单内")

        raw_secret = _decrypt_node_secret_fail_closed(node)
        body_hash = hashlib.sha256(raw_body).hexdigest()
        canonical = f"{method.upper()}\n{url_path}\n{ts_str}\n{nonce}\n{body_hash}"
        expected_sig = hmac.new(
            raw_secret.encode("utf-8"),
            canonical.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(sig.lower(), expected_sig.lower()):
            _record_telemetry_auth_failure()
            raise unauthorized("EDGE_AUTH_INVALID", "HMAC-SHA256 签名校验失败")

        _touch_last_seen_if_needed(sdb, node, caller_ip, auto_commit=auto_commit)
        return str(node.node_id), str(node.scope or "redirect_only")

    if db is not None:
        verified_node_id, node_scope = _verify_with_session(db, auto_commit=True)
    else:
        with session_scope(bind=db_engine, auto_commit=True) as sdb:
            verified_node_id, node_scope = _verify_with_session(sdb, auto_commit=True)

    # Step 3: HMAC 校验通过后再原子提交 Nonce（持锁复检防并发 TOCTOU）
    commit_mono = time.monotonic()
    with _NONCE_LOCK:
        _prune_nonces_locked(commit_mono)
        if nonce_key in _NONCE_CACHE:
            _record_telemetry_auth_failure()
            raise unauthorized("EDGE_AUTH_INVALID", "检测到并发重放请求（Nonce 已被使用）")
        _NONCE_CACHE[nonce_key] = commit_mono + _NONCE_TTL_SEC
        _NONCE_CACHE.move_to_end(nonce_key)
        while len(_NONCE_CACHE) > _NONCE_MAX_ENTRIES:
            _NONCE_CACHE.popitem(last=False)

    return verified_node_id, node_scope


def _compute_failover_available(
    db: Session,
    *,
    drive_key: str,
    clean_path: str,
    chosen_account_id: int,
    excluded_set: set[int],
) -> bool:
    is_cas_route = drive_key == "cas"
    is_drive_cas_path = (
        drive_key in DL2_SUPPORTED
        and (clean_path.lower().endswith(".cas") or clean_path.lower().startswith("cas/"))
    )
    if is_cas_route or is_drive_cas_path:
        try:
            from app.services import native_cas
            from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

            cfg = load_dl302_config(get_or_create_dl302_setting(db))
            cas_root_dir = str(cfg.get("cas_root_dir") or "").strip()
            manifest = native_cas.read_local_cas_manifest(clean_path, cas_root_dir=cas_root_dir)
            if manifest is None and "/" in clean_path:
                first_seg, rest_path = clean_path.split("/", 1)
                if first_seg.lower() in DL2_SUPPORTED and rest_path.strip("/"):
                    manifest = native_cas.read_local_cas_manifest(rest_path, cas_root_dir=cas_root_dir)
            if isinstance(manifest, dict):
                sources = [s for s in (manifest.get("sources") or []) if isinstance(s, dict)]
                valid_sources = 0
                for src in sources:
                    dkey = str(src.get("drive") or "").strip().lower()
                    if dkey not in DL2_DRIVE_SPECS:
                        continue
                    acc_id = int(src.get("account_id") or 0)
                    if acc_id > 0:
                        if acc_id in excluded_set:
                            continue
                        acc = db.get(DriveAccount, acc_id)
                        if acc is not None and bool(getattr(acc, "enabled", False)):
                            valid_sources += 1
                    else:
                        dtype = DL2_DRIVE_SPECS[dkey].drive_type
                        enabled_accs = list(
                            db.execute(
                                select(DriveAccount.id).where(
                                    DriveAccount.drive_type == dtype,
                                    DriveAccount.enabled.is_(True),
                                )
                            )
                            .scalars()
                            .all()
                        )
                        if any(int(aid) not in excluded_set for aid in enabled_accs):
                            valid_sources += 1
                if valid_sources > 1:
                    return True
                if is_cas_route:
                    return False
        except Exception as exc:
            logger.debug("edge failover cas check skipped path=%s err=%s", clean_path, exc)
            if is_cas_route:
                return False

    if drive_key == "auto":
        supported_types = list(DL2_SUPPORTED.values())
        ids = list(
            db.execute(
                select(DriveAccount.id).where(
                    DriveAccount.drive_type.in_(supported_types),
                    DriveAccount.enabled.is_(True),
                )
            )
            .scalars()
            .all()
        )
        return any(int(aid) not in excluded_set and int(aid) != chosen_account_id for aid in ids)

    dtype = DL2_SUPPORTED.get(drive_key)
    if not dtype:
        return False
    ids = list(
        db.execute(
            select(DriveAccount.id).where(
                DriveAccount.drive_type == dtype,
                DriveAccount.enabled.is_(True),
            )
        )
        .scalars()
        .all()
    )
    return any(int(aid) not in excluded_set and int(aid) != chosen_account_id for aid in ids)


def resolve_edge_request_sync(
    *,
    method: str,
    url_path: str,
    node_id: str,
    ts_str: str,
    nonce: str,
    sig: str,
    caller_ip: str | None,
    raw_body: bytes,
    parse_payload_fn: Callable[[bytes], Any],
    db: Session | None,
    db_engine: Any,
) -> dict[str, Any]:
    """同步执行完整边缘节点鉴权 + 直链解析 + scope 隔离响应组装（供线程池或 test override_db 调用）。"""
    _node_id, node_scope = _authenticate_edge_request_sync(
        method=method,
        url_path=url_path,
        node_id=node_id,
        ts_str=ts_str,
        nonce=nonce,
        sig=sig,
        caller_ip=caller_ip,
        raw_body=raw_body,
        db=db,
        db_engine=db_engine,
    )

    payload = parse_payload_fn(raw_body)

    if not is_dl2_enabled():
        _record_telemetry_resolve(ok=False)
        raise Dl2DisabledError()

    drive_key = str(payload.drive or "").strip().lower()
    if drive_key == "__ping__":
        return {
            "ok": True,
            "protocol": EDGE_PROTOCOL_VERSION,
            "drive": "__ping__",
            "mode": "ping",
            "pong": True,
            "node_id": _node_id,
            "scope": node_scope,
            "ts": int(time.time()),
        }

    clean_path = normalize_dl2_path(payload.path)

    if db is not None:
        playback_opts = get_dl2_playback_options(db)
    else:
        with session_scope(bind=db_engine, auto_commit=False) as sdb:
            playback_opts = get_dl2_playback_options(sdb)

    if str(playback_opts.get("token_state") or "") == "unknown":
        _record_telemetry_resolve(ok=False)
        raise ApiError(
            code="DL2_CONFIG_UNAVAILABLE",
            message="播放鉴权配置暂时不可用，请稍后重试",
            http_status=503,
        )
    expected_token = str(playback_opts.get("dl2_url_token") or "").strip()

    hint_fid: str | None = None
    hint_pc = ""
    hint_aid: int | None = None
    hint_size = 0
    hint_verified = False
    if payload.anchor is not None:
        v_fid, v_pc, v_aid, v_sz, v_ok = verify_dl2_anchor(
            drive_key=drive_key,
            clean_path=clean_path,
            fid=sanitize_dl2_anchor_param(payload.anchor.fid),
            pick_code=sanitize_dl2_anchor_param(payload.anchor.pc) or "",
            account_id=payload.anchor.aid,
            file_size=payload.anchor.sz,
            sig=payload.anchor.sig,
            url_token=expected_token,
        )
        if v_ok:
            hint_fid, hint_pc, hint_aid, hint_size, hint_verified = v_fid, v_pc, v_aid, v_sz, True

    eff_quality = resolve_effective_quark_quality(
        drive_key,
        playback_opts,
        client_ip=(str(payload.client_ip or "").strip() or caller_ip),
        explicit_quality=str(payload.quality or ""),
    )

    excluded_list = [int(x) for x in (payload.exclude_account_ids or ()) if int(x) > 0]
    excluded_set = set(excluded_list)

    try:
        if db is not None:
            link, cache_state, resolve_ms, hop_ms = resolve_for_redirect(
                db,
                drive_key,
                clean_path,
                user_agent=str(payload.user_agent or ""),
                nocache=bool(payload.nocache),
                is_head=False,
                quality=eff_quality,
                already_decoded=True,
                hint_fid=hint_fid,
                hint_pick_code=hint_pc,
                hint_account_id=hint_aid,
                hint_size=hint_size,
                hint_trusted=hint_verified,
                exclude_account_ids=excluded_list,
            )
            failover_available = _compute_failover_available(
                db,
                drive_key=drive_key,
                clean_path=clean_path,
                chosen_account_id=int(link.account_id or 0),
                excluded_set=excluded_set,
            )
        else:
            link, cache_state, resolve_ms, hop_ms = resolve_for_redirect_in_fresh_session(
                db_engine,
                drive_key,
                clean_path,
                user_agent=str(payload.user_agent or ""),
                nocache=bool(payload.nocache),
                is_head=False,
                quality=eff_quality,
                already_decoded=True,
                hint_fid=hint_fid,
                hint_pick_code=hint_pc,
                hint_account_id=hint_aid,
                hint_size=hint_size,
                hint_trusted=hint_verified,
                exclude_account_ids=excluded_list,
            )
            with session_scope(bind=db_engine, auto_commit=False) as sdb:
                failover_available = _compute_failover_available(
                    sdb,
                    drive_key=drive_key,
                    clean_path=clean_path,
                    chosen_account_id=int(link.account_id or 0),
                    excluded_set=excluded_set,
                )
    except Exception:
        _record_telemetry_resolve(ok=False)
        raise

    _record_telemetry_resolve(ok=True)

    encoded_path = "/".join(quote(seg, safe="-._~") for seg in clean_path.split("/"))
    proxy_fallback_url = f"/dl2/{drive_key}/{encoded_path}"
    if expected_token:
        proxy_fallback_url = f"{proxy_fallback_url}?token={quote(expected_token, safe='')}"

    now_ts = time.time()
    spec = DL2_DRIVE_SPECS.get(drive_key)
    fallback_ttl = min(get_dl2_cache_ttl(), spec.default_ttl if spec else 600)
    exp_ts = float(link.expires_at or 0.0)
    if exp_ts <= now_ts:
        exp_ts = now_ts + fallback_ttl
    expires_in = max(1, int(exp_ts - now_ts))
    expires_at = datetime.fromtimestamp(exp_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    chosen_aid = int(link.account_id or 0)
    allow_headers = (node_scope == "stream_headers") and bool(payload.want_stream_headers) and (link.mode == "proxy")
    eff_url = link.url if (allow_headers or link.mode == "redirect") else proxy_fallback_url

    response: dict[str, Any] = {
        "ok": True,
        "protocol": EDGE_PROTOCOL_VERSION,
        "drive": drive_key,
        "mode": link.mode,
        "url": eff_url,
        "proxy_fallback_url": proxy_fallback_url,
        "expires_in": expires_in,
        "expires_at": expires_at,
        "content_length": int(link.size or 0),
        "fid": link.fid,
        "account_id": chosen_aid,
        "failover_available": bool(failover_available),
        "cache_key_hint": f"{drive_key}:{chosen_aid}:{link.fid or clean_path}",
        "cache_state": cache_state,
        "resolve_ms": resolve_ms,
        "hop_ms": hop_ms,
    }
    if allow_headers:
        response["upstream_headers"] = {str(k): str(v) for k, v in (link.upstream_headers or ())}
        response["headers_ttl"] = min(180, expires_in)
    return response


def _has_webhook_nodes_fast() -> bool:
    now_mono = time.monotonic()
    with _WEBHOOK_PRESENCE_LOCK:
        exp, has_nodes = _WEBHOOK_PRESENCE_CACHE
        if now_mono < exp:
            return has_nodes
    return True


def schedule_edge_invalidation(
    *,
    event: str = "path_mutated",
    drive_type: str = "",
    account_id: int = 0,
    paths: Iterable[str] = (),
    clear_all: bool = False,
) -> None:
    """检查 5s TTL 存在性缓存后异步投递边缘节点缓存失效 Webhook（永不阻塞主流程）。"""
    if not _has_webhook_nodes_fast():
        return
    clean_paths = [str(p) for p in (paths or ()) if str(p or "").strip()]
    try:
        from app.services.background_jobs import background_job_manager

        background_job_manager.submit_ephemeral(
            lambda: dispatch_edge_invalidation(
                event=event,
                drive_type=drive_type,
                account_id=int(account_id or 0),
                paths=clean_paths,
                clear_all=bool(clear_all),
            ),
            name="edge-webhook-invalidate",
        )
    except Exception as exc:
        logger.debug("edge webhook schedule skipped err=%s", exc)


def _send_signed_webhook(
    *,
    node_id: str,
    node_name: str,
    webhook_url: str,
    raw_secret: str,
    raw_body: bytes,
    body_hash: str,
    outbound_cfg: dict[str, Any],
) -> None:
    deadline = time.monotonic() + 3.0
    current_url = validate_outbound_url(webhook_url)
    origin_url = current_url

    ts_str = str(int(time.time()))
    nonce = secrets.token_hex(16)
    url_path = urlsplit(current_url).path or "/"
    canonical = f"POST\n{url_path}\n{ts_str}\n{nonce}\n{body_hash}"
    sig = hmac.new(raw_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "X-Edge-Node": node_id,
        "X-Edge-Ts": ts_str,
        "X-Edge-Nonce": nonce,
        "X-Edge-Sig": sig,
    }

    max_redirects = 3
    with requests.Session() as sess:
        for hop in range(max_redirects + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise TimeoutError("边缘节点 Webhook 推送超过 3.0s 总超时预算")
            req_timeout = max(0.2, remaining)
            proxies = build_proxies("notify", target_url=current_url, override_cfg=outbound_cfg)
            resp = sess.post(
                current_url,
                data=raw_body,
                headers=headers,
                proxies=proxies,
                allow_redirects=False,
                timeout=req_timeout,
            )
            try:
                status_code = int(getattr(resp, "status_code", 0) or 0)
                if status_code in (301, 302, 303, 307, 308):
                    location = str((getattr(resp, "headers", None) or {}).get("location") or "").strip()
                    if not location or hop >= max_redirects:
                        raise ValueError("Webhook 重定向次数过多或缺少 Location")
                    next_url = validate_outbound_url(urljoin(current_url, location))
                    if not is_same_origin(origin_url, next_url):
                        for hname in _SENSITIVE_REDIRECT_HEADERS:
                            headers.pop(hname, None)
                    else:
                        # 同源重定向重新计算对应 path 的签名
                        next_path = urlsplit(next_url).path or "/"
                        next_canonical = f"POST\n{next_path}\n{ts_str}\n{nonce}\n{body_hash}"
                        headers["X-Edge-Sig"] = hmac.new(
                            raw_secret.encode("utf-8"),
                            next_canonical.encode("utf-8"),
                            hashlib.sha256,
                        ).hexdigest()
                    current_url = next_url
                    continue
                if not (200 <= status_code < 300):
                    raise RuntimeError(f"HTTP {status_code}")
                return
            finally:
                if hasattr(resp, "close"):
                    resp.close()
    raise ValueError("Webhook 重定向次数过多")


def dispatch_edge_invalidation(
    *,
    event: str = "path_mutated",
    drive_type: str = "",
    account_id: int = 0,
    paths: list[str] | tuple[str, ...] = (),
    clear_all: bool = False,
    db: Session | None = None,
) -> dict[str, Any]:
    """向所有已启用且配置了 invalidate_webhook_url 的边缘节点推送签名失效通知（逐跳 SSRF 校验）。"""
    global _WEBHOOK_PRESENCE_CACHE
    raw_dt = str(drive_type or "").strip().lower()
    drive_key = DL2_DRIVE_TYPE_TO_KEY.get(raw_dt, raw_dt)

    targets: list[tuple[str, str, str, str]] = []
    decrypt_failures = 0

    def _load_targets(sdb: Session) -> dict[str, Any]:
        nonlocal decrypt_failures
        rows = list(
            sdb.execute(
                select(EdgeGatewayNode)
                .where(
                    EdgeGatewayNode.enabled.is_(True),
                    EdgeGatewayNode.invalidate_webhook_url.is_not(None),
                    EdgeGatewayNode.invalidate_webhook_url != "",
                )
                .order_by(EdgeGatewayNode.id.asc())
            )
            .scalars()
            .all()
        )
        with _WEBHOOK_PRESENCE_LOCK:
            ttl = _WEBHOOK_PRESENCE_TTL_SEC if rows else _WEBHOOK_PRESENCE_EMPTY_TTL_SEC
            _WEBHOOK_PRESENCE_CACHE = (time.monotonic() + ttl, bool(rows))

        for row in rows:
            url = str(row.invalidate_webhook_url or "").strip()
            if not url:
                continue
            sec_status = verify_encrypted_secret(row.secret_encrypted)
            if sec_status in ("empty", "corrupted"):
                decrypt_failures += 1
                logger.error(
                    "edge webhook skipped corrupted secret node_id=%s id=%s status=%s",
                    row.node_id,
                    row.id,
                    sec_status,
                )
                continue
            plain = decrypt_secret(
                row.secret_encrypted,
                table="edge_gateway_nodes",
                field="secret_encrypted",
                row_id=row.id,
                label=row.name,
            )
            if not plain:
                decrypt_failures += 1
                continue
            targets.append((str(row.node_id), str(row.name), url, str(plain)))

        return load_outbound_proxy_config(sdb)

    if db is not None:
        outbound_cfg = _load_targets(db)
    else:
        with session_scope(auto_commit=False) as sdb:
            outbound_cfg = _load_targets(sdb)

    if decrypt_failures > 0:
        now_iso = _utc_now_iso()
        with _TELEMETRY_LOCK:
            _TELEMETRY["webhooks_failed"] = int(_TELEMETRY["webhooks_failed"]) + decrypt_failures
            _TELEMETRY["last_webhook_at"] = now_iso
            _TELEMETRY["last_webhook_error"] = "edge node secret unavailable"

    if not targets:
        return {"sent": 0, "failed": decrypt_failures}

    payload_dict = {
        "event": str(event or "path_mutated"),
        "drive": drive_key,
        "account_id": int(account_id or 0),
        "paths": [str(p) for p in (paths or ())],
        "clear_all": bool(clear_all),
        "ts": int(time.time()),
    }
    raw_body = json.dumps(payload_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body_hash = hashlib.sha256(raw_body).hexdigest()

    sent_cnt = 0
    failed_cnt = decrypt_failures
    for node_id, node_name, webhook_url, raw_secret in targets:
        try:
            _send_signed_webhook(
                node_id=node_id,
                node_name=node_name,
                webhook_url=webhook_url,
                raw_secret=raw_secret,
                raw_body=raw_body,
                body_hash=body_hash,
                outbound_cfg=outbound_cfg,
            )
            sent_cnt += 1
            now_iso = _utc_now_iso()
            with _TELEMETRY_LOCK:
                _TELEMETRY["webhooks_sent"] = int(_TELEMETRY["webhooks_sent"]) + 1
                _TELEMETRY["last_webhook_at"] = now_iso
        except Exception as exc:
            failed_cnt += 1
            safe_err = scrub_sensitive_text(str(exc), max_len=240) or type(exc).__name__
            now_iso = _utc_now_iso()
            with _TELEMETRY_LOCK:
                _TELEMETRY["webhooks_failed"] = int(_TELEMETRY["webhooks_failed"]) + 1
                _TELEMETRY["last_webhook_at"] = now_iso
                _TELEMETRY["last_webhook_error"] = safe_err
            logger.warning(
                "edge webhook invalidate failed node_id=%s name=%s err=%s",
                node_id,
                node_name,
                safe_err,
            )

    return {"sent": sent_cnt, "failed": failed_cnt}
