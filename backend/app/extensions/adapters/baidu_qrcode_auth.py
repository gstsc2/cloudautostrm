"""百度 Passport 扫码。临时票据仅供当前会话使用，网盘凭据须成对签发。"""

from __future__ import annotations

from contextvars import ContextVar
import html
import json
import logging
import re
import socket
import sys
import threading
import time
import uuid
from typing import Any
from urllib.parse import unquote, urlencode, urljoin, urlsplit

import requests

from app.core.net_safety import normalize_account_proxy_url, safe_http_request_bounded, scrub_sensitive_text

logger = logging.getLogger(__name__)
_PASSPORT = "https://passport.baidu.com"
_PAN = "https://pan.baidu.com"
_TTL = 300
_WAITING = "请使用百度 APP 或百度网盘 APP 扫码登录"
_SCANNED = "已扫码，请在百度 APP / 百度网盘 APP 点击确认登录"
_EXPIRED = "二维码已过期，请重新扫码"
_AUTH_COOKIES = {"BDUSS", "STOKEN", "PTOKEN"}
_ACTIVE_LISTENER: ContextVar[_Listener | None] = ContextVar("baidu_qr_listener", default=None)


def _result(status: str, message: str, **fields: Any) -> dict[str, Any]:
    return {"success": True, "data": {"status": status, "message": scrub_sensitive_text(message), **fields}}


def _failure(message: str) -> dict[str, Any]:
    return {"success": False, "message": scrub_sensitive_text(message)}


def _proxy(config: dict) -> str:
    raw = str(config.get("proxy_url") or "").strip()
    proxy = normalize_account_proxy_url(raw)
    if raw and not proxy:
        raise ValueError("账号代理无效")
    return proxy


def _baidu_host(url: str) -> str:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.username is not None or parsed.port not in (None, 443)
            or "\\" in url or not re.fullmatch(r"[a-z0-9.-]+", host)
            or not (host == "baidu.com" or host.endswith(".baidu.com"))):
        raise ValueError("百度登录地址无效")
    return host


class _Redirect(Exception):
    """在 requests 预读跳转响应体之前交回控制权，保留该跳的 Set-Cookie。"""

    def __init__(self, response: requests.Response):
        super().__init__("SSO")
        self.response = response


def _check_response(response: requests.Response, **_kwargs: Any) -> None:
    if response.status_code != 200:
        response.close()
        if response.status_code in (301, 302) and response.headers.get("Location"):
            raise _Redirect(response)
        raise requests.HTTPError("百度登录请求未成功", response=response)


class _ListenerAdapter(requests.adapters.HTTPAdapter):
    """仅接管本次请求的连接池，保留 requests 原有的代理和 TLS 校验。"""

    def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
        pool = super().get_connection_with_tls_context(request, verify, proxies, cert)
        listener = _ACTIVE_LISTENER.get()
        if listener is not None:
            # Session.close 只能清空池中空闲的连接。长轮询阻塞在响应头之前就要能中断。
            class Connection(pool.ConnectionCls):
                def connect(self):
                    super().connect()
                    # HTTPS 代理的 TLS-in-TLS 传输将底层套接字保存在 socket 属性上。
                    listener.track_socket(getattr(self.sock, "socket", self.sock))

            pool.ConnectionCls = Connection
        return pool


