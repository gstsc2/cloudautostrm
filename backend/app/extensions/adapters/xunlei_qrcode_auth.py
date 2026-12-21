"""迅雷扫码只使用官方服务发布的 OAuth 设备授权地址（RFC 8414、8628）。"""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

import requests

from app.core.net_safety import normalize_account_proxy_url, safe_http_request_bounded, scrub_sensitive_text

_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
_MANUAL = (
    "迅雷扫码暂不可用或需要安全验证。请在本人浏览器打开 https://pan.xunlei.com，"
    "完成官方登录和验证后，将本人账号的 refresh_token 填入手动登录表单。"
)
_WAITING = "请使用手机迅雷扫码，并在官方页面核对授权信息"
_EXPIRED = "迅雷二维码已过期或已取消，请重新扫码"


def _result(status: str, message: str, **fields: Any) -> dict:
    return {"success": True, "data": {"status": status, "message": scrub_sensitive_text(message), **fields}}


def _stop(meta: dict) -> dict:
    # 标准路由仅自动删除过期和成功的会话。保留终态以阻止客户端重复轮询上游。
    meta.clear()
    meta["status"] = "VERIFICATION_REQUIRED"
    return _result("VERIFICATION_REQUIRED", _MANUAL, _session_meta=meta)


def _field(payload: dict, name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not re.fullmatch(r"[\x21-\x7e]{1,8192}", value):
        raise ValueError("授权字段缺失或格式无效")
    return value


def _endpoint(url: str) -> str:
    from app.extensions.adapters.xunlei_adapter import AUTH_BASE

    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc != urlsplit(AUTH_BASE).netloc
            or parts.query or parts.fragment or "\\" in url):
        raise ValueError("授权接口地址无效")
    return url


def _challenge(payload: dict) -> bool:
    # 元数据中的 code_challenge_methods_supported 描述 PKCE 能力，不是验证请求。
    for key, value in payload.items():
        key = key.lower()
        if key == "code_challenge_methods_supported":
            continue
        if re.search(r"captcha|challenge|verify|verification_required|risk|security_check|proof_of_work", key):
            return True
        if isinstance(value, dict) and _challenge(value):
            return True
        if isinstance(value, list) and any(isinstance(v, dict) and _challenge(v) for v in value):
            return True
        if key in {"error", "error_description", "message", "msg", "status", "error_code", "code"}:
            if re.search(r"captcha|challenge|verif|risk|security|人机|验证|风控|安全检查|滑块", str(value), re.I):
                return True
    return False


def _check_response(response: requests.Response, **_kwargs: Any) -> None:
    if response.status_code != 200:
        response.close()
        raise ValueError("迅雷授权接口未接受请求")


def _request(url: str, meta: dict, form: dict | None = None) -> dict:
    from app.extensions.adapters.xunlei_adapter import XUNLEI_HEADERS

    headers = {**XUNLEI_HEADERS, "Accept": "application/json", "x-device-id": meta["device_id"]}
    headers["Content-Type"] = "application/x-www-form-urlencoded"
    proxy = meta["proxy_url"]
    with requests.Session() as session:
        session.trust_env = False
        response, raw = safe_http_request_bounded(
            session, "POST" if form else "GET", _endpoint(url), headers=headers, data=form,
            proxies={"http": proxy, "https": proxy} if proxy else {},
            allow_private_networks=False, allow_loopback=False, resolve_dns=True,
            allow_redirects=False, max_redirects=0, verify=True, timeout=(5, 12),
            max_bytes=128 * 1024, hooks={"response": _check_response},
        )
    payload = json.loads(raw)
    if (response.status_code != 200 or not isinstance(payload, dict) or _challenge(payload)
            or payload.get("code") not in (None, "", 0, "0", 200, "200")
            or payload.get("error_code") not in (None, "", 0, "0") or payload.get("success") is False):
        raise ValueError("迅雷授权需要用户处理")
    return payload


def _qr_url(payload: dict) -> str:
    url = _field(payload, "verification_uri_complete")
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (parts.scheme != "https" or parts.username is not None or parts.port not in (None, 443)
            or "\\" in url or not (host == "xunlei.com" or host.endswith(".xunlei.com"))):
        raise ValueError("迅雷扫码地址无效")
    return url


