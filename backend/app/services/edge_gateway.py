"""External Edge Protocol v1：中立开放边缘网关节点管理、HMAC 防重放鉴权、直链解析与失效 Webhook 推送服务。"""

from __future__ import annotations

import base64
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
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
    mask_url_credentials,
    safe_read_bounded_response,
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
EDGE_HEARTBEAT_PROTOCOL_VERSION = "edge-v1.1"
EDGE_FALLBACK_TICKET_MAX_TTL_SEC = 900
_EDGE_TICKET_SIG_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def _get_edge_fallback_hmac_key(url_token: str = "") -> bytes:
    """M-01: 派生边缘反代回退票据专用 HMAC 密钥，绝不对外透出全局 dl2_url_token。"""
    from app.core.settings import settings

    tok = str(url_token or "").strip()
    server_secret = (
        str(getattr(settings, "jwt_secret_key", "") or "").strip()
        or str(getattr(settings, "internal_runtime_notify_token", "") or "").strip()
        or str(getattr(settings, "credential_encryption_key", "") or "").strip()
        or "cloudautostrm-edge-ticket-fallback"
    )
    return hashlib.sha256(f"edge-fallback-ticket-v1|{tok}|{server_secret}".encode("utf-8")).digest()


def sign_edge_fallback_ticket(
    *,
    node_id: str,
    drive_key: str,
    clean_path: str,
    expires_at: int,
    url_token: str = "",
) -> str:
    """M-01: 签发短时效、绑定 (node_id, drive, path, exp) 的边缘回退票据（不含全局 dl2_url_token）。"""
    nid = str(node_id or "").strip()
    dkey = str(drive_key or "").strip().lower()
    norm_p = normalize_dl2_path(clean_path, decode=False)
    exp_i = int(expires_at)
    raw_payload = json.dumps({"nid": nid, "d": dkey, "exp": exp_i}, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw_payload).decode("ascii").rstrip("=")
    signing_input = f"v1|{nid}|{dkey}|{norm_p}|{exp_i}".encode("utf-8")
    sig_hex = hmac.new(_get_edge_fallback_hmac_key(url_token), signing_input, hashlib.sha256).hexdigest()[:32]
    return f"{payload_b64}.{sig_hex}"


def verify_edge_fallback_ticket(
    ticket: str | None,
    *,
    drive_key: str,
    clean_path: str,
    url_token: str = "",
    db: Session | None = None,
    db_engine: Any = None,
) -> tuple[bool, set[str] | None]:
    """M-01: 严格校验边缘反代回退票据签名、有效期、节点启用状态与 allowed_drives 白名单。"""
    raw = str(ticket or "").strip()
    if not raw or "." not in raw:
        return False, None
    payload_b64, sig_hex = raw.rsplit(".", 1)
    if not payload_b64 or not _EDGE_TICKET_SIG_RE.match(sig_hex):
        return False, None
    try:
        pad = "=" * ((4 - len(payload_b64) % 4) % 4)
        obj = json.loads(base64.urlsafe_b64decode((payload_b64 + pad).encode("ascii")).decode("utf-8"))
        if not isinstance(obj, dict):
            return False, None
        nid = str(obj.get("nid") or "").strip()
        tdrive = str(obj.get("d") or "").strip().lower()
        exp_i = int(obj.get("exp") or 0)
    except Exception as exc:
        logger.debug("verify_edge_fallback_ticket decode failed: %s", exc)
        return False, None

    req_drive = str(drive_key or "").strip().lower()
    if not nid or not tdrive or tdrive != req_drive or exp_i < int(time.time()):
        return False, None

    norm_p = normalize_dl2_path(clean_path, decode=False)
    signing_input = f"v1|{nid}|{tdrive}|{norm_p}|{exp_i}".encode("utf-8")
    expected_sig = hmac.new(_get_edge_fallback_hmac_key(url_token), signing_input, hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig_hex.lower(), expected_sig.lower()):
        return False, None

    def _load_node_state(sdb: Session) -> tuple[bool, str]:
        row = sdb.execute(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == nid)).scalars().first()
        if row is None or not bool(getattr(row, "enabled", False)):
            return False, ""
        return True, str(getattr(row, "allowed_drives", "") or "").strip()

    try:
        if db is not None:
            node_alive, raw_allowed = _load_node_state(db)
        else:
            with session_scope(bind=db_engine, auto_commit=False) as sdb:
                node_alive, raw_allowed = _load_node_state(sdb)
    except Exception as exc:
        logger.debug("verify_edge_fallback_ticket load node failed nid=%s err=%s", nid, exc)
        return False, None

    if not node_alive:
        return False, None

    allowed_set: set[str] | None = None
    if raw_allowed:
        parsed = {
            DL2_DRIVE_TYPE_TO_KEY.get(seg.strip().lower(), seg.strip().lower())
            for seg in raw_allowed.split(",")
            if seg.strip()
        }
        if parsed:
            norm_req = DL2_DRIVE_TYPE_TO_KEY.get(req_drive, req_drive)
            if norm_req not in parsed:
                return False, None
            target_only = {d for d in parsed if d not in {"auto", "cas"}}
            allowed_set = target_only or None
    return True, allowed_set


def verify_edge_resolved_account_drive(
    account_id: int,
    allowed_drive_keys: set[str] | None,
    *,
    db: Session | None = None,
    db_engine: Any = None,
) -> tuple[bool, str]:
    """M-02 / P0-R1: 出口二次核验实际落点账号所属网盘严格处于边缘节点白名单内（未知账号 Fail-Closed）。"""
    if allowed_drive_keys is None:
        return True, ""
    aid = int(account_id or 0)
    if aid <= 0:
        return True, ""

    def _resolve_acc_drive(sdb: Session) -> str:
        acc_row = sdb.get(DriveAccount, aid)
        if acc_row is None:
            return ""
        raw_dt = str(getattr(acc_row, "drive_type", "") or "").strip().lower()
        return DL2_DRIVE_TYPE_TO_KEY.get(raw_dt, raw_dt)

    if db is not None:
        actual_dkey = _resolve_acc_drive(db)
    else:
        with session_scope(bind=db_engine, auto_commit=False) as sdb:
            actual_dkey = _resolve_acc_drive(sdb)
    if not actual_dkey or actual_dkey not in allowed_drive_keys:
        return False, actual_dkey
    return True, actual_dkey
EDGE_HEARTBEAT_OFFLINE_SEC = 180
EDGE_HEARTBEAT_INTERVAL_SEC = 45
EDGE_WEBHOOK_ALERT_THRESHOLD = 3
_HEARTBEAT_META_MAX_BYTES = 4096
VALID_EDGE_SCOPES: frozenset[str] = frozenset({"redirect_only", "stream_headers"})
_VALID_EDGE_DRIVE_KEYS: frozenset[str] = frozenset(DL2_SUPPORTED.keys()) | frozenset({"auto", "cas"})

_PAIR_CODE_TTL_SEC = 600.0
_PAIR_CODE_MAX_ENTRIES = 128
_PAIR_LOCK = threading.Lock()
_PAIR_CODES: OrderedDict[str, dict[str, Any]] = OrderedDict()

_NONCE_RE = re.compile(r"^[A-Za-z0-9._-]{16,64}$")
_SIG_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TS_WINDOW_SEC = 60.0
_NONCE_TTL_SEC = 120.0
# M-06: 按 node_id 分区有界 Nonce 缓存，杜绝单恶意节点刷满全局队列驱逐其他节点 Nonce 造成重放窗口
_NONCE_MAX_NODES = 1024
_NONCE_MAX_PER_NODE = 2048
_NONCE_LOCK = threading.Lock()
_NONCE_CACHE_BY_NODE: OrderedDict[str, OrderedDict[str, float]] = OrderedDict()

_LAST_SEEN_TOUCH_TTL_SEC = 30.0
_LAST_SEEN_LOCK = threading.Lock()
_LAST_SEEN_TOUCHED: OrderedDict[str, float] = OrderedDict()

# M-06: /heartbeat 稳态 DB 写节流（状态/IP/遥测未变化时 5s 内跳过冗余 UPDATE；离线恢复/变更立即落库）
_HEARTBEAT_DB_THROTTLE_SEC = 5.0
_HEARTBEAT_WRITE_LOCK = threading.Lock()
_HEARTBEAT_LAST_WRITE: OrderedDict[str, tuple[float, str | None, str]] = OrderedDict()

_WEBHOOK_PRESENCE_TTL_SEC = 5.0
_WEBHOOK_PRESENCE_EMPTY_TTL_SEC = 1.0
_WEBHOOK_PRESENCE_LOCK = threading.Lock()
_WEBHOOK_PRESENCE_CACHE: tuple[float, bool] = (0.0, False)

