"""网络安全、凭据脱敏、路径白名单与正则 ReDoS 防护公共模块。"""

from __future__ import annotations

import ipaddress
import logging
import os
from pathlib import Path
import re
import socket
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlparse

from app.core.settings import settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 1. 凭据脱敏与占位符判定

_SECRET_KEY_TOKENS: tuple[str, ...] = (
    "cookie",
    "token",
    "secret",
    "password",
    "passwd",
    "authorization",
    "api_key",
    "apikey",
    "push_key",
    "sendkey",
    "fskey",
    "qywx_key",
    "qywx_am",
    "deer_key",
    "bark_push",
    "igot_push_key",
    "webhook",
    "app_key",
    "appkey",
    "client_secret",
    "access_key",
    "private_key",
    "device_key",
    "auth",
)

_NON_SECRET_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "lsdir_cache_path",
        "strm_scan_path",
        "static_lsdir_cache_path",
        "302_path",
        "family_id",
        "device_name",
        "client_type",
        "enabled",
        "username",
        "user_id",
        "tg_user_id",
        "smtp_server",
        "smtp_ssl",
        "smtp_email",
        "smtp_name",
        "smtp_email_to",
        "tg_api_host",
        "tg_proxy_host",
        "tg_proxy_port",
        "bark_group",
        "bark_sound",
        "bark_icon",
        "bark_level",
        "bark_archive",
        "bark_url",
        "qywx_origin",
        "push_plus_user",
        "push_plus_template",
        "push_plus_channel",
        "deer_url",
        "gotify_url",
        "gotify_priority",
        "__channel_enabled",
    }
)


def is_secret_key(key: str, *, explicit_secret_keys: Iterable[str] = ()) -> bool:
    raw = str(key or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if low in _NON_SECRET_EXACT_KEYS:
        return False
    if raw in explicit_secret_keys or low in {str(k).lower() for k in explicit_secret_keys}:
        return True
    return any(tok in low for tok in _SECRET_KEY_TOKENS)


def mask_secret_value(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) <= 8:
        return "****"
    return f"{text[:4]}****{text[-4:]}"


def is_masked_secret_placeholder(value: Any) -> bool:
    if value is None:
        return False
    text = str(value).strip()
    if not text:
        return False
    if text in ("***", "****") or set(text) == {"*"}:
        return True
    if "****" in text or ":***@" in text or "://***@" in text:
        return True
    return False


def mask_dict_secrets(
    data: dict[str, Any] | None,
    *,
    explicit_secret_keys: Iterable[str] = (),
) -> dict[str, Any]:
    """对字典中的敏感键做脱敏展示（非敏感字段如路径/开关原样保留）。"""
    if not isinstance(data, dict):
        return {}
    explicit = set(explicit_secret_keys)
    out: dict[str, Any] = {}
    for k, v in data.items():
        if isinstance(v, dict):
            out[k] = mask_dict_secrets(v, explicit_secret_keys=explicit)
        elif is_secret_key(str(k), explicit_secret_keys=explicit):
            if isinstance(v, str) and v.strip():
                out[k] = mask_secret_value(v)
            elif v:
                out[k] = "****"
            else:
                out[k] = ""
        else:
            out[k] = v
    return out


def merge_preserved_secrets(
    incoming: dict[str, Any] | None,
    existing: dict[str, Any] | None,
    *,
    explicit_secret_keys: Iterable[str] = (),
) -> dict[str, Any]:
    """保存配置时，若敏感字段或任意字段提交的是脱敏占位符（`***`/`abcd****efgh`），自动保留库中原值（R2-33）。"""
    if not isinstance(incoming, dict):
        return {}
    prev = existing if isinstance(existing, dict) else {}
    explicit = set(explicit_secret_keys)
    merged: dict[str, Any] = {}
    for k, v in incoming.items():
        if isinstance(v, dict) and isinstance(prev.get(k), dict):
            merged[k] = merge_preserved_secrets(v, prev.get(k), explicit_secret_keys=explicit)
        elif (
            is_masked_secret_placeholder(v) or (isinstance(v, str) and "****" in v)
        ) and (is_secret_key(str(k), explicit_secret_keys=explicit) or k in prev):
            merged[k] = prev.get(k, "")
        else:
            merged[k] = v
    return merged


_SENSITIVE_KEY_ALT = (
    r"SSON|COOKIE_LOGIN_USER|access_token|refresh_token|client_secret|sessionSecret|sessionKey|"
    r"auth_key|api_key|b-user-id|signature|password|passwd|authorization|secret|token|cookie|"
    r"sign|key|UID|CID|SEID|KID|__pus|__puus|BDUSS|STOKEN"
)
_CREDENTIAL_INLINE_RE = re.compile(
    rf"(?<![A-Za-z0-9_-])({_SENSITIVE_KEY_ALT})\s*=\s*([^;\s\"'&,}}]+)",
    re.I,
)
_CREDENTIAL_COLON_RE = re.compile(
    rf"(?<![A-Za-z0-9_-])([\"']?(?:{_SENSITIVE_KEY_ALT})[\"']?\s*:\s*)([\"']?)([^\"',\s;}}]+)\2",
    re.I,
)
_HEADER_SECRET_LINE_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(Cookie|Set-Cookie|Authorization)\s*:\s*([^\r\n\"']+)",
    re.I,
)
_PRIVATE_IPV4_RE = re.compile(
    r"(?<![0-9.])(?:10(?:\.\d{1,3}){3}|127(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})(?![0-9.])"
)
_URL_USER_PASS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@:\"']*):([^/\s@\"']+)@")
_URL_USER_ONLY_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@:\"']+)@")
_HTTP_URL_IN_ERR_RE = re.compile(r"(?:https?|socks(?:4a?|5h?))://(?:[^\s/@\"']+@)?([^\s/\"']+)[^\s\"']*", re.I)


