"""F-055: 出站代理配置、作用域匹配、内网直连放行与连通性测试。"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import threading
import time
from typing import Any
from urllib.parse import quote, urlparse, urlunparse

import requests
from sqlalchemy.orm import Session

from app.core.net_safety import is_masked_secret_placeholder, mask_secret_value, validate_outbound_url

logger = logging.getLogger(__name__)

OUTBOUND_PROXY_CONFIG_KEY = "outbound_proxy"

ALLOWED_SCOPES: tuple[str, ...] = ("drive_api", "tmdb", "ai", "notify", "telegram", "subreq", "pt_qb", "juying", "re0")

DOMESTIC_CLOUD_NO_PROXY_DOMAINS: tuple[str, ...] = (
    ".115.com",
    ".115cdn.net",
    ".115cdn.com",
    ".quark.cn",
    ".uc.cn",
    ".189.cn",
    ".21cn.com",
    ".wo189.cn",
    ".139.com",
    ".baidu.com",
    ".baidupcs.com",
    ".123pan.com",
    ".123pan.cn",
    ".123684.com",
    ".alipan.com",
    ".aliyundrive.com",
    ".xunlei.com",
    ".douban.com",
    ".doubanio.com",
)

DEFAULT_NO_PROXY: list[str] = [
    "127.0.0.1",
    "localhost",
    "::1",
    "172.17.0.1",
    "host.docker.internal",
    "192.168.0.0/16",
    "10.0.0.0/8",
    "172.16.0.0/12",
    ".local",
    *DOMESTIC_CLOUD_NO_PROXY_DOMAINS,
]

DEFAULT_OUTBOUND_PROXY_CONFIG: dict[str, Any] = {
    "enabled": False,
    "url": "",
    "username": "",
    "password": "",
    "scope": ["tmdb", "subreq"],
    "no_proxy": list(DEFAULT_NO_PROXY),
    "timeout_s": 15.0,
}

_cache_lock = threading.Lock()
_cached_config: dict[str, Any] | None = None
_last_egress_probe: dict[str, Any] = {}


def _normalize_proxy_url(raw_url: str) -> str:
    url = str(raw_url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https", "socks5", "socks5h"}:
        raise ValueError("代理协议仅支持 http://、https://、socks5://、socks5h://")
    if not parsed.hostname:
        raise ValueError("代理地址缺少主机名")
    # 复用 SSRF 校验（封禁云元数据 IP、Docker API 端口等危险目标，允许局域网代理如 OpenClash）
    check_url = url
    if scheme in {"socks5", "socks5h"}:
        check_url = urlunparse(parsed._replace(scheme="http"))
    validate_outbound_url(check_url)
    return url


def _normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    data = dict(DEFAULT_OUTBOUND_PROXY_CONFIG)
    if isinstance(raw, dict):
        data["enabled"] = bool(raw.get("enabled", False))
        data["url"] = str(raw.get("url") or "").strip()
        data["username"] = str(raw.get("username") or "").strip()
        data["password"] = str(raw.get("password") or "")
        scopes = raw.get("scope")
        if isinstance(scopes, list):
            cleaned_scopes = [str(s).strip() for s in scopes if str(s).strip() in ALLOWED_SCOPES]
            data["scope"] = cleaned_scopes
        no_proxy = raw.get("no_proxy")
        if isinstance(no_proxy, list):
            cleaned_np = [str(x).strip() for x in no_proxy if str(x).strip()]
            # m-15: 区分显式传入空列表 [] 与未配置（None），不静默回退 DEFAULT_NO_PROXY
            data["no_proxy"] = cleaned_np
        try:
            timeout_s = float(raw.get("timeout_s", 15.0))
        except (TypeError, ValueError):
            timeout_s = 15.0
        data["timeout_s"] = max(2.0, min(60.0, timeout_s))
    return data


def load_outbound_proxy_config(db: Session | None = None) -> dict[str, Any]:
    global _cached_config
    if db is None:
        with _cache_lock:
            if _cached_config is not None:
                return dict(_cached_config)
        return dict(DEFAULT_OUTBOUND_PROXY_CONFIG)

    from app.db.config_store import read_config_raw

    parsed = read_config_raw(db, OUTBOUND_PROXY_CONFIG_KEY)
    raw: dict[str, Any] | None = parsed if isinstance(parsed, dict) else None
    cfg = _normalize_config(raw)
    with _cache_lock:
        _cached_config = dict(cfg)
    return cfg


def mask_outbound_proxy_config(cfg: dict[str, Any]) -> dict[str, Any]:
    from app.core.net_safety import mask_url_credentials

    out = dict(cfg)
    raw_url = str(out.get("url") or "")
    masked_url = mask_url_credentials(raw_url)
    has_embedded_pwd = masked_url != raw_url
    out["url"] = masked_url
    pwd = str(out.get("password") or "")
    out["has_password"] = bool(pwd or has_embedded_pwd)
    out["password"] = "***" if pwd else ""
    out["allowed_scopes"] = list(ALLOWED_SCOPES)
    return out


def save_outbound_proxy_config(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    global _cached_config
    existing = load_outbound_proxy_config(db)
    merged = dict(existing)

    if "enabled" in payload and payload["enabled"] is not None:
        merged["enabled"] = bool(payload["enabled"])
    old_url = str(existing.get("url") or "").strip()
    old_pwd = str(existing.get("password") or "").strip()
    url_changed_origin = False
    url_cleared = False
    if "url" in payload and payload["url"] is not None:
        url = str(payload["url"]).strip()
        if url and "***@" in url and old_url:
            from app.core.net_safety import mask_url_credentials

            if mask_url_credentials(old_url) == url:
                url = old_url
        norm_new = _normalize_proxy_url(url) if url else ""
        if not norm_new:
            if old_url:
                url_cleared = True
        else:
            old_p = urlparse(old_url) if old_url else None
            new_p = urlparse(norm_new)
            old_host = (old_p.hostname or "").lower() if old_p else ""
            new_host = (new_p.hostname or "").lower()
            old_port = old_p.port if old_p else None
            new_port = new_p.port
            old_scheme = (old_p.scheme or "").lower() if old_p else ""
            new_scheme = (new_p.scheme or "").lower()
            if not old_url or (old_scheme, old_host, old_port) != (new_scheme, new_host, new_port):
                url_changed_origin = True
        merged["url"] = norm_new
    if "username" in payload and payload["username"] is not None:
        merged["username"] = str(payload["username"]).strip()
    if "password" in payload and payload["password"] is not None:
        raw_pwd = str(payload["password"])
        if is_masked_secret_placeholder(raw_pwd):
            if url_changed_origin and old_pwd:
                raise ValueError("更换出站代理地址时必须重新填写代理密码（安全策略禁止将已保存密钥发往其他主机）")
            merged["password"] = "" if url_cleared else existing.get("password", "")
        else:
            merged["password"] = raw_pwd
    elif url_changed_origin and old_pwd:
        raise ValueError("更换出站代理地址时必须重新填写代理密码（安全策略禁止将已保存密钥发往其他主机）")
    elif url_cleared and old_pwd:
        # Phase 4-3 (D-02/D-03): 清空代理地址时同步清空旧密码，堵死“先清空再改新主机”两步绕过
        merged["password"] = ""
    if "scope" in payload and isinstance(payload["scope"], list):
        merged["scope"] = [str(s).strip() for s in payload["scope"] if str(s).strip() in ALLOWED_SCOPES]
    if "no_proxy" in payload and isinstance(payload["no_proxy"], list):
        merged["no_proxy"] = [str(x).strip() for x in payload["no_proxy"] if str(x).strip()]
    if "timeout_s" in payload and payload["timeout_s"] is not None:
        merged["timeout_s"] = max(2.0, min(60.0, float(payload["timeout_s"])))

    if merged["enabled"] and not merged["url"]:
        raise ValueError("启用出站代理时必须填写有效的代理地址")
    if merged["url"]:
        merged["url"] = _normalize_proxy_url(merged["url"])

    from app.db.config_store import write_config_raw

    write_config_raw(db, OUTBOUND_PROXY_CONFIG_KEY, merged)

    with _cache_lock:
        _cached_config = dict(merged)
    return merged


def _upgrade_socks_remote_dns(url: str) -> str:
    """v2.46.3: 将 socks5:// / socks4:// 透明升级为 socks5h:// / socks4a://，强制走代理远端 DNS 解析，根治 Telegram / TMDB 本地 DNS 污染报错。"""
    text = str(url or "").strip()
    if not text:
        return ""
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").lower()
    if scheme == "socks5":
        return urlunparse(parsed._replace(scheme="socks5h"))
    if scheme == "socks4":
        return urlunparse(parsed._replace(scheme="socks4a"))
    return text


