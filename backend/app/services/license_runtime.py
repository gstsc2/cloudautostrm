"""Device storage, transport and presentation for the offline license evaluator."""
from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
from typing import Any

import threading
import time
from urllib.parse import urlsplit
from app.services import audit, pro_engine_bridge as bridge
from app.db.session import session_scope
from app.core.errors import ApiError

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.net_safety import normalize_account_proxy_url, validate_outbound_url
from app.core.settings import settings
from app.core.version import APP_VERSION
from app.models.drive_account import DriveAccount
from app.models.system_config import SystemConfig
from app.models.task import Task
from app.models.user import User
from app.services.community_rules_bundle import BUILTIN_RULES_BUNDLE, CompiledCommunityRules, compile_community_rules
from app.services.outbound_probe_coordinator import CircuitOpenError, outbound_probe_coordinator
from app.services.rules_bundle_tuf import get_tuf_rules_manager


logger = logging.getLogger(__name__)

_CROCKFORD_B32 = frozenset("0123456789ABCDEFGHJKMNPQRSTVWXYZ")
_KEY_PREFIX = "CAS-PRO-"

_SYS_CFG_RULES_META = "rules_bundle_meta"
_SYS_CFG_SERVER_URL = "license_server_url"
_SYS_CFG_ENDPOINTS = "license_endpoints_cache"
DEFAULT_GITHUB_RULES_URLS: tuple[str, ...] = (
    "https://cdn.jsdelivr.net/gh/hufangchao123/cloudautostrm@main/rules/rules_bundle.signed.json",
    "https://raw.githubusercontent.com/hufangchao123/cloudautostrm/main/rules/rules_bundle.signed.json",
)
DEFAULT_GITHUB_ENDPOINTS_URLS: tuple[str, ...] = (
    "https://cdn.jsdelivr.net/gh/hufangchao123/cloudautostrm@main/rules/endpoints.signed.json",
    "https://raw.githubusercontent.com/hufangchao123/cloudautostrm/main/rules/endpoints.signed.json",
)


def _sources(env, defaults):
    value = os.getenv(env, "").strip()
    if value.lower() in {"off", "disabled", "none", "0"}:
        return ()
    return tuple(part.strip() for part in value.split(",") if part.strip()) if value else defaults


def license_cert_path() -> Path:
    return Path(settings.resolved_app_data_dir) / "license.json"


def rules_bundle_path() -> Path:
    return Path(settings.resolved_app_data_dir) / "rules_bundle.signed.json"


def normalize_and_validate_license_key(raw: str | None) -> tuple[str, bool]:
    """校验并规范化 20 位 Crockford Base32（100-bit）授权码：`CAS-PRO-XXXXX-XXXXX-XXXXX-XXXXX`。"""
    text = str(raw or "").strip().upper()
    if text.startswith("CAS-PRO-"):
        body = text[len("CAS-PRO-") :]
    elif text.startswith("CASPRO"):
        body = text[len("CASPRO") :]
    else:
        return "", False
    compact = re.sub(r"[\s-]+", "", body)
    if len(compact) != 20 or any(ch not in _CROCKFORD_B32 for ch in compact):
        return "", False
    grouped = "-".join(compact[i : i + 5] for i in range(0, 20, 5))
    return f"{_KEY_PREFIX}{grouped}", True


def mask_license_key(raw: str | None) -> str:
    norm, ok = normalize_and_validate_license_key(raw)
    if not ok:
        return ""
    parts = norm.split("-")
    return f"CAS-PRO-{parts[2]}-****-****-{parts[5]}"


def _get_sys_cfg(db: Session, key: str) -> dict[str, Any] | None:
    row = db.execute(select(SystemConfig).where(SystemConfig.config_key == key)).scalars().first()
    if row is None or not str(row.config_json or "").strip():
        return None
    try:
        obj = json.loads(row.config_json)
        return obj if isinstance(obj, dict) else None
    except ValueError as exc:
        logger.debug("license_runtime invalid system_config json key=%s: %s", key, exc)
        return None


def _put_sys_cfg(db: Session, key: str, value: dict[str, Any]) -> None:
    row = db.execute(select(SystemConfig).where(SystemConfig.config_key == key)).scalars().first()
    encoded = json.dumps(value, ensure_ascii=False)
    if row is None:
        db.add(SystemConfig(config_key=key, config_json=encoded))
    else:
        row.config_json = encoded
    db.flush()


def get_effective_license_server_url(db: Session | None = None, explicit: str | None = None) -> str:
    cand = str(explicit or "")
    if not cand:
        cand = os.getenv("CLOUDAUTOSTRM_LICENSE_SERVER_URL", "").strip() or os.getenv("LICENSE_SERVER_URL", "").strip()
    if not cand and db is not None:
        saved = _get_sys_cfg(db, _SYS_CFG_SERVER_URL)
        if saved:
            cand = str(saved.get("url") or "").strip()
    return cand.rstrip("/") or cand



_FILES = bridge.evidence_lock
_LEGACY = "license_legacy_grace_v2"
LEGACY_ELIGIBILITY_CUTOFF_UTC = datetime(2027, 1, 31, 23, 59, 59, tzinfo=timezone.utc)
OFFLINE_LEGACY_CEILING_UTC = LEGACY_ELIGIBILITY_CUTOFF_UTC + timedelta(days=60)
LICENSE_FILES = bridge.EVIDENCE_FILES
_ANCHOR = "license_time_anchor.json"


def _path(name):
    return license_cert_path().with_name(name)


def _raw(path):
    if path.is_symlink():
        raise ValueError("授权文件路径无效")
    if not path.exists():
        return b""
    if not path.is_file():
        raise ValueError("授权文件类型无效")
    with path.open("rb") as stream:
        return stream.read(16385)


def _atomic(target, raw, *, create=False):
    target.parent.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
    temp = target.with_name(".lic-" + secrets.token_hex(12))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(temp, flags, 0o600)  # media-fs-perm: allowed-private-data
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(raw)
            fp.flush()
            os.fsync(fp.fileno())
        if create:
            os.link(temp, target)
        else:
            os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def _encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _private(kp):
    raw = kp["device_seed_b64"]
    key = Ed25519PrivateKey.from_private_bytes(base64.urlsafe_b64decode(raw + "="))
    pub = key.public_key().public_bytes_raw()
    if (kp.get("schema") != 2 or kp.get("alg") != "Ed25519" or _b64(key.private_bytes_raw()) != raw
            or _b64(pub) != kp.get("device_pub_b64") or hashlib.sha256(pub).hexdigest() != kp.get("device_id")):
        raise ValueError("设备密钥损坏")
    return key


