"""分享链接的定位、失败归因及有效期。仅处理分享级响应，不推断文件或登录凭据的期限。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

logger = logging.getLogger(__name__)
DAY = 86400
_CHINA = timezone(timedelta(hours=8))

_PROXY_404_HINTS = (
    "proxy 404", "proxy_404", "代理 404", "代理404", "代理返回 404", "代理返回404",
    "代理返回 http 404", "reverse proxy", "gateway 404", "via proxy", "nginx 404",
    "cloudflare 404", "upstream proxy", "中转 404", "反代 404", "反代404",
)
_ACCOUNT_PERMISSION_HINTS = (
    "unauthorized", "forbidden", "permission denied", "access denied", "not_logged_in",
    "account expired", "account not found", "account disabled", "cookie",
    "access_token", "refresh_token", "auth token", "invalid token", "token expired",
    "token失效", "token过期", "登录token", "认证token", "session",
    "login", "vip required", "无权限", "权限不足", "权限错误", "无权访问", "账号无权",
    "仅限会员", "登录", "授权", "认证", "凭证", "会话", "账号异常", "账号失效",
    "账号不存在", "账户失效", "账号已被", "账号违规", "账号已失效", "账号已过期",
    "账号被限制", "账号风控", "地区限制", "所在地区", "区域限制", "region restricted", "geo-block",
    "没有可用", "账号不可用", "账户不可用",
)
_RATE_LIMIT_HINTS = (
    "rate limit", "ratelimit", "too many requests", "risk control", "captcha",
    "限流", "频繁", "风控", "风险控制", "验证码", "安全验证", "访问受限", "冷却",
)
_TIMEOUT_HINTS = (
    "timeout", "timed out", "deadline", "budget", "超时", "预算超限",
)
_SOURCE_ERROR_HINTS = (
    "detachedinstanceerror", "is not bound to a session", "sqlalchemy", "operationalerror",
    "interfaceerror", "unboundlocalerror", "attributeerror", "typeerror", "keyerror",
    "connection", "connecterror", "proxyerror", "network", "name or service not known",
    "temporary failure", "name resolution", "getaddrinfo", "ssl", "tls", "certificate",
    "handshake", "eof occurred", "bad gateway", "service unavailable", "internal server error",
    "circuit", "5xx", "reset", "dns", "网络", "连接", "熔断", "繁忙", "响应解析失败",
    "搜索源", "来源故障", "目录不存在", "子目录", "代理", "proxy", "truncated", "不完整",
    "subdirectory", "subfolder", "folder not found", "directory not found",
)
_CONTENT_DEFECT_HINTS = (
    "content_mismatch", "mismatch", "异剧", "空包", "empty_share", "empty_pack",
    "虚标", "fake_episode", "title_contradiction", "episode_contradiction",
    "file_count_contradiction", "season_contradiction", "season_mismatch", "同剧异季",
    "广告包", "分享为空", "无视频",
)
_TRANSIENT = (
    *_PROXY_404_HINTS,
    *_ACCOUNT_PERMISSION_HINTS,
    *_RATE_LIMIT_HINTS,
    *_TIMEOUT_HINTS,
    *_SOURCE_ERROR_HINTS,
)
_DEAD = (
    "不存在", "已失效", "链接失效", "分享失效", "已取消", "被取消", "取消分享", "分享取消",
    "已删除", "被删除", "已过期", "分享过期", "链接过期", "违规", "停止分享",
    "提取码错误", "访问码错误", "密码错误", "提取码不正确", "链接无效", "无效分享",
    "已被屏蔽", "已清空", "not found", "does not exist", "no such share",
    "expired", "deleted", "cancelled", "canceled", "invalid share", "share closed",
    "revoked", "violation", "wrong password", "wrong passcode", "invalid passcode",
    "invalid password", "share_not_found", "share_banned", "removed",
)


@dataclass(slots=True, frozen=True)
class ShareFailureAttribution:
    """门① 统一失败归因模型：严格区分确认失效 / 代理404 / 账号权限 / 限流 / 超时 / 来源故障 / 内容缺陷。"""

    category: str
    is_confirmed_share_invalid: bool
    is_content_defect: bool
    is_rate_limited: bool
    is_transient: bool
    retryable: bool
    user_label: str


def _clean_failure_text(message: str | None) -> str:
    raw = str(message or "").strip().lower()
    raw = raw.removeprefix("阶段=get_stoken：").removeprefix("阶段=fetch_share_items：").removeprefix("阶段=share_parse：")
    return re.sub(r"^账号\s+[^:：]+[:：]\s*", "", raw).strip()


_HTTP_ERROR = re.compile(
    r"(?:(?<![a-z])http(?:/[\d.]+)?[ :：=]+|(?<![a-z])status(?:[ _-]*code)?[=:\s]+|^)"
    r"(401|403|404|408|410|429|5\d\d)(?!\d)"
    r"|\b(429|5\d\d)\s+(?:too many requests|server error|bad gateway|service unavailable|gateway timeout)",
    re.I,
)


def share_http_status(message: str | None) -> int | None:
    status = None
    for match in _HTTP_ERROR.finditer(_clean_failure_text(message)):
        status = int(match[1] or match[2])
        if status not in (404, 410):
            break
    return status


def classify_share_failure(
    message: str | None,
    *,
    status_code: int | None = None,
) -> ShareFailureAttribution:
    """将分享校验/预览失败原因严格归类到单一定性类别。"""
    msg = _clean_failure_text(message)
    code = int(status_code) if isinstance(status_code, int) else share_http_status(msg)
    if not msg and code is None:
        return ShareFailureAttribution("unknown_transient", False, False, False, True, True, "未知临时异常")

    # 1. 内容核验缺陷（异剧/空包/虚标）优先识别，严禁混为 404 或临时错
    if any(tok in msg for tok in _CONTENT_DEFECT_HINTS):
        return ShareFailureAttribution("content_defect", False, True, False, False, False, "分享内容不符或为空包")

    # 2. 代理/反代/网关 404：绝不当全局死链，绝不扣频道信誉
    if any(tok in msg for tok in _PROXY_404_HINTS) or (
        ("proxy" in msg or "代理" in msg or "反代" in msg or "gateway" in msg)
        and (code == 404 or bool(re.search(r"(?<!\d)404(?!\d)", msg)))
    ):
        return ShareFailureAttribution("proxy_404", False, False, False, True, True, "代理返回 404（非原链失效）")

    # 3. 限流 / 风控：按网盘范围暂停等待，不记死链不扣频道信誉
    if code == 429 or bool(re.search(r"(?<!\d)429(?!\d)", msg)) or any(tok in msg for tok in _RATE_LIMIT_HINTS):
        return ShareFailureAttribution("rate_limited", False, False, True, True, True, "网盘限流或风控冷却")

    # 4. 超时 / 预算耗尽
    if code == 408 or bool(re.search(r"(?<!\d)408(?!\d)", msg)) or any(tok in msg for tok in _TIMEOUT_HINTS):
        return ShareFailureAttribution("timeout", False, False, False, True, True, "校验超时")

    # 5. 单账号权限/登录/凭据错误：绝不当全局死链（同时防止宽泛词误劫持已明确 404/410 的原链失效）
    is_http_404_410 = code in (404, 410) or bool(re.search(r"(?<!\d)(?:404|410)(?!\d)", msg))
    if code in (401, 403) or bool(re.search(r"(?<!\d)(?:401|403)(?!\d)", msg)) or any(
        tok in msg for tok in _ACCOUNT_PERMISSION_HINTS
    ):
        return ShareFailureAttribution("account_permission", False, False, False, True, True, "单账号权限或登录状态异常")

    # 6. 来源/网络/5xx 故障
    if (code is not None and 500 <= code <= 599) or any(
        tok in msg for tok in _SOURCE_ERROR_HINTS
    ):
        return ShareFailureAttribution("source_error", False, False, False, True, True, "网络或上游服务临时故障")

    # 7. 原网盘确认分享失效（404/410/取消分享/已过期/违规/提取码错）
    if is_http_404_410 or any(tok in msg for tok in _DEAD):
        return ShareFailureAttribution("share_invalid", True, False, False, False, False, "原分享链接已失效")

    return ShareFailureAttribution("unknown_transient", False, False, False, True, True, "临时异常，待重试")


def classify_transient_preview_error(message: str | None) -> tuple[bool, int | None, float | None]:
    """Only drive-level failures should contribute to the outbound circuit."""
    attr = classify_share_failure(message)
    if attr.is_rate_limited:
        return True, 429, 60.0
    if attr.category in {"source_error", "timeout"}:
        return True, share_http_status(message), None
    return False, None, None


def is_content_defect_error(message: str | None) -> bool:
    return classify_share_failure(message).is_content_defect


def is_rate_limit_error(message: str | None) -> bool:
    return classify_share_failure(message).is_rate_limited


def redact_share_url_for_log(url: str | None) -> str:
    """脱敏分享链接用于日志与诊断输出：严禁落盘完整分享 URL 或提取码。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        from app.services.resource_share_identity import normalize_share_identity

        ident = normalize_share_identity(raw)
        if ident:
            dt, code, subdir, _pwd = ident
            tail = code[-4:] if len(code) > 4 else code
            sub_part = f"/{subdir[-4:]}" if subdir else ""
            return f"{dt}:****{tail}{sub_part}"
    except Exception as exc:
        logger.debug("redact_share_url_for_log fallback err=%s", type(exc).__name__)
    base = raw.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    seg = base.rsplit("/", 1)[-1] if "/" in base else base
    tail = seg[-4:] if len(seg) > 4 else "***"
    return f"share:****{tail}"