def _inject_auth_into_proxy_url(url: str, username: str, password: str) -> str:
    if not username and not password:
        return url
    parsed = urlparse(url)
    if parsed.username or parsed.password:
        return url
    userinfo = quote(username, safe="")
    if password:
        userinfo = f"{userinfo}:{quote(password, safe='')}"
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{userinfo}@{host}"
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return urlunparse(parsed._replace(netloc=netloc))


def is_no_proxy_target(target_url: str | None, no_proxy_entries: list[str] | None) -> bool:
    if not target_url:
        return False
    parsed = urlparse(str(target_url))
    # m-15: 去除 FQDN 尾点（如 115.com. / localhost.），防止尾点绕过 no_proxy 白名单
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    entries = DEFAULT_NO_PROXY if no_proxy_entries is None else no_proxy_entries
    ip_obj = None
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    for raw_rule in entries:
        rule = str(raw_rule or "").strip().lower().rstrip(".")
        if not rule:
            continue
        if rule == "*":
            return True
        if "/" in rule and ip_obj is not None:
            try:
                if ip_obj in ipaddress.ip_network(rule, strict=False):
                    return True
            except ValueError as _exc:
                logger.debug("handled exception at core/outbound.py:212: %s", _exc)
                continue
            continue
        if host == rule:
            return True
        if rule.startswith(".") and (host.endswith(rule) or host == rule.lstrip(".")):
            return True
        if not rule.startswith(".") and host.endswith(f".{rule}"):
            return True
    return False