# m-04: Webhook 同键事件合并队列 + 单节点连续失败指数退避熔断（防 2-3 个死节点打满 ephemeral 线程池）
_WEBHOOK_COALESCE_LOCK = threading.Lock()
_WEBHOOK_PENDING_BATCH: dict[tuple[str, str, int, bool], dict[str, Any]] = {}
_WEBHOOK_PENDING_SCHEDULED: set[tuple[str, str, int, bool]] = set()
_WEBHOOK_MAX_MERGED_PATHS = 500
_WEBHOOK_CIRCUIT_LOCK = threading.Lock()
_WEBHOOK_NODE_CIRCUIT: dict[str, tuple[int, float]] = {}

_RATE_LIMIT_MAX_NODES = 4096
_RATE_LIMIT_LOCK = threading.Lock()
_RATE_LIMIT_BUCKETS: OrderedDict[str, tuple[float, float]] = OrderedDict()

# M-03 & M-06: /register 按 IP 限流、/heartbeat 与 __ping__ 独立限流
_REGISTER_RATE_LIMIT_MAX = 30
_REGISTER_RATE_WINDOW_SEC = 60.0
_REGISTER_RATE_LOCK = threading.Lock()
_REGISTER_RATE_BUCKETS: OrderedDict[str, list[float]] = OrderedDict()
_HEARTBEAT_MAX_QPS = 2.0
_HEARTBEAT_BURST = 10.0
_PING_MAX_QPS = 2.0
_PING_BURST = 10.0

_TELEMETRY_LOCK = threading.Lock()
_TELEMETRY: dict[str, Any] = {
    "webhooks_sent": 0,
    "webhooks_failed": 0,
    "last_webhook_at": None,
    "last_webhook_error": None,
    "resolves_total": 0,
    "resolves_failed": 0,
    "auth_failures": 0,
    "rate_limited_total": 0,
    "last_resolve_at": None,
    "heartbeats_total": 0,
    "last_heartbeat_at": None,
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
    """仅供单元测试重置进程内边缘网关状态（配对码、Nonce 缓存、限流桶、熔断与遥测计数）。"""
    global _WEBHOOK_PRESENCE_CACHE
    with _PAIR_LOCK:
        _PAIR_CODES.clear()
    with _NONCE_LOCK:
        _NONCE_CACHE_BY_NODE.clear()
    with _LAST_SEEN_LOCK:
        _LAST_SEEN_TOUCHED.clear()
    with _HEARTBEAT_WRITE_LOCK:
        _HEARTBEAT_LAST_WRITE.clear()
    with _WEBHOOK_PRESENCE_LOCK:
        _WEBHOOK_PRESENCE_CACHE = (0.0, False)
    with _WEBHOOK_COALESCE_LOCK:
        _WEBHOOK_PENDING_BATCH.clear()
        _WEBHOOK_PENDING_SCHEDULED.clear()
    with _WEBHOOK_CIRCUIT_LOCK:
        _WEBHOOK_NODE_CIRCUIT.clear()
    with _RATE_LIMIT_LOCK:
        _RATE_LIMIT_BUCKETS.clear()
    with _REGISTER_RATE_LOCK:
        _REGISTER_RATE_BUCKETS.clear()
    with _TELEMETRY_LOCK:
        _TELEMETRY["webhooks_sent"] = 0
        _TELEMETRY["webhooks_failed"] = 0
        _TELEMETRY["last_webhook_at"] = None
        _TELEMETRY["last_webhook_error"] = None
        _TELEMETRY["resolves_total"] = 0
        _TELEMETRY["resolves_failed"] = 0
        _TELEMETRY["auth_failures"] = 0
        _TELEMETRY["rate_limited_total"] = 0
        _TELEMETRY["last_resolve_at"] = None
        _TELEMETRY["heartbeats_total"] = 0
        _TELEMETRY["last_heartbeat_at"] = None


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
        snap["nonce_cache_size"] = sum(len(bucket) for bucket in _NONCE_CACHE_BY_NODE.values())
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
        "rate_limited_total",
        "heartbeats_total",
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

    local_hb_at = str(local_snap.get("last_heartbeat_at") or "").strip()
    remote_hb_at = str(remote_snap.get("last_heartbeat_at") or "").strip()
    if remote_hb_at and (not local_hb_at or remote_hb_at >= local_hb_at):
        merged["last_heartbeat_at"] = remote_hb_at
    elif local_hb_at:
        merged["last_heartbeat_at"] = local_hb_at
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


def _record_telemetry_heartbeat() -> None:
    now_iso = _utc_now_iso()
    with _TELEMETRY_LOCK:
        _TELEMETRY["heartbeats_total"] = int(_TELEMETRY["heartbeats_total"]) + 1
        _TELEMETRY["last_heartbeat_at"] = now_iso


def _record_telemetry_rate_limited() -> None:
    with _TELEMETRY_LOCK:
        _TELEMETRY["rate_limited_total"] = int(_TELEMETRY["rate_limited_total"]) + 1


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
    parsed = urlsplit(text)
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise bad_request("EDGE_INVALID_WEBHOOK_URL", "Webhook 地址不允许包含内嵌凭据（userinfo）")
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


def _validate_admin_url(raw: str | None) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if len(text) > 512:
        raise bad_request("EDGE_INVALID_ADMIN_URL", "节点管理台地址长度不能超过 512 字符")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in text):
        raise bad_request("EDGE_INVALID_ADMIN_URL", "节点管理台地址包含非法空白或控制字符")
    parsed = urlsplit(text)
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or parsed.query
        or parsed.fragment
    ):
        raise bad_request("EDGE_INVALID_ADMIN_URL", "节点管理台地址必须是合法的 http:// 或 https:// 地址")
    return text.rstrip("/")


def _validate_group_name(raw: str | None) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if len(text) > 64 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise bad_request("VALIDATION_ERROR", "节点分组名称长度不能超过 64 字符且不得包含控制字符")
    return text


def _validate_allowed_drives(raw: str | None) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    seen: list[str] = []
    seen_set: set[str] = set()
    for seg in text.split(","):
        item = seg.strip().lower()
        if not item:
            continue
        norm = DL2_DRIVE_TYPE_TO_KEY.get(item, item)
        if norm not in _VALID_EDGE_DRIVE_KEYS:
            raise bad_request(
                "EDGE_INVALID_ALLOWED_DRIVES",
                f"不支持的网盘白名单标识：{item}（支持：{', '.join(sorted(_VALID_EDGE_DRIVE_KEYS))}）",
            )
        if norm not in seen_set:
            seen_set.add(norm)
            seen.append(norm)
    if not seen:
        return None
    joined = ",".join(seen)
    if len(joined) > 256:
        raise bad_request("EDGE_INVALID_ALLOWED_DRIVES", "网盘白名单总长度不能超过 256 字符")
    return joined


def _validate_max_resolve_qps(raw: int | None) -> int:
    val = int(raw or 0)
    if val < 0 or val > 10000:
        raise bad_request("VALIDATION_ERROR", "max_resolve_qps 须在 0~10000 之间（0 表示不限）")
    return val


def _consume_token_bucket(bucket_key: str, *, rate: float, burst: float) -> bool:
    if rate <= 0.0:
        return True
    eff_burst = max(float(burst), float(rate), 1.0)
    now_mono = time.monotonic()
    with _RATE_LIMIT_LOCK:
        entry = _RATE_LIMIT_BUCKETS.get(bucket_key)
        if entry is None:
            tokens = eff_burst
        else:
            prev_tokens, prev_mono = entry
            elapsed = max(0.0, now_mono - prev_mono)
            tokens = min(eff_burst, prev_tokens + elapsed * rate)
        if tokens < 1.0:
            _RATE_LIMIT_BUCKETS[bucket_key] = (tokens, now_mono)
            _RATE_LIMIT_BUCKETS.move_to_end(bucket_key)
            return False
        _RATE_LIMIT_BUCKETS[bucket_key] = (tokens - 1.0, now_mono)
        _RATE_LIMIT_BUCKETS.move_to_end(bucket_key)
        while len(_RATE_LIMIT_BUCKETS) > _RATE_LIMIT_MAX_NODES:
            _RATE_LIMIT_BUCKETS.popitem(last=False)
        return True


def _consume_resolve_rate_limit(node_id: str, max_qps: int) -> bool:
    if max_qps <= 0:
        return True
    return _consume_token_bucket(f"resolve:{node_id}", rate=float(max_qps), burst=max(float(max_qps), 1.0))


def _consume_heartbeat_rate_limit(node_id: str) -> bool:
    return _consume_token_bucket(f"hb:{node_id}", rate=_HEARTBEAT_MAX_QPS, burst=_HEARTBEAT_BURST)