def _get(url: str, proxy: str, jars: dict, params: dict | None = None) -> tuple[requests.Response, bytes]:
    from app.extensions.adapters.baidu_adapter import PAN_UA

    cookies = jars.get(_baidu_host(url), {})
    # urllib3 的调试日志包含完整查询串（含一次性票据）。只过滤本线程的本次请求。
    pool = logging.getLogger("urllib3.connectionpool")
    ident = threading.get_ident()

    def other_thread(record: logging.LogRecord) -> bool:
        return record.thread != ident

    with requests.Session() as session:
        session.trust_env = False
        listener = _ACTIVE_LISTENER.get()
        read_timeout = 35 if url == _PASSPORT + "/channel/unicast" else 12
        if listener is not None:
            remaining = listener.deadline - time.time()
            if remaining <= 0:
                raise requests.Timeout("扫码已过期")
            read_timeout = min(read_timeout, remaining)
            session.mount("https://", _ListenerAdapter())
            listener.track_session(session)
        pool.addFilter(other_thread)
        try:
            # safe_http_request_bounded 在发出每一跳前调用 validate_outbound_url，并限制解压后的大小。
            return safe_http_request_bounded(
                session, "GET", url, params=params, cookies=cookies,
                headers={"User-Agent": PAN_UA, "Referer": _PAN + "/"},
                proxies={"http": proxy, "https": proxy} if proxy else {},
                allow_private_networks=False, allow_loopback=False, resolve_dns=True,
                allow_redirects=False, max_redirects=0, verify=True,
                timeout=(min(5, read_timeout), read_timeout),
                max_bytes=2 * 1024 * 1024, hooks={"response": _check_response},
            )
        except _Redirect as redirect:
            return redirect.response, b""
        finally:
            pool.removeFilter(other_thread)
            if listener is not None:
                listener.release_session()


def _passport_json(path: str, proxy: str, cookies: dict, **params: Any) -> dict:
    response, raw = _get(_PASSPORT + path, proxy, {"passport.baidu.com": cookies},
                         {"tpl": "netdisk", "apiver": "v3", **params})
    if response.status_code != 200:
        raise ValueError("百度扫码接口返回跳转")
    text = raw.decode("utf-8-sig").strip()
    wrapped = re.fullmatch(r"(?:[\w.$]+)?\s*\((.*)\)\s*;?", text, re.S)
    payload = json.loads(wrapped[1] if wrapped else text)
    if not isinstance(payload, dict):
        raise ValueError("百度扫码响应无效")
    # 只继承本次 Passport 会话的辅助 Cookie，登录凭据必须来自后续换票。
    for item in response.cookies:
        if item.name.split("_", 1)[0].upper() not in _AUTH_COOKIES:
            cookies[item.name] = item.value
    return payload


def _callback_location(raw: bytes) -> str:
    # Passport 的 JSONP 也可能使用单引号或 HTML 实体。只读已知字段，不执行脚本。
    text = html.unescape(raw.decode("utf-8", errors="replace").strip())
    if not text or text.startswith("<"):
        return ""
    errors = re.findall(r"""["'](?:errno|error_code|no)["']\s*:\s*["']?(-?\d+)""", text)
    if any(code != "0" for code in errors):
        raise ValueError("百度登录未获授权")
    for match in re.finditer(r"""["'](?:hao123Param|[Ll]ocation)["']\s*:\s*["']([^"']+)["']""", text):
        value = match[1].replace("\\/", "/").replace("\\u0026", "&")
        if re.match(r"^(?:https?%3a|%2f)", value, re.I):
            value = unquote(value)
        if value.startswith("/") or urlsplit(value).scheme:
            return value
    return ""


def _update_cookies(response: requests.Response, jars: dict, credentials: dict) -> None:
    host = urlsplit(response.url).hostname
    if host not in jars:
        return
    for item in response.cookies:
        domain = item.domain.lstrip(".").lower() or host
        if domain not in (host, "baidu.com") or item.is_expired():
            continue
        if item.name == "STOKEN" and host != "pan.baidu.com":
            continue
        login_cookie = item.name in ("BDUSS", "BDUSS_BFESS")
        if login_cookie or item.name == "STOKEN":
            value = (item.value or "").strip()
            if not re.fullmatch(r"[\x21-\x3a\x3c-\x7e]+", value):
                raise ValueError("登录凭据无效")
            if item.name != "BDUSS_BFESS":
                credentials[item.name] = value
            # 仅共享 Passport 显式签发给父域的登录 Cookie，辅助 Cookie 仍按主机隔离。
            if host == "passport.baidu.com" and login_cookie and item.domain_specified and domain == "baidu.com":
                jars["pan.baidu.com"][item.name] = value
        jars[host][item.name] = item.value


def _passport_params(gid: str, timestamp: int) -> dict:
    return {"gid": gid, "tt": timestamp, "_": timestamp, "callback": f"bd__cbs__{timestamp}"}