def _iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def ensure_device_keypair(*, device_label=None):
    path = _path("license_device_key.json")
    with _FILES:
        if not path.exists():
            key = Ed25519PrivateKey.generate()
            pub = key.public_key().public_bytes_raw()
            obj = dict(schema=2, alg="Ed25519", device_id=hashlib.sha256(pub).hexdigest(),
                       device_pub_b64=_b64(pub), device_seed_b64=_b64(key.private_bytes_raw()),
                       device_label=device_label or "NAS-cloudautostrm", created_at=_iso(datetime.now(timezone.utc)))
            try:
                _atomic(path, _encode(obj), create=True)
            except FileExistsError:
                logger.debug("Another worker initialized the license device")
        try:
            kp = json.loads(_raw(path))
            _private(kp)
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise bad_request("LICENSE_ACTIVATE_FAILED", "设备密钥损坏，请恢复备份或重新绑定设备") from exc
        if device_label and device_label.strip() != kp.get("device_label"):
            kp["device_label"] = device_label.strip()[:96]
            _atomic(path, _encode(kp))
        return kp


def pop_headers(kp, method, path, body):
    ts, nonce = str(int(time.time())), secrets.token_hex(16)
    message = "\n".join(("cas-pop-v2", method, path, ts, nonce, hashlib.sha256(body).hexdigest()))
    return {"X-CAS-Device-Pub": kp["device_pub_b64"], "X-CAS-Pop-Ts": ts, "X-CAS-Pop-Nonce": nonce,
            "X-CAS-Pop-Sig": _b64(_private(kp).sign(message.encode())), "Content-Type": "application/json"}


def _read_config(server_url):
    with session_scope(auto_commit=False) as db:
        return get_effective_license_server_url(db, server_url), _get_sys_cfg(db, _SYS_CFG_RULES_META) or {}


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("重复字段")
    return value


class _Unavailable(ApiError):
    """Only connection failures and server outages are eligible for failover."""


def _validate_url(base, path=""):
    if not base:
        raise bad_request("LICENSE_SERVER_UNCONFIGURED", "请填写授权服务地址或使用离线证书")
    url = base + path
    try:
        parsed = urlsplit(base)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.port == 0 or re.search(r"[\s\\?#\x00-\x1f\x7f]", base)):
            raise ValueError("URL")
        validate_outbound_url(url, allow_private_networks=False, allow_loopback=False)
    except (ValueError, OSError) as exc:
        if isinstance(exc, OSError) or isinstance(exc.__cause__, OSError):
            raise _Unavailable("LICENSE_ACTIVATE_FAILED", "暂时无法连接授权服务") from exc
        raise bad_request("LICENSE_ACTIVATE_FAILED", "请填写有效的 HTTPS 授权服务地址") from exc
    return url


def _request(base, path, kp, fields=None, etag="", *, rules=False):
    url = _validate_url(base, path)
    method = "POST" if fields is not None else "GET"
    body = _encode(dict(fields, device_id=kp["device_id"])) if fields is not None else b""
    headers = pop_headers(kp, method, urlsplit(url).path, body) if fields is not None else {}
    if etag:
        headers["If-None-Match"] = etag
    try:
        proxy = normalize_account_proxy_url(os.getenv("CLOUDAUTOSTRM_LICENSE_PROXY_URL")) if rules else ""
        with httpx.Client(timeout=12, follow_redirects=False, trust_env=False, proxy=proxy or None) as client:
            with client.stream(method, url, content=body, headers=headers) as resp:
                if resp.status_code == 304 and fields is None:
                    return None, etag
                if resp.status_code == 409 and path == "/v1/activate":
                    raise ApiError("SEAT_LIMIT_REACHED", "设备席位已满，请选择需要解绑的旧设备", 409)
                if resp.status_code == 409 and path in {"/v1/swap", "/v1/self-unbind", "/v1/takeover"}:
                    raise ApiError("SWAP_CONFLICT", "换机或接管席位状态已变化，请刷新已绑设备后重试", 409)
                if resp.status_code != 200:
                    if rules:
                        raise ApiError("RULES_BUNDLE_INVALID", "规则服务暂时不可用", resp.status_code)
                    if 500 <= resp.status_code < 600:
                        raise _Unavailable("LICENSE_ACTIVATE_FAILED", "授权服务暂时不可用")
                    raise ApiError("LICENSE_ACTIVATE_FAILED", "授权服务未接受请求，请检查授权信息",
                                   429 if resp.status_code == 429 else 400)
                buf = bytearray()
                for chunk in resp.iter_bytes(chunk_size=8192):
                    buf.extend(chunk)
                    if rules and len(buf) > 16384:
                        raise bad_request("RULES_BUNDLE_INVALID", "规则包超过大小限制")
                    if len(buf) > 65536:
                        raise ValueError("授权响应过大")
                if rules:
                    return bytes(buf), resp.headers.get("etag", "")[:256]
                data = json.loads(buf.decode(), object_pairs_hook=_unique)
                if not isinstance(data, dict):
                    raise ValueError("授权响应格式无效")
                if "payload_b64" in data and len(buf) > 16384:
                    raise ValueError("授权响应过大")
                return data, resp.headers.get("etag", "")[:256]
    except (httpx.TransportError, OSError) as exc:
        raise _Unavailable("LICENSE_ACTIVATE_FAILED", "暂时无法连接授权服务") from exc
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError, ImportError) as exc:
        raise bad_request("LICENSE_ACTIVATE_FAILED", "无法获取有效授权响应，请检查服务地址与网络") from exc


_ENDPOINTS_LOCK = threading.Lock()


def _cached_endpoints():
    # Only signed bytes establish a rollback floor. Do not trust a parsed DB URL,
    # or discard the floor just because yesterday's host no longer resolves.
    with session_scope(auto_commit=False) as db:
        record = _get_sys_cfg(db, _SYS_CFG_ENDPOINTS) or {}
    raw = record.get("envelope")
    previous = _verify(raw, "cas-endpoints-v2") if isinstance(raw, str) else None
    try:
        local = _verify(_raw(_path("endpoints.signed.json")), "cas-endpoints-v2")
    except (OSError, ValueError) as exc:
        logger.debug("Cannot read endpoint file (%s)", type(exc).__name__)
        local = None
    if local and (not previous or _newer_endpoints(local, previous)):
        return local
    return previous


def _newer_endpoints(candidate, previous):
    if _utc(candidate["updated_at"]) <= _utc(previous["updated_at"]):
        return False
    # Both dotted releases and date/sequence labels may be used by the owner.
    def version(label):
        return tuple((0, int(s)) if s.isdecimal() else (1, s)
                     for s in re.split(r"([0-9]+)", label.removeprefix("v")))

    return version(candidate["version"]) >= version(previous["version"])


def _endpoint_urls(payload):
    return [_validate_url(url).rstrip("/") for url in payload["license_server_urls"]]


