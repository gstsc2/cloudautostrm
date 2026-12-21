"""RE0 网页签到。只读取本站静态资源，不执行网页脚本或跟随跳转。"""
from __future__ import annotations

import json
import logging
import re
from html import unescape
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests

from app.core.net_safety import safe_read_bounded_response, scrub_sensitive_text
from app.services.resource_search_xml import is_cloudflare_challenge_response

logger = logging.getLogger(__name__)
_MAX_BYTES = 2 * 1024 * 1024
_ACTION_ID = re.compile(r"(?<![0-9a-f])[0-9a-f]{40}(?:[0-9a-f]{2})?(?![0-9a-f])", re.I)
_DAILY = re.compile(r"check[-_ ]?in(?!g)|gambler|签到", re.I)
_SIGN_IN = re.compile(r"sign[-_ ]?in(?!g)", re.I)
_REFERENCE = re.compile(r"""createServerReference\s*\)?\s*\(\s*["']$""")
_CHUNK = re.compile(r"""["']([^"'\s<>]*_next/static/chunks/[^"'\s<>]+\.js(?:\?[^"'\s<>]*)?)["']""")
_STALE = re.compile(r"action not found|x-action-not-found|failed to find server action|unknown server action", re.I)
_AUTH = re.compile(
    r"未登录|请先登录|登录已过期|cookie\s*已?(?:失效|过期)|unauthorized|unauthenticated|forbidden|"
    r"login required|not logged in|authentication required|(?:session|cookie) expired|invalid (?:session|cookie)", re.I,
)
_CHALLENGE = "RE0 触发 Cloudflare 安全验证，请刷新浏览器 Cookie 并检查出站代理"
_MANUAL = "请在浏览器中确认登录状态，或手动填写签到请求的 Next-Action ID"


class _CloudflareChallenge(Exception):
    """站点要求人工验证，立即停止请求。"""


def _failed(message: str, **extra: Any) -> dict[str, Any]:
    return dict(ok=False, checked_today=False, points_awarded=0, message=message, **extra)


def _challenge(resp: requests.Response, text: str, raw: bytes | None = None) -> bool:
    return is_cloudflare_challenge_response(resp, body_bytes=raw) or any(
        marker in text[:2048].lower() for marker in ("just a moment...", "cloudflare challenge", "正在进行安全验证")
    )


def _summary(text: str, cookie: str) -> str:
    # 站点有时会在错误中回显单个 Cookie 值，不能只依赖键名脱敏。
    text = text[:4096]
    for pair in cookie.split(";"):
        value = pair.partition("=")[2].strip()
        if len(value) >= 4:
            text = text.replace(value, "***")
    return scrub_sensitive_text(" ".join(text.split()), max_len=160)


def _chunk_urls(safe_base: str, html: str) -> list[str]:
    origin = urlsplit(safe_base)
    urls = {}
    for match in _CHUNK.finditer(html.replace(r"\"", '"').replace(r"\/", "/")):
        src = unescape(match[1])
        if "\\" in src:
            continue
        try:
            url = urlsplit(urljoin(safe_base + "/", src))
        except ValueError:
            logger.debug("RE0 跳过无效的脚本地址")
            continue
        if (url.scheme, url.netloc) != (origin.scheme, origin.netloc):
            continue
        if not url.path.startswith("/_next/static/chunks/") or not url.path.endswith(".js"):
            continue
        urls[url.geturl()] = 0 if _DAILY.search(url.path) else 1 if "/app/" in url.path else 2
    # 首页常先列出框架运行库，优先读取页面脚本。
    return sorted(urls, key=urls.get)[:6]


def _action_id(source: str, sign_in: set[str], *, checkin_chunk: bool = False) -> str:
    # 优先使用绑定了签到函数名的引用。仅在签到专用脚本中接受唯一的匿名引用。
    source = source.replace(r"\"", '"')
    references = set()
    candidates = set()
    for match in _ACTION_ID.finditer(source):
        if source.startswith((".js", ".css"), match.end()):
            continue
        before = source[max(0, match.start() - 120):match.start()].rsplit(";", 1)[-1]
        after = source[match.end():match.end() + 180].split(";", 1)[0]
        before = _ACTION_ID.split(before)[-1].rsplit("),", 1)[-1]
        after = _ACTION_ID.split(after, maxsplit=1)[0].split("createServerReference", 1)[0]
        if _REFERENCE.search(before):
            references.add(match[0])
            after = after.split(")", 1)[0]
            if _DAILY.search(after):
                return match[0]
        if _DAILY.search(before) or _DAILY.search(after):
            candidates.add(match[0])
        elif _SIGN_IN.search(before) or _SIGN_IN.search(after):
            sign_in.add(match[0])
    if len(candidates) == 1:
        return candidates.pop()
    if checkin_chunk and len(references) == 1 and not candidates:
        return references.pop()
    return ""