def _expired(meta: dict) -> bool:
    created = meta.get("created_at")
    cancelled = meta.get("cancel_event")
    return (not isinstance(created, (int, float)) or not 0 <= time.time() - created < _TTL
            or (cancelled is not None and cancelled.is_set()))


def _exchange(ticket: str, meta: dict) -> dict:
    now = int(time.time() * 1000)
    url = _PASSPORT + "/v3/login/main/qrbdusslogin?" + urlencode({
        "v": now, "bduss": ticket, "u": _PAN + "/disk/main", "loginVersion": "v4",
        "qrcode": 1, "tpl": "netdisk", "apiver": "v3", **_passport_params(meta["gid"], now),
    })
    # 不把 Passport 的整罐 Cookie 展平发送给其他子域。
    jars = {"passport.baidu.com": meta["cookies"].copy(), "pan.baidu.com": {}}
    credentials = {}
    hops = 0
    used_bridge = False
    visited_main = False
    stage = "login"

    def warn_failure(status_code: int, missing: str = "-") -> None:
        logger.warning(
            "baidu_qr_exchange_failed: stage=%s host=%s status_code=%d missing_cred_name=%s",
            stage, host if host in jars else "other", status_code, missing,
        )

    while True:
        if _expired(meta):
            return _result("EXPIRED", _EXPIRED)
        host = ""
        response = None
        try:
            target = urlsplit(url)
            host = target.hostname or ""
            if host == "pan.baidu.com" and target.path == "/disk/main" and jars[host].get("BDUSS"):
                visited_main = True
            response, raw = _get(url, meta["proxy_url"], jars)
            _update_cookies(response, jars, credentials)
            location = response.headers.get("Location") or _callback_location(raw)
            if location:
                url = urljoin(url, location.strip())
        except (OSError, ValueError, TypeError, RuntimeError, OverflowError) as exc:
            failed_response = getattr(exc, "response", response)
            warn_failure(failed_response.status_code if failed_response is not None else 0)
            raise
        if location:
            stage = "redirect"
        elif not credentials.get("BDUSS") or credentials.get("STOKEN"):
            break
        elif not used_bridge and jars["passport.baidu.com"].get("BDUSS"):
            used_bridge = True
            stage = "bridge"
            url = _PASSPORT + "/v3/login/api/auth?" + urlencode({
                "return_type": 3, "tpl": "netdisk", "u": _PAN + "/disk/home",
            })
        elif used_bridge and jars["pan.baidu.com"].get("BDUSS") and not visited_main:
            stage = "disk_main"
            url = _PAN + "/disk/main"
        else:
            break
        # 重定向、授权桥和网盘首页共用八跳预算。
        if hops >= 8:
            stage = "hop_limit"
            warn_failure(response.status_code)
            raise ValueError("百度登录跳转次数过多")
        hops += 1
    if not credentials.get("BDUSS"):
        warn_failure(response.status_code, "BDUSS")
        return _failure("百度登录未取得 BDUSS，请重新扫码或手动填写完整 Cookie")
    if not credentials.get("STOKEN"):
        warn_failure(response.status_code, "STOKEN")
        return _failure("百度网盘未签发 STOKEN，请重新扫码或手动填写含 BDUSS 和 STOKEN 的 Cookie")
    cookie = f"BDUSS={credentials['BDUSS']}; STOKEN={credentials['STOKEN']}"
    return _result("CONFIRMED", "百度网盘扫码登录成功", config_patch={"cookie": cookie, "auth_type": "qrcode"})


def _pending(scanned: bool) -> dict:
    return _result("SCANNED", _SCANNED) if scanned else _result("NEW", _WAITING)