def mask_url_credentials(text: Any) -> str:
    """将文本或 URL 中内嵌的 scheme://user:pass@ 或 scheme://user@ 凭据脱敏（含用户名，兼容 http(s)/socks*）。"""
    raw = str(text or "")
    if not raw or "://" not in raw or "@" not in raw:
        return raw
    masked = _URL_USER_PASS_RE.sub(r"\1***:***@", raw)
    return _URL_USER_ONLY_RE.sub(r"\1***@", masked)


def scrub_sensitive_text(text: str | None, *, max_len: int = 240) -> str:
    """F-063 N.4 / M-08 / F-M03: 清洗错误文本里的多盘凭据、Header/JSON 键值、URL 账密与私网 IP，确保零明文落日志。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    cleaned = mask_url_credentials(raw)
    cleaned = _CREDENTIAL_INLINE_RE.sub(r"\1=***", cleaned)
    # Bearer / Basic 认证头脱敏
    cleaned = re.sub(r"\b(Bearer|Basic)\s+[A-Za-z0-9_\-./+=]{6,}", r"\1 ***", cleaned, flags=re.I)
    # Cookie / Authorization 整行 Header 脱敏（保留已脱敏字段外其余段）
    cleaned = _HEADER_SECRET_LINE_RE.sub(r"\1: ***", cleaned)
    # JSON / Header 冒号形式敏感键值脱敏
    cleaned = _CREDENTIAL_COLON_RE.sub(r"\1\2***\2", cleaned)
    # JWT / base64 cookiejar 片段脱敏
    cleaned = re.sub(r"eyJ[A-Za-z0-9_\-]{12,}\.?[A-Za-z0-9_\-.]*", "***", cleaned)
    # 内网/回环 IPv4 脱敏
    cleaned = _PRIVATE_IPV4_RE.sub("<private_ip>", cleaned)
    return cleaned[:max_len]


def humanize_adapter_error(exc: BaseException | str) -> str:
    """R2-35 / M-08: 把 requests/HTTP/编码等底层原始异常转成可读中文消息，URL 仅保留脱敏域名，不泄露账密与内部路径。"""
    raw = mask_url_credentials(str(exc or "").strip())
    if not raw:
        return "请求失败，请稍后重试"
    lower = raw.lower()
    host_match = _HTTP_URL_IN_ERR_RE.search(raw)
    host_hint = f"（{host_match.group(1)}）" if host_match else ""

    if "latin-1" in lower and "encode" in lower:
        return "请求头包含非 ASCII（中文/全角）字符，请检查 Cookie 或路径配置"
    if "401 client error" in lower or "unauthorized" in lower:
        return f"认证已失效或未授权（HTTP 401）{host_hint}，请重新登录或更新凭据"
    if "403 client error" in lower or "forbidden" in lower:
        return f"接口拒绝访问（HTTP 403）{host_hint}，可能触发风控或权限不足"
    if "404 client error" in lower:
        return f"目标接口不存在（HTTP 404）{host_hint}"
    if "409 client error" in lower or "conflict" in lower:
        return f"认证请求冲突或需要验证码验证（HTTP 409）{host_hint}，请稍后重试或改用其他登录方式"
    if "429 client error" in lower or "too many requests" in lower:
        return f"请求过于频繁已被限流（HTTP 429）{host_hint}，请稍后再试"
    if "400 client error" in lower:
        return f"请求参数被服务端拒绝（HTTP 400）{host_hint}，请检查凭据或刷新认证会话"
    if re.search(r"50[0234]\s+server error", lower):
        return f"上游服务暂时不可用（HTTP 5xx）{host_hint}，请稍后重试"
    if "timed out" in lower or "timeout" in lower:
        return f"连接上游接口超时{host_hint}，请检查网络或出站代理设置"
    if "connection refused" in lower or "failed to establish a new connection" in lower or "name or service not known" in lower:
        return f"无法连接到上游服务{host_hint}，请检查网络或服务地址"

    # 剥离 URL 路径与账密仅留脱敏域名并脱敏敏感键值
    sanitized = _HTTP_URL_IN_ERR_RE.sub(lambda m: f"https://{m.group(1)}/...", raw)
    return scrub_sensitive_text(sanitized, max_len=200)


def scrub_account_log_detail(detail: dict[str, Any] | None) -> dict[str, Any]:
    """F-063 N.4: 账号运行日志 detail 统一脱敏，禁止凭据明文落库。"""
    if not isinstance(detail, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in detail.items():
        key_l = str(k).lower()
        if any(tok in key_l for tok in ("cookie", "sson", "token", "password", "passwd", "secret", "authorization", "ticket")) and key_l not in ("config_keys", "credential_lens"):
            out[k] = "***"
        elif isinstance(v, str):
            out[k] = scrub_sensitive_text(v, max_len=300)
        elif isinstance(v, dict):
            out[k] = scrub_account_log_detail(v)
        else:
            out[k] = v
    return out


# ---------------------------------------------------------------- 2. SSRF 防护与同源校验

_BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
        "169.254.169.254",
        "100.100.100.200",
        "fd00:ec2::254",
    }
)

_BLOCKED_PORTS: frozenset[int] = frozenset(
    {
        2375,   # Docker unencrypted API
        2376,   # Docker TLS API
        2377,   # Docker Swarm
        6379,   # Redis
        11211,  # Memcached
        27017,  # MongoDB
        3306,   # MySQL
        5432,   # PostgreSQL
        9200,   # Elasticsearch
    }
)


def url_origin(raw: str | None) -> tuple[str, str, int] | None:
    """提取 (scheme, host_lower, effective_port)，用于判断目标是否变更主机/端口。"""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = urlparse(text)
    except ValueError as exc:
        logger.debug("url_origin parse failed: %s", exc)
        return None
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    if scheme not in ("http", "https") or not host:
        return None
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, host, int(port))


def is_same_origin(url_a: str | None, url_b: str | None) -> bool:
    oa = url_origin(url_a)
    ob = url_origin(url_b)
    return oa is not None and ob is not None and oa == ob


_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


def _check_ip_allowed(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_private: bool,
    allow_loopback: bool,
    allow_fake_ip: bool = False,
) -> None:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if allow_fake_ip and isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _FAKE_IP_NETWORK:
        return
    if ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified:
        raise ValueError(f"禁止访问链路本地或保留地址：{ip_obj}")
    if str(ip_obj) in ("169.254.169.254", "100.100.100.200", "fd00:ec2::254"):
        raise ValueError("禁止访问云元数据地址")
    if ip_obj.is_loopback and not allow_loopback:
        raise ValueError("禁止访问本机回环地址（127.0.0.1 / ::1）")
    if not allow_private and isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        raise ValueError(f"当前策略禁止访问运营商级 NAT 内网地址：{ip_obj}")
    if ip_obj.is_private and not ip_obj.is_loopback and not allow_private:
        raise ValueError("当前策略禁止访问内网私有地址")


def _parse_nonstandard_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """解析十进制整数/八进制/十六进制变形 IPv4 字面量（如 2130706433 / 0x7f000001 / 0177.0.0.1），防 SSRF 绕过。"""
    parts = host.split(".")
    if not (1 <= len(parts) <= 4) or any(not p for p in parts):
        return None
    vals: list[int] = []
    for p in parts:
        if p.startswith("0x"):
            hex_part = p[2:]
            if not hex_part or any(ch not in "0123456789abcdef" for ch in hex_part):
                return None
            vals.append(int(hex_part, 16))
        elif len(p) > 1 and p.startswith("0"):
            if any(ch not in "01234567" for ch in p):
                return None
            vals.append(int(p, 8))
        elif all(ch in "0123456789" for ch in p):
            vals.append(int(p, 10))
        else:
            return None

    if len(vals) == 1:
        if vals[0] > 0xFFFFFFFF:
            return None
        packed = vals[0]
    elif len(vals) == 2:
        if vals[0] > 0xFF or vals[1] > 0xFFFFFF:
            return None
        packed = (vals[0] << 24) | vals[1]
    elif len(vals) == 3:
        if vals[0] > 0xFF or vals[1] > 0xFF or vals[2] > 0xFFFF:
            return None
        packed = (vals[0] << 24) | (vals[1] << 16) | vals[2]
    else:
        if any(v > 0xFF for v in vals):
            return None
        packed = (vals[0] << 24) | (vals[1] << 16) | (vals[2] << 8) | vals[3]
    return ipaddress.IPv4Address(packed)


def validate_outbound_url(
    raw: str | None,
    *,
    allow_private_networks: bool | None = None,
    allow_loopback: bool | None = None,
    resolve_dns: bool | None = None,
) -> str:
    """校验服务端外发 HTTP(S) URL，阻断元数据/回环/高危管理端口（默认兼容 NAS 局域网私有网段）。"""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("URL 不能为空")
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("URL 必须以 http:// 或 https:// 开头")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("URL 缺少有效主机名")

    if host in _BLOCKED_HOSTNAMES:
        raise ValueError(f"禁止访问受保护地址：{host}")

    port = parsed.port or (443 if scheme == "https" else 80)
    if port in _BLOCKED_PORTS:
        raise ValueError(f"禁止访问高危服务端口：{port}")

    allow_priv = (
        settings.outbound_allow_private_networks
        if allow_private_networks is None
        else bool(allow_private_networks)
    )
    allow_lb = (
        settings.outbound_allow_loopback
        if allow_loopback is None
        else bool(allow_loopback)
    )
    # 兼容环境变量动态覆盖（方便测试或临时开关）
    env_lb = os.getenv("OUTBOUND_ALLOW_LOOPBACK")
    if allow_loopback is None and env_lb is not None and env_lb.strip() != "":
        allow_lb = env_lb.strip().lower() in ("1", "true", "yes", "on")
    env_priv = os.getenv("OUTBOUND_ALLOW_PRIVATE_NETWORKS")
    if allow_private_networks is None and env_priv is not None and env_priv.strip() != "":
        allow_priv = env_priv.strip().lower() in ("1", "true", "yes", "on")

    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        if not allow_lb:
            raise ValueError("禁止访问 localhost 回环地址")

    try:
        ip_obj = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip_obj = _parse_nonstandard_ipv4(host)

    # P0-R4: 默认始终执行 DNS 解析以拦截解析到云元数据（169.254.169.254/100.100.100.200）与回环（127.0.0.1/::1）的恶意域名；
    # 仅在 allow_priv=True 且调用方未显式要求 resolve_dns=True 且目标为无点号容器短主机名（如 emby/jellyfin）时容忍 DNS 解析失败。
    eff_resolve_dns = True if resolve_dns is None else bool(resolve_dns)

    if ip_obj is not None:
        _check_ip_allowed(ip_obj, allow_private=allow_priv, allow_loopback=allow_lb)
    elif eff_resolve_dns:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            for info in infos:
                addr = info[4][0]
                resolved_ip = ipaddress.ip_address(addr)
                # v2.38.2 P2-1: 真实域名经 Clash/Mihomo 透明代理 Fake-IP (198.18.0.0/15) 解析时放行，
                # 字面 IP 198.18.x.x 及全部 RFC1918/CGNAT/回环/元数据地址仍严格拦截
                _check_ip_allowed(resolved_ip, allow_private=allow_priv, allow_loopback=allow_lb, allow_fake_ip=True)
        except ValueError:
            raise
        except OSError as exc:
            is_hex_literal = (
                host.startswith("0x")
                and len(host) > 2
                and all(ch in "0123456789abcdef" for ch in host[2:])
            )
            is_short_container_host = (
                ("." not in host)
                and (":" not in host)
                and any(ch.isalpha() for ch in host)
                and (not is_hex_literal)
            )
            if allow_priv and resolve_dns is None and is_short_container_host:
                logger.warning("DNS 解析容器短主机名失败（内网模式放行交由下游处理）host=%s err=%s", host, exc)
            else:
                raise ValueError(f"无法解析目标主机域名：{host}") from exc

    return text


def safe_read_bounded_response(
    resp: Any,
    *,
    max_bytes: int = 10 * 1024 * 1024,
) -> bytes:
    """安全有界读取 requests.Response 流，超过 max_bytes 直接中止防内存 OOM。"""
    cap = max(1024, int(max_bytes))
    content_len = str(resp.headers.get("content-length") or "").strip() if hasattr(resp, "headers") and resp.headers else ""
    if content_len.isdigit() and int(content_len) > cap:
        raise ValueError(f"响应体体积 {content_len} 字节超过安全上限 {cap} 字节")
    if hasattr(resp, "iter_content"):
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > cap:
                raise ValueError(f"响应体体积超过安全上限 {cap} 字节，已中止读取")
            chunks.append(chunk)
        return b"".join(chunks)
    raw = getattr(resp, "content", None)
    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
    else:
        data = str(getattr(resp, "text", "") or "").encode("utf-8", errors="replace")
    if len(data) > cap:
        raise ValueError(f"响应体体积超过安全上限 {cap} 字节，已中止读取")
    return data


def safe_http_request_bounded(
    session_or_requests: Any,
    method: str,
    url: str,
    *,
    max_bytes: int = 10 * 1024 * 1024,
    max_redirects: int = 3,
    allow_private_networks: bool | None = None,
    allow_loopback: bool | None = None,
    resolve_dns: bool | None = None,
    **kwargs: Any,
) -> tuple[Any, bytes]:
    """逐跳 SSRF 校验 + allow_redirects=False + stream=True 有界读取响应体。"""
    from urllib.parse import urljoin

    current_url = validate_outbound_url(
        url,
        allow_private_networks=allow_private_networks,
        allow_loopback=allow_loopback,
        resolve_dns=resolve_dns,
    )
    req_kwargs = dict(kwargs)
    req_kwargs["allow_redirects"] = False
    req_kwargs["stream"] = True
    method_upper = method.upper()
    method_fn = getattr(session_or_requests, method_upper.lower(), None)

    for hop in range(max(0, int(max_redirects)) + 1):
        if callable(method_fn):
            resp = method_fn(current_url, **req_kwargs)
        else:
            resp = session_or_requests.request(method_upper, current_url, **req_kwargs)
        if getattr(resp, "status_code", 200) in (301, 302, 303, 307, 308):
            location = str((getattr(resp, "headers", None) or {}).get("location") or "").strip()
            if hasattr(resp, "close"):
                resp.close()
            if not location or hop >= max_redirects:
                raise ValueError("重定向次数过多或缺少 Location 响应头")
            current_url = validate_outbound_url(
                urljoin(current_url, location),
                allow_private_networks=allow_private_networks,
                allow_loopback=allow_loopback,
                resolve_dns=resolve_dns,
            )
            continue
        try:
            body = safe_read_bounded_response(resp, max_bytes=max_bytes)
            return resp, body
        finally:
            if hasattr(resp, "close"):
                resp.close()
    raise ValueError("重定向次数过多")


# ---------------------------------------------------------------- 3. 本地整理目录白名单校验

_FORBIDDEN_LOCAL_ROOTS: tuple[str, ...] = (
    "/etc",
    "/proc",
    "/sys",
    "/dev",
    "/root",
    "/boot",
    "/bin",
    "/sbin",
    "/usr",
    "/lib",
    "/var",
    "/app/backend/data",
    "/app/backend/app",
)


def get_allowed_local_roots() -> list[Path]:
    raw = os.getenv("MONITOR_LOCAL_ALLOWED_ROOTS")
    if raw is None:
        raw = str(getattr(settings, "monitor_local_allowed_roots", "") or "")
    roots: list[Path] = []
    for part in str(raw).split(","):
        cleaned = part.strip()
        if cleaned:
            roots.append(Path(cleaned).resolve())
    return roots


def is_path_within(path: Path | str, root: Path | str, *, strict_child: bool = False) -> bool:
    """基于 realpath (Path.resolve) 的包含校验，防御 `..` 与符号链接逃逸。"""
    try:
        resolved_path = Path(path).resolve()
        resolved_root = Path(root).resolve()
    except OSError as exc:
        logger.debug("is_path_within resolve failed path=%s: %s", path, exc)
        return False
    if strict_child and resolved_path == resolved_root:
        return False
    try:
        return resolved_path.is_relative_to(resolved_root)
    except AttributeError:
        # Python < 3.9 fallback
        return str(resolved_path).startswith(str(resolved_root) + os.sep) or (
            not strict_child and resolved_path == resolved_root
        )


def validate_local_organize_path(raw_path: str | None, *, field_name: str = "dir_path") -> str:
    """校验本地监控整理路径：禁止系统敏感目录，并限制在 MONITOR_LOCAL_ALLOWED_ROOTS 允许根内。"""
    text = str(raw_path or "").strip()
    if not text:
        raise ValueError(f"{field_name} 不能为空")

    # 允许测试环境中使用 pytest tmp_path（Windows 盘符或 /tmp/pytest-...）
    is_testing = os.getenv("XXM_TESTING", "").strip().lower() in ("1", "true", "yes")
    norm_posix = text.replace("\\", "/")

    # 无论是否测试模式，始终禁止系统敏感路径与应用密钥目录
    for forbidden in _FORBIDDEN_LOCAL_ROOTS:
        if norm_posix == forbidden or norm_posix.startswith(forbidden + "/"):
            raise ValueError(f"安全限制：不允许将敏感系统目录 {forbidden} 作为本地整理路径")

    # 校验 resolved 路径是否落入敏感目录（防止通过 /media/../etc 绕过）
    try:
        resolved = Path(text).resolve()
    except OSError as exc:
        raise ValueError(f"无效路径：{exc}") from exc

    resolved_posix = resolved.as_posix()
    for forbidden in _FORBIDDEN_LOCAL_ROOTS:
        if resolved_posix == forbidden or resolved_posix.startswith(forbidden + "/"):
            raise ValueError(f"安全限制：不允许访问敏感系统目录 {forbidden}")

    # 禁止直接将 app_data_dir（含 secrets.json / app.db）作为整理源或目标
    try:
        app_data_resolved = Path(settings.resolved_app_data_dir).resolve()
        if resolved == app_data_resolved or resolved.is_relative_to(app_data_resolved):
            # 允许测试时若显式指定了 MONITOR_LOCAL_ALLOWED_ROOTS 包含它则放行，否则拒绝
            explicit_env = os.getenv("MONITOR_LOCAL_ALLOWED_ROOTS", "").strip()
            if not explicit_env:
                raise ValueError("安全限制：不允许将应用数据目录（含密钥与数据库）作为本地整理路径")
    except ValueError:
        raise
    except OSError as exc:
        logger.debug("validate_local_organize_path app_data_dir resolve skipped: %s", exc)

    allowed_roots = get_allowed_local_roots()
    if allowed_roots:
        if any(is_path_within(resolved, root) for root in allowed_roots):
            return text
        if is_testing and os.getenv("MONITOR_LOCAL_ALLOWED_ROOTS") is None:
            # 单元测试默认用 pytest tmp_path（未显式设环境变量时放行临时测试目录，仍拦截 /etc 与 app_data_dir）
            return text
        allowed_display = ", ".join(str(r) for r in allowed_roots)
        raise ValueError(
            f"本地路径 {text} 不在允许的根目录下（当前允许：{allowed_display}，可通过环境变量 MONITOR_LOCAL_ALLOWED_ROOTS 调整）"
        )
    # P1-R10 (m-13): MONITOR_LOCAL_ALLOWED_ROOTS="" 显式清空时必须 Fail-Closed，严禁退化放行任意宿主机路径
    if is_testing and os.getenv("MONITOR_LOCAL_ALLOWED_ROOTS") is None:
        return text
    raise ValueError(
        f"本地路径 {text} 被安全拦截：当前未配置任何允许的本地根目录（MONITOR_LOCAL_ALLOWED_ROOTS 为空）"
    )


def validate_strm_root_path(raw_path: str | None) -> str:
    """P0-1: 校验 STRM 根目录路径，封堵通过设置 strm_root_dir 越权读取 app_data_dir/secrets.json 或系统目录。

    规则：
    1. 禁止 _FORBIDDEN_LOCAL_ROOTS 及其子目录，亦禁止把它们包进父目录（如 `/`、`/app`、`/app/backend`）；
    2. 禁止与 `settings.resolved_app_data_dir` 重叠（相等、子目录或包含 app_data_dir 的祖先目录）；
    3. 生产环境优先受 `MONITOR_LOCAL_ALLOWED_ROOTS` 白名单与默认 `/strm` 根约束；单测 `XXM_TESTING=1` 下放行 pytest 临时目录。
    """
    text = str(raw_path or "").strip()
    if not text:
        raise ValueError("STRM 生成目录不能为空")

    is_testing = os.getenv("XXM_TESTING", "").strip().lower() in ("1", "true", "yes")
    norm_posix = text.replace("\\", "/")
    if norm_posix.rstrip("/") == "":
        raise ValueError("安全限制：不允许将文件系统根目录 / 设为 STRM 生成目录")
    if any(seg == ".." for seg in norm_posix.split("/")):
        raise ValueError("安全限制：STRM 目录不允许包含 '..' 路径遍历段")

    # 1. 静态拦截敏感目录及其父级（例如 /app 或 /app/backend）
    norm_clean = norm_posix.rstrip("/")
    for forbidden in _FORBIDDEN_LOCAL_ROOTS:
        if (
            norm_clean == forbidden
            or norm_clean.startswith(forbidden + "/")
            or forbidden.startswith(norm_clean + "/")
        ):
            raise ValueError(f"安全限制：STRM 目录不允许与受保护系统目录 {forbidden} 重叠")

    try:
        resolved = Path(text).resolve()
    except OSError as exc:
        raise ValueError(f"无效的 STRM 目录路径：{exc}") from exc

    resolved_posix = resolved.as_posix().rstrip("/") or "/"
    if resolved_posix == "/":
        raise ValueError("安全限制：不允许将文件系统根目录 / 设为 STRM 生成目录")
    for forbidden in _FORBIDDEN_LOCAL_ROOTS:
        if (
            resolved_posix == forbidden
            or resolved_posix.startswith(forbidden + "/")
            or forbidden.startswith(resolved_posix + "/")
        ):
            raise ValueError(f"安全限制：STRM 目录不允许与受保护系统目录 {forbidden} 重叠")

    # 2. 强制拦截与 app_data_dir 的任何重叠（包含、相等或被包含，杜绝 secrets.json / app.db 暴露）
    try:
        app_data_resolved = Path(settings.resolved_app_data_dir).resolve()
        if (
            resolved == app_data_resolved
            or resolved.is_relative_to(app_data_resolved)
            or app_data_resolved.is_relative_to(resolved)
        ):
            raise ValueError("安全限制：STRM 目录不允许指向或包含应用数据目录（含密钥与数据库）")
    except ValueError:
        raise
    except OSError as exc:
        raise ValueError(f"安全限制：无法校验应用数据目录边界：{exc}") from exc

    # 3. 常规允许根：默认 /strm 及其子目录 + MONITOR_LOCAL_ALLOWED_ROOTS（严禁字符串前缀捷径，仅认 resolve 后归属）
    allowed_roots = get_allowed_local_roots()
    strm_default_root = Path("/strm").resolve()
    if is_path_within(resolved, strm_default_root):
        return text
    if allowed_roots and any(is_path_within(resolved, root) for root in allowed_roots):
        return text
    if is_testing and os.getenv("MONITOR_LOCAL_ALLOWED_ROOTS") is None:
        return text
    # m-13: MONITOR_LOCAL_ALLOWED_ROOTS="" 时 Fail-Closed（仅允许 /strm），禁止退化为全盘放行
    allowed_display = ", ".join(["/strm", *(str(r) for r in allowed_roots)])
    raise ValueError(
        f"STRM 目录 {text} 不在允许的根目录下（当前允许：{allowed_display}，可通过环境变量 MONITOR_LOCAL_ALLOWED_ROOTS 调整）"
    )


# ---------------------------------------------------------------- 4. 正则 ReDoS 防护

MAX_USER_REGEX_LENGTH = 512
_NESTED_QUANTIFIER_RE = re.compile(
    r"\((?:[^()\\]|\\.)*[*+?][^()]*\)\s*(?:[*+?]|\{\d+,\d*\})"
)
_REPEATED_ALTERNATION_RE = re.compile(
    r"\((?:[^()\\]|\\.)*\|(?:[^()\\]|\\.)*\)\s*(?:[*+?]|\{\d+,\d*\})"
)
_REPEATED_BACKREF_RE = re.compile(r"\\[1-9]\d*\s*(?:[*+?]|\{\d+,\d*\})")
_ADJACENT_WILDCARD_RE = re.compile(r"(?:\.\*|\.\+){2,}")


def validate_safe_regex(pattern: str, *, max_length: int = MAX_USER_REGEX_LENGTH) -> None:
    """BUG-019: 静态拦截常见灾难性回溯（ReDoS）正则模式并校验长度与语法。"""
    text = str(pattern or "")
    if not text:
        return
    if len(text) > max_length:
        raise ValueError(f"正则表达式长度超出上限（最大 {max_length} 字符）")
    if _NESTED_QUANTIFIER_RE.search(text):
        raise ValueError("正则表达式包含高危嵌套量词（可能导致 ReDoS 回溯卡死），已拒绝")
    if _REPEATED_ALTERNATION_RE.search(text) and any(tok in text for tok in (".*", ".+", "\\w+", "\\d+", "\\s+")):
        raise ValueError("正则表达式包含高危重复分支量词（可能导致 ReDoS），已拒绝")
    if _REPEATED_BACKREF_RE.search(text):
        raise ValueError("正则表达式包含高危重复反向引用（可能导致 ReDoS），已拒绝")
    if _ADJACENT_WILDCARD_RE.search(text):
        raise ValueError("正则表达式包含连续通配量词（可能导致 ReDoS），已拒绝")
    try:
        re.compile(text)
    except re.error as exc:
        raise ValueError(f"正则表达式语法错误：{exc}") from exc


def safe_compile_regex(
    pattern: str,
    flags: int = 0,
    *,
    max_length: int = MAX_USER_REGEX_LENGTH,
) -> re.Pattern[str]:
    """BUG-019: 经 ReDoS 静态安全护栏校验后再编译用户正则。"""
    text = str(pattern or "")
    validate_safe_regex(text, max_length=max_length)
    return re.compile(text, flags)


def safe_regex_search(
    compiled: re.Pattern[str] | None,
    text: str,
    *,
    max_input_len: int = 4096,
) -> re.Match[str] | None:
    """BUG-019: 限制单次正则匹配的输入文本长度，防止超长文件名触发二次方回溯。"""
    if compiled is None:
        return None
    raw = str(text or "")
    if len(raw) > max_input_len:
        raw = raw[:max_input_len]
    return compiled.search(raw)


# ---------------------------------------------------------------- 5. Trusted Proxy IP 与日志脱敏

_SENSITIVE_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "secret",
        "key",
        "api_key",
        "apikey",
        "password",
        "passwd",
        "cookie",
        "authorization",
        "access_token",
        "refresh_token",
        "sig",
        "signature",
        "ticket",
        "edge_ticket",
    }
)


def _trusted_proxy_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = os.getenv("TRUSTED_PROXIES")
    if raw is None:
        raw = str(getattr(settings, "trusted_proxies", "127.0.0.1/32,::1/128") or "")
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError as exc:
            logger.debug("skip invalid trusted proxy cidr=%s: %s", item, exc)
            continue
    return nets


def _is_trusted_proxy(peer_ip: str) -> bool:
    if not peer_ip:
        return False
    try:
        addr = ipaddress.ip_address(peer_ip.strip())
    except ValueError as exc:
        logger.debug("invalid peer_ip=%s: %s", peer_ip, exc)
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in _trusted_proxy_networks())


def resolve_client_ip(peer_ip: str | None, x_forwarded_for: str | None, x_real_ip: str | None = None) -> str:
    """仅当直连对端在 TRUSTED_PROXIES 内时才采信 X-Forwarded-For / X-Real-IP。"""
    peer = str(peer_ip or "").strip()
    if _is_trusted_proxy(peer):
        if x_forwarded_for:
            # 取 XFF 链中从右往左第一个非可信代理 IP（防止客户端伪造最左端 XFF）
            hops = [h.strip() for h in x_forwarded_for.split(",") if h.strip()]
            for hop in reversed(hops):
                if not _is_trusted_proxy(hop):
                    return hop
            if hops:
                return hops[0]
        if x_real_ip and x_real_ip.strip():
            return x_real_ip.strip()
    return peer


def get_client_ip(request: Any) -> str | None:
    """供 FastAPI 路由与审计日志统一获取真实客户端 IP。"""
    if request is None:
        return None
    peer = request.client.host if getattr(request, "client", None) else ""
    headers = getattr(request, "headers", None) or {}
    xff = headers.get("x-forwarded-for")
    xri = headers.get("x-real-ip")
    resolved = resolve_client_ip(peer, xff, xri)
    return resolved or None


def sanitize_query_string(raw_query: str) -> str:
    """打码 access log 中的敏感 query 参数（如 webhook ?token= / ?secret=）。"""
    if not raw_query or raw_query == "-":
        return "-"
    try:
        pairs = parse_qsl(raw_query, keep_blank_values=True)
    except Exception:
        return raw_query
    if not pairs:
        return raw_query
    masked: list[tuple[str, str]] = []
    changed = False
    for k, v in pairs:
        kl = k.lower()
        if kl in _SENSITIVE_QUERY_KEYS or any(tok in kl for tok in ("token", "secret", "password", "key", "cookie", "ticket")):
            masked.append((k, "***"))
            changed = True
        else:
            masked.append((k, v))
    return urlencode(masked) if changed else raw_query


_SECRET_TEXT_RE = re.compile(
    r"(?i)(?P<prefix>(?:[?&,\s\"']|\b)(?:api[_-]?key|auth[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|edge[_-]?ticket|token|passcode|password|pwd|secret|key)\s*[=:]\s*)(?P<val>[^&\s\"',;)}\]]+)"
)


def mask_secrets(text: Any) -> str:
    """R2-77: 对任意日志/异常文本中的 api_key/key/token/passcode/pwd/secret 值及 URL 内嵌口令做 *** 脱敏。"""
    raw = str(text or "")
    if not raw:
        return ""
    return _SECRET_TEXT_RE.sub(r"\g<prefix>***", mask_url_credentials(raw))


_ALLOWED_ACCOUNT_PROXY_SCHEMES: frozenset[str] = frozenset({"http", "https", "socks5", "socks5h", "socks4", "socks4a"})


def validate_account_proxy_url(raw: str | None, *, resolve_dns: bool = False) -> str:
    """M-08: 严格校验单账号独立出口代理 URL（协议白名单 + validate_outbound_url 防 SSRF/回环/云元数据/高危端口）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if any(ch in text for ch in ("\r", "\n", "\x00")):
        raise ValueError("代理地址包含非法控制字符")
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").strip().lower()
    if scheme not in _ALLOWED_ACCOUNT_PROXY_SCHEMES:
        raise ValueError("独立代理格式仅支持 http://、https://、socks5://、socks5h://、socks4:// 或 socks4a://")
    if scheme == "socks5":
        normalized = "socks5h://" + text[len("socks5://") :]
    elif scheme == "socks4":
        normalized = "socks4a://" + text[len("socks4://") :]
    else:
        normalized = text
    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError("代理地址缺少有效主机名")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("代理地址端口号不合法") from exc
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    check_url = f"http://{host_fmt}:{port}/" if port else f"http://{host_fmt}/"
    validate_outbound_url(
        check_url,
        allow_private_networks=True,
        allow_loopback=False,
        resolve_dns=resolve_dns,
    )
    return normalized