def _discover_re0_next_action(safe_base: str, cookie: str, headers: dict, proxies: dict | None) -> str:
    """safe_base 已由调用方校验。首页和各脚本均限制解压后大小。"""
    def fetch(url: str) -> str:
        resp = requests.get(url, headers={**headers, "Cookie": cookie}, proxies=proxies,
                            stream=True, timeout=8, allow_redirects=False)
        try:
            raw = safe_read_bounded_response(resp, max_bytes=_MAX_BYTES)
            text = raw.decode("utf-8", errors="replace")
            if _challenge(resp, text, raw):
                raise _CloudflareChallenge
            if not 200 <= resp.status_code < 300:
                raise ValueError(f"站点返回 HTTP {resp.status_code} {_summary(text, cookie)}".strip())
            return text
        finally:
            resp.close()

    # signIn 也可能指登录，先在首页和脚本中查找更明确的每日签到操作。
    sign_in: set[str] = set()
    html = fetch(safe_base + "/")
    action = _action_id(html, sign_in)
    if action:
        return action
    last_error = None
    for url in _chunk_urls(safe_base, html):
        try:
            action = _action_id(fetch(url), sign_in, checkin_chunk=bool(_DAILY.search(urlsplit(url).path)))
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            continue
        if action:
            return action
    if len(sign_in) == 1:
        return sign_in.pop()
    if last_error:
        raise last_error
    return ""


def _interpret(resp: requests.Response, cookie: str) -> tuple[dict[str, Any], bool]:
    """返回签到结果及是否需要重新查找 Server Action。"""
    text = str(resp.text or "")
    status = resp.status_code
    headers = requests.structures.CaseInsensitiveDict(getattr(resp, "headers", None) or {})
    if _challenge(resp, text):
        return _failed(_CHALLENGE), False
    detail = _summary(text, cookie)
    reason = f"HTTP {status}" + (f"，{detail}" if detail else "")
    redirect = headers.get("x-nextjs-redirect") or headers.get("x-action-redirect") or headers.get("location")
    if status in (401, 403) or _AUTH.search(text):
        return _failed(f"RE0 未登录或 Cookie 已失效（{reason}）", auth_error=True), False
    if redirect or 300 <= status < 400 or re.search(r"csrf|invalid origin|cross-site request|NEXT_REDIRECT|x-nextjs-redirect", text, re.I):
        return _failed(f"RE0 要求跳转或请求校验失败，请检查登录状态（{reason}）"), False
    if status == 404 or "x-action-not-found" in headers or _STALE.search(text):
        return _failed(f"RE0 找不到签到操作（{reason}）"), True
    if status == 409:
        return dict(ok=True, checked_today=True, points_awarded=0, message="今日已签到（站点返回 409 冲突，无需重复签到）"), False
    if status >= 400 or text.lstrip().lower().startswith(("<!doctype", "<html")):
        return _failed(f"RE0 签到失败（{reason}）"), False
    if "已经签到过" in text or "已签到" in text:
        return dict(ok=True, checked_today=True, points_awarded=0, message="今日已签到（明天再来吧）"), False
    if "签到失败" in text or re.search(r'"(?:success|ok)"\s*:\s*false', text):
        return _failed(f"RE0 签到失败（{reason}）"), False
    points = re.search(r"获得\s*(-?\d+)\s*积分", text)
    message = "RE0 签到成功" if "签到成功" in text else "RE0 签到请求已受理"
    if points:
        message = f"签到成功！获得 {points[1]} 积分"
    return dict(ok=True, checked_today=True, points_awarded=int(points[1]) if points else 0, message=message), False


def execute_cookie_checkin(safe_base: str, cookie: str, action_id: str, is_gambler: bool,
                           user_agent: str, proxies: dict | None) -> dict[str, Any]:
    headers = {"User-Agent": user_agent, "Referer": safe_base + "/"}

    def submit(action: str) -> tuple[dict[str, Any], bool]:
        try:
            resp = requests.post(
                safe_base + "/",
                headers={
                    **headers, "Accept": "text/x-component", "Content-Type": "text/plain;charset=UTF-8",
                    "Origin": safe_base, "Cookie": cookie, "Next-Action": action,
                    "Next-Router-State-Tree": "%5B%22%22%2C%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%5D%7D%2Cnull%2Cnull%2Ctrue%5D",
                },
                data=json.dumps([bool(is_gambler)]).encode("utf-8"),
                proxies=proxies, timeout=15, allow_redirects=False,
            )
        except (requests.RequestException, ValueError) as exc:
            return _failed(f"RE0 签到请求失败（{type(exc).__name__}）"), False
        return _interpret(resp, cookie)

    prefix = ""
    if action_id:
        result, stale = submit(action_id)
        if not stale:
            return result
        prefix = result["message"] + "。"
    try:
        discovered = _discover_re0_next_action(safe_base, cookie, headers, proxies)
    except _CloudflareChallenge:
        return _failed(prefix + _CHALLENGE + "。" + _MANUAL)
    except (requests.RequestException, ValueError) as exc:
        detail = type(exc).__name__ if isinstance(exc, requests.RequestException) else _summary(str(exc), cookie)
        return _failed(f"{prefix}RE0 无法自动查找签到 ID（{detail}）。{_MANUAL}")
    if not discovered or discovered == action_id:
        return _failed(f"{prefix}RE0 未找到可用的签到 ID，{_MANUAL}")
    result, stale = submit(discovered)
    if stale:
        result["message"] += f"。自动找到的签到 ID 已失效，{_MANUAL}"
    result["discovered_next_action"] = discovered
    return result
