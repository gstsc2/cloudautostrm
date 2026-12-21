from __future__ import annotations

from app.services import pro_engine_bridge as _pro

from contextvars import ContextVar
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

PAN123_EPHEMERAL_DIR_NAME = "_cloudautostrm_play_tmp"
PAN123_EPHEMERAL_EXCLUDED_DIR_NAMES = frozenset({"_cloudautostrm_play_tmp", ".cloudautostrm_play_tmp"})
PAN123_EPHEMERAL_PLAY_MODES = ("auto_on_50006", "always", "off")
DEFAULT_PAN123_EPHEMERAL_PLAY_MODE = "off"
PAN123_EPHEMERAL_NAME_RE = re.compile(r"^play-[0-9a-f]{24}-.+$")

EPHEMERAL_REUSE_TTL_SEC = 900.0
EPHEMERAL_GC_RETENTION_SEC = 21600.0
EPHEMERAL_GC_MIN_INTERVAL_SEC = 600.0
RISK_50006_HINT_TTL_SEC = 1800.0


def get_ephemeral_gc_retention_sec() -> float:
    from app.services.community_rules_bundle import get_drive_risk_hint

    seconds = get_drive_risk_hint("123pan", "min_ephemeral_protect_sec", int(EPHEMERAL_GC_RETENTION_SEC))
    return float(max(1800, min(86400, seconds)))


def is_50006_risk_error_text(text: Any) -> bool:
    low = str(text or "").lower()
    return "50006" in low or ("1010" in low and "download err" in low)



# A playback flight can try other authorized accounts before allocating a new replica.
defer_replica_write = ContextVar("pan123_defer_replica_write", default=False)


# Bound only while resolving a single candidate. Always reset in finally.
risk_observer = ContextVar("pan123_risk_observer", default=None)


def observe_50006(fid=""):
    callback = risk_observer.get()
    if callback:
        callback(fid)


class ReplicaDeferred(RuntimeError):
    """An existing replica was unavailable. Try the remaining candidates first."""


class ReplicaRecoveryFailed(RuntimeError):
    """The single controlled recovery failed or the write budget refused it."""


def is_non_fallback_123_err(err_text: str, code_val: Any = None) -> bool:
    low = str(err_text or "").lower()
    if str(code_val or "") in ("401", "403", "429", "5113"):
        return True
    return any(
        kw in low
        for kw in (
            "429", "5113", "今日流量", "流量已达上限", "流量不足", "自用下载流量不足", "日流量", "今日下载", "配额",
            "超出每日", "quota", "traffic", "bandwidth limit", "限流", "频控", "频繁", "风控",
            "risk control", "risk_control", "rate limit", "too many requests",
        )
    )


# Directory scans outside playback retain the regular pagination/retry policy.
playback_listing = ContextVar("pan123_playback_listing", default=False)


def download_response(resp):
    from app.extensions.adapters.base_adapter import AdapterProtocolError, safe_parse_json
    from app.services.routing_v2.playback_errors import RateLimited, explicit_provider_code

    status = getattr(resp, "status_code", 200)
    headers = getattr(resp, "headers", None) or {}
    retry = headers.get("Retry-After") or headers.get("retry-after")
    if status == 429:
        raise RateLimited(retry)
    try:
        result = safe_parse_json(resp, "123 云盘")
    except AdapterProtocolError:
        if status in (403, 503) and retry:
            raise RateLimited(retry)
        if status not in (401, 403):
            raise
        result = {"code": status}
    code = explicit_provider_code(result)
    if code == "429" or (status in (403, 503) and retry and code is None):
        raise RateLimited(retry or result.get("retry_after"))
    return dict(result, http_status=status, retry_after=retry or result.get("retry_after"))


class DownloadError(RuntimeError):
    """Keep provider fields independent of the human-readable diagnostic."""

    def __init__(self, result):
        self.errno = result.get("errno")
        self.code = result.get("code")
        self.http_status = result.get("http_status") or result.get("status_code")
        self.retry_after = (result.get("retry_after") or result.get("Retry-After")
                            or (result.get("headers") or {}).get("Retry-After"))
        message = str(result.get("message") or result.get("msg") or "获取下载信息失败")
        code = self.code if self.code not in (None, 0, 200, "0", "200") else self.errno
        codes = {str(self.code), str(self.errno), str(self.http_status)}
        self.server_error = any(re.fullmatch(r"5[0-9]{2}", value) for value in codes)
        risk_50006 = "50006" in codes or is_50006_risk_error_text(message)
        blocked = risk_50006 or bool(codes & {"403", "429", "5113"}) or is_non_fallback_123_err(message)
        self.auth_expired = (str(self.code) == "401" or self.http_status == 401) and not (blocked or self.server_error)
        self.terminal = blocked or "401" in codes
        if risk_50006:
            message = "download err: 50006"
        elif str(code) == "401" or self.http_status == 401:
            message = "登录已失效"
        super().__init__(f"123 {message} (code={code})")