def build_proxies(
    scope: str,
    *,
    target_url: str | None = None,
    db: Session | None = None,
    override_cfg: dict[str, Any] | None = None,
) -> dict[str, str] | None:
    cfg = _normalize_config(override_cfg) if override_cfg is not None else load_outbound_proxy_config(db)
    if not cfg.get("enabled") or not cfg.get("url"):
        return None
    if scope and scope not in (cfg.get("scope") or []):
        return None
    if target_url and is_no_proxy_target(target_url, cfg.get("no_proxy")):
        return None
    eff_url = _upgrade_socks_remote_dns(
        _inject_auth_into_proxy_url(
            str(cfg["url"]),
            str(cfg.get("username") or ""),
            str(cfg.get("password") or ""),
        )
    )
    return {"http": eff_url, "https": eff_url}


def build_telegram_proxy_url(
    db: Session | None = None,
    *,
    target_url: str | None = "https://api.telegram.org",
    enforce_scope: bool = False,
) -> str:
    """统一读取全局「设置 → 出站代理」供 Telegram Bot / MTProto 个人号监控 / TG 通知共用。

    产品约定（见 OutboundProxySection.vue / test_telegram_unified_proxy.py）：前端代理作用域卡片不单独暴露
    telegram 复选框，启用全局出站代理后 Telegram 自动复用（仍受 no_proxy 约束）；调用方可显式传
    enforce_scope=True 强制按 `"telegram" in scope` 过滤。
    """
    proxies = build_proxies("telegram" if enforce_scope else "", target_url=target_url, db=db)
    if proxies and proxies.get("https"):
        return str(proxies["https"])
    return ""


def _format_proxy_host_port(parsed: Any) -> str:
    host = str(getattr(parsed, "hostname", "") or "").strip()
    if not host:
        return ""
    host_disp = f"[{host}]" if ":" in host and not host.startswith("[") else host
    try:
        port = parsed.port
    except ValueError as exc:
        logger.debug("ignore malformed proxy port: %s", exc)
        return ""
    return f"{host_disp}:{port}" if port else host_disp