def discover_license_server_urls(*, force: bool = False) -> list[str]:
    sources = _sources("CLOUDAUTOSTRM_ENDPOINTS_URL", DEFAULT_GITHUB_ENDPOINTS_URLS)
    if not sources or not bridge.hook():
        return []
    with _ENDPOINTS_LOCK:
        previous = _cached_endpoints()
        for source in sources:
            try:
                raw, _ = _fetch_rules(source, "", endpoints=True)
                payload = _verify(raw, "cas-endpoints-v2")
                if not payload or (previous and payload != previous and not _newer_endpoints(payload, previous)):
                    continue
                if force and payload == previous:
                    # An unchanged CDN copy may be lagging the origin during migration.
                    continue
                urls = _endpoint_urls(payload)
                _atomic(_path("endpoints.signed.json"), raw)
                with session_scope() as db:
                    _put_sys_cfg(db, _SYS_CFG_ENDPOINTS, dict(payload, envelope=raw.decode("utf-8")))
                return urls
            except (ApiError, CircuitOpenError, OSError, httpx.HTTPError, ValueError) as exc:
                logger.debug("Endpoint discovery deferred (%s)", type(exc).__name__)
        if previous:
            try:
                return _endpoint_urls(previous)
            except (ApiError, ValueError) as exc:
                logger.info("Cached license addresses unavailable (%s)", type(exc).__name__)
        return []


def _license_request(base, server_url, path, kp, fields):
    try:
        data, _ = _request(base, path, kp, fields)
    except (ApiError, httpx.TransportError, OSError) as exc:
        if isinstance(exc, ApiError) and not isinstance(exc, _Unavailable) and not 500 <= exc.http_status < 600:
            raise
        if server_url or not _sources("CLOUDAUTOSTRM_ENDPOINTS_URL", DEFAULT_GITHUB_ENDPOINTS_URLS):
            raise
        urls = discover_license_server_urls(force=True)
        other = next((url for url in urls if url != base), None)
        if not other:
            raise
        data, _ = _request(other, path, kp, fields)
        base = other
    return data, base


def _license_base(server_url):
    """Return the selected address and the original setting for persistence after verification."""
    configured, _ = _read_config(server_url)
    if configured or server_url:
        return configured, configured
    return next(iter(discover_license_server_urls()), ""), configured


def _finish(action, actor, *, config=None, rules=None, notify=True):
    with session_scope(auto_commit=False) as db:
        if config is not None:
            if "masked_key" not in config:
                config = {**(_get_sys_cfg(db, _SYS_CFG_SERVER_URL) or {}), **config}
            _put_sys_cfg(db, _SYS_CFG_SERVER_URL, config)
        if rules is not None:
            _put_sys_cfg(db, _SYS_CFG_RULES_META, rules)
        if actor.get("actor_user_id") is not None:
            audit.write_audit_log(db, actor_user_id=actor["actor_user_id"], action="license." + action,
                                  target_type="license", target_id="", success=True, detail=action,
                                  ip=actor.get("client_ip", ""), user_agent=actor.get("user_agent", ""))
        db.commit()
    if notify:
        bridge.notify_dataplane_license_reloaded()


def _key(raw):
    key, ok = normalize_and_validate_license_key(raw)
    if not ok:
        raise bad_request("LICENSE_KEY_INVALID", "授权码格式无效，应为 CAS-PRO-XXXXX-XXXXX-XXXXX-XXXXX")
    return key


def _verify(raw, domain):
    api = bridge.hook()
    return api.verify_envelope(raw, domain) if api else None


def _checked(raw, domain, kp):
    obj = _verify(raw, domain)
    if not obj or obj["device_id"] != kp["device_id"]:
        raise bad_request("LICENSE_ACTIVATE_FAILED", "授权凭据无效或属于其他设备，请检查后重新激活")
    return obj


def _envelope(value):
    return value.encode() if isinstance(value, str) else _encode(value)


def invalidate_license_runtime_cache():
    bridge.invalidate()


def _anchor_timestamp(raw):
    if not raw:
        return 0
    try:
        doc = json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, RecursionError) as exc:
        logger.warning("授权时间锚点无法解析 (%s)", type(exc).__name__)
        return 0
    ts = doc.get("last_accepted_server_ts") if isinstance(doc, dict) else None
    return ts if type(ts) is int and 0 < ts <= 253402300799 else 0


def _reload(*, received=False):
    bridge.invalidate()
    result = bridge.status(refresh=True, received=received)
    accepted = result.get("last_accepted_server_ts")
    if type(accepted) is int and _anchor_timestamp(_raw(_path(_ANCHOR))) < accepted <= 253402300799:
        _atomic(_path(_ANCHOR), _encode({"last_accepted_server_ts": accepted}))


def _publish_evidence(changes, *, received=False):
    """Caller holds the evaluator lock. Roll back failed replacements, never trusted time or the ledger."""
    old = {name: _raw(_path(name)) for name in changes}
    if any(len(raw) > 16384 for raw in old.values()):
        raise ValueError("授权文件大小无效")
    written = []
    try:
        for name, raw in changes.items():
            if raw == old[name]:
                continue
            if raw is None:
                _path(name).unlink(missing_ok=True)
            else:
                _atomic(_path(name), raw)
            written.append(name)
        _reload(received=received)
    except Exception:
        bridge.invalidate()
        for name in reversed(written):
            if name == _ANCHOR:
                continue
            if old[name]:
                _atomic(_path(name), old[name])
            else:
                _path(name).unlink(missing_ok=True)
        raise


def _commit(kp, *, cert_raw=None, lease_raw=None, received=False):
    with _FILES:
        if ensure_device_keypair()["device_id"] != kp["device_id"]:
            raise bad_request("LICENSE_ACTIVATE_FAILED", "本机设备已变更，请重试")
        cert = _checked(cert_raw or _raw(license_cert_path()), "cas-cert-v2", kp)
        path = _path("license_lease.json")
        prior = _verify(_raw(path), "cas-lease-v2")
        same = prior and prior["cert_id"] == cert["cert_id"]
        changes = {}
        if lease_raw is not None:
            lease = _checked(lease_raw, "cas-lease-v2", kp)
            if (lease["cert_id"] != cert["cert_id"] or lease["license_key_hash"] != cert["license_key_hash"]
                    or (same and (lease.get("seat_epoch", 1) < prior.get("seat_epoch", 1)
                                  or lease["lease_seq"] < prior["lease_seq"]
                                  or lease["lease_seq"] == prior["lease_seq"] and lease != prior))):
                raise bad_request("LICENSE_ACTIVATE_FAILED", "续租信息不匹配或已过期")
            changes[path.name] = lease_raw
        elif cert_raw is not None and not same:
            changes[path.name] = None
        if cert_raw is not None:
            changes["license.json"] = cert_raw
        _publish_evidence(changes, received=received)


