"""Failure classes shared by playback resolution and telemetry."""
from contextvars import ContextVar
from dataclasses import dataclass
import json
import time
from email.utils import parsedate_to_datetime
import re

from app.core.errors import ApiError
from app.core.playback_contract import Dl2Error, Dl2PathNotFoundError, Dl2UpstreamError


# Some legacy adapters translate an HTTP refusal into an ordinary result.
# Bind the stop signal to one signing attempt, including adapter retries.
_signing_limit = ContextVar("playback_http_limit", default=None)
_AUTH_EXPIRED = re.compile(
    r"登录态初始化失败|登录失败|请重新登录|未登录|登录已失效|登录已过期|凭证已失效|cookie\s*已?失效|"
    r"reauth_required|invalid_token|cookie_expired|auth_failed|unauthorized|need[\s_-]?login",
    re.I,
)


def explicit_provider_code(result):
    if not isinstance(result, dict):
        return None
    codes = {str(result.get(k)) for k in ("code", "errno")}
    return next((code for code in ("429", "5113", "401") if code in codes), None)


def check_http_limit(response=None):
    state = _signing_limit.get()
    if state is None:
        return
    if state:
        raise state[0]
    status = getattr(response, "status_code", None)
    headers = getattr(response, "headers", None) or {}
    retry = headers.get("Retry-After") or headers.get("retry-after")
    if status in (403, 503) and retry and getattr(response, "_content_consumed", True):
        # Only inspect buffered API responses. Streaming CDN refusals must
        # remain bounded and must not consume the media body here.
        try:
            code = explicit_provider_code(response.json())
        except (AttributeError, TypeError, ValueError):
            code = None
        if code in ("401", "5113"):
            # The adapter owns token refresh and quota handling.
            return
    if status == 429 or (status in (403, 503) and retry):
        state.append(RateLimited(retry))
        if callable(getattr(response, "close", None)):
            response.close()
        raise state[0]


def sign_once(sign):
    state = []
    token = _signing_limit.set(state)
    try:
        return sign()
    finally:
        _signing_limit.reset(token)
        if state:
            raise state[0]


class ProtocolFailure(Dl2UpstreamError):
    reason_code = "protocol_error"


class CredentialExpired(Dl2UpstreamError):
    reason_code = "unauthorized"

    def __init__(self):
        super().__init__("401 登录已失效")


class QuotaExhausted(Dl2UpstreamError):
    reason_code = "quota_exhausted"

    def __init__(self, message="账号今日播放流量已用完"):
        Dl2Error.__init__(self, "DL2_UPSTREAM_FAILED", message, http_status=503,
                          detail=self.reason_code)


class RateLimited(Dl2UpstreamError):
    reason_code = "upstream_rate_limit"

    def __init__(self, retry_after=None):
        self.retry_after = retry_after
        Dl2Error.__init__(self, "DL2_UPSTREAM_FAILED", "网盘限流，请稍后重试", http_status=429,
                         detail=self.reason_code)


class ProviderBlocked(Dl2UpstreamError):
    reason_code = "provider_blocked"

    def __init__(self):
        Dl2Error.__init__(self, "DL2_UPSTREAM_FAILED", "网盘已限制该账号，请稍后重试", http_status=503,
                          detail=self.reason_code)


def retry_seconds(exc):
    # Preserve Retry-After through adapter and protocol exception wrappers.
    for _ in range(8):
        headers = getattr(getattr(exc, "response", None), "headers", None) or getattr(exc, "headers", {}) or {}
        raw = getattr(exc, "retry_after", None) or headers.get("Retry-After") or headers.get("retry-after")
        if raw is not None:
            value = str(raw).strip()
            if value.isascii() and value.isdecimal() and len(value) <= 10:
                return max(1, min(86400, int(value)))
            try:
                at = parsedate_to_datetime(value)
                if at.tzinfo:
                    return max(1, min(86400, int(at.timestamp()) - int(time.time())))
            except (TypeError, ValueError, OverflowError):
                return 60
        exc = getattr(exc, "__cause__", None)
        if exc is None:
            break
    return 60