def _consume_ping_rate_limit(node_id: str) -> bool:
    return _consume_token_bucket(f"ping:{node_id}", rate=_PING_MAX_QPS, burst=_PING_BURST)


def _consume_register_rate_limit(caller_ip: str | None) -> bool:
    key = str(caller_ip or "unknown").strip()[:64] or "unknown"
    now_mono = time.monotonic()
    cutoff = now_mono - _REGISTER_RATE_WINDOW_SEC
    with _REGISTER_RATE_LOCK:
        hits = [t for t in _REGISTER_RATE_BUCKETS.get(key, ()) if t >= cutoff]
        if len(hits) >= _REGISTER_RATE_LIMIT_MAX:
            _REGISTER_RATE_BUCKETS[key] = hits
            _REGISTER_RATE_BUCKETS.move_to_end(key)
            return False
        hits.append(now_mono)
        _REGISTER_RATE_BUCKETS[key] = hits
        _REGISTER_RATE_BUCKETS.move_to_end(key)
        while len(_REGISTER_RATE_BUCKETS) > 1024:
            _REGISTER_RATE_BUCKETS.popitem(last=False)
        return True


def _dispatch_edge_alert_async(
    *,
    event_key: str,
    title: str,
    reason: str,
    bind: Any = None,
) -> None:
    try:
        from app.services.notifications.sender import send_runtime_async
        from app.services.playback_sync import get_app_role

        # m-05: :8001 播放面进程无 APScheduler 定时冲刷静默队列，关键边缘告警跳过免打扰内存暂存防永久滞留
        bypass_dnd = get_app_role() == "playback"
        send_runtime_async(
            title,
            reason,
            event_key=event_key,
            ctx={"task_name": title, "reason": reason},
            bypass_quiet_hours=bypass_dnd,
            bind=bind,
            job_name=f"边缘告警:{title[:40]}",
        )
    except Exception as exc:
        logger.debug("edge alert async dispatch skipped event=%s err=%s", event_key, exc)


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_grace_active(node: EdgeGatewayNode, now_utc: datetime | None = None) -> bool:
    exp = _ensure_utc(getattr(node, "prev_secret_expires_at", None))
    if exp is None or not getattr(node, "prev_secret_encrypted", None):
        return False
    ref_now = now_utc or datetime.now(timezone.utc)
    return exp > ref_now


def _compute_online_status(node: EdgeGatewayNode, now_utc: datetime | None = None) -> str:
    if not bool(node.enabled):
        return "disabled"
    ref_ts = _ensure_utc(getattr(node, "last_heartbeat_at", None)) or _ensure_utc(node.last_seen_at)
    if ref_ts is None:
        return "never_connected"
    ref_now = now_utc or datetime.now(timezone.utc)
    if (ref_now - ref_ts).total_seconds() <= float(EDGE_HEARTBEAT_OFFLINE_SEC):
        return "online"
    return "offline"


def _parse_heartbeat_meta_json(raw: str | None) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        logger.debug("edge gateway ignore malformed heartbeat meta json err=%s", exc)
        return None
    return parsed if isinstance(parsed, dict) else None


def _sanitize_heartbeat_meta(payload: Any) -> dict[str, Any]:
    ver_raw = str(getattr(payload, "agent_version", "") or "").strip()[:64]
    meta: dict[str, Any] = {
        "agent_version": ver_raw or None,
        "active_sessions": max(0, int(getattr(payload, "active_sessions", 0) or 0)),
        "active_302_sessions": max(0, int(getattr(payload, "active_302_sessions", 0) or 0)),
        "active_proxy_sessions": max(0, int(getattr(payload, "active_proxy_sessions", 0) or 0)),
        "proxy_mbps": round(max(0.0, float(getattr(payload, "proxy_mbps", 0.0) or 0.0)), 2),
        "redirect_estimated_mbps": round(
            max(0.0, float(getattr(payload, "redirect_estimated_mbps", 0.0) or 0.0)),
            2,
        ),
        "l1_hit_rate": round(min(1.0, max(0.0, float(getattr(payload, "l1_hit_rate", 0.0) or 0.0))), 4),
        "l2_hit_rate": round(min(1.0, max(0.0, float(getattr(payload, "l2_hit_rate", 0.0) or 0.0))), 4),
        "failovers_total": max(0, int(getattr(payload, "failovers_total", 0) or 0)),
        "uptime_sec": max(0, int(getattr(payload, "uptime_sec", 0) or 0)),
    }
    return meta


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


def _decrypt_prev_secret_if_active(node: EdgeGatewayNode, now_utc: datetime) -> str | None:
    if not _is_grace_active(node, now_utc):
        return None
    enc = getattr(node, "prev_secret_encrypted", None)
    if not enc:
        return None
    sec_status = verify_encrypted_secret(enc)
    if sec_status in ("empty", "corrupted"):
        logger.warning(
            "edge gateway prev secret unusable during grace node_id=%s status=%s",
            node.node_id,
            sec_status,
        )
        return None
    plain = decrypt_secret(
        enc,
        table="edge_gateway_nodes",
        field="prev_secret_encrypted",
        row_id=node.id,
        label=node.name,
    )
    return str(plain) if plain else None


