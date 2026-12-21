"""网络安全、凭据脱敏、路径白名单与正则 ReDoS 防护公共模块。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import ipaddress
import logging
import os
from pathlib import Path
import re
import socket
import threading
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlparse

from app.core.settings import settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 1. 凭据脱敏与占位符判定

_SECRET_KEY_TOKENS: tuple[str, ...] = (
    "cookie", "token", "secret", "password", "passwd", "authorization",
    "api_key", "api-key", "apikey", "push_key", "sendkey", "sckey",
    "fskey", "qywx_key", "qywx_am", "deer_key", "bark_push", "igot_push_key",
    "webhook", "app_key", "appkey", "client_secret", "access_key", "private_key",
    "device_key", "auth", "session_string", "api_hash", "aes_key", "encoding_aes_key",
    "p256dh", "passphrase", "passcode", "smtp_pass", "dd_bot_sign", "signing_key",
    "sign_key", "signature", "sson", "session_key", "bduss", "stoken", "passkey",
)

_NON_SECRET_EXACT_KEYS: frozenset[str] = frozenset({
    "lsdir_cache_path", "strm_scan_path", "static_lsdir_cache_path", "302_path",
    "family_id", "device_name", "client_type", "enabled", "username", "user_id",
    "tg_user_id", "smtp_server", "smtp_ssl", "smtp_email", "smtp_name", "smtp_email_to",
    "tg_api_host", "tg_proxy_host", "tg_proxy_port", "bark_group", "bark_sound",
    "bark_icon", "bark_level", "bark_archive", "bark_url", "qywx_origin",
    "push_plus_user", "push_plus_template", "push_plus_channel", "deer_url",
    "gotify_url", "gotify_priority", "__channel_enabled",
})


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


def _mask_list_secrets(items: list[Any], *, explicit_secret_keys: set[str]) -> list[Any]:
    out_list: list[Any] = []
    for elem in items:
        if isinstance(elem, dict):
            out_list.append(mask_dict_secrets(elem, explicit_secret_keys=explicit_secret_keys))
        elif isinstance(elem, list):
            out_list.append(_mask_list_secrets(elem, explicit_secret_keys=explicit_secret_keys))
        else:
            out_list.append(elem)
    return out_list


def mask_dict_secrets(
    data: dict[str, Any] | None,
    *,
    explicit_secret_keys: Iterable[str] = (),
) -> dict[str, Any]:
    """对字典中的敏感键做脱敏展示（非敏感字段如路径/开关原样保留，支持递归 list）。"""
    if not isinstance(data, dict):
        return {}
    explicit = set(explicit_secret_keys)
    out: dict[str, Any] = {}
    for k, v in data.items():
        if isinstance(v, dict):
            out[k] = mask_dict_secrets(v, explicit_secret_keys=explicit)
        elif isinstance(v, list):
            if is_secret_key(str(k), explicit_secret_keys=explicit):
                out[k] = ["****" for _ in v] if v else []
            else:
                out[k] = _mask_list_secrets(v, explicit_secret_keys=explicit)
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


def _merge_preserved_list_secrets(
    incoming: list[Any],
    existing: list[Any],
    *,
    explicit_secret_keys: set[str],
) -> list[Any]:
    out_list: list[Any] = []
    for idx, elem in enumerate(incoming):
        prev_elem = existing[idx] if idx < len(existing) else None
        if isinstance(elem, dict) and isinstance(prev_elem, dict):
            out_list.append(merge_preserved_secrets(elem, prev_elem, explicit_secret_keys=explicit_secret_keys))
        elif isinstance(elem, list) and isinstance(prev_elem, list):
            out_list.append(_merge_preserved_list_secrets(elem, prev_elem, explicit_secret_keys=explicit_secret_keys))
        else:
            out_list.append(elem)
    return out_list


def merge_preserved_secrets(
    incoming: dict[str, Any] | None,
    existing: dict[str, Any] | None,
    *,
    explicit_secret_keys: Iterable[str] = (),
) -> dict[str, Any]:
    """保存配置时，若敏感字段或任意字段提交的是脱敏占位符（`***`/`abcd****efgh`），自动保留库中原值（R2-33，支持递归 list）。"""
    if not isinstance(incoming, dict):
        return {}
    prev = existing if isinstance(existing, dict) else {}
    explicit = set(explicit_secret_keys)
    merged: dict[str, Any] = {}
    for k, v in incoming.items():
        if isinstance(v, dict) and isinstance(prev.get(k), dict):
            merged[k] = merge_preserved_secrets(v, prev.get(k), explicit_secret_keys=explicit)
        elif isinstance(v, list) and isinstance(prev.get(k), list):
            merged[k] = _merge_preserved_list_secrets(v, prev.get(k), explicit_secret_keys=explicit)
        elif (
            is_masked_secret_placeholder(v) or (isinstance(v, str) and "****" in v)
        ) and (is_secret_key(str(k), explicit_secret_keys=explicit) or k in prev):
            merged[k] = prev.get(k, "")
        else:
            merged[k] = v
    return merged


_SENSITIVE_KEY_ALT = (
    r"SSON|COOKIE_LOGIN_USER|(?:open[_-]?)?(?:access|refresh)[_-]?token|client[_-]?secret|"
    r"(?:x-)?session[_-]?(?:secret|key|string|id)|(?:x-)?(?:api|auth|app|access|private|device)[_-]?key|"
    r"(?:x-)?(?:auth|api|emby|webhook|lease|reply|fid|bot|csrf|xsrf)[_-]?token|"
    r"passkey|passphrase|passcode|b-user-id|signature|password|passwd|pwd|(?:proxy-)?authorization|"
    r"secret|(?:x-)?token|(?:set-)?cookie|api[_-]?hash|edge[_-]?ticket|dd_bot_sign|qywx_am|bark_push|"
    r"smtp_pass|igot_push_key|qywx_key|aes_key|encoding_aes_key|sendkey|sckey|fskey|deer_key|"
    r"sid|ssid|push_key|sign_key|signing_key|webhook|p256dh|x-app-id|x-gotify-key|x-access-token|"
    r"sign|key|auth|UID|CID|SEID|KID|__pus|__puus|BDUSS|STOKEN|verification[_-]?code|code|"
    r"share[_-]?(?:pwd|password)|receive[_-]?code|fid_token_list|license[_-]?key|验证码|提取码|访问码|口令|解压码|解压密码"
)
_CREDENTIAL_RE = re.compile(
    rf"""(?=\w)(?<![a-z0-9_-])(?P<key>{_SENSITIVE_KEY_ALT})(?:\\?["'‘’“”\x60])?\s*[:=：]\s*""",
    re.I,
)
_QUOTED_VALUE = re.compile(r"""(?P<q>["'\x60])(?:\\[\s\S]|(?!(?P=q))[^\\])*(?P=q)""")
_PLAIN_VALUE = re.compile(r"""[^;\s"'&,}\]]+""")
_HEADER_KEYS = {"cookie", "set-cookie", "authorization", "proxy-authorization"}


def is_sensitive_text_key(key: str) -> bool:
    return bool(_CREDENTIAL_RE.fullmatch(key.strip() + "="))


def _mask_query_value(match: re.Match) -> str:
    from urllib.parse import unquote_plus

    key = unquote_plus(match["name"])
    if is_sensitive_text_key(key) or is_secret_key(key):
        if match["value"]:
            return match["prefix"] + "***"
        # Quoted and whitespace-separated values need the full credential scanner.
        return match["prefix"][0] + (key if is_sensitive_text_key(key) else "token") + "="
    return match[0]


def _mask_credentials(text: str) -> str:
    # Scan once, consuming the whole value before looking for another key inside it.
    parts, pos = [], 0
    while match := _CREDENTIAL_RE.search(text, pos):
        start = match.end()
        prefix = text[pos:start]
        if match["key"] in ("验证码", "提取码", "访问码", "口令", "解压码", "解压密码"):
            prefix = text[pos:match.start()] + match["key"] + "："
        parts.append(prefix)
        quote = text[start:start + 1]
        if quoted := _QUOTED_VALUE.match(text, start):
            parts.append(quote + "***" + quote)
            pos = quoted.end()
            continue
        parts.append('"***"' if quote in ("[", "{") else "***")
        if quote in ("[", "{"):
            # Lists of tokens and cookie maps may themselves contain nested values.
            import json
            try:
                _, pos = json.JSONDecoder().raw_decode(text, start)
            except (ValueError, RecursionError):
                # Malformed nested input has no reliable end delimiter. Drop its tail.
                return "".join(parts)
        elif quote in ('"', "'", "\x60", "“", "‘", "\\") or match["key"].lower() in _HEADER_KEYS:
            end = text.find("\n", start)
            pos = len(text) if end < 0 else end
        else:
            value = _PLAIN_VALUE.match(text, start)
            pos = value.end() if value else start
    parts.append(text[pos:])
    return "".join(parts)


_PRIVATE_IPV4_RE = re.compile(
    r"(?<![0-9.])(?:10(?:\.\d{1,3}){3}|127(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
    r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|"
    r"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2})(?![0-9.])"
)
_TG_BOT_TOKEN_PATH_RE = re.compile(r"(/bot)\d+:[A-Za-z0-9_-]{8,}", re.I)
_BEARER_BASIC_RE = re.compile(
    r"""\b(Bearer|Basic)\s+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[A-Za-z0-9_\-./+=]{6,})""", re.I,
)
_JWT_TOKEN_RE = re.compile(r"eyJ[A-Za-z0-9_\-]{12,}\.?[A-Za-z0-9_\-.]*")
_IPV6_HEX_COLON_RE = re.compile(r"[\da-fA-F]:[\da-fA-F]")
_IPV6_ADDR_RE = re.compile(r"(?i)(?<![\da-f:])(?:[\da-f]{0,4}:){2,7}[\da-f]{0,4}(?:%[\w.-]+)?")
_UDS_SOCK_RE = re.compile(r"""(?i)/(?:[^/\s'"<>]+/)*[^/\s'"<>]+\.sock\b""")
# 从固定分隔符开始匹配，避免在长文本的每个位置重复扫描协议名。
_URL_USER_PASSWORD_RE = re.compile(r"://[^/\s@:\"']*:[^/\s@\"']*@")
_URL_USER_RE = re.compile(r"://[^/\s@:\"']*@")
_HTTP_URL_IN_ERR_RE = re.compile(r"(?:https?|socks(?:4a?|5h?))://(?:[^\s/@\"']+@)?([^\s/\"']+)[^\s\"']*", re.I)


def mask_url_credentials(text: Any) -> str:
    """将文本或 URL 中内嵌的 scheme://user:pass@ 或 scheme://user@ 凭据脱敏（含用户名，兼容 http(s)/socks*）。"""
    raw = str(text or "")
    if not raw or "://" not in raw or "@" not in raw:
        return raw
    # 两种形式互斥，固定替换串避免每次命中都回调 Python。
    masked = _URL_USER_PASSWORD_RE.sub("://***:***@", raw)
    return _URL_USER_RE.sub("://***@", masked)


_INBOUND_EMBY_TOKEN_PATH_RE = re.compile(r"^(/api/inbound/emby/+)[^/]+", re.IGNORECASE)


def redact_access_path(path: str | None) -> str:
    """脱敏访问日志与异常日志中的路径型入站令牌（如 `/api/inbound/emby/<TOKEN>`，兼容多斜杠与大小写）。"""
    raw = str(path or "")
    if not raw:
        return ""
    return _INBOUND_EMBY_TOKEN_PATH_RE.sub(r"\1<REDACTED>", raw)


def scrub_sensitive_text(text: str | None, *, max_len: int = 240) -> str:
    """F-063 N.4 / M-08 / F-M03: 清洗错误文本里的多盘凭据、Header/JSON 键值、URL 账密与私网 IP，确保零明文落日志。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    cleaned = mask_secrets(raw)
    if "/bot" in cleaned.lower():
        cleaned = _TG_BOT_TOKEN_PATH_RE.sub(r"\1<REDACTED>", cleaned)
    if "::" in cleaned or (":" in cleaned and _IPV6_HEX_COLON_RE.search(cleaned)):
        def mask_v6(match):
            try:
                address = ipaddress.IPv6Address(match[0].split("%", 1)[0])
            except ValueError:
                return match[0]
            return "<private_ip>" if address.is_private or address.is_link_local or address.is_loopback else match[0]

        cleaned = _IPV6_ADDR_RE.sub(mask_v6, cleaned)
    if ".sock" in cleaned.lower():
        cleaned = _UDS_SOCK_RE.sub("<uds>", cleaned)
    # 内网/回环 IPv4 脱敏
    if "." in cleaned:
        cleaned = _PRIVATE_IPV4_RE.sub("<private_ip>", cleaned)
    return cleaned[:max_len]


def humanize_adapter_error(exc: BaseException | str) -> str:
    """R2-35 / M-08 / US-P1-03: 把 requests/HTTP/编码等底层原始异常转成可读中文消息，URL 仅保留脱敏域名，不泄露账密、私网 IP 与内部路径。"""
    raw = mask_url_credentials(str(exc or "").strip())
    if not raw:
        return "请求失败，请稍后重试"
    lower = raw.lower()
    host_match = _HTTP_URL_IN_ERR_RE.search(raw)
    host_hint = ""
    if host_match:
        safe_host = scrub_sensitive_text(host_match.group(1), max_len=80)
        if safe_host and safe_host != "<private_ip>":
            host_hint = f"（{safe_host}）"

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
    if "sslerror" in lower or "certificate verify failed" in lower or "ssl:" in lower:
        return f"上游 HTTPS 证书校验失败{host_hint}，请检查网络或证书配置"
    if "proxyerror" in lower or "unable to connect to proxy" in lower:
        return f"出站代理连接失败{host_hint}，请检查系统代理设置"
    if (
        "connection refused" in lower
        or "failed to establish a new connection" in lower
        or "name or service not known" in lower
        or "getaddrinfo failed" in lower
        or "remotedisconnected" in lower
        or "max retries exceeded" in lower
        or "connectionpool(" in lower
    ):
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
_BLOCKED_IPV6 = (ipaddress.ip_network("2001:db8::/32"), ipaddress.ip_network("64:ff9b::/96"))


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
    if any(ip_obj in network for network in _BLOCKED_IPV6):
        raise ValueError("禁止访问文档地址或 NAT64 转换地址")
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
    check_active: Any = None,
    max_bytes: int = 10 * 1024 * 1024,
) -> bytes:
    """安全有界读取 requests.Response 流，超过 max_bytes 直接中止防内存 OOM。"""
    cap = max(1, int(max_bytes))
    content_len = str(resp.headers.get("content-length") or resp.headers.get("Content-Length") or "").strip() if hasattr(resp, "headers") and resp.headers else ""
    if content_len.isdigit() and int(content_len) > cap:
        raise ValueError(f"响应体体积 {content_len} 字节超过安全上限 {cap} 字节")
    # 已缓冲的 Response 可能没有底层流，仍需执行同一字节上限。
    if isinstance(getattr(resp, "_content", None), bytes) and getattr(resp, "_content_consumed", True):
        resp._content_consumed = True
        if len(resp.content) > cap:
            raise ValueError(f"响应体体积超过安全上限 {cap} 字节，已中止读取")
        return resp.content
    if hasattr(resp, "iter_content"):
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content(chunk_size=65536):
            if check_active:
                check_active()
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


def _proxy_is_private_or_loopback(proxy_url: str | None) -> bool:
    """判断代理服务器本身是否位于私网/回环/CGNAT/链路本地网段（如宿主机或局域网 Clash/Mihomo）。"""
    text = str(proxy_url or "").strip()
    if not text:
        return False
    try:
        host = (urlparse(text).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return True
    if not host:
        return False
    if (
        host in ("localhost", "localhost.localdomain", "host.docker.internal")
        or host.endswith(".localhost")
        or host.endswith(".local")
    ):
        return True
    try:
        ip_obj = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip_obj = _parse_nonstandard_ipv4(host)
    if ip_obj is not None:
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            ip_obj = ip_obj.ipv4_mapped
        return bool(
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or (isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK)
        )
    return "." not in host and ":" not in host


def validate_archive_budget(data: bytes, *, max_entries: int = 1024, max_bytes: int = 64 << 20) -> None:
    """Preflight downloaded ZIPs before handing them to a consumer. Never extract to disk."""
    import io
    import stat
    import zipfile

    # ZipFile eagerly allocates one object per central-directory entry.
    if data.count(b"PK\x01\x02") > max_entries:
        raise ValueError("归档条目数超过安全上限")
    if max_bytes < 0 or max_entries < 0:
        raise ValueError("归档预算无效")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if len(archive.filelist) > max_entries:
                raise ValueError("归档条目数超过安全上限")
            names, remaining = set(), max_bytes
            for info in archive.infolist():
                name = info.filename.replace("\\", "/").rstrip("/")
                parts = name.split("/")
                mode = stat.S_IFMT(info.external_attr >> 16)
                if (len(name) > 1024 or len(parts) > 32 or ":" in name or name in names
                        or any(part in ("", ".", "..") for part in parts)
                        or mode not in (0, stat.S_IFREG, stat.S_IFDIR) or info.flag_bits & 1
                        or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                    raise ValueError("归档条目无效")
                names.add(name)
                remaining -= info.file_size
                if remaining < 0 or info.file_size > max(1 << 20, info.compress_size * 100):
                    raise ValueError("归档解压体积或压缩比超过安全上限")
            remaining = max_bytes
            for info in archive.infolist():
                with archive.open(info) as stream:
                    while chunk := stream.read(min(65536, remaining + 1)):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise ValueError("归档实际解压体积超过安全上限")
    except (zipfile.BadZipFile, NotImplementedError, EOFError) as exc:
        raise ValueError("归档格式无效") from exc


_CROSS_ORIGIN_SECRET = re.compile(
    r"auth|cookie|token|secret|credential|api[-_]?key|signature|ticket|session|password|"
    r"^(?:host|origin|referer|forwarded|x-forwarded-.*|x-real-ip|x-app-id|.*[-_]key)$", re.I,
)


def _strip_redirect_credentials(method: str, target: str, kwargs: dict) -> None:
    if (method not in {"GET", "HEAD", "OPTIONS"} or urlparse(target).username is not None
            or any(kwargs.get(k) is not None for k in ("data", "json", "files"))):
        raise ValueError("禁止跨源重放写请求或凭据")
    kwargs["headers"] = {k: v for k, v in (kwargs.get("headers") or {}).items()
                         if not _CROSS_ORIGIN_SECRET.search(str(k).strip())}
    for key in ("cookies", "auth", "cert", "hooks"):
        kwargs.pop(key, None)


def safe_http_request_bounded(
    session_or_requests: Any,
    method: str,
    url: str,
    *,
    max_bytes: int = 10 * 1024 * 1024,
    max_redirects: int = 3,
    return_redirect: bool = False,
    check_active: Any = None,
    allow_private_networks: bool | None = None,
    allow_loopback: bool | None = None,
    resolve_dns: bool | None = None,
    **kwargs: Any,
) -> tuple[Any, bytes]:
    """逐跳 SSRF 校验 + allow_redirects=False + stream=True 有界读取响应体。"""
    from urllib.parse import urljoin
    import requests as _req_mod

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
    if method_upper not in _SAFE_HTTP_METHODS:
        raise ValueError("不支持的 HTTP 请求方法")
    method_fn = getattr(session_or_requests, method_upper.lower(), None)
    if session_or_requests is None:
        session_or_requests = _req_mod
    hop_allow_private = allow_private_networks
    hop_allow_loopback = allow_loopback
    hop_resolve_dns = resolve_dns

    for hop in range(max(0, int(max_redirects)) + 1):
        if hop > 0:
            req_kwargs.pop("params", None)
        if check_active:
            check_active()
        if callable(method_fn):
            resp = method_fn(current_url, **req_kwargs)
        else:
            resp = session_or_requests.request(method_upper, current_url, **req_kwargs)
        if getattr(resp, "status_code", 200) in _SAFE_HTTP_REDIRECT_CODES:
            resp_hdrs = getattr(resp, "headers", None) or {}
            location = str(resp_hdrs.get("location") or resp_hdrs.get("Location") or "").strip()
            if hasattr(resp, "close"):
                resp.close()
            if return_redirect and max_redirects == 0:
                return resp, b""
            if not location or hop >= max_redirects:
                raise ValueError("重定向次数过多或缺少 Location 响应头")
            next_url = urljoin(current_url, location)
            if (resp.status_code == 303 and method_upper != "HEAD") or (
                    resp.status_code in (301, 302) and method_upper == "POST"):
                method_upper = "GET"
                method_fn = None
                for key in ("data", "json", "files"):
                    req_kwargs.pop(key, None)
                req_kwargs["headers"] = {k: v for k, v in (req_kwargs.get("headers") or {}).items()
                                         if str(k).lower() not in {"content-length", "content-type", "transfer-encoding"}}
            if not is_same_origin(current_url, next_url):
                # US-P0-05 / RR-P1-03: 跨源重定向强禁私网与回环、剥离认证头，隔离 Session 级头/Cookie，并按新目标重算代理与本地 DNS 校验
                from app.core import outbound as _outbound_mod

                hop_allow_private = False
                hop_allow_loopback = False
                eff_proxies = dict(getattr(session_or_requests, "proxies", None) or {})
                if isinstance(req_kwargs.get("proxies"), dict):
                    eff_proxies.update(req_kwargs["proxies"])
                session_or_requests = _req_mod
                method_fn = None
                _strip_redirect_credentials(method_upper, next_url, req_kwargs)
                no_proxy_rules = _outbound_mod.load_outbound_proxy_config().get("no_proxy")
                if _outbound_mod.is_no_proxy_target(next_url, no_proxy_rules):
                    req_kwargs.pop("proxies", None)
                    hop_resolve_dns = True
                else:
                    selected_proxy = _req_mod.utils.select_proxy(next_url, eff_proxies) if eff_proxies else None
                    if not selected_proxy:
                        req_kwargs.pop("proxies", None)
                        hop_resolve_dns = True
                    else:
                        req_kwargs["proxies"] = eff_proxies
                        if _proxy_is_private_or_loopback(selected_proxy):
                            hop_resolve_dns = True
            current_url = validate_outbound_url(
                next_url,
                allow_private_networks=hop_allow_private,
                allow_loopback=hop_allow_loopback,
                resolve_dns=hop_resolve_dns,
            )
            continue
        try:
            body = safe_read_bounded_response(resp, max_bytes=max_bytes, check_active=check_active)
            if body.startswith((b"PK\x03\x04", b"PK\x05\x06")):
                validate_archive_budget(body, max_bytes=min(max_bytes * 16, 64 << 20))
            if isinstance(resp, _req_mod.Response) or hasattr(resp, "_content"):
                resp._content = body
                resp._content_consumed = True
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
        from urllib.parse import unquote

        resolved_root = Path(root).resolve()
        candidate = os.fspath(path)
        for _ in range(4):
            resolved = Path(candidate).resolve()
            if not resolved.is_relative_to(resolved_root) or (strict_child and resolved == resolved_root):
                return False
            if os.name != "nt" and "\\" in candidate:
                candidate = candidate.replace("\\", "/")
                continue
            decoded = unquote(candidate, errors="strict")
            if candidate == decoded:
                return True
            candidate = decoded
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        logger.debug("is_path_within resolve failed: %s", type(exc).__name__)
    return False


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


def validate_strm_root_path(raw_path: str | None, *, default_root: str = "/strm") -> str:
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
    strm_default_root = Path(default_root).resolve()
    if is_path_within(resolved, strm_default_root):
        return text
    if allowed_roots and any(is_path_within(resolved, root) for root in allowed_roots):
        return text
    if is_testing and os.getenv("MONITOR_LOCAL_ALLOWED_ROOTS") is None:
        return text
    # m-13: MONITOR_LOCAL_ALLOWED_ROOTS="" 时 Fail-Closed（仅允许 /strm），禁止退化为全盘放行
    allowed_display = ", ".join([default_root, *(str(r) for r in allowed_roots)])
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


_proxy_lock = threading.Lock()
_proxy_override: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] | None = None


def _parse_proxy_networks(cidrs: Iterable[str]) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in cidrs:
        item = part.strip()
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError as exc:
            logger.debug("skip invalid trusted proxy cidr=%s: %s", item, exc)
            continue
    return tuple(nets)


def set_trusted_proxy_cidrs_override(cidrs: Sequence[str] | None) -> None:
    """None restores legacy settings. An empty V2 policy trusts no proxy."""
    global _proxy_override
    networks = None if cidrs is None else _parse_proxy_networks(cidrs)
    with _proxy_lock:
        _proxy_override = networks


def _trusted_proxy_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    with _proxy_lock:
        if _proxy_override is not None:
            return _proxy_override
    raw = os.getenv("TRUSTED_PROXIES")
    if raw is None:
        raw = str(getattr(settings, "trusted_proxies", "127.0.0.1/32,::1/128") or "")
    return _parse_proxy_networks(raw.split(","))


def _is_trusted_proxy(
    peer_ip: str,
    networks: Sequence[ipaddress.IPv4Network | ipaddress.IPv6Network] | None = None,
) -> bool:
    if not peer_ip:
        return False
    try:
        addr = ipaddress.ip_address(peer_ip.strip())
    except ValueError as exc:
        logger.debug("invalid peer_ip=%s: %s", peer_ip, exc)
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if networks is None:
        networks = _trusted_proxy_networks()
    return any(addr in net for net in networks)


_LOCAL_UDS_NETWORKS = _parse_proxy_networks(("127.0.0.1/32", "::1/128"))


def resolve_client_ip(
    peer_ip: str,
    x_forwarded_for: str | None = None,
    x_real_ip: str | None = None,
    *,
    trusted_proxies: Iterable[str] | None = None,
    trust_local_uds_hop: bool = False,
) -> str:
    """仅当直连对端在当前可信代理名单内时才采信转发头。"""
    peer = str(peer_ip or "").strip()
    # Evaluate the entire chain against one immutable policy, even during a reload.
    networks = _trusted_proxy_networks() if trusted_proxies is None else _parse_proxy_networks(trusted_proxies)
    if trust_local_uds_hop:
        networks += _LOCAL_UDS_NETWORKS
    if not (x_forwarded_for or x_real_ip) or not _is_trusted_proxy(peer, networks):
        return peer

    # 从右向左只越过可信代理。遇到非法地址时不能继续采信其左侧的值。
    hops = x_forwarded_for.split(",") if x_forwarded_for else [x_real_ip or ""]
    candidate = peer
    for raw in reversed(hops):
        candidate = raw.strip()
        if "%" in candidate:
            return peer
        try:
            ipaddress.ip_address(candidate)
        except ValueError:
            return peer
        if not _is_trusted_proxy(candidate, networks):
            break
    return candidate


def is_verified_local_uds_scope(scope: Any) -> bool:
    """判断 ASGI scope 是否来自本机 Unix Domain Socket（兼容 Linux uvicorn --uds 下 client/server 双为 None）。"""
    if not isinstance(scope, Mapping):
        return False
    client = scope.get("client")
    if client is not None:
        if isinstance(client, (list, tuple)) and len(client) > 0 and str(client[0] or "").strip():
            return False
        if isinstance(client, str) and client.strip():
            return False
    server = scope.get("server")
    if isinstance(server, str) and server.strip().startswith("/"):
        return True
    if isinstance(server, (list, tuple)) and len(server) > 0 and str(server[0] or "").strip().startswith("/"):
        return True
    if server is None:
        uds_addr = str(os.getenv("CONTROL_UDS_ADDR", "") or "").strip()
        if uds_addr.startswith("unix://") or uds_addr.startswith("/"):
            return True
    return False


def _forwarded_ip(value: str):
    raw = value.strip()
    if "%" in raw:
        raise ValueError("scoped address")
    if raw.startswith("["):
        match = re.fullmatch(r"\[([0-9a-fA-F:.]+)\](?::([0-9]{1,5}))?", raw)
        if not match or ":" not in match[1] or int(match[2] or 0) > 65535:
            raise ValueError("invalid bracketed address")
        raw = match[1]
    elif raw.count(":") == 1:
        raw, port = raw.split(":")
        if not re.fullmatch(r"[0-9]{1,5}", port) or int(port) > 65535:
            raise ValueError("invalid port")
    addr = ipaddress.ip_address(raw)
    addr = getattr(addr, "ipv4_mapped", None) or addr
    if addr.is_unspecified or addr.is_multicast:
        raise ValueError("invalid viewer")
    return str(addr)


def _forwarded_chain(name, values, networks):
    hops = ",".join(values).split(",")
    if len(hops) > 32 or (name == "x-real-ip" and len(hops) != 1):
        raise ValueError("ambiguous forwarding chain")
    selected = None
    for raw in reversed(hops):
        if name == "forwarded":
            fields = [part.strip().partition("=") for part in raw.split(";")]
            raw, = [v.strip() for k, sep, v in fields if sep and k.lower() == "for"]
            if len(raw) >= 2 and raw[0] == raw[-1] == '"':
                raw = raw[1:-1]
        ip = _forwarded_ip(raw)
        if not selected and not _is_trusted_proxy(ip, networks):
            selected = ip
    return selected or ip


def playback_egress(request) -> tuple[str, str]:
    """Use Go's original provenance only on the local control socket."""
    headers = request.headers
    uds = is_verified_local_uds_scope(request.scope)
    networks = _trusted_proxy_networks()
    ambiguous = ("", "ambiguous")
    try:
        peer = "127.0.0.1" if uds else _forwarded_ip(request.client.host if request.client else "")
        trusted = uds or _is_trusted_proxy(peer, networks)
        clients = set()
        for name in ("x-forwarded-for", "forwarded", "x-real-ip"):
            values = headers.getlist(name)
            if values:
                if not trusted:
                    return ambiguous
                clients.add(_forwarded_chain(name, values, networks))
        if not clients:
            return ambiguous if uds or trusted and not ipaddress.ip_address(peer).is_loopback else (peer, "direct_verified")
        if len(clients) != 1:
            return ambiguous
        trust = "trusted_proxy_verified"
        if uds:
            trust, = headers.getlist("x-core-egress-trust")
            if trust not in {"direct_verified", "trusted_proxy_verified"}:
                return ambiguous
        return clients.pop(), trust
    except ValueError:
        return ambiguous


def get_client_ip(request: Any) -> str | None:
    """供 FastAPI 路由与审计日志统一获取真实客户端 IP。"""
    if request is None:
        return None
    is_uds = is_verified_local_uds_scope(getattr(request, "scope", None))
    headers = getattr(request, "headers", None) or {}
    xff = headers.get("x-forwarded-for")
    xri = headers.get("x-real-ip")
    if is_uds:
        return resolve_client_ip("127.0.0.1", xff, xri, trust_local_uds_hop=True)
    peer = request.client.host if getattr(request, "client", None) else ""
    resolved = resolve_client_ip(peer, xff, xri, trust_local_uds_hop=False)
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
        if kl in _SENSITIVE_QUERY_KEYS or is_sensitive_text_key(k) or any(tok in kl for tok in ("token", "secret", "password", "key", "cookie", "ticket")):
            masked.append((k, "***"))
            changed = True
        else:
            masked.append((k, v))
    return urlencode(masked) if changed else raw_query


_TG_BOT_URL_TOKEN_RE = re.compile(r"(?i)\b(bot)(\d{5,}:[A-Za-z0-9_-]{20,})")
_TG_BARE_BOT_TOKEN_RE = re.compile(r"\b\d{6,12}:AA[A-Za-z0-9_-]{25,}")
_OPENAI_BARE_KEY_RE = re.compile(r"\bsk-(?:proj-|ant-|svcacct-)?[A-Za-z0-9_-]{16,}")
_GOOGLE_AI_BARE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}")