def classify(exc):
    if isinstance(exc, (QuotaExhausted, RateLimited, CredentialExpired, ProviderBlocked, ResolveError)):
        return exc.reason_code
    if getattr(exc, "code", "") == "DL2_QUOTA_EXHAUSTED":
        return "quota_exhausted"
    if getattr(exc, "code", "") == "DL2_RATE_LIMITED":
        return "upstream_rate_limit"
    if isinstance(exc, Dl2Error) and not isinstance(exc, Dl2UpstreamError):
        return exc.reason_code
    if getattr(exc, "code", "") in {"DL2_ADMISSION_DENIED", "DL2_NO_ACCOUNT", "DL2_FORBIDDEN", "DL2_DISABLED",
                                    "DL2_MASTER_PLAYBACK_BLOCKED", "EDGE_DRIVE_FORBIDDEN"}:
        return "local_denied"
    if getattr(exc, "code", "") == "DL2_PATH_NOT_FOUND":
        return "not_found"
    status = getattr(getattr(exc, "response", None), "status_code", None) or getattr(
        exc, "status_code", None) or getattr(exc, "http_status", None)
    reason = getattr(exc, "reason", "")
    msg = str(getattr(exc, "detail", None) or exc).strip().lower()
    codes = {str(getattr(exc, key, "")) for key in ("code", "errno")}
    if str(status) == "429" or "429" in codes:
        return "upstream_rate_limit"
    if "5113" in codes:
        return "quota_exhausted"
    if (str(status) == "401" or "401" in codes
            or reason in {"unauthorized", "reauth_required", "auth_expired", "cookie_expired"}
            or _AUTH_EXPIRED.search(msg)):
        return "unauthorized"
    if str(status) in {"403", "503"} and getattr(exc, "retry_after", None):
        return "upstream_rate_limit"
    if reason == "quota_exhausted" or re.search(
            r"""(?:^|code["']?\s*[:=]\s*["']?)5113\b|自用下载流量不足|今日流量|流量已达上限|流量不足|流量配额已用完|日流量|配额已满|quota[\s_-]?exceeded|quota[\s_-]?exhausted|daily traffic|traffic limit|bandwidth limit""",
            msg):
        return "quota_exhausted"
    if reason in {"rate_limited", "risk_control"} or re.search(
            r"(?:^|http\s*|status[=: ]+|code[=: ]+)429\b|too many requests|\brate[\s_-]?limit(?:ed)?\b|请求过于频繁|访问频繁|限流|风控拦截", msg):
        return "upstream_rate_limit"
    if isinstance(exc, (ProtocolFailure, json.JSONDecodeError, KeyError, TypeError, ValueError)) or (
            type(exc).__name__ in {"AdapterProtocolError", "ProtocolDriftError", "JSONDecodeError"}):
        return "protocol_error"
    if reason in {"risk_control", "transient_or_risk"} or isinstance(exc, (TimeoutError, ConnectionError)) or re.search(
            r"timeout|timed out|超时|(?:^|http\s*|status[=: ]+)(?:5\d\d|403)\b", msg):
        return "upstream_error"
    if isinstance(exc, (Dl2PathNotFoundError, FileNotFoundError)) or status == 404 or (
            not status and re.search(
                r"^(?:http\s*)?404\b|文件不存在|路径不存在|file not found|path not found|\bfile\b[^\r\n:,;]{0,40}\bnot found\b",
                msg,
            )):
        return "not_found"
    return "upstream_error"


def stop_unsafe_retry(exc):
    category = classify(exc)
    if isinstance(exc, (RateLimited, QuotaExhausted, CredentialExpired)):
        raise exc
    if category == "quota_exhausted":
        raise QuotaExhausted() from exc
    if category == "unauthorized":
        raise CredentialExpired() from exc
    if category == "upstream_rate_limit":
        raise RateLimited(retry_seconds(exc)) from exc
    if category == "protocol_error" and not isinstance(exc, ProtocolFailure):
        raise ProtocolFailure("网盘响应格式异常") from exc