def serialize_edge_node(node: EdgeGatewayNode) -> dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    sec_status = verify_encrypted_secret(node.secret_encrypted)
    grace_active = _is_grace_active(node, now_utc)
    return {
        "id": int(node.id),
        "node_id": str(node.node_id),
        "name": str(node.name),
        "scope": str(node.scope or "redirect_only"),
        "invalidate_webhook_url": node.invalidate_webhook_url,
        "allowed_cidrs": node.allowed_cidrs,
        "group_name": getattr(node, "group_name", None),
        "admin_url": getattr(node, "admin_url", None),
        "allowed_drives": getattr(node, "allowed_drives", None),
        "max_resolve_qps": int(getattr(node, "max_resolve_qps", 0) or 0),
        "enabled": bool(node.enabled),
        "has_secret": sec_status == "encrypted_ok",
        "secret_status": sec_status,
        "online_status": _compute_online_status(node, now_utc),
        "last_seen_at": _iso_utc(node.last_seen_at),
        "last_ip": node.last_ip,
        "last_heartbeat_at": _iso_utc(getattr(node, "last_heartbeat_at", None)),
        "heartbeat_meta": _parse_heartbeat_meta_json(getattr(node, "last_heartbeat_meta_json", None)),
        "last_webhook_at": _iso_utc(getattr(node, "last_webhook_at", None)),
        "last_webhook_status": getattr(node, "last_webhook_status", None),
        "last_webhook_latency_ms": getattr(node, "last_webhook_latency_ms", None),
        "last_webhook_error": getattr(node, "last_webhook_error", None),
        "consecutive_webhook_failures": int(getattr(node, "consecutive_webhook_failures", 0) or 0),
        "key_rotation_grace_active": grace_active,
        "prev_secret_expires_at": _iso_utc(getattr(node, "prev_secret_expires_at", None)) if grace_active else None,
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
    db: Session | None,
    *,
    pair_code: str,
    node_name: str,
    invalidate_webhook_url: str | None = None,
    allowed_cidrs: str | None = None,
    admin_url: str | None = None,
    group_name: str | None = None,
    caller_ip: str | None = None,
    db_engine: Any = None,
) -> dict[str, Any]:
    # M-03: 按来源 IP 限流 + 先只读校验 pair_code 再做 Webhook DNS 与短会话入库，彻底杜绝未鉴权 DNS/DB DoS
    if caller_ip is not None and not _consume_register_rate_limit(caller_ip):
        _record_telemetry_rate_limited()
        raise ApiError(
            code="EDGE_RATE_LIMITED",
            message="边缘节点配对注册过于频繁，请稍后重试",
            http_status=429,
        )

    code_key = str(pair_code or "").strip()
    now_mono = time.monotonic()
    with _PAIR_LOCK:
        _prune_pair_codes_locked(now_mono)
        peek = _PAIR_CODES.get(code_key)
        peek_valid = peek is not None and now_mono < float(peek.get("expires_at") or 0.0)
    if not peek_valid:
        raise bad_request("EDGE_PAIR_CODE_INVALID", "配对码无效、已过期或已被使用")

    clean_name = str(node_name or "").strip()
    if not clean_name or len(clean_name) > 128:
        raise bad_request("VALIDATION_ERROR", "节点名称不能为空且长度不能超过 128 字符")
    clean_webhook = _validate_webhook_url(invalidate_webhook_url)
    clean_cidrs = _validate_allowed_cidrs(allowed_cidrs)
    clean_admin_url = _validate_admin_url(admin_url)
    clean_group = _validate_group_name(group_name)

    consume_mono = time.monotonic()
    with _PAIR_LOCK:
        _prune_pair_codes_locked(consume_mono)
        record = _PAIR_CODES.pop(code_key, None)

    if record is None or consume_mono >= float(record.get("expires_at") or 0.0):
        raise bad_request("EDGE_PAIR_CODE_INVALID", "配对码无效、已过期或已被使用")

    eff_scope = str(record.get("scope") or "redirect_only")
    if eff_scope not in VALID_EDGE_SCOPES:
        eff_scope = "redirect_only"

    node_id = f"edge_{secrets.token_hex(12)}"
    raw_secret = secrets.token_hex(32)
    encrypted = encrypt_secret(raw_secret) or ""

    def _insert_node(sdb: Session) -> dict[str, Any]:
        from app.services import audit

        node = EdgeGatewayNode(
            node_id=node_id,
            name=clean_name,
            secret_encrypted=encrypted,
            scope=eff_scope,
            invalidate_webhook_url=clean_webhook,
            allowed_cidrs=clean_cidrs,
            admin_url=clean_admin_url,
            group_name=clean_group,
            enabled=True,
        )
        sdb.add(node)
        sdb.flush()
        audit.audit_log(
            sdb,
            actor=audit.SystemActor("边缘配对注册"),
            action="dl2.edge.register",
            summary=f"边缘网关节点配对注册：{clean_name}（scope={eff_scope}）",
            target_type="edge_gateway_node",
            target_id=node_id,
            target_name=clean_name,
            ip=(str(caller_ip or "").strip() or None),
        )
        sdb.commit()
        sdb.refresh(node)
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

    if db is not None:
        result = _insert_node(db)
    else:
        with session_scope(bind=db_engine, auto_commit=False) as sdb:
            result = _insert_node(sdb)
    invalidate_edge_node_cache()
    return result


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
    group_name: str | None = None,
    admin_url: str | None = None,
    allowed_drives: str | None = None,
    max_resolve_qps: int = 0,
    enabled: bool = True,
) -> tuple[EdgeGatewayNode, dict[str, Any]]:
    clean_name = str(name or "").strip()
    if not clean_name or len(clean_name) > 128:
        raise bad_request("VALIDATION_ERROR", "节点名称不能为空且长度不能超过 128 字符")
    eff_scope = _validate_scope(scope)
    clean_webhook = _validate_webhook_url(invalidate_webhook_url)
    clean_cidrs = _validate_allowed_cidrs(allowed_cidrs)
    clean_group = _validate_group_name(group_name)
    clean_admin_url = _validate_admin_url(admin_url)
    clean_drives = _validate_allowed_drives(allowed_drives)
    clean_qps = _validate_max_resolve_qps(max_resolve_qps)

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
        group_name=clean_group,
        admin_url=clean_admin_url,
        allowed_drives=clean_drives,
        max_resolve_qps=clean_qps,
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
    if "group_name" in updates:
        node.group_name = _validate_group_name(updates["group_name"])
    if "admin_url" in updates:
        node.admin_url = _validate_admin_url(updates["admin_url"])
    if "allowed_drives" in updates:
        node.allowed_drives = _validate_allowed_drives(updates["allowed_drives"])
    if "max_resolve_qps" in updates and updates["max_resolve_qps"] is not None:
        node.max_resolve_qps = _validate_max_resolve_qps(updates["max_resolve_qps"])
    if "enabled" in updates and updates["enabled"] is not None:
        node.enabled = bool(updates["enabled"])
    db.flush()
    db.refresh(node)
    invalidate_edge_node_cache()
    return node, serialize_edge_node(node)


def batch_toggle_edge_nodes(
    db: Session,
    *,
    node_ids: list[str] | tuple[str, ...],
    enabled: bool,
) -> int:
    clean_ids = [str(nid).strip() for nid in (node_ids or ()) if str(nid).strip()]
    if not clean_ids:
        return 0
    rows = list(
        db.execute(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id.in_(clean_ids))).scalars().all()
    )
    updated = 0
    target = bool(enabled)
    for row in rows:
        if bool(row.enabled) != target:
            row.enabled = target
            updated += 1
    db.flush()
    invalidate_edge_node_cache()
    return updated


def rotate_edge_node_secret(
    db: Session,
    node_id: str,
    *,
    grace_seconds: int = 0,
) -> tuple[EdgeGatewayNode, dict[str, Any]]:
    node = get_edge_node_by_id(db, node_id)
    eff_grace = int(grace_seconds or 0)
    if eff_grace < 0 or eff_grace > 3600:
        raise bad_request("VALIDATION_ERROR", "grace_seconds 须在 0~3600 之间")

    now_utc = datetime.now(timezone.utc)
    if eff_grace > 0 and verify_encrypted_secret(node.secret_encrypted) == "encrypted_ok":
        node.prev_secret_encrypted = node.secret_encrypted
        node.prev_secret_expires_at = now_utc + timedelta(seconds=eff_grace)
    else:
        eff_grace = 0
        node.prev_secret_encrypted = None
        node.prev_secret_expires_at = None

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
        "grace_seconds": eff_grace,
        "prev_secret_expires_at": _iso_utc(node.prev_secret_expires_at) if eff_grace > 0 else None,
    }


def delete_edge_node(db: Session, node_id: str) -> str:
    node = get_edge_node_by_id(db, node_id)
    name = str(node.name or "")
    db.delete(node)
    db.flush()
    invalidate_edge_node_cache()
    return name