def share_response_status(response: dict) -> str:
    """An HTTP success envelope may contain a transient provider error, or vice versa."""
    codes = [str(response.get(key) or "") for key in ("status", "status_code", "http_status", "code")]
    errors = [c for c in codes if re.fullmatch(r"[45]\d\d", c)]
    return next((c for c in errors if c not in {"404", "410"}), errors[0] if errors else "")


def share_failure_message(response: dict, fallback: str) -> str:
    message = str(response.get("message") or fallback)
    status = share_response_status(response)
    if status in {"404", "410"} and not response.get("message"):
        return f"HTTP {status}"
    if status in {"401", "403", "404", "408", "410", "429"} or re.fullmatch(r"5\d\d", status):
        return f"HTTP {status} {message}"
    return message


def is_transient_share_error(message: str | None) -> bool:
    return classify_share_failure(message).is_transient


def is_invalid_share(message: str | None) -> bool:
    """只有可确认的失效才写负缓存。代理404/单账号权限/限流/超时/内容缺陷绝不误写死链。"""
    return classify_share_failure(message).is_confirmed_share_invalid


def rewrite_share_subdir_url_preserving_code(
    url: str, share_pwd: str | None, subdir_fid: str | None,
) -> tuple[str, str]:
    """任务以 URL 持久化取码，补集队列另存 passcode。两者使用同一份口令。"""
    from app.services.resource_share_identity import is_short_share_passcode, normalize_share_identity

    url = str(url or "").strip()
    parsed = urlsplit(url)
    identity = normalize_share_identity(url)
    frag = parsed.fragment
    code = frag if is_short_share_passcode(frag) else ""
    effective_pwd = str(share_pwd or "").strip() or (identity[3] if identity else "") or code
    fid = str(subdir_fid or "").strip()
    if fid in ("0", "root", "/"):
        fid = ""
    host = (parsed.hostname or "").lower()
    routed = host in ("yun.139.com", "caiyun.139.com", "mcloud.139.com") or (
        host == "cloud.189.cn" and frag.startswith(("/t/", "/s/"))
    ) or (host == "content.21cn.com" and "sharecode=" in frag.lower())
    if routed:
        path, _, query = frag.partition("?")
        pairs = [(k, v) for k, v in parse_qsl(query if frag else parsed.query, keep_blank_values=True)
                 if k.lower() != "fid"]
        if fid:
            pairs.append(("fid", fid))
        if frag:
            parsed = parsed._replace(fragment=path + ("?" + urlencode(pairs) if pairs else ""))
        else:
            parsed = parsed._replace(query=urlencode(pairs))
        return urlunsplit(parsed), effective_pwd

    if not fid and code and effective_pwd == code:
        return url, effective_pwd
    if effective_pwd:
        keys = {"pwd", "password", "passcode", "receive_code", "accesscode", "sharepwd", "passwd"}
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        if not any(k.lower() in keys and v == effective_pwd for k, v in pairs):
            pairs = [(k, v) for k, v in pairs if k.lower() not in keys]
            parsed = parsed._replace(query=urlencode([*pairs, ("pwd", effective_pwd)]))
    fragment = f"/list/share/{fid}" if fid else ""
    return urlunsplit(parsed._replace(fragment=fragment)), effective_pwd