def _detect_env_proxy_for_target(target_url: str | None) -> str:
    """检测进程环境中的 HTTPS_PROXY/HTTP_PROXY（尊重 NO_PROXY）并返回脱敏后的 scheme://host[:port]。"""
    env_no_proxy_raw = str(os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "").strip()
    if target_url and env_no_proxy_raw:
        env_no_proxy = [part.strip() for part in env_no_proxy_raw.split(",") if part.strip()]
        if env_no_proxy and is_no_proxy_target(target_url, env_no_proxy):
            return ""
    scheme = (urlparse(str(target_url or "https://api.telegram.org")).scheme or "https").lower()
    env_keys = (
        ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy")
        if scheme == "http"
        else ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
    )
    for key in env_keys:
        raw = str(os.environ.get(key) or "").strip()
        if not raw:
            continue
        p = urlparse(raw if "://" in raw else f"http://{raw}")
        host_port = _format_proxy_host_port(p)
        if not host_port:
            continue
        return f"{(p.scheme or 'http').lower()}://{host_port}"
    return ""


def describe_telegram_proxy(
    db: Session | None = None,
    *,
    target_url: str | None = "https://api.telegram.org",
) -> tuple[str, str]:
    """返回 Telegram 当前生效的代理来源与可读脱敏摘要（outbound_proxy / env_proxy / direct）。"""
    proxy_url = build_telegram_proxy_url(db, target_url=target_url)
    if proxy_url:
        p = urlparse(proxy_url)
        host_port = _format_proxy_host_port(p) or (p.hostname or "")
        return "outbound_proxy", f"出站代理（{p.scheme}://{host_port}）"
    env_masked = _detect_env_proxy_for_target(target_url)
    if env_masked:
        return "env_proxy", f"直连 / 环境变量代理（{env_masked}）"
    return "direct", "直连（沿用容器/宿主机网络，兼容透明代理）"


def apply_outbound_proxies(
    session: requests.Session,
    scope: str,
    *,
    target_url: str | None = None,
    db: Session | None = None,
) -> bool:
    proxies = build_proxies(scope, target_url=target_url, db=db)
    if not proxies:
        return False
    session.proxies.update(proxies)
    return True