def activate_license_key(*, license_key="", server_url=None, offline_cert_json=None, device_label=None, **actor):
    kp = ensure_device_keypair(device_label=device_label)
    config = None
    if offline_cert_json:
        _commit(kp, cert_raw=offline_cert_json.encode())
    else:
        key = _key(license_key)
        base, _ = _license_base(server_url)
        fields = dict(license_key=key, device_label=kp["device_label"], app_version=APP_VERSION)
        data, base = _license_request(base, server_url, "/v1/activate", kp, fields)
        raw = _envelope(data.get("cert", data.get("certificate", data)))
        lease = data.get("lease")
        if _checked(raw, "cas-cert-v2", kp)["license_key_hash"] != hashlib.sha256(key.encode()).hexdigest():
            raise bad_request("LICENSE_ACTIVATE_FAILED", "授权凭据与本次激活请求不匹配")
        _commit(kp, cert_raw=raw, lease_raw=_envelope(lease) if lease is not None else None, received=True)
        config = dict(url=base, masked_key=mask_license_key(key))
    _finish("activate", actor, config=config)
    return get_license_and_rules_status_short_session()


def heartbeat(*, server_url=None, **actor):
    kp = ensure_device_keypair()
    cert = _checked(_raw(license_cert_path()), "cas-cert-v2", kp)
    base, configured = _license_base(server_url)
    fields = dict(cert_id=cert["cert_id"], app_version=APP_VERSION)
    data, base = _license_request(base, server_url, "/v1/heartbeat", kp, fields)
    _commit(kp, lease_raw=_envelope(data.get("lease", data)), received=True)
    _finish("heartbeat", actor, config={"url": base} if base != configured else None)
    return get_license_and_rules_status_short_session()


def list_devices(*, license_key, server_url=None, **actor):
    kp = ensure_device_keypair()
    key = _key(license_key)
    base, _ = _license_base(server_url)
    data, _ = _license_request(base, server_url, "/v2/devices/list", kp, dict(license_key=key))
    _finish("devices", actor, notify=False)
    return data


def self_unbind(*, license_key, target_device_id, swap_tx_id=None, server_url=None, **actor):
    if not re.fullmatch("[a-f0-9]{64}", target_device_id):
        raise bad_request("LICENSE_ACTIVATE_FAILED", "请选择要解绑的设备")
    kp = ensure_device_keypair()
    key = _key(license_key)
    base, _ = _license_base(server_url)
    fields = dict(license_key=key, target_device_id=target_device_id)
    if swap_tx_id:
        fields["swap_tx_id"] = str(swap_tx_id).strip()
    data, _ = _license_request(base, server_url, "/v1/self-unbind", kp, fields)
    _finish("self_unbind", actor)
    return data


def swap_device(*, license_key, target_device_id, swap_tx_id=None, device_label=None, server_url=None, **actor):
    if not re.fullmatch("[a-f0-9]{64}", target_device_id):
        raise bad_request("LICENSE_ACTIVATE_FAILED", "请选择要替换的旧设备")
    kp = ensure_device_keypair(device_label=device_label)
    key = _key(license_key)
    base, _ = _license_base(server_url)
    tx_id = str(swap_tx_id or "").strip() or ("swap-" + secrets.token_hex(12))
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", tx_id):
        raise bad_request("LICENSE_ACTIVATE_FAILED", "换机凭据格式无效，请刷新后重试")
    fields = dict(
        license_key=key,
        target_device_id=target_device_id,
        swap_tx_id=tx_id,
        device_label=kp["device_label"],
        app_version=APP_VERSION,
        install_id=kp["device_id"],
    )
    data, base = _license_request(base, server_url, "/v1/swap", kp, fields)
    raw = _envelope(data.get("cert", data.get("certificate", data)))
    lease = data.get("lease")
    if _checked(raw, "cas-cert-v2", kp)["license_key_hash"] != hashlib.sha256(key.encode()).hexdigest():
        raise bad_request("LICENSE_ACTIVATE_FAILED", "换机授权凭据与请求不匹配")
    _commit(kp, cert_raw=raw, lease_raw=_envelope(lease) if lease is not None else None, received=True)
    _finish("swap", actor, config=dict(url=base, masked_key=mask_license_key(key)))
    status = get_license_and_rules_status_short_session()
    status["swap_tx_id"] = tx_id
    status["idempotent_replay"] = bool(data.get("idempotent_replay", False))
    status["remaining_swaps_24h"] = data.get("remaining_swaps_24h")
    return status