def mask_secrets(text: Any) -> str:
    """R2-77 / v2.61.2 / Phase 4-3 (E-01): 对任意日志/异常文本中的带引号 JSON/KV 凭据、URL 内嵌口令、JWT、裸 AI 密钥与 Telegram Bot Token 做脱敏。"""
    raw = str(text or "")
    if not raw:
        return ""
    masked = mask_url_credentials(raw)
    if "=" in masked and ("?" in masked or "&" in masked):
        masked = re.sub(r"""(?P<prefix>[?&#](?P<name>[\w%.+-]{1,128})=)(?P<value>[^&\s#"'<>‘“\x60\\]*)""", _mask_query_value, masked)
    if "=" in masked or ":" in masked or "：" in masked:
        masked = _mask_credentials(masked)
    if any(ch in masked for ch in " \t\n\r"):
        masked = _BEARER_BASIC_RE.sub(r"\1 ***", masked)
    if "eyJ" in masked:
        masked = _JWT_TOKEN_RE.sub("***", masked)
    if "sk-" in masked:
        masked = _OPENAI_BARE_KEY_RE.sub("***", masked)
    if "AIza" in masked:
        masked = _GOOGLE_AI_BARE_KEY_RE.sub("***", masked)
    if "bot" in masked.lower():
        masked = _TG_BOT_URL_TOKEN_RE.sub(r"\1***", masked)
    if ":AA" in masked:
        masked = _TG_BARE_BOT_TOKEN_RE.sub("***TG_BOT_TOKEN***", masked)
    if "enc:v1:" in masked:
        masked = re.sub(r"enc:v1:[A-Za-z0-9_\-=+/]+", "***ENCRYPTED***", masked)
    return masked