def check_download(result):
    if not isinstance(result, dict):
        raise ValueError("123 下载响应格式异常")
    # Legacy adapter mocks and local results omit transport status entirely.
    status = result.get("http_status", result.get("status_code", 200))
    raw_code = result.get("code", result.get("errno"))
    raw_errno = result.get("errno")
    if (isinstance(raw_code, bool) or isinstance(raw_errno, bool) or isinstance(status, bool)
            or raw_code not in (0, 200, "0", "200")
            or raw_errno not in (None, 0, "0", 200, "200")
            or not re.fullmatch(r"2[0-9]{2}", str(status))):
        error = DownloadError(result)
        if "429" in {str(error.code), str(error.errno), str(error.http_status)}:
            from app.services.routing_v2.playback_errors import RateLimited
            raise RateLimited(error.retry_after) from error
        raise error


def check_listing(result):
    """Stop before a second endpoint only for terminal playback errors."""
    if not playback_listing.get():
        return
    try:
        check_download(result)
    except DownloadError as exc:
        if exc.terminal or result.get("code") == 0:
            raise


def download_body(fid_int, etag, file_name, s3_key_flag, size, raw_type):
    return {
        "driveId": 0,
        "etag": str(etag or ""),
        "fileId": int(fid_int),
        "fileName": str(file_name or ""),
        "s3keyFlag": str(s3_key_flag or ""),
        "size": int(size or 0),
        "type": int(raw_type or 0),
    }


def _download_info(adapter, url, body, headers=None, **sign_options):
    for replay in (False, True):
        signed_url = adapter._sign_path_123(url, **sign_options)
        used_auth = getattr(adapter, "_authorization", "")
        request_headers = {**(headers or {}), "Authorization": used_auth}
        result = adapter._request("POST", signed_url, json_data=body, headers=request_headers, timeout=25)
        try:
            check_download(result)
            return result
        except DownloadError as exc:
            if replay or exc.server_error:
                # Neither the alternate Web host nor Android fallback may extend this attempt.
                exc.terminal = True
                raise
            if not exc.auth_expired or not adapter._refresh_web_authorization_once(used_auth):
                raise


def web_download_url(adapter, body):
    for base in ("https://yun.123pan.com", adapter._api_base):
        try:
            result = _download_info(adapter, f"{base}/b/api/file/download_info", body)
        except DownloadError as exc:
            if exc.terminal or base == adapter._api_base:
                raise
            continue
        url = str((result.get("data") or {}).get("DownloadUrl") or "").strip()
        if url:
            return url
        break
    raise RuntimeError("123 云盘未返回 DownloadUrl")


def request_android_download_info(
    adapter: Any,
    fid_int: int,
    *,
    etag: str = "",
    file_name: str = "",
    s3_key_flag: str = "",
    size: int = 0,
    raw_type: int = 0,
) -> str:
    """v3.3.0: 复用同一 Web Bearer Token 调用 123 Android `/a/api/file/download_info`（直出 `123773.com` 原生 302 调度链）。"""
    if not adapter._ensure_login():
        raise RuntimeError("123 云盘未登录或 Authorization 已失效")
    body = download_body(fid_int, etag, file_name, s3_key_flag, size, raw_type)
    android_headers = {
        "content-type": "application/json",
        "platform": "android",
        "app-version": adapter.ANDROID_APP_VERSION,
        "x-app-version": adapter.ANDROID_X_APP_VERSION,
        "osversion": adapter._os_version,
        "devicetype": adapter._device_type,
        "devicename": adapter.ANDROID_DEVICE_BRAND,
        "user-agent": f"123pan/v{adapter.ANDROID_X_APP_VERSION}({adapter._os_version};{adapter.ANDROID_DEVICE_BRAND})",
    }
    res = _download_info(
        adapter, f"{adapter._api_base}/a/api/file/download_info", body, android_headers,
        os_name="android",
        version=adapter.ANDROID_APP_VERSION,
    )
    download_url = str(((res.get("data") or {}).get("DownloadUrl")) or "").strip()
    if not download_url:
        raise RuntimeError("123 Android 未返回 DownloadUrl")
    return download_url