def recover_takeover(
    *,
    license_key: str,
    confirm_takeover: bool,
    recovery_tx_id: str,
    from_cert_id: str | None = None,
    expected_seat_epoch: int | None = None,
    device_label: str | None = None,
    server_url: str | None = None,
    **actor,
):
    """Explicit user-confirmed seat takeover for stale backups lacking current session credentials."""
    if not confirm_takeover:
        raise bad_request("LICENSE_ACTIVATE_FAILED", "接管席位需要显式确认（confirm_takeover=true），不会自动推进席位代际")
    tx_id = str(recovery_tx_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", tx_id):
        raise bad_request("LICENSE_ACTIVATE_FAILED", "接管事务编号格式无效")
    kp = ensure_device_keypair(device_label=device_label)
    key = _key(license_key)
    base, _ = _license_base(server_url)
    fields: dict[str, str] = {
        "license_key": key,
        "confirm_takeover": "true",
        "recovery_tx_id": tx_id,
        "device_label": kp["device_label"],
        "app_version": APP_VERSION,
        "install_id": kp["device_id"],
    }
    if from_cert_id:
        fields["from_cert_id"] = str(from_cert_id).strip()
    if expected_seat_epoch is not None and int(expected_seat_epoch) >= 1:
        fields["expected_seat_epoch"] = str(int(expected_seat_epoch))
    data, base = _license_request(base, server_url, "/v1/takeover", kp, fields)
    raw = _envelope(data.get("cert", data.get("certificate", data)))
    lease = data.get("lease")
    if _checked(raw, "cas-cert-v2", kp)["license_key_hash"] != hashlib.sha256(key.encode()).hexdigest():
        raise bad_request("LICENSE_ACTIVATE_FAILED", "接管签发凭据与请求不匹配")
    _commit(kp, cert_raw=raw, lease_raw=_envelope(lease) if lease is not None else None, received=True)
    _finish("takeover", actor, config=dict(url=base, masked_key=mask_license_key(key)))
    status = get_license_and_rules_status_short_session()
    status["recovery_tx_id"] = tx_id
    status["idempotent_replay"] = bool(data.get("idempotent_replay", False))
    status["remaining_swaps_24h"] = data.get("remaining_swaps_24h")
    return status


def deactivate_current_device(*, license_key=None, server_url=None, **actor):
    kp = ensure_device_keypair()
    base, _ = _license_base(server_url)
    initial = _raw(license_cert_path())
    initial_cert = None
    if initial:
        try:
            initial_cert = _checked(initial, "cas-cert-v2", kp)
        except (ApiError, ValueError):
            initial_cert = None
    remote = False
    new_seat_epoch = 0
    if base:
        if license_key:
            data, base = _license_request(base, server_url, "/v1/deactivate", kp, dict(license_key=_key(license_key)))
            remote = data.get("ok") is True
            if isinstance(data.get("seat_epoch"), int):
                new_seat_epoch = data["seat_epoch"]
        elif initial_cert and initial_cert.get("cert_id"):
            fields = dict(cert_id=initial_cert["cert_id"], app_version=APP_VERSION)
            data, base = _license_request(base, server_url, "/v1/deactivate", kp, fields)
            remote = data.get("ok") is True
            if isinstance(data.get("seat_epoch"), int):
                new_seat_epoch = data["seat_epoch"]
    with _FILES:
        if remote and initial_cert:
            api = bridge.hook()
            if api is not None and hasattr(api, "record_local_revocation"):
                api.record_local_revocation(
                    str(settings.resolved_app_data_dir),
                    initial_cert,
                    seat_epoch=new_seat_epoch,
                    reason="seat_unbound",
                )
        if _raw(license_cert_path()) == initial:
            license_cert_path().unlink(missing_ok=True)
            _path("license_lease.json").unlink(missing_ok=True)
            _reload()
    _finish("deactivate", actor, config={"url": base, "masked_key": ""})
    return dict(get_license_and_rules_status_short_session(), remote_unbound=remote)


def get_effective_policy_cached(db=None):
    return bridge.status()["effective_policy"]


def compare_semver_numeric(a, b):
    return bridge.hook().compare_semver_numeric(a, b)


@dataclass(frozen=True, slots=True)
class _RulesState:
    bundle: dict[str, Any]
    compiled: CompiledCommunityRules
    source: str
    checked: str | None = None
    engine: Any = None
    legacy_file: tuple[Path, int, int] | None = None
    published_at: datetime | None = None


_RULES_LOCK = threading.RLock()
_rules_cache: tuple[tuple[str, int], _RulesState] | None = None


@lru_cache(maxsize=1)
def _builtin_rules():
    return _RulesState(BUILTIN_RULES_BUNDLE, compile_community_rules(BUILTIN_RULES_BUNDLE), "builtin")


def _checked_rules(raw, source, previous=None):
    try:
        bundle = _verify(raw, "cas-rules-v2")
        # The verifier caps the envelope at 16 KiB. Our decoded payload cap is 9,000 bytes.
        if not bundle or len(json.loads(raw)["payload_b64"]) > 4 * (9000 // 3):
            raise ValueError("Invalid signed payload")
        compiled = compile_community_rules(bundle, previous)
        stamp = bundle.get("updated_at") or bundle.get("issued_at")
        published_at = _utc(stamp) if stamp else None
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError) as exc:
        raise bad_request("RULES_BUNDLE_INVALID", "规则包签名或内容无效，已保留当前规则") from exc
    return _RulesState(bundle, compiled, source, _iso(datetime.now(timezone.utc)), bridge.module("identify"),
                       published_at=published_at)


def _local_rules(previous=None):
    path = rules_bundle_path()
    if not path.exists():
        path = path.with_name("rules_bundle.json")  # Existing v2 installations.
    if not path.exists():
        return replace(_builtin_rules(), checked=_iso(datetime.now(timezone.utc)))
    try:
        state = _checked_rules(_raw(path), "local_cached", previous)
        # Older token-only files may be edited in place by the legacy updater.
        if not any(k in state.bundle for k in ("anime_subgroups", "pt_release_groups", "anime_identify_rules")):
            stat = path.stat()
            state = replace(state, legacy_file=(path, stat.st_size, stat.st_mtime_ns))
        return state
    except (ValueError, OSError) as exc:
        raise bad_request("RULES_BUNDLE_INVALID", "无法读取本地签名规则包") from exc


def _rules_key():
    tuf_gen = get_tuf_rules_manager().current_generation_info()["rules_generation"]
    return settings.app_data_dir, bridge.generation(), tuf_gen


def _tuf_active_rules_state() -> _RulesState | None:
    mgr = get_tuf_rules_manager()
    st = mgr.load_state()
    if str(st.get("active_version") or "0.0.0") == "0.0.0":
        return None
    bundle = mgr.active_bundle()
    community_view = {k: v for k, v in bundle.items() if k not in ("regex_rules", "category_suggestions")}
    community_view.setdefault("extra_audio_noise_tokens", [])
    community_view.setdefault("extra_title_prefixes", [])
    try:
        compiled = compile_community_rules(community_view)
        stamp = bundle.get("updated_at") or bundle.get("issued_at")
        published_at = _utc(stamp) if stamp else None
    except (ValueError, TypeError, KeyError) as exc:
        logger.warning("Ignoring invalid TUF active bundle: %s", exc)
        return None
    return _RulesState(bundle, compiled, "tuf_active", _iso(datetime.now(timezone.utc)), bridge.module("identify"),
                       published_at=published_at)


def active_community_rules() -> _RulesState:
    """Cold load once per license + TUF rules generation. The native capability expires in memory."""
    global _rules_cache
    cached = _rules_cache
    if cached is None or cached[0] != _rules_key():
        with _RULES_LOCK:
            cached = _rules_cache
            key = _rules_key()
            if cached is None or cached[0] != key:
                state = _tuf_active_rules_state() or _builtin_rules()
                if state.source == "builtin" and get_effective_policy_cached()["allow_rules_hot_update"]:
                    try:
                        state = _local_rules()
                    except ApiError as exc:
                        logger.warning("Ignoring invalid local rules (%s)", exc.code)
                cached = _rules_cache = (key, state)
    state = cached[1]
    if state.source not in ("builtin", "tuf_active") and not (state.engine and state.engine.rules_available()):
        return _builtin_rules()
    return state


def get_active_rules_bundle():
    state = active_community_rules()
    source = "builtin_fallback" if state.source == "builtin" else "signed_hot_update"
    return {"source": source, "bundle": deepcopy(state.bundle)}


def get_active_rules_tokens_fast():
    state = active_community_rules()
    if state.source == "builtin":
        return frozenset(), ()
    if state.legacy_file:
        path, size, modified = state.legacy_file
        try:
            stat = path.stat()
        except OSError as exc:
            logger.debug("Legacy rules unavailable (%s)", type(exc).__name__)
            return frozenset(), ()
        if (stat.st_size, stat.st_mtime_ns) != (size, modified):
            return frozenset(), ()
    return state.engine.active_rules_tokens()


def _rules_status(state):
    bundle = state.bundle
    names = ("anime_subgroups", "pt_release_groups", "anime_identify_rules")
    counts = {key: len(bundle.get(key, ())) for key in names}
    counts["drive_risk_hints"] = len(bundle.get("drive_risk_hints") or {})
    counts.update(noise_tokens=len(bundle.get("extra_audio_noise_tokens", ())),
                  title_prefixes=len(bundle.get("extra_title_prefixes", ())))
    samples = dict.fromkeys(rule["canonical_title"] for rule in bundle.get("anime_identify_rules", ()))
    tuf_mgr = get_tuf_rules_manager()
    tuf_gen = tuf_mgr.current_generation_info()
    tuf_st = tuf_mgr.load_state()
    return dict(version=state.compiled.version, updated_at=bundle.get("updated_at") or bundle.get("issued_at"),
                source=state.source, signature_verified=state.source != "builtin", last_checked_at=state.checked,
                counts=counts, sample_titles=list(samples)[:6],
                rules_generation=tuf_gen["rules_generation"], rules_version=tuf_gen["rules_version"],
                rules_fingerprint=tuf_gen["rules_fingerprint"], max_accepted_version=tuf_gen["max_accepted_version"],
                last_warning=str(tuf_st.get("last_warning") or ""))


def get_rules_bundle_status():
    return _rules_status(active_community_rules())


def get_tuf_rules_status() -> dict[str, Any]:
    mgr = get_tuf_rules_manager()
    st = mgr.load_state()
    gen = mgr.current_generation_info()
    return {
        **gen,
        "last_healthy_version": st.get("last_healthy_version", "0.0.0"),
        "bad_bundles_count": len(st.get("bad_bundles") or {}),
        "manual_rules_count": len(mgr.load_manual_rules()),
        "last_warning": str(st.get("last_warning") or ""),
    }


def shadow_dry_run_rules_bundle(*, signed_package: dict[str, Any], sample_inputs: list[str] | None = None) -> dict[str, Any]:
    mgr = get_tuf_rules_manager()
    return mgr.shadow_dry_run(signed_package, list(sample_inputs or []))


def rollback_rules_bundle(**actor) -> dict[str, Any]:
    global _rules_cache
    mgr = get_tuf_rules_manager()
    res = mgr.rollback_to_last_healthy()
    with _RULES_LOCK:
        _rules_cache = None
    _finish("rules_bundle.rollback", actor, notify=False)
    return {**res, **get_rules_bundle_status()}


def save_manual_rules_override(rule: dict[str, Any], **actor) -> dict[str, Any]:
    global _rules_cache
    mgr = get_tuf_rules_manager()
    saved = mgr.save_manual_rule(rule)
    with _RULES_LOCK:
        _rules_cache = None
    _finish("rules_bundle.manual_rule", actor, notify=False)
    return {"ok": True, "rule": saved, **mgr.current_generation_info()}


def _rules_version_key(version: str) -> tuple[int, int, int, int] | None:
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-._a-zA-Z]*(\d+))?$", str(version or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4) or 0))