def check_response(result):
    if not isinstance(result, dict):
        return
    parts = [result]
    if isinstance(result.get("data"), dict):
        parts.append(result["data"])
    codes = {str(part.get(k) or "").strip() for part in parts
             for k in ("status", "status_code", "http_status", "code", "errno", "errNo", "err_code", "error_code")}
    messages = " ".join(str(part.get(k) or "") for part in parts for k in ("msg", "message", "error", "error_msg"))
    headers = result.get("headers") if isinstance(result.get("headers"), dict) else {}
    retry = result.get("retry_after") or result.get("Retry-After") or headers.get("Retry-After") or headers.get("retry-after")
    if "429" in codes:
        raise RateLimited(retry)
    if "5113" in codes:
        raise QuotaExhausted("123 今日下载流量已用完 (5113)")
    if "50006" in codes:
        raise Dl2UpstreamError("123 直链被拦截 (50006)")
    if "401" in codes or _AUTH_EXPIRED.search(messages):
        raise CredentialExpired()
    if re.search(r"自用下载流量不足|今日流量|流量已达上限|流量不足|quota[\s_-]?exceeded|quota[\s_-]?exhausted", messages, re.I):
        raise QuotaExhausted()
    if codes.intersection({"risk_control", "rate_limited"}) or re.search(r"too many requests|\brate[\s_-]?limit\b|请求过于频繁|限流|访问频繁", messages, re.I):
        raise RateLimited(retry)
    if "403" in codes or any(re.fullmatch(r"5\d\d", c) for c in codes):
        raise Dl2UpstreamError("上游请求失败")
    if "404" in codes:
        raise Dl2PathNotFoundError()


def require_link(url, result):
    check_response(result)
    if not url:
        raise ProtocolFailure("网盘未返回有效直链")


@dataclass
class ResolveError(ApiError):
    reason_code: str = "upstream_error"
    retry_after: int | None = None


def resolve_error(exc, *, for_webdav=False):
    """Map to a public code only after classifying the original exception."""
    from app.core.playback_privacy import playback_error

    safe = playback_error(exc)
    reason = classify(exc)
    code, status = safe.code, safe.http_status
    if getattr(exc, "code", "") == "DL2_FORBIDDEN":
        code = "DL2_FORBIDDEN"
    if code == "DL2_ADMISSION_DENIED":
        if for_webdav and getattr(exc, "reason", "") == "proxy_forbidden":
            code, status = "WEBDAV_PROXY_FORBIDDEN", 403
        elif getattr(exc, "reason", "") == "client_aborted":
            status = 499
    if code == "DL2_UPSTREAM_FAILED":
        if reason == "quota_exhausted":
            code, status = "DL2_QUOTA_EXHAUSTED", 503
        elif reason == "upstream_rate_limit":
            code, status = "DL2_RATE_LIMITED", 429
    elif code == "DL2_MASTER_PLAYBACK_BLOCKED" and reason == "replica_unavailable":
        safe.message = "暂无可播放副本，请稍后重试"
    elif code != "DL2_PATH_NOT_FOUND":
        reason = "local_denied"
    retry = retry_seconds(exc) if reason == "upstream_rate_limit" else None
    return ResolveError(code, safe.message, status, safe.detail, reason, retry)


def resolve_error_response(exc):
    from fastapi.responses import JSONResponse
    error = exc if isinstance(exc, ResolveError) else resolve_error(exc)
    return JSONResponse(status_code=error.http_status, content={
        "code": error.code, "message": error.message, "detail": error.detail,
        "reason_code": error.reason_code, "retry_after": error.retry_after, "http_status": error.http_status,
    }, headers={"Retry-After": str(error.retry_after)} if error.retry_after else {})


def authoritative_missing(item, accounts):
    """A CDN error, unbound path or absent replica is not evidence of source deletion."""
    from app.core.playback_contract import DL2_SUPPORTED
    owner = accounts.get(getattr(item, "account_id", 0))
    drive = str(getattr(item, "drive", "") or "").lower()
    dtype = DL2_SUPPORTED.get(drive, drive)
    if (not owner or owner["drive_type"] != dtype or owner["role"] in {"sub_player", "cas_backup"}
            or getattr(item, "cache_hit", False) or getattr(item, "is_head", False)
            or str(getattr(item, "method", "")).upper() == "HEAD" or str(getattr(item, "mode", "")).lower() == "proxy"
            or getattr(item, "outcome", "") in {"client_aborted", "admission_denied", "upstream_error"}):
        return False
    detail = str(getattr(item, "error_detail", "") or "").lower().strip()
    if detail not in {"not_found", "dl2_path_not_found", "target_missing", "no_such_file"}:
        return False
    return sum(a["drive_type"] == dtype and a["role"] not in {"sub_player", "cas_backup"}
               for a in accounts.values()) == 1