def test_outbound_proxy(
    db: Session,
    *,
    override: dict[str, Any] | None = None,
    test_url: str | None = None,
) -> dict[str, Any]:
    """测试当前或临时代理配置连通性并返回出口公网 IP 与耗时。"""
    global _last_egress_probe
    base_cfg = load_outbound_proxy_config(db)
    eff_cfg = dict(base_cfg)
    if isinstance(override, dict):
        if "enabled" in override and override["enabled"] is not None:
            eff_cfg["enabled"] = bool(override["enabled"])
        if "url" in override and override["url"] is not None:
            u = str(override["url"]).strip()
            if u and "***@" in u and base_cfg.get("url"):
                from app.core.net_safety import mask_url_credentials

                if mask_url_credentials(str(base_cfg["url"])) == u:
                    u = str(base_cfg["url"])
            eff_cfg["url"] = _normalize_proxy_url(u) if u else ""
        if "username" in override and override["username"] is not None:
            eff_cfg["username"] = str(override["username"]).strip()
        if "password" in override and override["password"] is not None:
            p = str(override["password"])
            if not is_masked_secret_placeholder(p):
                eff_cfg["password"] = p
        if "timeout_s" in override and override["timeout_s"] is not None:
            eff_cfg["timeout_s"] = max(2.0, min(30.0, float(override["timeout_s"])))

    probe_urls = [str(test_url).strip()] if test_url else [
        "https://api.ipify.org?format=json",
        "https://ifconfig.me/ip",
    ]
    for candidate in probe_urls:
        validate_outbound_url(candidate, resolve_dns=True)

    use_proxy = bool(eff_cfg.get("enabled") and eff_cfg.get("url"))
    proxies = None
    if use_proxy:
        proxy_url = _upgrade_socks_remote_dns(
            _inject_auth_into_proxy_url(
                str(eff_cfg["url"]),
                str(eff_cfg.get("username") or ""),
                str(eff_cfg.get("password") or ""),
            )
        )
        proxies = {"http": proxy_url, "https": proxy_url}

    timeout_s = min(float(eff_cfg.get("timeout_s") or 10.0), 15.0)
    started = time.monotonic()
    last_err = ""
    error_code = ""
    egress_ip = ""

    from app.core.net_safety import mask_secrets, mask_url_credentials

    for candidate in probe_urls:
        try:
            resp = requests.get(
                candidate,
                proxies=proxies,
                timeout=timeout_s,
                headers={"User-Agent": "cloudautostrm/2.6.0"},
                allow_redirects=False,
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                raise requests.exceptions.TooManyRedirects(f"拒绝跟随重定向（HTTP {resp.status_code}）")
            resp.raise_for_status()
            text = (resp.text or "").strip()
            if text.startswith("{"):
                parsed = resp.json()
                egress_ip = str(parsed.get("ip") or parsed.get("origin") or "").strip()
            else:
                egress_ip = text.splitlines()[0].strip()[:64]
            latency_ms = int((time.monotonic() - started) * 1000)
            result = {
                "ok": True,
                "mode": "proxy" if use_proxy else "direct",
                "proxy_url_masked": mask_url_credentials(eff_cfg["url"]) if use_proxy else "",
                "egress_ip": egress_ip,
                "latency_ms": latency_ms,
                "probe_url": candidate,
                "message": f"{'代理' if use_proxy else '直连'}测试成功，出口 IP：{egress_ip or '未知'}（{latency_ms} ms）",
            }
            _last_egress_probe = dict(result)
            return result
        except requests.exceptions.ProxyError as exc:
            error_code = "OUTBOUND_PROXY_UNREACHABLE"
            last_err = f"出站代理不可达：{mask_secrets(str(exc))}"
            break
        except requests.exceptions.RequestException as exc:
            error_code = "OUTBOUND_PROXY_UNREACHABLE" if use_proxy else "OUTBOUND_DIRECT_FAILED"
            last_err = mask_secrets(str(exc))

    latency_ms = int((time.monotonic() - started) * 1000)
    result = {
        "ok": False,
        "mode": "proxy" if use_proxy else "direct",
        "proxy_url_masked": mask_url_credentials(eff_cfg["url"]) if use_proxy else "",
        "egress_ip": "",
        "latency_ms": latency_ms,
        "error_code": error_code or "OUTBOUND_TEST_FAILED",
        "error": last_err[:500],
        "message": f"{'代理' if use_proxy else '直连'}测试失败：{last_err[:200]}",
    }
    _last_egress_probe = dict(result)
    return result


def get_egress_status(db: Session) -> dict[str, Any]:
    from app.core.net_safety import mask_url_credentials

    cfg = load_outbound_proxy_config(db)
    raw_url = str(cfg.get("url") or "")
    masked_url = mask_url_credentials(raw_url) if raw_url else ""
    return {
        "mode": "proxy" if (cfg.get("enabled") and raw_url) else "direct",
        "enabled": bool(cfg.get("enabled")),
        "url": masked_url,
        "url_masked": masked_url,
        "scope": cfg.get("scope") or [],
        "no_proxy": cfg.get("no_proxy") or [],
        "timeout_s": cfg.get("timeout_s", 15.0),
        "last_probe": dict(_last_egress_probe) if _last_egress_probe else None,
    }


__all__ = [
    "ALLOWED_SCOPES",
    "DEFAULT_NO_PROXY",
    "DOMESTIC_CLOUD_NO_PROXY_DOMAINS",
    "apply_outbound_proxies",
    "build_proxies",
    "build_telegram_proxy_url",
    "describe_telegram_proxy",
    "get_egress_status",
    "is_no_proxy_target",
    "load_outbound_proxy_config",
    "mask_outbound_proxy_config",
    "save_outbound_proxy_config",
    "test_outbound_proxy",
]