def resolve_123_download_by_path(
    adapter: Any,
    file_path: str,
    user_agent: str = "",
    *,
    known_parent_fid: str = "",
    prefer_ephemeral_replica: bool = False,
    ephemeral_play_mode: str = "off",
    account_id: int = 0,
    allow_dispatcher_redirect: bool = False,
) -> dict[str, Any]:
    """优先用 known_parent_fid 单层定位，未命中再逐级缓存定位 123 文件并取直链（支持 50006 临时副本）。"""
    if not adapter._has_openapi_credentials() and not adapter._ensure_login():
        raise RuntimeError("123 云盘未登录或 Authorization 已失效")
    normalized = re.sub(r"/{2,}", "/", f"/{str(file_path or '').strip()}").rstrip("/")
    if normalized in ("", "/"):
        raise RuntimeError("目标路径为根目录，非可播放文件")
    segments = [seg for seg in normalized.split("/") if seg]
    target_name = segments[-1]
    target_item: dict[str, Any] | None = None

    known_pid = str(known_parent_fid or "").strip()
    if known_pid:
        try:
            items, from_cache = adapter._ls_dir_cached_with_meta(known_pid)
            matched = next((it for it in items if str(it.get("file_name") or "") == target_name and not it.get("dir")), None)
            if matched is None and from_cache:
                items, _ = adapter._ls_dir_cached_with_meta(known_pid, force_refresh=True)
                matched = next((it for it in items if str(it.get("file_name") or "") == target_name and not it.get("dir")), None)
            if matched is not None:
                target_item = matched
        except Exception as exc:
            from app.services.routing_v2.playback_errors import stop_unsafe_retry
            stop_unsafe_retry(exc)
            if getattr(exc, "terminal", False):
                raise
            low_err = str(exc or "").lower()
            if is_non_fallback_123_err(low_err, getattr(exc, "code", None)) or any(
                    tok in low_err for tok in ("401", "403", "token", "登录")):
                raise
            logger.debug("[123pan] known_parent_fid=%s fast resolve miss for %s, falling back: %s", known_pid, normalized, exc)

    if target_item is None:
        parent_id = "0"
        for idx, seg in enumerate(segments):
            is_last = idx == len(segments) - 1
            items, from_cache = adapter._ls_dir_cached_with_meta(parent_id)
            matched = next((it for it in items if str(it.get("file_name") or "") == seg), None)
            if matched is None and from_cache:
                items, _ = adapter._ls_dir_cached_with_meta(parent_id, force_refresh=True)
                matched = next((it for it in items if str(it.get("file_name") or "") == seg), None)
            if matched is None:
                raise RuntimeError(f"路径不存在：{normalized}")
            if not is_last:
                if not matched.get("dir"):
                    raise RuntimeError(f"路径段是文件非目录：{seg}")
                parent_id = str(matched.get("fid") or "0")
            else:
                if matched.get("dir"):
                    raise RuntimeError(f"目标路径为目录：{normalized}")
                target_item = matched
    if not target_item:
        raise RuntimeError(f"路径不存在：{normalized}")
    fid = str(target_item.get("fid") or "")
    try:
        url = adapter.get_download_url_by_fid(
            fid,
            user_agent=user_agent,
            file_meta=target_item,
            prefer_ephemeral_replica=bool(prefer_ephemeral_replica),
            ephemeral_play_mode=ephemeral_play_mode,
            account_id=int(account_id or 0),
            allow_dispatcher_redirect=bool(allow_dispatcher_redirect),
        )
    except TypeError:
        try:
            url = adapter.get_download_url_by_fid(
                fid,
                user_agent=user_agent,
                file_meta=target_item,
                prefer_ephemeral_replica=bool(prefer_ephemeral_replica),
                ephemeral_play_mode=ephemeral_play_mode,
                account_id=int(account_id or 0),
            )
        except TypeError:
            try:
                url = adapter.get_download_url_by_fid(fid, user_agent=user_agent, file_meta=target_item)
            except TypeError:
                url = adapter.get_download_url_by_fid(fid, user_agent=user_agent)
    return {
        "fid": fid,
        "url": url,
        "file_name": str(target_item.get("file_name") or ""),
        "size": int(target_item.get("size") or 0),
        # Dispatcher redirects are explicitly resolved without private headers.
        "headers": {} if allow_dispatcher_redirect else {
            "Referer": f"{adapter._api_base}/", "User-Agent": str(user_agent or adapter.WEB_USER_AGENT)},
    }