def _rules_update_guard(current, candidate):
    if current.source == "builtin" or candidate.source == "builtin":
        return None
    if candidate.compiled.version == current.compiled.version:
        return dict(_rules_status(current), ok=True, updated=False, not_modified=True, message="规则版本未变化")
    old_ver = _rules_version_key(current.compiled.version)
    new_ver = _rules_version_key(candidate.compiled.version)
    version_older = old_ver is not None and new_ver is not None and new_ver < old_ver
    if current.published_at is not None:
        if candidate.published_at is None:
            return dict(_rules_status(current), ok=False, updated=False, not_modified=False,
                        message="规则包缺少更新时间，已保留当前规则")
        older = version_older or candidate.published_at < current.published_at
    else:
        older = version_older
    if older:
        return dict(_rules_status(current), ok=False, updated=False, not_modified=False,
                    message="规则包版本较旧，已保留当前规则")
    return None


def _fetch_rules(base, path, etag="", *, endpoints=False):
    # One unhealthy mirror must not open the circuit of the others.
    source = "license_endpoints" if endpoints else "license_rules"
    return outbound_probe_coordinator.execute(
        domain="license", source_key=source + ":" + hashlib.sha256(_encode([base, path])).hexdigest()[:24],
        fn=lambda: _request(base, path, None, etag=etag, rules=True),
        request_key=hashlib.sha256(_encode([source, base, path, etag])).hexdigest(),
    )


def _rules_sources(base, server_url, rules_url, legacy):
    if legacy:
        return [(base, "/v1/rules-bundle.json")] if base else []
    if rules_url is not None:
        return [(rules_url, "")]
    if server_url and server_url.lower().endswith(".json"):
        return [(server_url, "")]
    urls = () if server_url else _sources("CLOUDAUTOSTRM_RULES_BUNDLE_URL", DEFAULT_GITHUB_RULES_URLS)
    sources = [(url, "") for url in urls]
    if base:
        sources.append((base, "/v1/rules/latest?schema=2"))
    return sources


def _download_rules(base, path, meta, current, force):
    endpoint_key = hashlib.sha256(_encode([base, path])).hexdigest()
    etag = ""
    if (not force and current.source != "builtin" and endpoint_key == meta.get("endpoint_key")
            and current.compiled.payload_hash == meta.get("payload_hash")):
        etag = meta.get("etag", "")
    try:
        raw, tag = _fetch_rules(base, path, etag)
    except ApiError as exc:
        if exc.http_status == 404 and path == "/v1/rules/latest?schema=2":
            return _download_rules(base, "/v1/rules-bundle.json", meta, current, force)
        raise
    return raw, tag, endpoint_key, base + path