def suggestion_with_code(item: dict[str, Any]) -> dict[str, Any]:
    """把独立提供的口令也交给只接收 URL 的批量预览。"""
    from app.services.resource_share_identity import normalize_share_identity

    url = str(item.get("shareurl") or "").strip()
    password = item.get("share_pwd") or item.get("password") or item.get("passcode")
    if not url or (not password and "#" not in url):
        return item
    identity = normalize_share_identity(url)
    if not identity or identity[0] not in ("115", "baidu"):
        return item
    if not password:
        return {**item, "share_pwd": identity[3]} if identity[3] else item
    url, pwd = rewrite_share_subdir_url_preserving_code(url, password, identity[2])
    return {**item, "shareurl": url, "share_pwd": pwd}


def _timestamp(raw: Any) -> int | None:
    """上游无时区的日期按东八区读取，输出统一为 UTC 秒。"""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        if re.fullmatch(r"\d{9,13}(?:\.\d+)?", text):
            value = int(float(text))
            if value >= 10**12:
                value //= 1000
            return value if 100_000_000 <= value <= 253402300799 else None
        date = datetime.fromisoformat(text)
        if date.tzinfo is None:
            date = date.replace(tzinfo=_CHINA)
        return int(date.timestamp()) if date.year >= 1970 else None
    except (ValueError, OverflowError, OSError) as exc:
        logger.debug("忽略无法解析的分享时间 err=%s", type(exc).__name__)
        return None


