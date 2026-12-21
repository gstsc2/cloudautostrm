"""Origin-bound HTTP and bounded untrusted payload parsing."""
import base64
import hashlib
import logging
import threading
from contextlib import contextmanager
import re
from urllib.parse import parse_qs, urljoin, urlsplit

import requests

from app.core.errors import ApiError, bad_request
from app.core.net_safety import scrub_sensitive_text, validate_outbound_url
from app.core.outbound import build_proxies
from app.core.subscription_http import needs_local_dns
from app.services.openlist_drive_plugin import _local_service_ports

MIB = 1024 ** 2


def _parse_retry_after(raw: str | None) -> float:
    if raw is not None:
        try:
            return max(1.0, min(3600.0, float(str(raw).strip())))
        except (TypeError, ValueError):
            return 60.0
    return 60.0


def scrub_pt_sensitive_text(value):
    text = re.sub(r"(?i)(?:https?://|magnet:\?)\S+", "***", str(value))
    text = re.sub(r"""(?i)\b(passkey|api_?key|sid|password|token)\b['"\s:=/]+[^&,;\s]+""", "***", text)
    text = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}\b|(?i:\b(?:f[cd]\w{2}|fe80):[\da-f:]+)", "***", text)
    return scrub_sensitive_text(text)


def upstream(*, status_code: int | None = None, retry_after_seconds: float | None = None):
    err = ApiError("PT_QB_UPSTREAM_ERROR", "站点或下载器响应异常，请检查连接和数据格式", 502)
    err.status_code = status_code
    err.retry_after_seconds = retry_after_seconds
    return err


def origin(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.port == 0
            or parsed.netloc.endswith(":") or "@" in parsed.netloc or "%" in parsed.netloc
            or "\\" in url or re.search(r"[\x00-\x20]", url)):
        raise ValueError("地址格式无效")
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def assert_url_not_self_service(url):
    if origin(url)[2] in _local_service_ports() | {5115, 5116, 8000, 8001, 8097, 2375, 6379, 3306}:
        raise ValueError("受保护的服务端口")


def validate_url(url, lan, *, resolve=False):
    try:
        assert_url_not_self_service(url)
        validate_outbound_url(url, allow_private_networks=lan, allow_loopback=lan, resolve_dns=resolve)
    except (ValueError, UnicodeError):
        raise bad_request("PT_QB_SSRF_BLOCKED", "目标地址不符合出网策略") from None


@contextmanager
def _private_http_logs():
    # urllib3 DEBUG records include the complete request target, including path credentials.
    logger = logging.getLogger("urllib3.connectionpool")
    owner = threading.get_ident()

    def other_threads(record):
        return record.thread != owner

    logger.addFilter(other_threads)
    try:
        yield
    finally:
        logger.removeFilter(other_threads)


def pt_qb_safe_request(url, *, anchor, allow_lan=False, method="GET", qb=False,
                       max_bytes=2 * MIB, headers=None, verify=True, **kwargs):
    """Send one prepared request per hop. Session.send would drain redirects before the byte guard."""
    validate_url(url, allow_lan)
    try:
        trusted = origin(url) == origin(anchor)
        if qb and not trusted:
            raise ValueError
        with _private_http_logs(), requests.Session() as session:
            session.trust_env = False
            for hop in range(5):
                lan = allow_lan and trusted
                validate_url(url, lan)
                prepared = requests.Request(method, url, headers=headers if trusted else None,
                                            **(kwargs if trusted else {})).prepare()
                proxies = (
                    None
                    if qb
                    else (
                        build_proxies("pt_qb", target_url=prepared.url)
                        or build_proxies("subreq", target_url=prepared.url)
                    )
                )
                validate_url(prepared.url, lan, resolve=True if qb else needs_local_dns(prepared.url, proxies))
                if origin(prepared.url) != origin(url):
                    raise ValueError
                adapter = session.get_adapter(prepared.url)
                with adapter.send(prepared, stream=True, timeout=12, verify=verify if trusted else True, proxies=proxies) as resp:
                    if 300 <= resp.status_code < 400:
                        location = resp.headers.get("Location", "").strip()
                        if qb or not location or hop == 4:
                            raise upstream(status_code=int(resp.status_code))
                        if location.lower().startswith("magnet:?"):
                            return location
                        url = urljoin(prepared.url, location)
                        validate_url(url, lan)
                        trusted = trusted and origin(url) == origin(anchor)
                        kwargs, method = {}, "GET"
                        continue
                    if int(resp.headers.get("Content-Length", 0)) > max_bytes:
                        raise upstream()
                    data = bytearray()
                    for chunk in resp.iter_content(16384):
                        data.extend(chunk)
                        if len(data) > max_bytes:
                            raise upstream()
                    resp._content = bytes(data)
                    resp._content_consumed = True
                    if not qb and resp.status_code != 200:
                        sc = int(resp.status_code)
                        ra = _parse_retry_after(resp.headers.get("Retry-After")) if sc == 429 else None
                        raise upstream(status_code=sc, retry_after_seconds=ra)
                    return resp
    except (ValueError, requests.RequestException, OSError, UnicodeError) as exc:
        sc = getattr(getattr(exc, "response", None), "status_code", None)
        raise upstream(status_code=int(sc) if isinstance(sc, int) else None) from None
    raise upstream()


def magnet_hash(uri):
    if len(uri) > 16384 or re.search(r"[\x00-\x20]", uri) or not uri.lower().startswith("magnet:?"):
        raise upstream()
    xts = [xt for xt in parse_qs(uri.partition("?")[2]).get("xt", []) if xt.lower().startswith("urn:btih:")]
    if len(xts) != 1:
        raise upstream()
    xt = xts[0]
    if re.fullmatch(r"urn:btih:[a-f0-9]{40}", xt, re.I):
        return xt[9:].lower()
    if re.fullmatch(r"urn:btih:[a-z2-7]{32}", xt, re.I):
        return base64.b32decode(xt[9:].upper()).hex()
    raise upstream()


def torrent_infohash(data):
    """Hash the original bencoded info dictionary, rejecting ambiguous/trailing data."""
    if not data.startswith(b"d") or len(data) > 4 * MIB:
        raise upstream()
    info = None

    def string(i):
        end = data.find(b":", i, i + 9)
        if end < 0 or not data[i:end].isdigit():
            raise upstream()
        stop = end + 1 + int(data[i:end])
        if stop > len(data):
            raise upstream()
        return data[end + 1:stop], stop

    def scan(i, depth):
        nonlocal info
        if depth > 48 or i >= len(data):
            raise upstream()
        kind = data[i:i + 1]
        if kind == b"i":
            end = data.find(b"e", i, i + 32)
            if end < 0 or not re.fullmatch(rb"-?\d+", data[i + 1:end]):
                raise upstream()
            return end + 1
        if kind not in (b"d", b"l"):
            return string(i)[1]
        i += 1
        while data[i:i + 1] != b"e":
            key = None
            if kind == b"d":
                key, i = string(i)
            start = i
            i = scan(i, depth + 1)
            if depth == 0 and key == b"info":
                if info or data[start:start + 1] != b"d" or i - start <= 2:
                    raise upstream()
                info = hashlib.sha1(data[start:i]).hexdigest()
        return i + 1

    if scan(0, 0) != len(data) or not info:
        raise upstream()
    return info