def _try_parse_tuf_package(raw: bytes | None, signed_package: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if isinstance(signed_package, dict):
        return signed_package
    if not raw:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        logger.debug("Ignoring non-TUF JSON payload: %s", type(exc).__name__)
        return None
    if isinstance(parsed, dict) and "manifest_envelope" in parsed and "content_b64" in parsed:
        return parsed
    return None


def refresh_rules_bundle(*, signed_envelope=None, signed_package=None, server_url=None, rules_url=None, force=False, legacy=False, **actor):
    global _rules_cache
    # P0-4: Route TUF-signed rules packages directly through RulesBundleTUFManager 4-gate state machine.
    tuf_pkg = _try_parse_tuf_package(
        signed_envelope.encode("utf-8") if isinstance(signed_envelope, str) else None,
        signed_package=signed_package,
    )
    if tuf_pkg is not None:
        mgr = get_tuf_rules_manager()
        res = mgr.apply_signed_bundle(tuf_pkg)
        with _RULES_LOCK:
            _rules_cache = None
        if res.get("ok") and res.get("updated"):
            _finish("rules_bundle.refresh_tuf", actor, notify=False)
        return {**_rules_status(active_community_rules()), **res}

    current = active_community_rules()
    info = dict(_rules_status(current), ok=True, updated=False, not_modified=False)
    raw = None
    if signed_envelope is not None:
        try:
            raw = signed_envelope.encode("utf-8")
        except (UnicodeError, AttributeError) as exc:
            raise bad_request("RULES_BUNDLE_INVALID", "规则包格式无效") from exc
        candidate = _checked_rules(raw, "local_cached", current.compiled)
    if not get_effective_policy_cached()["allow_rules_hot_update"]:
        return dict(info, gated_by_policy=True, message="当前授权使用内置规则")
    etag = endpoint_key = source_url = ""
    if raw is None:
        base, meta = _read_config(server_url)
        sources = _rules_sources(base, server_url, rules_url, legacy)
        if not sources:
            with _RULES_LOCK:
                current = active_community_rules()
                state = _local_rules(current.compiled)
                skipped = _rules_update_guard(current, state)
                if skipped:
                    return dict(skipped, offline_fallback=True)
                _rules_cache = (_rules_key(), state)
            return dict(info, **_rules_status(state), offline_fallback=True, message="未配置授权服务，已检查本地规则")
        explicit = legacy or bool(server_url) or rules_url is not None
        for base, path in sources:
            try:
                if explicit:
                    # Reject unsafe caller-supplied addresses before probing or joining an in-flight request.
                    _validate_url(base)
                raw, etag, endpoint_key, source_url = _download_rules(base, path, meta, current, force)
                if raw is None:
                    with _RULES_LOCK:
                        state = replace(active_community_rules(), checked=_iso(datetime.now(timezone.utc)))
                        _rules_cache = (_rules_key(), state)
                    return dict(_rules_status(state), ok=True, updated=False, not_modified=True)
                remote_tuf = _try_parse_tuf_package(raw)
                if remote_tuf is not None:
                    mgr = get_tuf_rules_manager()
                    res = mgr.apply_signed_bundle(remote_tuf)
                    with _RULES_LOCK:
                        _rules_cache = None
                    if res.get("ok") and res.get("updated"):
                        _finish("rules_bundle.refresh_tuf", actor, notify=False)
                    return {**_rules_status(active_community_rules()), **res}
                candidate = _checked_rules(raw, "remote_signed", current.compiled)
                skipped = _rules_update_guard(current, candidate)
                if skipped and not skipped["ok"] and not explicit:
                    continue
                break
            except (ApiError, CircuitOpenError, OSError, httpx.HTTPError) as exc:
                if (explicit and isinstance(exc, ApiError) and exc.code == "RULES_BUNDLE_INVALID"
                        and exc.http_status == 400):
                    raise
                logger.info("Rules refresh deferred (%s)", type(exc).__name__)
        else:
            get_tuf_rules_manager().record_poll_warning("rules_poll_unavailable")
            return dict(info, ok=False, offline_fallback=True, message="暂时无法获取新规则，继续使用当前规则")
    with _RULES_LOCK:
        if not candidate.engine or not candidate.engine.rules_available():
            return dict(info, gated_by_policy=True)
        # A different refresh may have completed during download or verification.
        active = active_community_rules()
        skipped = _rules_update_guard(active, candidate)
        metadata = dict(source_url=source_url, etag=etag, updated_at=candidate.checked,
                        endpoint_key=endpoint_key, payload_hash=candidate.compiled.payload_hash)
        if skipped:
            # A mirror can serve identical content with a different ETag. Never
            # associate the new tag with a different payload of the same version.
            if source_url and candidate.compiled.payload_hash == active.compiled.payload_hash:
                _finish("rules_bundle.refresh", actor, notify=False, rules=metadata)
                _rules_cache = (_rules_key(), replace(active, checked=candidate.checked))
                skipped["last_checked_at"] = candidate.checked
            return skipped
        try:
            _atomic(rules_bundle_path(), raw)
        except OSError as exc:
            raise bad_request("RULES_BUNDLE_INVALID", "规则包无法保存，已保留当前规则") from exc
        _rules_cache = (_rules_key(), candidate)
        _finish("rules_bundle.refresh", actor, notify=False, rules=metadata)
    try:
        from app.db.session import engine
        from app.services import core_client, playback_sync
        from app.services.routing_v2 import policy_store

        if playback_sync.dataplane_configured():
            # A confirmed ACK or a subsequent live read replaces this pending state.
            policy_store.observe_digest(engine, "")
        core_client.invalidate_local_routing_policy_cache()
        core_client.push_runtime_snapshot_best_effort()
    except Exception as exc:
        logger.debug("Rules applied, routing refresh unavailable (%s)", type(exc).__name__)
    return dict(_rules_status(candidate), ok=True, updated=True, not_modified=False)


def fetch_and_apply_rules_bundle(*, server_url=None, force=False, **actor):
    """Retain the original service endpoint for existing callers."""
    return refresh_rules_bundle(server_url=server_url, force=force, legacy=True, **actor)


def _status_info():
    try:
        kp = ensure_device_keypair()
    except (ApiError, OSError) as exc:
        logger.warning("License identity unavailable (%s)", type(exc).__name__)
        kp = {}
    st = bridge.status(refresh=True)
    cur = get_active_rules_bundle()
    st.update(device_id=kp.get("device_id", ""), device_label=kp.get("device_label", ""),
              rules_bundle=dict(source=cur["source"], version=cur["bundle"]["version"],
                                extra_audio_noise_count=len(cur["bundle"].get("extra_audio_noise_tokens", []))))
    st.setdefault("app_version", APP_VERSION)
    return st


def _metadata(db, st):
    srv = _get_sys_cfg(db, _SYS_CFG_SERVER_URL) or {}
    meta = _get_sys_cfg(db, _SYS_CFG_RULES_META) or {}
    st.update(masked_key=srv.get("masked_key", ""), server_url=get_effective_license_server_url(db))
    st["rules_bundle"].update(etag=meta.get("etag", ""), updated_at=meta.get("updated_at"))
    return st


def get_license_and_rules_status_short_session():
    st = _status_info()
    with session_scope(auto_commit=False) as db:
        return _metadata(db, st)


def get_license_and_rules_status(db):
    return _metadata(db, _status_info())


def _utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _legacy_record():
    with session_scope(auto_commit=False) as db:
        record = _get_sys_cfg(db, _LEGACY)
        if record:
            return record
        dates = [db.scalar(select(func.min(model.created_at))) for model in (User, DriveAccount, Task)]
    earliest = min((_utc(v) for v in dates if v), default=None)
    if not earliest or earliest >= LEGACY_ELIGIBILITY_CUTOFF_UTC:
        return None
    identity = _iso(earliest) + "|" + (_iso(_utc(dates[0])) if dates[0] else "")
    start = datetime.now(timezone.utc)
    until = min(start + timedelta(days=60), OFFLINE_LEGACY_CEILING_UTC)
    return dict(installation_id=hashlib.sha256(identity.encode()).hexdigest(),
                earliest=_iso(earliest), started_at=_iso(start), entitlement_until=_iso(until))


def ensure_offline_legacy_grace() -> bool:
    """Zero-network Wave 1 initializer: write offline 60-day transition receipt immediately on legacy DB boot."""
    offline_path = _path("license_legacy_offline.json")
    if (
        license_cert_path().exists()
        or _path("license_legacy_entitlement.json").exists()
        or offline_path.exists()
        or not bridge.hook()
    ):
        return False
    record = _legacy_record()
    if not record or not record.get("earliest"):
        return False
    kp = ensure_device_keypair()
    message = "\n".join(("license_legacy_grace_v2", kp["device_id"], record["installation_id"],
                         record["earliest"], record["started_at"], record["entitlement_until"])).encode()
    row = dict(record, device_id=kp["device_id"], proof=_b64(_private(kp).sign(message)))
    _atomic(offline_path, _encode(row))
    _reload()
    with session_scope() as db:
        _put_sys_cfg(db, _LEGACY, record)
    bridge.notify_dataplane_license_reloaded()
    return True


def claim_legacy(*, server_url=None):
    target = _path("license_legacy_entitlement.json")
    if license_cert_path().exists() or target.exists() or not bridge.hook():
        return
    record = _legacy_record()
    if not record:
        return
    kp = ensure_device_keypair()
    base, _ = _license_base(server_url)
    if base:
        try:
            fields = dict(installation_id=record["installation_id"], app_version=APP_VERSION)
            data, _ = _license_request(base, server_url, "/v2/legacy-claim", kp, fields)
            raw = _envelope(data.get("entitlement", data))
            payload = _checked(raw, "cas-legacy-v2", kp)
            if payload["installation_id"] != record["installation_id"]:
                raise ValueError("迁移凭据不匹配")
            _atomic(target, raw)
            record["entitlement_until"] = payload["entitlement_until"]
        except (ApiError, ValueError, httpx.HTTPError) as exc:
            logger.info("Legacy claim deferred (%s)", type(exc).__name__)
    if not target.exists():
        if not record.get("earliest"):
            return
        message = "\n".join(("license_legacy_grace_v2", kp["device_id"], record["installation_id"],
                             record["earliest"], record["started_at"], record["entitlement_until"])).encode()
        row = dict(record, device_id=kp["device_id"], proof=_b64(_private(kp).sign(message)))
        _atomic(_path("license_legacy_offline.json"), _encode(row))
    else:
        _path("license_legacy_offline.json").unlink(missing_ok=True)
    _reload()
    with session_scope() as db:
        _put_sys_cfg(db, _LEGACY, record)
    bridge.notify_dataplane_license_reloaded()


def periodic_rules_refresh() -> None:
    try:
        if not get_effective_policy_cached().get("allow_rules_hot_update"):
            return
        result = refresh_rules_bundle(force=False)
        logger.debug("Daily rules refresh ok=%s updated=%s", result.get("ok"), result.get("updated"))
    except Exception as exc:
        get_tuf_rules_manager().record_poll_warning(f"periodic_poll_error:{type(exc).__name__}")
        logger.info("Daily rules refresh deferred (%s)", type(exc).__name__)


def periodic_heartbeat():
    try:
        if license_cert_path().exists():
            heartbeat()
        else:
            claim_legacy()
    except Exception as exc:
        logger.info("License sync deferred (%s)", type(exc).__name__)


def backup_files():
    with _FILES:
        return {name: _raw(_path(name)) for name in LICENSE_FILES if _path(name).is_file()}


def _restore_plan(files):
    changes = dict(files)
    if _ANCHOR in files:
        existing = _anchor_timestamp(_raw(_path(_ANCHOR)))
        incoming = _anchor_timestamp(files[_ANCHOR])
        if not existing and not incoming:
            raise ValueError("授权时间锚点无效")
        changes[_ANCHOR] = _encode({"last_accepted_server_ts": max(existing, incoming)})

    device = "license_device_key.json"
    local = _raw(_path(device))
    if device in files:
        kp = json.loads(files[device], object_pairs_hook=_unique)
        _private(kp)
        if local and json.loads(local, object_pairs_hook=_unique).get("device_id") != kp["device_id"]:
            # A fresh key may have been generated after loss of the original one.
            # Rebind only to the device in the installed signed cert (or an empty installation).
            installed = _raw(license_cert_path())
            current = _verify(installed, "cas-cert-v2") if installed else None
            if (installed or _path("license_state_ledger.json").exists()) and (
                    not current or current["device_id"] != kp["device_id"] or "license.json" not in files):
                raise ValueError("备份属于其他设备，请重新激活")
    elif local:
        kp = json.loads(local, object_pairs_hook=_unique)
        _private(kp)
    else:
        kp = None

    evidence = ("license.json", "license_lease.json")
    if not files.keys().isdisjoint(evidence) and any(files[k] != _raw(_path(k)) for k in (*evidence, device) if k in files):
        cert_raw = files.get("license.json") or _raw(license_cert_path())
        cert = _verify(cert_raw, "cas-cert-v2")
        if not kp or not cert or cert["device_id"] != kp["device_id"]:
            raise ValueError("备份授权证书无效或不属于本机")
        live = _raw(_path("license_lease.json"))
        lease_raw = files.get("license_lease.json", live)
        if lease_raw:
            lease = _verify(lease_raw, "cas-lease-v2")
            if not lease or any(lease[k] != cert[k] for k in ("device_id", "cert_id", "license_key_hash")):
                raise ValueError("备份租约与授权证书不一致")
            if live and live != lease_raw:
                # Reconcile signed live evidence before replacing it, even on first load.
                bridge.status(refresh=True)
    if "license_legacy_entitlement.json" in files:
        legacy = _verify(files["license_legacy_entitlement.json"], "cas-legacy-v2")
        if not kp or not legacy or legacy["device_id"] != kp["device_id"]:
            raise ValueError("旧版授权凭据无效")
    if "license_legacy_offline.json" in files:
        receipt = json.loads(files["license_legacy_offline.json"], object_pairs_hook=_unique)
        if not kp or not isinstance(receipt, dict) or receipt.get("device_id") != kp["device_id"]:
            raise ValueError("旧版离线凭据无效")
        if prior := _raw(_path("license_legacy_offline.json")):
            changes["license_legacy_offline.json"] = prior
    return changes


def restore_files(payloads):
    files = {name: payloads[name] for name in LICENSE_FILES if name in payloads}
    if not files:
        return []
    if any(not isinstance(raw, bytes) or not 0 < len(raw) <= 16384 for raw in files.values()):
        raise ValueError("授权文件大小无效")
    with _FILES:
        _publish_evidence(_restore_plan(files))
    bridge.notify_dataplane_license_reloaded()
    return list(files)