def _prune_nonces_locked(now_mono: float, *, target_node_id: str | None = None) -> None:
    if target_node_id is not None:
        bucket = _NONCE_CACHE_BY_NODE.get(target_node_id)
        if bucket is not None:
            while bucket:
                first_nonce, exp = next(iter(bucket.items()))
                if now_mono < exp:
                    break
                bucket.pop(first_nonce, None)
            if not bucket:
                _NONCE_CACHE_BY_NODE.pop(target_node_id, None)
        return
    empty_nodes: list[str] = []
    for nid, bucket in _NONCE_CACHE_BY_NODE.items():
        while bucket:
            first_nonce, exp = next(iter(bucket.items()))
            if now_mono < exp:
                break
            bucket.pop(first_nonce, None)
        if not bucket:
            empty_nodes.append(nid)
    for nid in empty_nodes:
        _NONCE_CACHE_BY_NODE.pop(nid, None)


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
) -> tuple[str, str, str | None, int]:
    """执行 Step 1 (Nonce 预检) -> Step 2 (节点/CIDR/双密钥宽限期 HMAC 校验 + 节流更新 last_seen) -> Step 3 (原子 Nonce 提交)。

    返回 (node_id, node_scope, allowed_drives, max_resolve_qps)。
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

    now_mono = time.monotonic()

    # Step 1: 锁内前置快速拦截重放 Nonce（按 node_id 分区隔离）
    with _NONCE_LOCK:
        _prune_nonces_locked(now_mono, target_node_id=node_id)
        node_bucket = _NONCE_CACHE_BY_NODE.get(node_id)
        if node_bucket is not None and nonce in node_bucket:
            _record_telemetry_auth_failure()
            raise unauthorized("EDGE_AUTH_INVALID", "检测到重放请求（Nonce 已被使用）")

    # Step 2: 查节点、启用态、CIDR 与双密钥宽限期 HMAC（短事务用完即关，绝不把长会话带到上游网络 I/O）
    def _verify_with_session(sdb: Session, *, auto_commit: bool) -> tuple[str, str, str | None, int]:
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

        now_utc = datetime.now(timezone.utc)
        raw_secret = _decrypt_node_secret_fail_closed(node)
        body_hash = hashlib.sha256(raw_body).hexdigest()
        canonical = f"{method.upper()}\n{url_path}\n{ts_str}\n{nonce}\n{body_hash}"
        expected_sig = hmac.new(
            raw_secret.encode("utf-8"),
            canonical.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        sig_matched = hmac.compare_digest(sig.lower(), expected_sig.lower())
        if not sig_matched:
            prev_plain = _decrypt_prev_secret_if_active(node, now_utc)
            if prev_plain:
                prev_expected = hmac.new(
                    prev_plain.encode("utf-8"),
                    canonical.encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
                sig_matched = hmac.compare_digest(sig.lower(), prev_expected.lower())

        if not sig_matched:
            _record_telemetry_auth_failure()
            raise unauthorized("EDGE_AUTH_INVALID", "HMAC-SHA256 签名校验失败")

        # 若宽限期已过，顺手清空过期旧密钥密文
        prev_exp = _ensure_utc(getattr(node, "prev_secret_expires_at", None))
        if prev_exp is not None and prev_exp <= now_utc:
            node.prev_secret_encrypted = None
            node.prev_secret_expires_at = None
            if auto_commit:
                sdb.commit()
            else:
                sdb.flush()

        _touch_last_seen_if_needed(sdb, node, caller_ip, auto_commit=auto_commit)
        return (
            str(node.node_id),
            str(node.scope or "redirect_only"),
            getattr(node, "allowed_drives", None),
            int(getattr(node, "max_resolve_qps", 0) or 0),
        )

    if db is not None:
        verified_node_id, node_scope, allowed_drives, max_qps = _verify_with_session(db, auto_commit=True)
    else:
        with session_scope(bind=db_engine, auto_commit=True) as sdb:
            verified_node_id, node_scope, allowed_drives, max_qps = _verify_with_session(sdb, auto_commit=True)

    # Step 3: HMAC 校验通过后再按 node_id 分区原子提交 Nonce（持锁复检防并发 TOCTOU，隔离多节点驱逐）
    commit_mono = time.monotonic()
    with _NONCE_LOCK:
        _prune_nonces_locked(commit_mono, target_node_id=node_id)
        node_bucket = _NONCE_CACHE_BY_NODE.get(node_id)
        if node_bucket is None:
            while len(_NONCE_CACHE_BY_NODE) >= _NONCE_MAX_NODES:
                _NONCE_CACHE_BY_NODE.popitem(last=False)
            node_bucket = OrderedDict()
            _NONCE_CACHE_BY_NODE[node_id] = node_bucket
        else:
            _NONCE_CACHE_BY_NODE.move_to_end(node_id)
        if nonce in node_bucket:
            _record_telemetry_auth_failure()
            raise unauthorized("EDGE_AUTH_INVALID", "检测到并发重放请求（Nonce 已被使用）")
        node_bucket[nonce] = commit_mono + _NONCE_TTL_SEC
        node_bucket.move_to_end(nonce)
        while len(node_bucket) > _NONCE_MAX_PER_NODE:
            node_bucket.popitem(last=False)

    return verified_node_id, node_scope, allowed_drives, max_qps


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
    """同步执行完整边缘节点鉴权 + 网盘白名单/QPS 护栏 + 直链解析 + scope 隔离响应组装（供线程池或 test override_db 调用）。"""
    _node_id, node_scope, node_allowed_drives, node_max_qps = _authenticate_edge_request_sync(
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

    raw_drive_key = str(payload.drive or "").strip().lower()
    if raw_drive_key == "__ping__":
        # M-06: __ping__ 独立限流保护，防止无上限探活刷库
        if not _consume_ping_rate_limit(_node_id):
            _record_telemetry_rate_limited()
            raise ApiError(
                code="EDGE_RATE_LIMITED",
                message="边缘节点连通性探测过于频繁，请稍后重试",
                http_status=429,
            )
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

    # m-02: 统一规范化驱动别名（如 cloud189 -> 189, aliyun -> ali, 123pan -> 123），避免缓存键/白名单/代理回退 URL 漂移
    drive_key = DL2_DRIVE_TYPE_TO_KEY.get(raw_drive_key, raw_drive_key)

    # Phase 2 护栏 1 / M-02：单节点网盘白名单（空=不限；同时透传至 resolve_for_redirect* 与 CAS 防跨盘越权）
    allowed_target_drives: set[str] | None = None
    if node_allowed_drives:
        allowed_set = {
            DL2_DRIVE_TYPE_TO_KEY.get(seg.strip().lower(), seg.strip().lower())
            for seg in node_allowed_drives.split(",")
            if seg.strip()
        }
        if allowed_set and drive_key not in allowed_set:
            _record_telemetry_resolve(ok=False)
            raise forbidden(
                "EDGE_DRIVE_FORBIDDEN",
                f"该边缘网关节点未获授权解析网盘「{drive_key}」（白名单：{node_allowed_drives}）",
            )
        if allowed_set:
            target_only = {d for d in allowed_set if d not in {"auto", "cas"}}
            allowed_target_drives = target_only or None

    # Phase 2 护栏 2：单节点每秒解析 QPS 令牌桶限流（0=不限）
    if node_max_qps > 0 and not _consume_resolve_rate_limit(_node_id, node_max_qps):
        _record_telemetry_rate_limited()
        _record_telemetry_resolve(ok=False)
        raise ApiError(
            code="EDGE_RATE_LIMITED",
            message=f"边缘节点解析速率超过配额上限（{node_max_qps} QPS），请稍后重试",
            http_status=429,
        )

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

    eff_client_ip = str(payload.client_ip or "").strip() or str(caller_ip or "").strip()
    eff_quality = resolve_effective_quark_quality(
        drive_key,
        playback_opts,
        client_ip=eff_client_ip,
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
                client_ip=eff_client_ip,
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
                allowed_drive_keys=allowed_target_drives,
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
                client_ip=eff_client_ip,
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
                allowed_drive_keys=allowed_target_drives,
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

    # M-02 出口二次核验：确认最终实际落点账号所属网盘严格处于节点白名单内
    chosen_aid = int(link.account_id or 0)
    if allowed_target_drives is not None and chosen_aid > 0:
        drive_ok, actual_dkey = verify_edge_resolved_account_drive(
            chosen_aid,
            allowed_target_drives,
            db=db,
            db_engine=db_engine,
        )
        if not drive_ok:
            _record_telemetry_resolve(ok=False)
            raise forbidden(
                "EDGE_DRIVE_FORBIDDEN",
                f"安全拦截：实际解析落点网盘「{actual_dkey or 'unknown'}」不在该边缘节点白名单内",
            )

    _record_telemetry_resolve(ok=True)

    now_ts = time.time()
    spec = DL2_DRIVE_SPECS.get(drive_key)
    fallback_ttl = min(get_dl2_cache_ttl(), spec.default_ttl if spec else 600)
    exp_ts = float(link.expires_at or 0.0)
    if exp_ts <= now_ts:
        exp_ts = now_ts + fallback_ttl
    expires_in = max(1, int(exp_ts - now_ts))
    expires_at = datetime.fromtimestamp(exp_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    encoded_path = "/".join(quote(seg, safe="-._~") for seg in clean_path.split("/"))
    proxy_fallback_url = f"/dl2/{drive_key}/{encoded_path}"
    if expected_token:
        # M-01: 仅下发绑定 (node_id, drive, path, exp) 的短时效 HMAC 票据，绝不泄露全局 dl2_url_token
        ticket_exp = int(min(exp_ts, now_ts + EDGE_FALLBACK_TICKET_MAX_TTL_SEC))
        edge_ticket = sign_edge_fallback_ticket(
            node_id=_node_id,
            drive_key=drive_key,
            clean_path=clean_path,
            expires_at=ticket_exp,
            url_token=expected_token,
        )
        proxy_fallback_url = f"{proxy_fallback_url}?edge_ticket={quote(edge_ticket, safe='')}"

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


def heartbeat_edge_request_sync(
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
    """edge-v1.1: 处理边缘节点 HMAC 签名心跳上报，短会话持久化在线态与遥测快照（离线恢复自动发通知）。"""
    verified_node_id, node_scope, _allowed_drives, _max_qps = _authenticate_edge_request_sync(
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

    # M-06: /heartbeat 独立限流，防止恶意高频心跳打爆写锁
    if not _consume_heartbeat_rate_limit(verified_node_id):
        _record_telemetry_rate_limited()
        raise ApiError(
            code="EDGE_RATE_LIMITED",
            message="边缘节点心跳上报过于频繁，请稍后重试",
            http_status=429,
        )

    payload = parse_payload_fn(raw_body)
    meta_dict = _sanitize_heartbeat_meta(payload)
    meta_json = json.dumps(meta_dict, ensure_ascii=False, separators=(",", ":"))
    if len(meta_json.encode("utf-8")) > _HEARTBEAT_META_MAX_BYTES:
        meta_dict["agent_version"] = (str(meta_dict.get("agent_version") or "")[:32]) or None
        meta_json = json.dumps(meta_dict, ensure_ascii=False, separators=(",", ":"))[:_HEARTBEAT_META_MAX_BYTES]

    now_utc = datetime.now(timezone.utc)
    now_mono = time.monotonic()
    ip_val = (str(caller_ip or "").strip())[:64] or None

    # M-06 / P1-R6: 稳态心跳 DB 写节流——仅比较稳定字段（ip + 静态版本 agent_version），排除 uptime_sec/带宽/命中率等瞬时遥测
    stable_sig = str(meta_dict.get("agent_version") or "")
    with _HEARTBEAT_WRITE_LOCK:
        prev_w = _HEARTBEAT_LAST_WRITE.get(verified_node_id)
    throttle_candidate = bool(
        prev_w is not None
        and (now_mono - prev_w[0]) < _HEARTBEAT_DB_THROTTLE_SEC
        and prev_w[1] == ip_val
        and prev_w[2] == stable_sig
    )

    def _persist(sdb: Session) -> tuple[bool, bool, str | None, bool]:
        row = sdb.execute(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == verified_node_id)).scalar_one_or_none()
        if row is None:
            raise not_found("EDGE_NODE_NOT_FOUND", "指定的边缘网关节点不存在")
        if throttle_candidate and row.offline_alerted_at is None and row.last_heartbeat_at is not None:
            return bool(row.enabled), _is_grace_active(row, now_utc), None, False
        recovered_name: str | None = None
        row.last_heartbeat_at = now_utc
        row.last_seen_at = now_utc
        row.last_ip = ip_val
        row.last_heartbeat_meta_json = meta_json
        if row.offline_alerted_at is not None:
            row.offline_alerted_at = None
            recovered_name = str(row.name or row.node_id)
        sdb.commit()
        return bool(row.enabled), _is_grace_active(row, now_utc), recovered_name, True

    if db is not None:
        node_enabled, grace_active, recovered_name, wrote_db = _persist(db)
        notify_bind = db.get_bind()
    else:
        with session_scope(bind=db_engine, auto_commit=False) as sdb:
            node_enabled, grace_active, recovered_name, wrote_db = _persist(sdb)
        notify_bind = db_engine

    if wrote_db:
        with _HEARTBEAT_WRITE_LOCK:
            _HEARTBEAT_LAST_WRITE[verified_node_id] = (now_mono, ip_val, stable_sig)
            _HEARTBEAT_LAST_WRITE.move_to_end(verified_node_id)
            while len(_HEARTBEAT_LAST_WRITE) > 1024:
                _HEARTBEAT_LAST_WRITE.popitem(last=False)

    if recovered_name:
        _dispatch_edge_alert_async(
            event_key="edge_node_offline",
            title=f"✅ 边缘网关节点恢复在线：{recovered_name}",
            reason=f"节点 {recovered_name}（{verified_node_id}）已重新恢复心跳上报，来源 IP：{ip_val or '-'}。",
            bind=notify_bind,
        )

    _record_telemetry_heartbeat()
    return {
        "ok": True,
        "protocol": EDGE_HEARTBEAT_PROTOCOL_VERSION,
        "node_id": verified_node_id,
        "server_ts": int(time.time()),
        "node_enabled": node_enabled,
        "scope": node_scope,
        "key_rotation_grace_active": grace_active,
        "heartbeat_interval_sec": EDGE_HEARTBEAT_INTERVAL_SEC,
    }


def check_edge_nodes_offline_alerts(
    db: Session | None = None,
    *,
    db_engine: Any = None,
) -> dict[str, int]:
    """定时巡检已启用且启用了定时心跳的边缘节点：超过 180s 无心跳触发一次去重离线告警。"""
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(seconds=EDGE_HEARTBEAT_OFFLINE_SEC)
    alerts_to_send: list[tuple[str, str, str, str | None]] = []

    def _scan(sdb: Session) -> int:
        rows = list(
            sdb.execute(
                select(EdgeGatewayNode).where(
                    EdgeGatewayNode.enabled.is_(True),
                    EdgeGatewayNode.last_heartbeat_at.is_not(None),
                    EdgeGatewayNode.offline_alerted_at.is_(None),
                )
            )
            .scalars()
            .all()
        )
        marked = 0
        for row in rows:
            hb_at = _ensure_utc(row.last_heartbeat_at)
            if hb_at is None or hb_at > cutoff:
                continue
            row.offline_alerted_at = now_utc
            marked += 1
            silent_sec = max(EDGE_HEARTBEAT_OFFLINE_SEC, int((now_utc - hb_at).total_seconds()))
            alerts_to_send.append(
                (
                    str(row.node_id),
                    str(row.name or row.node_id),
                    f"节点「{row.name}」（{row.node_id}）已连续 {silent_sec} 秒未收到心跳（上次心跳：{_iso_utc(hb_at)}，IP：{row.last_ip or '-'}）。",
                    row.group_name,
                )
            )
        if marked > 0:
            sdb.commit()
        return marked

    if db is not None:
        alerted = _scan(db)
        notify_bind = db.get_bind()
    else:
        with session_scope(bind=db_engine, auto_commit=False) as sdb:
            alerted = _scan(sdb)
        notify_bind = db_engine

    for _nid, name, reason, group_name in alerts_to_send:
        grp = f" [{group_name}]" if group_name else ""
        _dispatch_edge_alert_async(
            event_key="edge_node_offline",
            title=f"🔴 边缘网关节点离线：{name}{grp}",
            reason=reason,
            bind=notify_bind,
        )

    return {"checked_alerted": alerted}


def _has_webhook_nodes_fast() -> bool:
    now_mono = time.monotonic()
    with _WEBHOOK_PRESENCE_LOCK:
        exp, has_nodes = _WEBHOOK_PRESENCE_CACHE
        if now_mono < exp:
            return has_nodes
    return True


def _is_webhook_node_circuit_open(node_id: str) -> bool:
    now_mono = time.monotonic()
    with _WEBHOOK_CIRCUIT_LOCK:
        ent = _WEBHOOK_NODE_CIRCUIT.get(node_id)
        if ent is None:
            return False
        _streak, open_until = ent
        return open_until > now_mono


def _record_webhook_circuit_result(node_id: str, *, ok: bool) -> None:
    now_mono = time.monotonic()
    with _WEBHOOK_CIRCUIT_LOCK:
        if ok:
            _WEBHOOK_NODE_CIRCUIT.pop(node_id, None)
            return
        prev_streak, _ = _WEBHOOK_NODE_CIRCUIT.get(node_id, (0, 0.0))
        next_streak = prev_streak + 1
        if next_streak >= EDGE_WEBHOOK_ALERT_THRESHOLD:
            backoff = min(300.0, 15.0 * (2 ** min(5, next_streak - EDGE_WEBHOOK_ALERT_THRESHOLD)))
            _WEBHOOK_NODE_CIRCUIT[node_id] = (next_streak, now_mono + backoff)
        else:
            _WEBHOOK_NODE_CIRCUIT[node_id] = (next_streak, 0.0)


def _drain_coalesced_edge_invalidation(batch_key: tuple[str, str, int, bool]) -> None:
    """m-04 / P1-R6: 在途投递期间保持 batch_key 驻留 _WEBHOOK_PENDING_SCHEDULED，杜绝同键并发穿透合并防抖。"""
    requeued = False
    try:
        with _WEBHOOK_COALESCE_LOCK:
            batch = _WEBHOOK_PENDING_BATCH.pop(batch_key, None)
        if not batch:
            return
        dispatch_edge_invalidation(
            event=str(batch["event"]),
            drive_type=str(batch["drive_type"]),
            account_id=int(batch["account_id"]),
            paths=list(batch["paths"]),
            clear_all=bool(batch["clear_all"]),
            use_circuit_breaker=True,
        )
    finally:
        has_more = False
        with _WEBHOOK_COALESCE_LOCK:
            if batch_key in _WEBHOOK_PENDING_BATCH:
                has_more = True
            else:
                _WEBHOOK_PENDING_SCHEDULED.discard(batch_key)
        if has_more:
            try:
                from app.services.background_jobs import background_job_manager

                fut = background_job_manager.submit_ephemeral(
                    lambda: _drain_coalesced_edge_invalidation(batch_key),
                    name="edge-webhook-invalidate",
                )
                requeued = fut is not None
            except Exception as exc:
                logger.debug("edge webhook requeue skipped err=%s", exc)
            if not requeued:
                with _WEBHOOK_COALESCE_LOCK:
                    _WEBHOOK_PENDING_SCHEDULED.discard(batch_key)


def _is_static_pool_session_local() -> bool:
    """检测当前默认 SessionLocal 是否绑定单连接 StaticPool（常见于内存 SQLite 单测）。"""
    try:
        from sqlalchemy.pool import StaticPool

        from app.db import session as db_session_mod

        factory = getattr(db_session_mod, "SessionLocal", None)
        bind = getattr(factory, "bind", None)
        if bind is None:
            kw = getattr(factory, "kw", None)
            if isinstance(kw, dict):
                bind = kw.get("bind")
        return isinstance(getattr(bind, "pool", None), StaticPool)
    except Exception as exc:
        logger.debug("static pool detection skipped err=%s", exc)
        return False


def schedule_edge_invalidation(
    *,
    event: str = "path_mutated",
    drive_type: str = "",
    account_id: int = 0,
    paths: Iterable[str] = (),
    clear_all: bool = False,
) -> None:
    """检查 5s TTL 存在性缓存后按同键合并并异步投递边缘节点缓存失效 Webhook（永不阻塞主流程）。"""
    if not _has_webhook_nodes_fast():
        return
    clean_paths = [str(p) for p in (paths or ()) if str(p or "").strip()]
    eff_event = str(event or "path_mutated")
    eff_drive = str(drive_type or "").strip()
    eff_aid = int(account_id or 0)
    eff_clear = bool(clear_all)
    batch_key = (eff_event, eff_drive, eff_aid, eff_clear)

    should_submit = False
    with _WEBHOOK_COALESCE_LOCK:
        existing = _WEBHOOK_PENDING_BATCH.get(batch_key)
        if existing is None:
            _WEBHOOK_PENDING_BATCH[batch_key] = {
                "event": eff_event,
                "drive_type": eff_drive,
                "account_id": eff_aid,
                "paths": list(dict.fromkeys(clean_paths))[:_WEBHOOK_MAX_MERGED_PATHS],
                "clear_all": eff_clear or (len(clean_paths) > _WEBHOOK_MAX_MERGED_PATHS),
            }
        else:
            if eff_clear:
                existing["clear_all"] = True
                existing["paths"] = []
            elif not existing["clear_all"] and clean_paths:
                merged_paths = list(dict.fromkeys([*existing["paths"], *clean_paths]))
                if len(merged_paths) > _WEBHOOK_MAX_MERGED_PATHS:
                    existing["clear_all"] = True
                    existing["paths"] = []
                else:
                    existing["paths"] = merged_paths
        if batch_key not in _WEBHOOK_PENDING_SCHEDULED:
            _WEBHOOK_PENDING_SCHEDULED.add(batch_key)
            should_submit = True

    if not should_submit:
        return
    if _is_static_pool_session_local():
        try:
            _drain_coalesced_edge_invalidation(batch_key)
        except Exception as exc:
            logger.debug("edge webhook inline drain skipped err=%s", exc)
        return
    try:
        from app.services.background_jobs import background_job_manager

        fut = background_job_manager.submit_ephemeral(
            lambda: _drain_coalesced_edge_invalidation(batch_key),
            name="edge-webhook-invalidate",
        )
        if fut is None:
            with _WEBHOOK_COALESCE_LOCK:
                _WEBHOOK_PENDING_SCHEDULED.discard(batch_key)
    except Exception as exc:
        with _WEBHOOK_COALESCE_LOCK:
            _WEBHOOK_PENDING_SCHEDULED.discard(batch_key)
        logger.debug("edge webhook schedule skipped err=%s", exc)


class _WebhookHTTPStatusError(RuntimeError):
    def __init__(self, status_code: int, message: str = "") -> None:
        self.status_code = int(status_code)
        super().__init__(message or f"HTTP {self.status_code}")


def _send_signed_webhook(
    *,
    node_id: str,
    node_name: str,
    webhook_url: str,
    raw_secret: str,
    raw_body: bytes,
    body_hash: str,
    outbound_cfg: dict[str, Any],
) -> tuple[int, int, dict[str, Any] | None]:
    started_mono = time.monotonic()
    deadline = started_mono + 3.0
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
                stream=True,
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
                    raise _WebhookHTTPStatusError(status_code)
                parsed_json: dict[str, Any] | None = None
                try:
                    # M-04: stream=True + 16 KiB 硬上限读取响应体，防止恶意边缘节点回灌巨包 OOM
                    raw_resp_bytes = safe_read_bounded_response(resp, max_bytes=16384)
                    raw_text = raw_resp_bytes.decode("utf-8", errors="replace").strip()
                    if raw_text:
                        obj = json.loads(raw_text[:16384])
                        if isinstance(obj, dict):
                            parsed_json = obj
                except ValueError as parse_exc:
                    logger.debug("edge webhook non-json or oversized ok response node_id=%s err=%s", node_id, parse_exc)
                latency_ms = max(0, int((time.monotonic() - started_mono) * 1000))
                return status_code, latency_ms, parsed_json
            finally:
                if hasattr(resp, "close"):
                    resp.close()
    raise ValueError("Webhook 重定向次数过多")


def _send_signed_webhook_with_retry(
    *,
    node_id: str,
    node_name: str,
    webhook_url: str,
    raw_secret: str,
    raw_body: bytes,
    body_hash: str,
    outbound_cfg: dict[str, Any],
    max_retries: int = 1,
) -> tuple[int, int, dict[str, Any] | None]:
    last_exc: Exception | None = None
    attempts = max(1, int(max_retries) + 1)
    for attempt in range(attempts):
        try:
            return _send_signed_webhook(
                node_id=node_id,
                node_name=node_name,
                webhook_url=webhook_url,
                raw_secret=raw_secret,
                raw_body=raw_body,
                body_hash=body_hash,
                outbound_cfg=outbound_cfg,
            )
        except ValueError:
            # SSRF / URL 校验失败永不重试
            raise
        except _WebhookHTTPStatusError as exc:
            last_exc = exc
            if exc.status_code < 500 or attempt + 1 >= attempts:
                raise
            time.sleep(0.25)
        except Exception as exc:
            last_exc = exc
            if attempt + 1 >= attempts:
                raise
            time.sleep(0.25)
    assert last_exc is not None
    raise last_exc


def _persist_node_webhook_results(
    *,
    db: Session | None,
    db_engine: Any,
    outcomes: list[dict[str, Any]],
) -> None:
    if not outcomes:
        return
    now_utc = datetime.now(timezone.utc)
    webhook_alerts: list[tuple[str, str]] = []

    def _apply(sdb: Session) -> None:
        node_ids = [str(item["node_id"]) for item in outcomes]
        rows = list(
            sdb.execute(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id.in_(node_ids))).scalars().all()
        )
        by_id = {str(r.node_id): r for r in rows}
        for item in outcomes:
            row = by_id.get(str(item["node_id"]))
            if row is None:
                continue
            prev_fails = int(row.consecutive_webhook_failures or 0)
            row.last_webhook_at = now_utc
            row.last_webhook_latency_ms = int(item.get("latency_ms") or 0)
            if item.get("ok"):
                row.last_webhook_status = "ok"
                row.last_webhook_error = None
                row.consecutive_webhook_failures = 0
                if prev_fails >= EDGE_WEBHOOK_ALERT_THRESHOLD:
                    webhook_alerts.append(
                        (
                            f"✅ 边缘节点 Webhook 恢复正常：{row.name}",
                            f"节点「{row.name}」（{row.node_id}）Webhook 推送已恢复（延迟 {row.last_webhook_latency_ms}ms，此前连续失败 {prev_fails} 次）。",
                        )
                    )
            else:
                next_fails = prev_fails + 1
                err_text = str(item.get("error") or "failed")[:256]
                row.last_webhook_status = "failed"
                row.last_webhook_error = err_text
                row.consecutive_webhook_failures = next_fails
                if next_fails == EDGE_WEBHOOK_ALERT_THRESHOLD or (
                    next_fails > EDGE_WEBHOOK_ALERT_THRESHOLD and (next_fails - EDGE_WEBHOOK_ALERT_THRESHOLD) % 10 == 0
                ):
                    webhook_alerts.append(
                        (
                            f"⚠️ 边缘节点 Webhook 连续失败 {next_fails} 次：{row.name}",
                            f"节点「{row.name}」（{row.node_id}）缓存失效 Webhook 连续失败 {next_fails} 次，最近错误：{err_text}。",
                        )
                    )
        sdb.commit()

    notify_bind = db.get_bind() if db is not None else db_engine
    try:
        if db is not None:
            _apply(db)
        else:
            with session_scope(bind=db_engine, auto_commit=False) as sdb:
                _apply(sdb)
    except Exception as exc:
        logger.debug("edge webhook status persistence skipped err=%s", exc)
        return

    for alert_title, alert_reason in webhook_alerts:
        _dispatch_edge_alert_async(
            event_key="edge_webhook_failed",
            title=alert_title,
            reason=alert_reason,
            bind=notify_bind,
        )


def test_edge_node_webhook_sync(
    node_id: str,
    *,
    db: Session | None = None,
    db_engine: Any = None,
) -> dict[str, Any]:
    """向指定边缘节点发送无副作用签名 ping Webhook，测试连通性、HMAC 双向验签与 RTT。"""

    def _load(sdb: Session) -> tuple[str, str, str, str, dict[str, Any]]:
        node = get_edge_node_by_id(sdb, node_id)
        webhook_url = str(node.invalidate_webhook_url or "").strip()
        if not webhook_url:
            raise bad_request("EDGE_WEBHOOK_NOT_CONFIGURED", "该节点尚未配置失效 Webhook 地址")
        raw_secret = _decrypt_node_secret_fail_closed(node)
        outbound_cfg = load_outbound_proxy_config(sdb)
        return str(node.node_id), str(node.name), webhook_url, raw_secret, outbound_cfg

    if db is not None:
        nid, nname, webhook_url, raw_secret, outbound_cfg = _load(db)
    else:
        with session_scope(bind=db_engine, auto_commit=False) as sdb:
            nid, nname, webhook_url, raw_secret, outbound_cfg = _load(sdb)

    payload_dict = {
        "event": "ping",
        "drive": "",
        "account_id": 0,
        "paths": [],
        "clear_all": False,
        "ts": int(time.time()),
    }
    raw_body = json.dumps(payload_dict, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body_hash = hashlib.sha256(raw_body).hexdigest()

    started = time.monotonic()
    try:
        status_code, latency_ms, resp_json = _send_signed_webhook_with_retry(
            node_id=nid,
            node_name=nname,
            webhook_url=webhook_url,
            raw_secret=raw_secret,
            raw_body=raw_body,
            body_hash=body_hash,
            outbound_cfg=outbound_cfg,
            max_retries=0,
        )
        pong = bool((resp_json or {}).get("pong", False))
        evicted = int((resp_json or {}).get("evicted") or 0)
        _record_webhook_circuit_result(nid, ok=True)
        _persist_node_webhook_results(
            db=db,
            db_engine=db_engine,
            outcomes=[{"node_id": nid, "ok": True, "latency_ms": latency_ms, "error": None}],
        )
        return {
            "ok": True,
            "node_id": nid,
            "webhook_url": webhook_url,
            "http_status": status_code,
            "latency_ms": latency_ms,
            "pong": pong,
            "evicted": evicted,
            "error": None,
        }
    except Exception as exc:
        latency_ms = max(0, int((time.monotonic() - started) * 1000))
        http_status = exc.status_code if isinstance(exc, _WebhookHTTPStatusError) else None
        safe_err = mask_url_credentials(scrub_sensitive_text(str(exc), max_len=240)) or type(exc).__name__
        _persist_node_webhook_results(
            db=db,
            db_engine=db_engine,
            outcomes=[{"node_id": nid, "ok": False, "latency_ms": latency_ms, "error": safe_err}],
        )
        return {
            "ok": False,
            "node_id": nid,
            "webhook_url": webhook_url,
            "http_status": http_status,
            "latency_ms": latency_ms,
            "pong": False,
            "evicted": 0,
            "error": safe_err,
        }


def dispatch_edge_invalidation(
    *,
    event: str = "path_mutated",
    drive_type: str = "",
    account_id: int = 0,
    paths: list[str] | tuple[str, ...] = (),
    clear_all: bool = False,
    group_name: str | None = None,
    node_ids: list[str] | tuple[str, ...] = (),
    db: Session | None = None,
    db_engine: Any = None,
    use_circuit_breaker: bool = False,
) -> dict[str, Any]:
    """向已启用且配置了 invalidate_webhook_url 的边缘节点推送签名失效通知（逐跳 SSRF 校验 + 瞬断重试 + 单节点回执落库）。"""
    global _WEBHOOK_PRESENCE_CACHE
    raw_dt = str(drive_type or "").strip().lower()
    drive_key = DL2_DRIVE_TYPE_TO_KEY.get(raw_dt, raw_dt)
    clean_group = str(group_name or "").strip() or None
    clean_node_ids = [str(x).strip() for x in (node_ids or ()) if str(x).strip()]
    is_filtered = bool(clean_group or clean_node_ids)

    targets: list[tuple[str, str, str, str]] = []
    decrypt_failures = 0
    skipped_cnt = 0
    results: list[dict[str, Any]] = []
    db_outcomes: list[dict[str, Any]] = []

    def _load_targets(sdb: Session) -> dict[str, Any]:
        nonlocal decrypt_failures, skipped_cnt
        stmt = select(EdgeGatewayNode).where(EdgeGatewayNode.enabled.is_(True))
        if clean_group:
            stmt = stmt.where(EdgeGatewayNode.group_name == clean_group)
        if clean_node_ids:
            stmt = stmt.where(EdgeGatewayNode.node_id.in_(clean_node_ids))
        all_rows = list(sdb.execute(stmt.order_by(EdgeGatewayNode.id.asc())).scalars().all())
        rows = [r for r in all_rows if str(r.invalidate_webhook_url or "").strip()]
        skipped_cnt = len(all_rows) - len(rows)

        if not is_filtered:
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
                results.append(
                    {
                        "node_id": str(row.node_id),
                        "name": str(row.name),
                        "ok": False,
                        "http_status": None,
                        "latency_ms": 0,
                        "evicted": 0,
                        "error": "edge node secret unavailable",
                    }
                )
                db_outcomes.append(
                    {"node_id": str(row.node_id), "ok": False, "latency_ms": 0, "error": "edge node secret unavailable"}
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
                results.append(
                    {
                        "node_id": str(row.node_id),
                        "name": str(row.name),
                        "ok": False,
                        "http_status": None,
                        "latency_ms": 0,
                        "evicted": 0,
                        "error": "edge node secret unavailable",
                    }
                )
                db_outcomes.append(
                    {"node_id": str(row.node_id), "ok": False, "latency_ms": 0, "error": "edge node secret unavailable"}
                )
                continue
            targets.append((str(row.node_id), str(row.name), url, str(plain)))

        return load_outbound_proxy_config(sdb)

    if db is not None:
        outbound_cfg = _load_targets(db)
    else:
        with session_scope(bind=db_engine, auto_commit=False) as sdb:
            outbound_cfg = _load_targets(sdb)

    if decrypt_failures > 0:
        now_iso = _utc_now_iso()
        with _TELEMETRY_LOCK:
            _TELEMETRY["webhooks_failed"] = int(_TELEMETRY["webhooks_failed"]) + decrypt_failures
            _TELEMETRY["last_webhook_at"] = now_iso
            _TELEMETRY["last_webhook_error"] = "edge node secret unavailable"

    if not targets:
        _persist_node_webhook_results(db=db, db_engine=db_engine, outcomes=db_outcomes)
        return {
            "ok": decrypt_failures == 0,
            "sent": 0,
            "failed": decrypt_failures,
            "skipped": skipped_cnt,
            "results": results,
        }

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
        if use_circuit_breaker and _is_webhook_node_circuit_open(node_id):
            skipped_cnt += 1
            results.append(
                {
                    "node_id": node_id,
                    "name": node_name,
                    "ok": False,
                    "http_status": None,
                    "latency_ms": 0,
                    "evicted": 0,
                    "error": "circuit_open",
                }
            )
            continue
        started = time.monotonic()
        try:
            status_code, latency_ms, resp_json = _send_signed_webhook_with_retry(
                node_id=node_id,
                node_name=node_name,
                webhook_url=webhook_url,
                raw_secret=raw_secret,
                raw_body=raw_body,
                body_hash=body_hash,
                outbound_cfg=outbound_cfg,
                max_retries=1,
            )
            _record_webhook_circuit_result(node_id, ok=True)
            evicted = int((resp_json or {}).get("evicted") or 0)
            sent_cnt += 1
            now_iso = _utc_now_iso()
            with _TELEMETRY_LOCK:
                _TELEMETRY["webhooks_sent"] = int(_TELEMETRY["webhooks_sent"]) + 1
                _TELEMETRY["last_webhook_at"] = now_iso
            results.append(
                {
                    "node_id": node_id,
                    "name": node_name,
                    "ok": True,
                    "http_status": status_code,
                    "latency_ms": latency_ms,
                    "evicted": evicted,
                    "error": None,
                }
            )
            db_outcomes.append({"node_id": node_id, "ok": True, "latency_ms": latency_ms, "error": None})
        except Exception as exc:
            _record_webhook_circuit_result(node_id, ok=False)
            latency_ms = max(0, int((time.monotonic() - started) * 1000))
            http_status = exc.status_code if isinstance(exc, _WebhookHTTPStatusError) else None
            failed_cnt += 1
            safe_err = mask_url_credentials(scrub_sensitive_text(str(exc), max_len=240)) or type(exc).__name__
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
            results.append(
                {
                    "node_id": node_id,
                    "name": node_name,
                    "ok": False,
                    "http_status": http_status,
                    "latency_ms": latency_ms,
                    "evicted": 0,
                    "error": safe_err,
                }
            )
            db_outcomes.append({"node_id": node_id, "ok": False, "latency_ms": latency_ms, "error": safe_err})

    _persist_node_webhook_results(db=db, db_engine=db_engine, outcomes=db_outcomes)
    return {
        "ok": failed_cnt == 0,
        "sent": sent_cnt,
        "failed": failed_cnt,
        "skipped": skipped_cnt,
        "results": results,
    }