def _poll_unicast_once(meta: dict) -> dict | None:
    """仅监听者接触票据和 Cookie。空轮询不改变已扫码状态。"""
    try:
        payload = _passport_json(
            "/channel/unicast", meta["proxy_url"], meta["cookies"], channel_id=meta["sign"],
            **_passport_params(meta["gid"], int(time.time() * 1000)),
        )
    except requests.ReadTimeout:
        # 长轮询超时等同于空事件，换票阶段的超时则不能重试。
        payload = {"errno": 1}
    if _expired(meta):
        return _result("EXPIRED", _EXPIRED)
    errno = str(payload.get("errno"))
    if errno == "1":
        return None
    if errno != "0":
        return _failure("百度扫码状态查询失败，请刷新二维码")
    event = payload.get("channel_v")
    if isinstance(event, str):
        event = json.loads(event)
    if not isinstance(event, dict):
        return _failure("百度未返回有效扫码状态，请重新扫码")
    status = str(event.get("status"))
    if status == "1":
        return _pending(True)
    if status == "2":
        return _result("EXPIRED", _EXPIRED)
    ticket = event.get("v")
    if status != "0" or not isinstance(ticket, str) or not re.fullmatch(r"[\x21-\x7e]{1,4096}", ticket):
        return _failure("百度未返回有效登录票据，请重新扫码")
    return _exchange(ticket, meta)


def _poll_once(meta: dict) -> dict | None:
    try:
        result = _poll_unicast_once(meta)
    except (OSError, ValueError, TypeError, RuntimeError, OverflowError):
        result = _failure("无法安全完成百度扫码登录，请检查网络和账号代理后重新扫码")
    if _expired(meta):
        return _result("EXPIRED", _EXPIRED)
    return result