_ALLOWED_ACCOUNT_PROXY_SCHEMES: frozenset[str] = frozenset({"http", "https", "socks5", "socks5h"})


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
        raise ValueError("不支持此代理协议，请改用 socks5h://、http://、https:// 或 socks5://")
    if scheme == "socks5":
        normalized = "socks5h://" + text[len("socks5://") :]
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
    import requests

    cur_method = str(method or "GET").strip().upper()
    if cur_method not in _SAFE_HTTP_METHODS:
        raise ValueError(f"不支持的 HTTP 请求方法：{cur_method}")

    try:
        response, _ = safe_http_request_bounded(
            None, cur_method, url, timeout=max(1.0, min(60.0, float(timeout or 15.0))),
            max_redirects=max(0, min(5, int(max_redirects))),
            max_bytes=max(1, min(16 << 20, int(max_bytes))),
            allow_private_networks=allow_private_networks, allow_loopback=allow_loopback,
            headers=dict(headers or {}), **kwargs,
        )
        return response
    except requests.RequestException as exc:
        raise RuntimeError(f"出网请求失败：{scrub_sensitive_text(str(exc))}") from None


# ---------------------------------------------------------------- 6. 115 Web Cookie 真实性识别

_REAL_115_WEB_COOKIE_KEYS: frozenset[str] = frozenset({"UID", "CID", "SEID", "KID"})
_NON_115_WEB_COOKIE_KEYS: frozenset[str] = frozenset(
    {
        "open_access_token",
        "open_refresh_token",
        "open_token_expires_at",
        "life_delta_enabled",
        "life_delta_interval_sec",
        "life_realtime_enabled",
        "life_realtime_interval_sec",
        "life_prefer_channel",
        "fast_flat_scan_enabled",
        "strm_scan_path",
        "lsdir_cache_path",
        "static_lsdir_cache_path",
        "default_transfer_dir",
        "default_media_root_dir",
        "strm_output_subdir",
        "proxy_url",
        "dl2_weight",
        "dl2_max_qps",
        "dl2_daily_redirect_limit",
        "account_group",
    }
)