def _iso(ts: int | None) -> str | None:
    if ts is None or not 0 <= ts <= 253402300799:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _days(value: Any) -> int | None:
    text = str(value).strip()
    return int(text) if re.fullmatch(r"\d{1,5}", text) else None


def _expiry_timestamp(value: Any, now: int) -> int | None:
    # 只在明确标明“剩余”时从当前时刻计算，普通天数须结合分享创建日期。
    remaining = re.fullmatch(r"剩余\s*(\d{1,5})\s*天", str(value).strip())
    if remaining:
        return now + int(remaining[1]) * DAY
    return _timestamp(value)


def normalize_share_expiry(drive_type: str, data: dict[str, Any], *, now: int | None = None) -> dict[str, Any]:
    """只使用对应盘的分享字段。有效天数必须与分享创建时间配对，不能从预览时刻起算。"""
    now = int(datetime.now(timezone.utc).timestamp()) if now is None else now
    created = expires = publisher = days = None
    kind = "unknown"
    if drive_type == "115":
        created = _timestamp(data.get("create_time"))
        expires = _expiry_timestamp(data.get("expire_time"), now)
        publisher = data.get("user_id")
    elif drive_type == "quark":
        created = _timestamp(data.get("created_at"))
        expires = _expiry_timestamp(data.get("expired_at"), now)
        publisher = data.get("share_user_id")
        expiry_type = str(data.get("expired_type"))
        if expiry_type == "1":
            kind = "long_term"
        days = {"2": 1, "3": 7, "4": 30}.get(expiry_type)
    elif drive_type in ("123", "123pan"):
        created = _timestamp(data.get("CreateAt") or data.get("createAt"))
        expires = _expiry_timestamp(data.get("Expiration") or data.get("expiration"), now)
        publisher = data.get("UserID")
    elif drive_type == "cloud189":
        created = _timestamp(data.get("shareDate"))
        expires = _expiry_timestamp(data.get("expireTime"), now)
        days = _days(data.get("expireTime"))
        creator = data.get("creator")
        if isinstance(creator, dict):
            publisher = creator.get("ownerAccount")
    if expires is None and days and created is not None:
        expires = created + days * DAY
    if expires is not None and not 0 <= expires <= 253402300799:
        expires = None
    if expires is not None and kind != "long_term":
        kind = "limited"
    return {
        "share_created_at": _iso(created),
        "share_expires_at": _iso(expires),
        "remaining_seconds": expires - now if expires is not None else None,
        "expire_type": kind,
        "publisher_id": (str(publisher).strip() or None) if isinstance(publisher, (int, str)) else None,
    }


def refresh_cached_expiry(preview: Any) -> None:
    expires = _timestamp(preview.share_expires_at)
    if expires is not None:
        preview.remaining_seconds = expires - int(datetime.now(timezone.utc).timestamp())


def share_stability(preview: Any) -> int:
    """-1 拒绝绑定，0 短期，1 普通或未知，2 长期。"""
    left = getattr(preview, "remaining_seconds", None)
    if left is not None and left < DAY:
        return -1
    if getattr(preview, "expire_type", None) == "long_term" or (left is not None and left >= 30 * DAY):
        return 2
    return 0 if left is not None and left < 7 * DAY else 1


def stability_key(stability: int, episode: int) -> tuple[int, int, int]:
    """长期优先。短期链接需领先普通链接至少四集才可反超。"""
    return (int(stability == 2), episode - (3 if stability == 0 else 0), stability)