def normalize_account_proxy_url(raw: str | None) -> str:
    """校验并规范化单账号独立出口代理 URL（非法或命中 SSRF 时降级返回空串，确保运行时安全）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return validate_account_proxy_url(text, resolve_dns=False)
    except ValueError as exc:
        logger.warning("忽略不安全或非法的账号代理配置: %s", mask_url_credentials(str(exc)))
        return ""


_SAFE_HTTP_METHODS: frozenset[str] = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"})
_SAFE_HTTP_REDIRECT_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_SAFE_HTTP_STRIP_ON_CROSS_ORIGIN: frozenset[str] = frozenset(
    {
        "authorization",
        "cookie",
        "referer",
        "proxy-authorization",
        "x-api-key",
        "x-emby-token",
        "x-gotify-key",
    }
)


def safe_http_request(
    method: str,
    url: str,
    *,
    timeout: float = 15.0,
    max_redirects: int = 3,
    max_bytes: int = 2 * 1024 * 1024,
    allow_private_networks: bool | None = None,
    allow_loopback: bool | None = False,
    headers: dict[str, Any] | None = None,
    **kwargs: Any,
):
    """B-12: 插件与出网组件统一安全 HTTP 请求封装：禁自动跳转 + 逐跳 SSRF/DNS 校验 + 跨源剥密头 + 2 MiB 流式体积上限。"""
    from urllib.parse import urljoin
    import requests as _requests

    cur_method = str(method or "GET").strip().upper()
    if cur_method not in _SAFE_HTTP_METHODS:
        raise ValueError(f"不支持的 HTTP 请求方法：{cur_method}")

    current_url = str(url or "").strip()
    cur_headers = {str(k): v for k, v in (headers or {}).items()}
    cur_kwargs = dict(kwargs)
    cur_kwargs.pop("allow_redirects", None)
    cur_kwargs.pop("stream", None)
    eff_timeout = max(1.0, min(60.0, float(timeout or 15.0)))
    eff_max_bytes = max(1024, min(16 * 1024 * 1024, int(max_bytes or (2 * 1024 * 1024))))
    eff_max_redirects = max(0, min(5, int(max_redirects)))

    for hop in range(eff_max_redirects + 1):
        validate_outbound_url(
            current_url,
            allow_private_networks=allow_private_networks,
            allow_loopback=allow_loopback,
        )
        try:
            resp = _requests.request(
                cur_method,
                current_url,
                headers=cur_headers,
                timeout=eff_timeout,
                allow_redirects=False,
                stream=True,
                **cur_kwargs,
            )
        except Exception as exc:
            raise RuntimeError(f"出网请求失败：{mask_secrets(scrub_sensitive_text(str(exc), max_len=240))}") from None

        if int(getattr(resp, "status_code", 0) or 0) in _SAFE_HTTP_REDIRECT_CODES:
            location = str(resp.headers.get("Location") or "").strip()
            try:
                resp.close()
            except Exception as close_exc:
                logger.debug("safe_http_request close redirect resp err=%s", close_exc)
            if not location:
                raise ValueError(f"目标返回空重定向（HTTP {resp.status_code}）")
            if hop >= eff_max_redirects:
                raise ValueError(f"目标重定向次数超过 {eff_max_redirects} 次上限")
            next_url = urljoin(current_url, location)
            if not is_same_origin(current_url, next_url):
                cur_headers = {
                    k: v
                    for k, v in cur_headers.items()
                    if str(k).strip().lower() not in _SAFE_HTTP_STRIP_ON_CROSS_ORIGIN
                }
                cur_kwargs.pop("auth", None)
                cur_kwargs.pop("cookies", None)
            cur_kwargs.pop("params", None)
            if int(resp.status_code) == 303 or (int(resp.status_code) in (301, 302) and cur_method == "POST"):
                cur_method = "GET"
                cur_kwargs.pop("data", None)
                cur_kwargs.pop("json", None)
            current_url = next_url
            continue

        try:
            raw_cl = resp.headers.get("Content-Length") if hasattr(resp, "headers") else None
            if raw_cl:
                try:
                    if int(raw_cl) > eff_max_bytes:
                        raise ValueError(f"响应体超过 {eff_max_bytes // 1024} KB 安全上限")
                except ValueError as cl_exc:
                    if "安全上限" in str(cl_exc):
                        raise
            if hasattr(resp, "iter_content"):
                buf = bytearray()
                for chunk in resp.iter_content(chunk_size=16384):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > eff_max_bytes:
                        raise ValueError(f"响应体超过 {eff_max_bytes // 1024} KB 安全上限")
                resp._content = bytes(buf)
                resp._content_consumed = True
            return resp
        finally:
            try:
                resp.close()
            except Exception as close_exc:
                logger.debug("safe_http_request close resp err=%s", close_exc)

    raise ValueError(f"目标重定向次数超过 {eff_max_redirects} 次上限")