def extract_real_115_web_cookie(cfg_cookie: str, *, fallback_cookie: str = "") -> str:
    """提取真实 115 Web Cookie（含 UID/CID/SEID/KID，过滤 open_* 伪 Cookie）。"""
    for raw in (cfg_cookie, fallback_cookie):
        text = str(raw or "").strip()
        if not text:
            continue
        pairs: list[tuple[str, str]] = []
        has_real_key = False
        for kv in text.split(";"):
            kv = kv.strip()
            if "=" not in kv:
                continue
            k, v = kv.split("=", 1)
            k_clean = k.strip()
            v_clean = v.strip()
            if not k_clean or not v_clean:
                continue
            if k_clean in _NON_115_WEB_COOKIE_KEYS:
                continue
            if k_clean.upper() in _REAL_115_WEB_COOKIE_KEYS:
                has_real_key = True
            pairs.append((k_clean, v_clean))
        if has_real_key and pairs:
            return "; ".join(f"{k}={v}" for k, v in pairs)
    return ""


def has_real_115_web_cookie(cfg: dict[str, Any] | None, raw_cookie: str | None = None) -> bool:
    """统一检测真实 115 Web Cookie，拒绝将纯 OpenAPI open_access_token 误判为网页 Cookie。"""
    cfg_cookie = str((cfg or {}).get("cookie") or "").strip() if isinstance(cfg, dict) else ""
    fb_cookie = str(raw_cookie or "").strip()
    return bool(extract_real_115_web_cookie(cfg_cookie, fallback_cookie=fb_cookie))