class _Listener:
    """每个会话只保留一份结果。锁内不做网络请求，作业历史不接收凭据。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.cancel_event = threading.Event()
        self.deadline = 0.0
        self.scanned = False
        self.result: dict | None = None
        self._session: requests.Session | None = None
        self._socket: socket.socket | None = None

    def track_session(self, session: requests.Session) -> None:
        with self.lock:
            if self.cancel_event.is_set():
                raise requests.ConnectionError("扫码已取消")
            self._session = session

    def track_socket(self, sock: socket.socket) -> None:
        with self.lock:
            if self.cancel_event.is_set():
                sock.close()
                raise requests.ConnectionError("扫码已取消")
            self._socket = sock

    def release_session(self) -> None:
        with self.lock:
            self._session = self._socket = None

    def close(self) -> None:
        with self.lock:
            self.cancel_event.set()
            self.result = None
            self.closed.set()
            session, self._session = self._session, None
            sock, self._socket = self._socket, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError as exc:
                logger.debug("百度扫码连接已关闭 (%s)", type(exc).__name__)
            if sys.platform == "win32" and isinstance(sock, socket.socket):
                # Windows 的 shutdown 不会唤醒 select，makefile 也会延迟 close。
                # 先移交句柄所有权，避免响应释放时重复关闭已被复用的句柄。
                try:
                    handle = sock.detach()
                    if handle != -1:
                        socket.close(handle)
                except OSError as exc:
                    logger.debug("百度扫码套接字已释放 (%s)", type(exc).__name__)
        if session is not None:
            session.close()

    def poll(self, meta: dict) -> dict:
        with self.lock:
            if not self.closed.is_set() and self.result is None:
                return _pending(self.scanned)
            result, self.result = self.result, None
            self.closed.set()
            meta.clear()
            return result or _result("EXPIRED", _EXPIRED)

    def run(self, source: dict) -> None:
        self.deadline = source["created_at"] + _TTL
        token = _ACTIVE_LISTENER.set(self)
        try:
            while not self.closed.is_set() and not _expired(source):
                started = time.monotonic()
                result = _poll_once(source)
                if result is None:
                    # 防止上游持续秒回空事件时忙循环。
                    self.closed.wait(max(0, 0.2 - (time.monotonic() - started)))
                    continue
                status = result.get("data", {}).get("status")
                if status == "SCANNED":
                    with self.lock:
                        self.scanned = True
                    # 百度确认事件只发送一次，扫码后立即续接，不等前端再次轮询。
                    continue
                with self.lock:
                    if self.closed.is_set() or _expired(source):
                        break
                    self.result = result
                if status != "CONFIRMED":
                    return
                # 用户关页后也要按时清除凭据。消费时立即唤醒，不在作业栈中另留副本。
                source.clear()
                del result
                while not self.cancel_event.is_set() and time.time() < self.deadline:
                    if self.closed.wait(min(1, self.deadline - time.time())):
                        return
                break
            with self.lock:
                self.result = None
                self.closed.set()
        finally:
            _ACTIVE_LISTENER.reset(token)
            source.clear()


_REAL_GET = _get
_REAL_PASSPORT_JSON = _passport_json


def _use_listener() -> bool:
    # 注入的同步传输由调用者逐次驱动，避免在后台继续使用已撤销的传输。
    return _get is _REAL_GET and _passport_json is _REAL_PASSPORT_JSON


def _start_listener(source: dict) -> dict | None:
    from app.services.background_jobs import background_job_manager

    listener = _Listener()
    source["cancel_event"] = listener.cancel_event
    meta = {"created_at": source["created_at"], "_listener": listener, "cancel_event": listener.cancel_event}
    # 路由先提交监听再登记新会话。连续刷新时，上次已取消的作业可能尚未归还线程池名额。
    # 只重试未入队的提交，不重新申请二维码或增加并发上限。
    for delay in (0, 0.005, 0.015, 0.05):
        if delay:
            time.sleep(delay)
        job = background_job_manager.submit(
            "baidu_qr_unicast", lambda _ctx: listener.run(source),
            name="百度扫码登录", max_concurrency=4, max_pending=0, timeout_seconds=_TTL + 40,
            cancel_event=listener.cancel_event, on_cancel=listener.close,
        )
        if not job.get("dropped"):
            break
    if job.get("dropped") or job.get("status") == "cancelled":
        source.clear()
        return None
    return meta


class BaiduQrcodeAuthMixin:
    @classmethod
    def start_qrcode_auth(cls, config: dict | None = None, *, client_type: str | None = None) -> dict:
        try:
            proxy = _proxy(config or {})
            now = time.time()
            timestamp = int(now * 1000)
            # Passport 的 gid 首段为 7 位，其余各段沿用 UUID v4。
            gid = str(uuid.uuid4()).upper()[1:]
            cookies = {}
            payload = _passport_json(
                "/v2/api/getqrcode", proxy, cookies, lp="pc", qrloginfrom="pc", **_passport_params(gid, timestamp),
            )
            sign = payload.get("sign")
            if (str(payload.get("errno")) != "0" or not isinstance(sign, str)
                    or not re.fullmatch(r"[\x21-\x7e]{1,1024}", sign)):
                return _failure("百度未签发二维码，请稍后重试")
            query = urlencode({"t": timestamp, "error": 0, "sign": sign, "cmd": "login"})
            meta = {"sign": sign, "gid": gid, "cookies": cookies, "proxy_url": proxy, "created_at": now}
            if _use_listener():
                meta = _start_listener(meta)
                if meta is None:
                    return _failure("百度扫码登录繁忙，请稍后重试")
            return _result(
                "NEW", _WAITING, qrcode_url="https://wappass.baidu.com/wp/?qrlogin&" + query,
                expires_in=_TTL, expires_at=int(now) + _TTL, _session_meta=meta,
            )
        except (OSError, ValueError, TypeError, RuntimeError, OverflowError):
            return _failure("百度二维码生成失败，请检查网络和账号代理后重试")

    @classmethod
    def poll_qrcode_auth(cls, session_meta: dict | None = None) -> dict:
        meta = session_meta or {}
        listener = meta.get("_listener")
        if _expired(meta):
            if listener:
                listener.close()
            meta.clear()
            return _result("EXPIRED", _EXPIRED)
        if listener:
            return listener.poll(meta)
        if not meta.get("sign") or not meta.get("gid") or "cookies" not in meta or "proxy_url" not in meta:
            meta.clear()
            return _result("EXPIRED", _EXPIRED)
        result = _poll_once(meta)
        if result is None:
            return _pending(bool(meta.get("scanned")))
        if result.get("data", {}).get("status") == "SCANNED":
            meta["scanned"] = True
        else:
            meta.clear()
        return result