def resolve_pan123_by_path(
    adapter: Any,
    cand: str,
    *,
    user_agent: str,
    known_parent_fid: str,
    prefer_ephemeral_replica: bool,
    pan123_ephemeral_play_mode: str,
    account_id: int,
    allow_dispatcher_redirect: bool = False,
) -> Any:
    p123_kw: dict[str, Any] = {
        "user_agent": user_agent,
        "prefer_ephemeral_replica": bool(prefer_ephemeral_replica),
        "ephemeral_play_mode": str(pan123_ephemeral_play_mode or "off"),
        "account_id": account_id,
        "allow_dispatcher_redirect": bool(allow_dispatcher_redirect),
    }
    if known_parent_fid:
        p123_kw["known_parent_fid"] = known_parent_fid
    try:
        return adapter.resolve_download_by_path(cand, **p123_kw)
    except TypeError:
        p123_kw.pop("allow_dispatcher_redirect", None)
        try:
            return adapter.resolve_download_by_path(cand, **p123_kw)
        except TypeError:
            if known_parent_fid:
                try:
                    return adapter.resolve_download_by_path(cand, user_agent=user_agent, known_parent_fid=known_parent_fid)
                except TypeError:
                    return adapter.resolve_download_by_path(cand, user_agent=user_agent)
            return adapter.resolve_download_by_path(cand, user_agent=user_agent)




def resolve_ephemeral_download_url(*args, **kwargs):
    return _pro.call("pan123", "orchestrate_123_ephemeral_recovery", ("", ""), *args, **kwargs)


def maybe_heal_123_dispatcher_50006(adapter, dispatcher_url, **kwargs):
    return _pro.call("pan123", "maybe_heal_123_dispatcher_50006", dispatcher_url, adapter, dispatcher_url, **kwargs)


def maybe_resolve_ephemeral_before_direct(*args, **kwargs):
    return _pro.call("pan123", "maybe_resolve_ephemeral_before_direct", None, *args, **kwargs)


def try_ephemeral_on_50006_error(*args, **kwargs):
    return _pro.call("pan123", "try_ephemeral_on_50006_error", None, *args, **kwargs)


def pan123_needs_ephemeral_path(*args, **kwargs):
    return _pro.call("pan123", "pan123_needs_ephemeral_path", False, *args, **kwargs)


def gc_expired_ephemeral_files(*args, **kwargs):
    return _pro.call("pan123", "gc_expired_ephemeral_files", 0, *args, **kwargs)


def has_recent_50006(*args, **kwargs):
    return _pro.call("pan123", "has_recent_50006", False, *args, **kwargs)


def has_android_preferred(*args, **kwargs):
    return _pro.call("pan123", "has_android_preferred", False, *args, **kwargs)


def mark_50006_detected(*args, **kwargs):
    return _pro.call("pan123", "mark_50006_detected", None, *args, **kwargs)


def mark_android_preferred(*args, **kwargs):
    return _pro.call("pan123", "mark_android_preferred", None, *args, **kwargs)


def clear_android_preferred(*args, **kwargs):
    return _pro.call("pan123", "clear_android_preferred", None, *args, **kwargs)


def reset_ephemeral_play_state(*args, **kwargs):
    return _pro.call("pan123", "reset_ephemeral_play_state", None, *args, **kwargs)


def probe_123_dispatcher_for_50006(*args, **kwargs):
    return _pro.call("pan123", "probe_123_dispatcher_for_50006", False, *args, **kwargs)


def probe_123_dispatcher_status(*args, **kwargs):
    return _pro.call("pan123", "probe_123_dispatcher_status", "inconclusive", *args, **kwargs)


def _read_bounded_bytes(resp_obj: Any, limit: int) -> bytes:
    iter_fn = getattr(resp_obj, "iter_content", None)
    if callable(iter_fn):
        chunks: list[bytes] = []
        total = 0
        for chunk in iter_fn(chunk_size=min(4096, limit)):
            if not chunk:
                continue
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="ignore")
            take = limit - total
            if take <= 0:
                break
            chunks.append(chunk[:take])
            total += min(len(chunk), take)
            if total >= limit:
                break
        return b"".join(chunks)
    raw_content = getattr(resp_obj, "content", b"")
    if isinstance(raw_content, bytes):
        return raw_content[:limit]
    raw_text = getattr(resp_obj, "text", "")
    return str(raw_text or "").encode("utf-8", errors="ignore")[:limit]