class XunleiQrcodeAuthMixin:
    @classmethod
    def start_qrcode_auth(cls, config: dict | None = None, *, client_type: str | None = None) -> dict:
        from app.extensions.adapters.xunlei_adapter import AUTH_BASE, CLIENT_ID

        cfg = config or {}
        meta = {}
        try:
            raw_proxy = str(cfg.get("proxy_url") or "").strip()
            proxy = normalize_account_proxy_url(raw_proxy)
            device = str(cfg.get("device_id") or uuid.uuid4().hex).strip()
            if (raw_proxy and not proxy) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", device):
                return _stop(meta)
            meta.update(device_id=device, proxy_url=proxy)
            discovery = _request(AUTH_BASE + "/.well-known/oauth-authorization-server", meta)
            grants = discovery.get("grant_types_supported", [_GRANT])
            if (discovery.get("issuer") != AUTH_BASE or discovery.get("error")
                    or not isinstance(grants, list) or _GRANT not in grants):
                return _stop(meta)
            meta["token_endpoint"] = _endpoint(_field(discovery, "token_endpoint"))
            grant = _request(_field(discovery, "device_authorization_endpoint"), meta, {"client_id": CLIENT_ID})
            if grant.get("error"):
                return _stop(meta)
            qr_url = _qr_url(grant)
            code = _field(grant, "user_code")
            ttl = min(int(grant["expires_in"]), 300)
            if ttl <= 0 or not re.fullmatch(r"[A-Za-z0-9-]{1,32}", code):
                return _stop(meta)
            interval = max(1, int(grant.get("interval", 5)))
            expires = int(time.time()) + ttl
            device_code = _field(grant, "device_code")
            if device_code == code or device_code in qr_url:
                return _stop(meta)
            meta.update(device_code=device_code, user_code=code, interval=interval, expires_at=expires,
                        next_poll=time.monotonic() + interval, status="NEW")
            return _result("NEW", f"{_WAITING}，确认码 {code}", qrcode_url=qr_url,
                           expires_in=ttl, expires_at=expires, _session_meta=meta)
        except (KeyError, OSError, ValueError, TypeError, RuntimeError, OverflowError):
            return _stop(meta)

    @classmethod
    def poll_qrcode_auth(cls, session_meta: dict | None = None) -> dict:
        from app.extensions.adapters.xunlei_adapter import CLIENT_ID

        meta = session_meta or {}
        if meta.get("status") == "VERIFICATION_REQUIRED":
            return _stop(meta)
        try:
            if time.time() >= meta.get("expires_at", 0):
                meta.clear()
                return _result("EXPIRED", _EXPIRED)
            if time.monotonic() < meta["next_poll"]:
                return _result(meta["status"], f"{_WAITING}，确认码 {meta['user_code']}")
            payload = _request(meta["token_endpoint"], meta, {
                "client_id": CLIENT_ID, "grant_type": _GRANT, "device_code": meta["device_code"],
            })
            error = payload.get("error")
            status = str(payload.get("status") or "").upper()
            if error in ("expired_token", "access_denied") or status in ("EXPIRED", "CANCELED"):
                meta.clear()
                return _result("EXPIRED", _EXPIRED)
            if error and error not in ("authorization_pending", "slow_down"):
                return _stop(meta)
            if error or status in ("NEW", "WAITING", "PENDING", "SCANNED"):
                if error == "slow_down":
                    meta["interval"] += 5
                if status == "SCANNED":
                    meta["status"] = status
                meta["next_poll"] = time.monotonic() + meta["interval"]
                return _result(meta["status"], f"{_WAITING}，确认码 {meta['user_code']}")
            if status not in ("", "CONFIRMED", "SUCCESS"):
                return _stop(meta)
            patch = {
                "refresh_token": _field(payload, "refresh_token"),
                "access_token": _field(payload, "access_token"),
                "user_id": _field(payload, "sub" if "sub" in payload else "user_id"),
                "device_id": meta["device_id"],
            }
            meta.clear()
            return _result("CONFIRMED", "迅雷扫码登录成功", config_patch=patch)
        except (KeyError, OSError, ValueError, TypeError, RuntimeError, OverflowError):
            return _stop(meta)
