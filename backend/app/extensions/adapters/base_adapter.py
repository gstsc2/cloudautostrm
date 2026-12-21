# -*- coding: utf-8 -*-
"""
云盘适配器基类
定义所有网盘适配器必须实现的接口
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.cookiejar import DefaultCookiePolicy
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import hashlib
import logging
import math
import os
import random
import re
import threading
import time

from . import adapter_pagination as pagination
from .listing_page import ListingPage, page_request
from .preview_budget import count_detail_request


logger = logging.getLogger(__name__)
_proxy_notice_lock = threading.Lock()
_proxy_notice_logged = False


_ROTATING_COOKIE_KEYS = ("__puus", "__pus")


class _SessionCookiePolicy(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        # requests stores Set-Cookie in the shared session before returning the response.
        # Rotating credentials travel in the explicit request header, subject to the CAS below.
        return cookie.name not in _ROTATING_COOKIE_KEYS and super().set_ok(cookie, request)


@dataclass(frozen=True, slots=True, repr=False)
class _CookieRequest:
    name: str
    generation: tuple[int | None, int | None] | None
    revision: int
    cookie: str
    persisted_cookie: str
    refresh_token: str
    access_token: str


def configure_drive_proxy(session: Any, proxies: dict[str, str] | None) -> None:
    """Keep signing and playback on the same egress. Respect direct-only sessions."""
    global _proxy_notice_logged
    if proxies:
        session.trust_env = False
        session.proxies = proxies
        return
    if os.getenv("DRIVE_INHERIT_ENV_PROXY", "").strip().lower() in {"1", "true", "yes", "on"}:
        return
    session.trust_env = False
    if not _proxy_notice_logged and any(os.getenv(k) for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")):
        with _proxy_notice_lock:
            if not _proxy_notice_logged:
                logger.info("检测到环境代理，网盘默认直连。可单独设置账号代理或启用 DRIVE_INHERIT_ENV_PROXY=1")
                _proxy_notice_logged = True

# v2.37.1: 按网盘驱动默认安全请求间隔（秒）——覆盖基类过激的 0.05-0.10s，防高频风控/封号
_DEFAULT_DRIVE_RATE_LIMITS: dict[str, tuple[float, float]] = {
    "115": (0.70, 1.00),
    "aliyun": (0.25, 0.45),
    "quark": (0.20, 0.35),
    "uc": (0.20, 0.35),
    "baidu": (0.20, 0.35),
    "xunlei": (0.20, 0.35),
    "cloud189": (0.15, 0.28),
    "cloud139": (0.15, 0.28),
    "123pan": (0.15, 0.28),
    "guangya": (0.12, 0.22),
}
_FALLBACK_DRIVE_RATE_LIMIT: tuple[float, float] = (0.10, 0.20)

# v2.37.1: 进程级「驱动 + 账号指纹」共享节流槽位，避免多线程各 new 适配器导致实例级锁失效
_GLOBAL_RATE_LIMIT_GUARD = threading.Lock()
_GLOBAL_RATE_LIMIT_SLOTS: dict[str, tuple[threading.Lock, list[float]]] = {}


def _get_global_rate_limit_slot(key: str) -> tuple[threading.Lock, list[float]]:
    with _GLOBAL_RATE_LIMIT_GUARD:
        slot = _GLOBAL_RATE_LIMIT_SLOTS.get(key)
        if slot is None:
            slot = (threading.Lock(), [0.0])
            _GLOBAL_RATE_LIMIT_SLOTS[key] = slot
        return slot


def reset_global_rate_limit_slots() -> None:
    """清理进程级节流状态（仅供测试隔离使用）。"""
    from app.extensions.runtime.drive_op import account_health_gatekeeper, reset_drive_pacers

    with _GLOBAL_RATE_LIMIT_GUARD:
        _GLOBAL_RATE_LIMIT_SLOTS.clear()
    reset_drive_pacers()
    account_health_gatekeeper.reset()


_DEFAULT_NAIVE_TZ = timezone(timedelta(hours=8))
_HTML_RISK_PREFIXES = ("<!doctype", "<html", "<head", "<script", "<body", "<?xml")


class AdapterProtocolError(RuntimeError):
    """网盘上游协议异常（HTML 风控页、非 JSON、`data: null` 或缺少核心字段）。"""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "protocol_error",
        code: int = 1,
        protocol_drift: bool = False,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = str(reason or "protocol_error")
        self.code = int(code or 1)
        self.protocol_drift = bool(protocol_drift)
        self.status_code = status_code

    def to_error_response(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "message": str(self),
            "data": {"list": []},
        }
        if self.protocol_drift:
            out["protocol_drift"] = True
            out["protocol_drift_reason"] = self.reason
        return out


class PaginationLimitError(AdapterProtocolError):
    """分页达到上限仍有余量时的 Fail-Closed 异常，绝不返回截断列表。"""


def parse_remote_timestamp_ms(
    raw: Any,
    *,
    naive_tz: timezone | None = None,
) -> int:
    """API-4: 统一解析远端时间戳/日期字符串为 UTC 毫秒；拒收 <=0，无时区默认按 UTC+8 转 UTC。"""
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        if not math.isfinite(raw) or raw <= 0:
            return 0
        return int(raw * 1000) if raw < 1_000_000_000_000 else int(raw)
    text = str(raw).strip()
    if not text:
        return 0
    if text.startswith("-") and text[1:].replace(".", "", 1).isdigit():
        return 0
    if text.replace(".", "", 1).isdigit():
        try:
            num = float(text)
        except ValueError as exc:
            logger.debug("parse_remote_timestamp_ms numeric skip raw=%r: %s", text, exc)
            return 0
        if not math.isfinite(num) or num <= 0:
            return 0
        return int(num * 1000) if num < 1_000_000_000_000 else int(num)
    eff_tz = naive_tz or _DEFAULT_NAIVE_TZ
    iso_norm = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    for candidate in (iso_norm, iso_norm.replace(" ", "T", 1)):
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=eff_tz)
            ms = int(dt.astimezone(timezone.utc).timestamp() * 1000)
            return ms if ms > 0 else 0
        except ValueError as exc:
            logger.debug("parse_remote_timestamp_ms iso skip candidate=%r: %s", candidate, exc)
            continue
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            part = text[:19] if "%H" in fmt else text[:10]
            dt = datetime.strptime(part, fmt).replace(tzinfo=eff_tz)
            ms = int(dt.astimezone(timezone.utc).timestamp() * 1000)
            return ms if ms > 0 else 0
        except ValueError as exc:
            logger.debug("parse_remote_timestamp_ms strptime skip fmt=%s raw=%r: %s", fmt, text[:19], exc)
            continue
    return 0


def parse_remote_timestamp_s(
    raw: Any,
    *,
    naive_tz: timezone | None = None,
) -> int:
    """API-4: 统一解析远端时间戳为 UTC 秒（复用 parse_remote_timestamp_ms）。"""
    ms = parse_remote_timestamp_ms(raw, naive_tz=naive_tz)
    return ms // 1000 if ms > 0 else 0


def _lookup_dotted_key(obj: dict[str, Any], dotted_key: str) -> tuple[bool, Any]:
    cur: Any = obj
    for seg in dotted_key.split("."):
        if not isinstance(cur, dict) or seg not in cur:
            return False, None
        cur = cur[seg]
    return True, cur


def safe_parse_json(resp: Any, drive_label: str = "") -> dict[str, Any]:
    """只返回对象，错误中不带上游正文、请求地址或凭据。"""
    label = f"[{drive_label}] " if drive_label else ""
    status_code = getattr(resp, "status_code", None)
    if isinstance(resp, dict):
        data = resp
    else:
        headers = getattr(resp, "headers", None) or {}
        ctype = str(headers.get("Content-Type") or headers.get("content-type") or "").lower()
        raw_text = str(getattr(resp, "text", "") or "")
        stripped = raw_text.lstrip("\ufeff \t\r\n")
        if stripped[:16].lower().startswith(_HTML_RISK_PREFIXES) or (
            "text/html" in ctype and not stripped.startswith("{")
        ):
            raise AdapterProtocolError(
                f"{label}网盘返回了网页，可能需要重新登录或稍后重试（HTTP {status_code or 0}）",
                reason="html_risk_page",
                code=int(status_code or 502),
                protocol_drift=False,
                status_code=status_code,
            )
        try:
            if not stripped and getattr(resp, "content", None) == b"":
                raise ValueError("empty response")
            if raw_text.startswith("\ufeff"):
                import json as _json

                data = _json.loads(stripped)
            else:
                data = resp.json()
        except ValueError:
            detail = "返回内容为空" if not stripped else "返回内容无法解析"
            raise AdapterProtocolError(
                f"{label}网盘{detail}，请稍后重试（HTTP {status_code or 0}）",
                reason="invalid_json",
                code=int(status_code or 500),
                protocol_drift=False,
                status_code=status_code,
            ) from None

    if not isinstance(data, dict):
        raise AdapterProtocolError(
            f"{label}网盘返回格式异常（HTTP {status_code or 0}）",
            reason="non_dict_json",
            code=1,
            protocol_drift=True,
            status_code=status_code,
        )
    return data


def safe_json_dict(
    resp: Any,
    *,
    required_keys: Sequence[str] = (),
    context: str = "",
) -> dict[str, Any]:
    """API-4: 校验响应字典及必需字段，拒绝缺失或为 null 的核心数据。"""
    data = safe_parse_json(resp, context)
    label = f"[{context}] " if context else ""
    status_code = getattr(resp, "status_code", None)
    for req_key in required_keys:
        found, val = _lookup_dotted_key(data, str(req_key))
        if not found:
            raise AdapterProtocolError(
                f"{label}protocol_drift: 响应缺少核心字段 {req_key}",
                reason=f"missing_key:{req_key}",
                code=1,
                protocol_drift=True,
                status_code=status_code,
            )
        if val is None:
            raise AdapterProtocolError(
                f"{label}protocol_drift: 响应核心字段 {req_key} 为 null",
                reason=f"null_key:{req_key}",
                code=1,
                protocol_drift=True,
                status_code=status_code,
            )
    return data


class BaseCloudDriveAdapter(ABC):
    """云盘适配器抽象基类"""

    # 网盘类型标识
    DRIVE_TYPE = "base"
    DRIVE_NAME = "基础网盘"
    CONFIG_FORMAT = "raw"
    # 网盘签到附加说明（仅实现 sign_in 的子类按需填写，如夸克需手机 App 参数）
    SIGN_IN_NOTE: str = ""
    # F-067: 离线下载能力标记（子类按支持度覆盖）
    supports_offline: bool = False
    offline_supported_schemes: tuple[str, ...] = ("magnet",)
    # R2-128: 文件移动能力标记（子类实现 move_files 后必须置 True；基类默认不支持并抛 NotImplementedError）
    supports_move: bool = False
    # R2-149 / R2-151: 删除语义与原生回收站能力位（子类按真实行为覆盖）
    # delete_semantics: "recycle" | "permanent" | "unknown"
    delete_semantics: str = "unknown"
    supports_recycle: bool = False
    # v3.1.0: 临时加密分享创建与撤链能力位（子类按真实支持度覆盖；阿里云盘保持 False）
    supports_soft_delete: bool = True
    supports_share_transfer: bool = True
    supports_create_share: bool = False
    default_config: dict[str, Any] = {"cookie": ""}
    config_fields: list[dict[str, Any]] = [
        {
            "key": "cookie",
            "label": "Cookie",
            "description": "登录态原文，按驱动要求填写。",
            "input_type": "textarea",
            "required": True,
            "secret": True,
            "placeholder": "",
        }
    ]

    def __init__(
        self,
        cookie: str = "",
        index: int = 0,
        config: dict[str, Any] | None = None,
        *,
        no_login: bool = False,
    ):
        self.config = self.resolve_runtime_config(config=config, cookie=cookie)
        self.cookie = self.serialize_config(self.config)
        self.index = index + 1
        self.is_active = False
        self.nickname = ""
        self.no_login = bool(no_login)
        self.last_init_error: str | None = None

        min_iv, max_iv = _DEFAULT_DRIVE_RATE_LIMITS.get(
            str(self.DRIVE_TYPE or "").strip().lower(),
            _FALLBACK_DRIVE_RATE_LIMIT,
        )
        ov_interval_ms = self.get_protocol_override("min_interval_ms")
        if isinstance(ov_interval_ms, int) and ov_interval_ms >= 50:
            ov_sec = ov_interval_ms / 1000.0
            min_iv = max(min_iv, ov_sec)
            max_iv = max(max_iv, min_iv)
        self._rate_limit_min_interval = min_iv
        self._rate_limit_max_interval = max_iv
        cookie_text = str(self.cookie or "").strip()
        if cookie_text:
            fp = hashlib.sha256(cookie_text.encode("utf-8", errors="ignore")).hexdigest()[:12]
            self._rate_limit_key = f"{str(self.DRIVE_TYPE or 'base').lower()}:{fp}"
            self._rate_limit_lock, self._global_last_request_box = _get_global_rate_limit_slot(
                self._rate_limit_key
            )
        else:
            self._rate_limit_key = f"{str(self.DRIVE_TYPE or 'base').lower()}:anon:{id(self)}"
            self._rate_limit_lock = threading.Lock()
            self._global_last_request_box = [0.0]
        self._last_request_at = self._global_last_request_box[0]
        self._cookie_persist_lock = threading.Lock()
        self._cookie_revision = 0
        self._cookie_generation = None
        self._last_cookie_persist_mono: float | None = None
        self._persisted_cookie = str(self.config.get("cookie") or "").strip()

        self.savepath_fid: Dict[str, str] = {"/": "0"}

    def _throttle_request(self) -> None:
        from app.extensions.runtime.drive_op import (
            get_current_drive_priority,
            get_drive_pacer,
            is_adapter_throttle_bypassed,
        )

        # v2.46.1: 扫盘引擎接管统一令牌桶时跳过适配器内层 sleep，彻底消除双/三重叠睡
        if is_adapter_throttle_bypassed():
            return
        min_iv = max(0.02, float(getattr(self, "_rate_limit_min_interval", 0.1) or 0.1))
        max_iv = max(min_iv, float(getattr(self, "_rate_limit_max_interval", min_iv) or min_iv))
        avg_iv = (min_iv + max_iv) / 2.0
        pacer = get_drive_pacer(
            self._rate_limit_key,
            base_rps=max(0.2, 1.0 / max(avg_iv, 0.05)),
            min_rps=0.1,
            max_rps=max(4.0, 1.0 / max(min_iv, 0.05)),
            jitter_ratio=0.15,
        )
        # 锁外 sleep + 播放高优抢占后台扫盘
        interval_override = random.uniform(min_iv, max_iv)
        pacer.acquire(
            priority=get_current_drive_priority(),
            min_interval_override=interval_override,
        )
        now = time.monotonic()
        self._last_request_at = now
        self._global_last_request_box[0] = now

    def _apply_proxy_to_session(self, sess_obj: Any, *, pool_connections: int = 16, pool_maxsize: int = 32) -> Any:
        """M-09: 统一为适配器持久 Session 装配连接池与单账号独立代理（如已配置）。"""
        if sess_obj is None or not hasattr(sess_obj, "mount"):
            return sess_obj
        from app.extensions.runtime.drive_op import configure_session_pool

        configure_session_pool(sess_obj, pool_connections=pool_connections, pool_maxsize=pool_maxsize)
        configure_drive_proxy(sess_obj, self._build_proxy_dict())
        return sess_obj

    def get_protocol_override(self, field: str, default: Any = None) -> Any:
        """API-5: 读取当前网盘生效的非敏感协议参数热覆写（运行态缓存，零 DB 锁）。"""
        from app.services.lsdir_engine.profiles import get_drive_protocol_override

        ov = get_drive_protocol_override(getattr(self, "DRIVE_TYPE", ""))
        val = ov.get(field)
        return default if val is None else val

    def get_effective_user_agent(self, default: str) -> str:
        val = self.get_protocol_override("user_agent")
        return str(val).strip() if isinstance(val, str) and val.strip() else default

    def get_effective_base_url(self, default: str) -> str:
        val = self.get_protocol_override("base_url")
        return str(val).strip().rstrip("/") if isinstance(val, str) and val.strip() else str(default or "").rstrip("/")

    def get_effective_page_size(self, default: int, *, min_size: int = 1, max_size: int = 5000) -> int:
        if req := page_request(self):
            max_size = req.size(max_size)
        val = self.get_protocol_override("page_size")
        if isinstance(val, int) and not isinstance(val, bool):
            return max(min_size, min(max_size, val))
        return max(min_size, min(max_size, int(default)))

    def _get_account_proxy_url(self) -> str:
        from app.core.net_safety import normalize_account_proxy_url

        raw_proxy = str((getattr(self, "config", None) or {}).get("proxy_url") or "").strip()
        return normalize_account_proxy_url(raw_proxy) if raw_proxy else ""

    @classmethod
    def build_proxy_dict_from_url(cls, proxy_url: str | None) -> dict[str, str] | None:
        from app.core.net_safety import normalize_account_proxy_url

        raw = str(proxy_url or "").strip()
        norm = normalize_account_proxy_url(raw) if raw else ""
        return {"http": norm, "https": norm} if norm else None

    def _build_proxy_dict(self, proxy_url: str | None = None) -> dict[str, str] | None:
        if proxy_url is not None:
            return self.build_proxy_dict_from_url(proxy_url)
        norm = self._get_account_proxy_url()
        return {"http": norm, "https": norm} if norm else None

    @classmethod
    def create_proxy_session(cls, proxy_url: str | None = None) -> Any:
        import requests

        sess = requests.Session()
        configure_drive_proxy(sess, cls.build_proxy_dict_from_url(proxy_url))
        return sess

    @classmethod
    def request_with_proxy(
        cls,
        method: str,
        url: str,
        *,
        proxy_url: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """API-4: 供无实例扫码登录等类方法统一发起可选代理请求，杜绝裸 requests 漏配代理。"""
        with cls.create_proxy_session(proxy_url) as sess:
            return sess.request(method, url, **kwargs)

    def _cookie_state(self) -> _CookieRequest:
        generation = getattr(self, "_ingest_generation", None) or self._cookie_generation
        account_id = getattr(self, "account_id", None)
        if account_id is not None and (generation is None or generation[0] != account_id):
            generation = (account_id, None)
        return _CookieRequest(
            self.account_name or "", generation,
            self._cookie_revision, self.cookie, self._persisted_cookie, self.refresh_token, self.access_token,
        )

    def _cookie_request(self) -> _CookieRequest:
        from requests.cookies import RequestsCookieJar
        from app.extensions.runtime.adapter_credential_store import cookie_generation

        with self._cookie_persist_lock:
            jar = getattr(getattr(self, "_session", None), "cookies", None)
            if isinstance(jar, RequestsCookieJar) and type(jar.get_policy()) is DefaultCookiePolicy:
                jar.set_policy(_SessionCookiePolicy())
            # Retry an incomplete lookup only on a new request, never on its response.
            if getattr(self, "_ingest_generation", None) is None and (
                self._cookie_generation is None or None in self._cookie_generation
            ):
                self._cookie_generation = cookie_generation(self.DRIVE_TYPE, self.account_name)
            return self._cookie_state()

    def _capture_rotating_cookies(
        self,
        response: Any,
        *,
        request: _CookieRequest,
        cookie_keys: Sequence[str] = _ROTATING_COOKIE_KEYS,
        min_persist_interval_sec: float = 60.0,
    ) -> bool:
        """WP-2: 捕获响应 Set-Cookie 中轮转的新 __puus/__pus，仅值真实变化且节流 >=60s 才落库。"""
        if response is None:
            return False
        target_keys = {str(k).strip() for k in cookie_keys if str(k).strip()}
        if not target_keys:
            return False
        incoming: dict[str, str] = {}
        resp_cookies = getattr(response, "cookies", None)
        if resp_cookies is not None:
            try:
                if isinstance(resp_cookies, dict):
                    for k, v in resp_cookies.items():
                        if k in target_keys and v:
                            incoming[str(k)] = str(v).strip()
                else:
                    for c in resp_cookies:
                        cname = str(getattr(c, "name", "") or "").strip()
                        cval = str(getattr(c, "value", "") or "").strip()
                        if cname in target_keys and cval:
                            incoming[cname] = cval
            except Exception as exc:
                logger.debug("[%s] read response.cookies skipped: %s", self.DRIVE_TYPE, exc)
        headers = getattr(response, "headers", None) or {}
        raw_set_cookies: list[str] = []
        raw_obj = getattr(response, "raw", None)
        raw_headers = getattr(raw_obj, "headers", None) if raw_obj is not None else None
        if raw_headers is not None and hasattr(raw_headers, "getlist"):
            try:
                raw_set_cookies.extend(str(x) for x in raw_headers.getlist("Set-Cookie") if x)
            except Exception as exc:
                logger.debug("[%s] getlist Set-Cookie skipped: %s", self.DRIVE_TYPE, exc)
        if not raw_set_cookies:
            sc = headers.get("Set-Cookie") or headers.get("set-cookie") or ""
            if isinstance(sc, (list, tuple)):
                raw_set_cookies.extend(str(x) for x in sc if x)
            elif sc:
                raw_set_cookies.append(str(sc))
        for header_val in raw_set_cookies:
            for key in target_keys:
                m = re.search(rf"(?:^|,\s*|\s){re.escape(key)}=([^;\s,]+)", header_val)
                if m:
                    val = m.group(1).strip()
                    if val and val.lower() not in ("deleted", "none", "null"):
                        incoming[key] = val
        if not incoming:
            return False

        with self._cookie_persist_lock:
            # Reject delayed replies before changing any live cookie representation.
            if request != self._cookie_state():
                return False
            if request.generation is not None and None in request.generation:
                return False
            current_cookie = request.cookie
            ordered_keys: list[str] = []
            merged: dict[str, str] = {}
            for chunk in current_cookie.split(";"):
                chunk = chunk.strip()
                if not chunk or "=" not in chunk:
                    continue
                k, v = chunk.split("=", 1)
                k = k.strip()
                if k:
                    if k not in merged:
                        ordered_keys.append(k)
                    merged[k] = v.strip()
            changed = False
            for k, new_v in incoming.items():
                if merged.get(k) != new_v:
                    if k not in merged:
                        ordered_keys.append(k)
                    merged[k] = new_v
                    changed = True
            if not changed:
                return False
            updated_cookie = "; ".join(f"{k}={merged[k]}" for k in ordered_keys if merged.get(k))
            if request.generation is not None:
                now = time.monotonic()
                critical = any(
                    k.lower() in {"__puus", "sson", "cid", "seid", "uid", "kid", "bduss", "stoken", "refresh_token"}
                    for k in incoming
                )
                last = self._last_cookie_persist_mono
                if not critical and last is not None and now - last < min_persist_interval_sec:
                    return False
                # A different worker can rotate credentials without changing our local revision.
                from app.extensions.runtime.adapter_credential_store import persist_adapter_runtime_config

                account_id, epoch = request.generation
                before = dict(cookie=request.persisted_cookie, refresh_token=request.refresh_token,
                              access_token=request.access_token)
                try:
                    if not persist_adapter_runtime_config(
                        self.DRIVE_TYPE, request.name, {"cookie": updated_cookie}, expected_credentials=before,
                        account_id=account_id, expected_epoch=epoch,
                    ):
                        return False
                except Exception as exc:
                    logger.debug("[%s] rotating cookie persist skipped: %s", self.DRIVE_TYPE, exc)
                    return False
                self._persisted_cookie = updated_cookie
                self._last_cookie_persist_mono = now
            self._cookie_revision += 1
            self.cookie = updated_cookie
            if isinstance(getattr(self, "config", None), dict):
                self.config["cookie"] = updated_cookie
            if isinstance(getattr(self, "_cookies_dict", None), dict):
                self._cookies_dict.update(incoming)
            return request.generation is not None

    def _request_with_account_proxy(
        self,
        method: str,
        url: str,
        *,
        session: Any = None,
        proxy_url: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """API-4: 统一继承账号 proxy_url 的 HTTP 请求原语，消除临时请求绕过代理宿主机 IP 泄露。"""
        import requests

        proxies = self._build_proxy_dict(proxy_url)
        if session is not None:
            if proxies or getattr(session, "proxies", None):
                session.trust_env = False
            else:
                configure_drive_proxy(session, None)
            if proxies and not getattr(session, "proxies", None):
                kwargs.setdefault("proxies", proxies)
            return session.request(method, url, **kwargs)
        with requests.Session() as sess:
            configure_drive_proxy(sess, proxies)
            return sess.request(method, url, **kwargs)

    def _safe_json_dict(
        self,
        resp: Any,
        *,
        required_keys: Sequence[str] = (),
        context: str = "",
    ) -> dict[str, Any]:
        return safe_json_dict(
            resp,
            required_keys=required_keys,
            context=context or str(getattr(self, "DRIVE_TYPE", "") or ""),
        )

    @staticmethod
    def parse_remote_timestamp_ms(raw: Any, *, naive_tz: timezone | None = None) -> int:
        return parse_remote_timestamp_ms(raw, naive_tz=naive_tz)

    @staticmethod
    def parse_remote_timestamp_s(raw: Any, *, naive_tz: timezone | None = None) -> int:
        return parse_remote_timestamp_s(raw, naive_tz=naive_tz)

    @staticmethod
    def _collect_page_rows(raw_items: Sequence[Any], *, convert_item: pagination.Converter,
                           fid_getter: pagination.FidGetter, seen_fids: set[str],
                           merged: list[dict[str, Any]], max_items: int) -> tuple[int, int]:
        return pagination._collect_page_rows(raw_items, convert_item=convert_item, fid_getter=fid_getter,
                                             seen_fids=seen_fids, merged=merged, max_items=max_items)

    def _paginate_by_page(self, fetch_page: pagination.PageFetch, *, convert_item: pagination.Converter,
                          fid_getter: pagination.FidGetter = pagination.row_fid, page_size: int = 100,
                          start_page: int = 1, max_pages: int = 500, max_items: int = 0, strict: bool = True, drive_label: str = "",
                          on_after_page: Optional[Callable[[], None]] = None) -> list[dict[str, Any]]:
        if req := page_request(self):
            return req.numbered(fetch_page, convert_item, page_size, drive_label)
        return pagination._paginate_by_page(self, fetch_page, convert_item=convert_item, fid_getter=fid_getter, page_size=page_size,
                                            start_page=start_page, max_pages=max_pages, max_items=max_items, drive_label=drive_label, strict=strict, on_after_page=on_after_page)

    def _paginate_by_offset(self, fetch_page: pagination.PageFetch, *, convert_item: pagination.Converter,
                            fid_getter: pagination.FidGetter = pagination.row_fid, limit: int = 1000,
                            start_offset: int = 0, max_pages: int = 500, max_items: int = 0,
                            strict: bool = True, drive_label: str = "", page_info: dict | None = None) -> list[dict[str, Any]]:
        if req := page_request(self):
            return req.numbered(fetch_page, convert_item, limit, drive_label, offset=True)
        return pagination._paginate_by_offset(self, fetch_page, convert_item=convert_item, fid_getter=fid_getter, limit=limit,
                                              start_offset=start_offset, max_pages=max_pages, max_items=max_items,
                                              drive_label=drive_label, strict=strict, page_info=page_info)

    def _paginate_by_cursor(self, fetch_page: pagination.CursorFetch, *, convert_item: pagination.Converter,
                            fid_getter: pagination.FidGetter = pagination.row_fid, initial_cursor: str = "",
                            end_cursors: Sequence[str] = ("", "-1"), allow_repeat_cursor: bool = False,
                            max_pages: int = 1000, max_items: int = 0, strict: bool = True, drive_label: str = "") -> list[dict[str, Any]]:
        if req := page_request(self):
            return req.by_cursor(fetch_page, convert_item, initial_cursor, end_cursors, allow_repeat_cursor, drive_label)
        return pagination._paginate_by_cursor(self, fetch_page, convert_item=convert_item, fid_getter=fid_getter, initial_cursor=initial_cursor,
                                              end_cursors=end_cursors, allow_repeat_cursor=allow_repeat_cursor, max_pages=max_pages, max_items=max_items, drive_label=drive_label, strict=strict)

    def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        session: Any = None,
        attempts: int = 3,
        idempotent: bool = True,
        retry_on: tuple[int, ...] = (429, 500, 502, 503, 504),
        backoff: tuple[float, ...] = (0.6, 1.4),
        jitter: tuple[float, float] | None = None,
        throttle: bool = True,
        should_retry_response: Optional[Callable[[Any], bool]] = None,
        raise_on_retry_exhausted: bool = True,
        **kw,
    ) -> Any:
        """R2-148 / Batch A2 / P1-4 (M-30): 统一可重试 HTTP 请求入口（默认节流与 30s 超时、抖动指数退避、业务码重试）。"""
        import requests

        kw.setdefault("timeout", 30)

        if not idempotent:
            kw["allow_redirects"] = False
        max_attempts = max(1, int(attempts)) if idempotent else 1
        retry_codes = set(int(c) for c in retry_on)
        url_tail = str(url or "").split("?", 1)[0][-80:]
        eff_session = session if session is not None else getattr(self, "_session", None)
        caller = eff_session.request if eff_session is not None else requests.request

        def _compute_delay(attempt_num: int) -> float:
            if jitter is not None:
                lo, hi = float(jitter[0]), float(jitter[1])
                if hi < lo:
                    lo, hi = hi, lo
                return max(0.0, random.uniform(lo, hi) * (2 ** (attempt_num - 1)))
            if backoff:
                return max(0.0, float(backoff[min(attempt_num - 1, len(backoff) - 1)]))
            return 0.6 * attempt_num

        transient_errors = (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ContentDecodingError,
            requests.exceptions.ProxyError,
        )

        for attempt in range(1, max_attempts + 1):
            if throttle:
                self._throttle_request()
            try:
                from app.services.routing_v2.playback_errors import check_http_limit
                check_http_limit()
                count_detail_request(self.DRIVE_TYPE, url)
                resp = caller(method, url, **kw)
                check_http_limit(resp)
            except transient_errors as exc:
                if attempt < max_attempts:
                    delay = _compute_delay(attempt)
                    logger.warning(
                        "[%s] HTTP 网络异常重试 url_tail=%s status=%s attempt=%d/%d delay=%.2fs",
                        self.DRIVE_TYPE,
                        url_tail,
                        type(exc).__name__,
                        attempt,
                        max_attempts,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                raise

            status_code = getattr(resp, "status_code", None)
            if status_code in retry_codes:
                from app.extensions.runtime.drive_op import (
                    account_health_gatekeeper,
                    get_drive_pacer,
                    parse_retry_after,
                )

                resp_headers = getattr(resp, "headers", None) or {}
                retry_after_sec = parse_retry_after(resp_headers.get("Retry-After"))
                if status_code == 429:
                    get_drive_pacer(self._rate_limit_key).record_rate_limit(retry_after=retry_after_sec)
                    account_health_gatekeeper.record_rate_limit(
                        self._rate_limit_key,
                        cooldown_sec=retry_after_sec or 30.0,
                        reason=f"http_429:{url_tail}",
                    )
                if attempt < max_attempts:
                    delay = retry_after_sec if (retry_after_sec is not None and retry_after_sec <= 30.0) else _compute_delay(attempt)
                    logger.warning(
                        "[%s] HTTP 状态重试 url_tail=%s status=%s attempt=%d/%d delay=%.2fs retry_after=%s",
                        self.DRIVE_TYPE,
                        url_tail,
                        status_code,
                        attempt,
                        max_attempts,
                        delay,
                        retry_after_sec,
                    )
                    time.sleep(delay)
                    continue
                if raise_on_retry_exhausted and hasattr(resp, "raise_for_status"):
                    resp.raise_for_status()
                return resp

            if should_retry_response is not None and should_retry_response(resp):
                if attempt < max_attempts:
                    delay = _compute_delay(attempt)
                    logger.warning(
                        "[%s] HTTP 业务限流重试 url_tail=%s status=%s attempt=%d/%d delay=%.2fs",
                        self.DRIVE_TYPE,
                        url_tail,
                        status_code,
                        attempt,
                        max_attempts,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                return resp

            return resp
        raise RuntimeError(f"HTTP 请求重试耗尽 url_tail={url_tail}")

    @classmethod
    def supports_sign_in_capability(cls) -> bool:
        """动态检测子类是否覆写了 sign_in，作为前后端/调度层签到能力的唯一真实来源。"""
        return cls.sign_in is not BaseCloudDriveAdapter.sign_in

    @classmethod
    def get_config_meta(cls) -> dict[str, Any]:
        return {
            "drive_name": getattr(cls, "DRIVE_NAME", getattr(cls, "DRIVE_TYPE", "base")),
            "config_format": getattr(cls, "CONFIG_FORMAT", "raw"),
            "default_config": dict(getattr(cls, "default_config", {}) or {}),
            "config_fields": list(getattr(cls, "config_fields", []) or []),
            "supports_sign_in": cls.supports_sign_in_capability(),
            "sign_in_note": str(getattr(cls, "SIGN_IN_NOTE", "") or ""),
            "supports_soft_delete": bool(getattr(cls, "supports_soft_delete", True)),
            "supports_share_transfer": bool(getattr(cls, "supports_share_transfer", True)),
        }

    @classmethod
    def normalize_config(cls, config: dict[str, Any] | None) -> dict[str, Any]:
        result = dict(getattr(cls, "default_config", {}) or {})
        for key, value in (config or {}).items():
            result[key] = value
        return result

    _NON_CREDENTIAL_CONFIG_KEYS = {
        "lsdir_cache_path",
        "static_lsdir_cache_path",
        "strm_scan_path",
        "strm_output_subdir",
        "302_path",
        "302Path",
        "cas_root_dir",
        "family_id",
        "familyId",
        "scan_rps",
        "scan_concurrency",
        "proxy_url",
        "dl2_weight",
        "dl2_max_qps",
        "dl2_daily_redirect_limit",
        "account_group",
        "account_role",
        "master_account_id",
        "master_playback_policy",
        "offload_mode",
        "replica_cache_dir",
        "replica_quota_gb",
        "storage_space",
        "recycle_password",
        "default_transfer_dir",
        "default_library_root",
        "base_url",
        "mount_whitelist",
        "transport_mode",
        "link_ttl_sec",
        "always_proxy",
    }

    @classmethod
    def sanitize_cookie_header_pairs(
        cls,
        pairs: dict[str, Any],
        *,
        reserved_keys: set[str] | None = None,
    ) -> tuple[dict[str, str], str]:
        """R2-30 + R2-34: 过滤非 Cookie 配置键并保证 HTTP Cookie 头严格满足 latin-1 编码安全。"""
        from urllib.parse import quote

        skip = set(cls._NON_CREDENTIAL_CONFIG_KEYS) | set(reserved_keys or ())
        safe_dict: dict[str, str] = {}
        for raw_k, raw_v in (pairs or {}).items():
            k = str(raw_k or "").strip()
            if not k or k in skip:
                continue
            v = str(raw_v or "").strip()
            if not v:
                continue
            try:
                k.encode("latin-1")
            except UnicodeEncodeError:
                logger.warning("[%s] 跳过含非 ASCII 字符的 Cookie 键名: %r", cls.DRIVE_TYPE, k)
                continue
            try:
                v.encode("latin-1")
                safe_v = v
            except UnicodeEncodeError:
                logger.warning("[%s] Cookie 键 %s 含非 ASCII 字符，已自动 URL 编码防 latin-1 崩溃", cls.DRIVE_TYPE, k)
                safe_v = quote(v, safe="!$&'()*+,-./:;=?@_~")
            safe_dict[k] = safe_v
        header = "; ".join(f"{k}={v}" for k, v in safe_dict.items())
        header = header.encode("latin-1", "ignore").decode("latin-1")
        return safe_dict, header
    _ALT_CREDENTIAL_KEYS = (
        "refresh_token",
        "access_token",
        "query_token",
        "token",
        "ssoncookie",
        "cookiejar",
        "password",
    )

    @classmethod
    def _parse_kv_pairs(cls, raw: str) -> dict[str, str]:
        parsed: dict[str, str] = {}
        for chunk in raw.split(";"):
            chunk = chunk.strip()
            if not chunk or "=" not in chunk:
                continue
            key, value = chunk.split("=", 1)
            parsed[key.strip()] = value.strip()
        return parsed

    @classmethod
    def _looks_like_alt_kv_cookie(cls, raw_cookie: str, config: dict[str, Any], primary_key: str) -> bool:
        first_chunk = raw_cookie.split(";", 1)[0].strip()
        if "=" not in first_chunk:
            return False
        first_key = first_chunk.split("=", 1)[0].strip()
        if not first_key or first_key == primary_key:
            return False
        return first_key in config or first_key in cls._ALT_CREDENTIAL_KEYS

    @classmethod
    def deserialize_cookie(cls, cookie: str | None) -> dict[str, Any]:
        config = cls.normalize_config(None)
        raw_cookie = str(cookie or "").strip()
        if not raw_cookie:
            return config
        primary_key = cls.primary_config_key()
        if getattr(cls, "CONFIG_FORMAT", "raw") == "kv" or cls._looks_like_alt_kv_cookie(raw_cookie, config, primary_key):
            parsed = cls._parse_kv_pairs(raw_cookie)
            for key, default_value in config.items():
                if key not in parsed:
                    continue
                if isinstance(default_value, bool):
                    config[key] = str(parsed[key]).strip().lower() in ("1", "true", "yes", "on")
                elif isinstance(default_value, int) and not isinstance(default_value, bool):
                    try:
                        config[key] = int(parsed[key])
                    except ValueError:
                        config[key] = parsed[key]
                else:
                    config[key] = parsed[key]
            for key, value in parsed.items():
                if key not in config:
                    config[key] = value
            return config
        config[primary_key] = raw_cookie
        return config

    @classmethod
    def resolve_runtime_config(
        cls,
        *,
        config: dict[str, Any] | None = None,
        cookie: str | None = None,
    ) -> dict[str, Any]:
        if config is not None:
            return cls.normalize_config(config)
        return cls.deserialize_cookie(cookie)

    @classmethod
    def _has_alt_credentials(cls, payload: dict[str, Any], primary_key: str) -> bool:
        secret_keys = {
            str(f.get("key") or "")
            for f in (getattr(cls, "config_fields", []) or [])
            if f.get("secret") and str(f.get("key") or "") not in cls._NON_CREDENTIAL_CONFIG_KEYS
        }
        candidate_keys = (set(cls._ALT_CREDENTIAL_KEYS) | secret_keys) - {primary_key}
        return any(cls.keep_value(payload.get(key)) for key in candidate_keys if key in payload)

    @classmethod
    def serialize_config(cls, config: dict[str, Any] | None) -> str:
        payload = cls.normalize_config(config)
        if getattr(cls, "CONFIG_FORMAT", "raw") == "kv":
            parts: list[str] = []
            for key, value in payload.items():
                if key in cls._NON_CREDENTIAL_CONFIG_KEYS:
                    continue
                if not cls.keep_value(value):
                    continue
                parts.append(f"{key}={str(value).strip() if not isinstance(value, bool) else str(value)}")
            return ";".join(parts)
        primary_key = cls.primary_config_key()
        primary_value = str(payload.get(primary_key, "") or "").strip()
        if primary_value:
            return primary_value
        # raw 模式主键为空（如夸克/UC TV 扫码仅返回 refresh_token/device_id/query_token）时，
        # 若其它凭据字段非空，则回退为 kv 序列化，避免误判为空配置；空对象仍返回 "" 触发 400 校验。
        if cls._has_alt_credentials(payload, primary_key):
            parts = []
            for key, value in payload.items():
                if key == primary_key or key in cls._NON_CREDENTIAL_CONFIG_KEYS:
                    continue
                if not cls.keep_value(value):
                    continue
                parts.append(f"{key}={str(value).strip() if not isinstance(value, bool) else str(value)}")
            return ";".join(parts)
        return ""

    @classmethod
    def primary_config_key(cls) -> str:
        fields = getattr(cls, "config_fields", []) or []
        if fields and fields[0].get("key"):
            return str(fields[0]["key"])
        defaults = getattr(cls, "default_config", {}) or {}
        if defaults:
            return next(iter(defaults.keys()))
        return "cookie"

    @staticmethod
    def keep_value(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and not isinstance(value, bool):
            return True
        return str(value or "").strip() != ""

    # ── F-067: 磁力/离线下载阶段二统一抽象（支持离线的驱动覆写） ──

    def submit_offline(self, urls: list[str], *, save_dir: str = "/离线下载") -> dict[str, Any]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持离线下载提交")

    def query_offline(self, task_id: str) -> dict[str, Any]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持离线任务状态查询")

    def list_offline(self) -> list[dict[str, Any]]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持离线任务列表")

    # ── F-078: 网盘回收站列表与还原抽象（支持回收站的驱动覆写） ──

    def recycle_list(self, page: int = 1, size: int = 30) -> list[dict[str, Any]]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持查询回收站列表")

    def recycle_restore(self, record_list: list[str]) -> dict[str, Any]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持从回收站还原文件")

    @abstractmethod
    def init(self) -> Any:
        """
        初始化账户，验证 cookie 有效性
        Returns:
            成功返回账户信息 dict，失败返回 False
        """
        pass

    @abstractmethod
    def get_stoken(self, pwd_id: str, passcode: str = "") -> Dict:
        """
        获取分享令牌，验证资源有效性
        Args:
            pwd_id: 分享ID
            passcode: 提取码
        Returns:
            响应字典，包含 status, data, message 等字段
        """
        pass

    @abstractmethod
    def get_detail(
        self,
        pwd_id: str,
        stoken: str,
        pdir_fid: str,
        _fetch_share: int = 0,
        fetch_share_full_path: int = 0,
    ) -> Dict:
        """
        获取分享文件详情列表
        Args:
            pwd_id: 分享ID
            stoken: 分享令牌
            pdir_fid: 父目录ID
            _fetch_share: 是否获取分享信息
            fetch_share_full_path: 是否获取完整路径
        Returns:
            响应字典，包含 code, data.list 等字段
        """
        pass

    @abstractmethod
    def ls_dir(self, pdir_fid: str, max_items: int = 0, **kwargs) -> Dict:
        """
        列出目录内容
        Args:
            pdir_fid: 目录ID
            max_items: 最大返回条目数，0 表示不限制（全量加载）
        Returns:
            响应字典，包含 code, data.list 等字段
        """
        pass

    @abstractmethod
    def save_file(
        self,
        fid_list: List[str],
        fid_token_list: List[str],
        to_pdir_fid: str,
        pwd_id: str,
        stoken: str,
    ) -> Dict:
        """
        转存文件到指定目录
        Args:
            fid_list: 文件ID列表
            fid_token_list: 文件token列表
            to_pdir_fid: 目标目录ID
            pwd_id: 分享ID
            stoken: 分享令牌
        Returns:
            响应字典，包含 code, data.task_id 等字段
        """
        pass

    @abstractmethod
    def query_task(self, task_id: str) -> Dict:
        """
        查询转存任务状态
        Args:
            task_id: 任务ID
        Returns:
            响应字典，包含任务状态信息
        """
        pass

    @abstractmethod
    def mkdir(self, dir_path: str) -> Dict:
        """
        创建目录
        Args:
            dir_path: 目录路径
        Returns:
            响应字典，包含 code, data.fid 等字段
        """
        pass

    @abstractmethod
    def rename(self, fid: str, file_name: str) -> Dict:
        """
        重命名文件
        Args:
            fid: 文件ID
            file_name: 新文件名
        Returns:
            响应字典
        """
        pass

    @abstractmethod
    def delete(self, filelist: List[str]) -> Dict:
        """
        删除文件
        Args:
            filelist: 文件ID列表
        Returns:
            响应字典
        """
        pass

    @abstractmethod
    def get_fids(self, file_paths: List[str]) -> List[Dict]:
        """
        根据路径获取文件ID
        Args:
            file_paths: 文件路径列表
        Returns:
            包含 file_path 和 fid 的字典列表
        """
        pass

    @abstractmethod
    def extract_url(self, url: str) -> Tuple[Optional[str], str, Any, List]:
        """
        解析分享链接
        Args:
            url: 分享链接
        Returns:
            (pwd_id, passcode, pdir_fid, paths) 元组
        """
        pass

    def unarchive(self, fid: str, to_pdir_fid: str) -> Dict:
        """
        云解压文件（可选实现）
        Args:
            fid: 压缩包文件ID
            to_pdir_fid: 解压到的目录ID
        Returns:
            响应字典，包含 code, data.task_id 等字段
        """
        return {"code": 0, "message": "success", "data": {"task_id": ""}}

    def move_files(self, fids: List[str], to_pdir_fid: str) -> Dict:
        """
        批量移动文件（R2-128: 子类需显式实现并置 supports_move = True；未实现默认抛 NotImplementedError，不再伪造成功）。
        Args:
            fids: 文件ID列表
            to_pdir_fid: 目标目录ID
        Returns:
            响应字典
        """
        raise NotImplementedError(f"{self.DRIVE_NAME or self.DRIVE_TYPE or type(self).__name__} 不支持 move_files，请改用转存直落")

    def get_account_info(self) -> Any:
        """获取账户信息（可选实现）"""
        return False

    def get_account_config(self) -> Dict[str, Any]:
        """获取账号配置/概览信息（用于管理页展示）"""
        return {
            "drive_type": self.DRIVE_TYPE,
            "drive_name": self.DRIVE_NAME,
            "nickname": self.nickname or "",
            "username": "",
            "used_space": None,
            "total_space": None,
            "raw": None,
        }

    def sign_in(self) -> Dict[str, Any]:
        return {"supported": False, "message": "not supported"}

    def export_runtime_config(self) -> dict[str, Any]:
        return self.deserialize_cookie(self.cookie)

    def update_savepath_fid(self, tasklist: List[Dict]) -> bool:
        """
        更新保存路径的 fid 映射
        Args:
            tasklist: 任务列表
        Returns:
            是否成功
        """
        # 通用实现，子类可重写
        import re
        from datetime import datetime

        dir_paths = [
            re.sub(r"/{2,}", "/", f"/{item['savepath']}")
            for item in tasklist
            if not item.get("enddate")
            or (
                datetime.now().date()
                <= datetime.strptime(item["enddate"], "%Y-%m-%d").date()
            )
        ]
        if not dir_paths:
            return False

        dir_paths_exist_arr = self.get_fids(dir_paths)
        dir_paths_exist = [item["file_path"] for item in dir_paths_exist_arr]

        # 创建不存在的目录
        dir_paths_unexist = list(set(dir_paths) - set(dir_paths_exist) - set(["/"]))
        for dir_path in dir_paths_unexist:
            mkdir_return = self.mkdir(dir_path)
            if mkdir_return.get("code") == 0:
                new_dir = mkdir_return["data"]
                dir_paths_exist_arr.append(
                    {"file_path": dir_path, "fid": new_dir["fid"]}
                )
                logger.info("创建文件夹：%s", dir_path)
            else:
                logger.warning("创建文件夹：%s 失败, %s", dir_path, mkdir_return.get("message", "未知错误"))

        # 储存目标目录的fid
        for dir_path in dir_paths_exist_arr:
            self.savepath_fid[dir_path["file_path"]] = dir_path["fid"]

        return True

    @staticmethod
    def _extract_dir_item_fid(item: dict[str, Any]) -> str:
        if not isinstance(item, dict):
            return ""
        for key in ("fid", "file_id", "id", "fileId", "fs_id"):
            value = str(item.get(key) or "").strip()
            if value:
                return value
        return ""

    @staticmethod
    def _extract_dir_item_name(item: dict[str, Any]) -> str:
        if not isinstance(item, dict):
            return ""
        for key in ("file_name", "name", "server_filename", "fileName", "title"):
            value = str(item.get(key) or "").strip()
            if value:
                return value
        return ""

    def ls_dir_page(self, pdir_fid: str, cursor: str | None = None, *, page_size: int | None = None) -> ListingPage:
        """只拉取一页。续扫时请原样传回 next_cursor。"""
        from .listing_page import fetch_listing_page
        return fetch_listing_page(self, pdir_fid, cursor, page_size=page_size)

    def list_directory_page(self, directory, cursor=None, limit=None, context=None) -> ListingPage:
        return self.ls_dir_page(directory, cursor, page_size=limit)

    def snapshot_dest_dir_items(self, pdir_fid: str, *, max_items: int = 1000) -> dict[str, str] | None:
        from ._parts_a1b.ownership import snapshot
        try:
            return snapshot(self, pdir_fid, max_items)
        except Exception as exc:
            logger.warning("无法获取完整的转存目录清单（%s）", type(exc).__name__)
            return None

    def align_saved_fids_from_dir(
        self,
        pdir_fid: str,
        file_names: List[str] | None,
        *,
        before_items: dict[str, str] | None = None,
        max_items: int = 1000,
        timeout_seconds: float = 0.0,
        interval_seconds: float = 1.0,
        accept_partial_best: bool = True,
    ) -> list[str]:
        from ._parts_a1b.ownership import align
        return align(self, pdir_fid, file_names, before_items, max_items,
                     timeout_seconds, interval_seconds, accept_partial_best)

    def create_share(
        self,
        fids: List[str],
        *,
        expire_days: int = 1,
        password: str = "",
    ) -> Dict[str, Any]:
        """创建短效加密临时分享（供多账号子号 JIT / 分批镜像转存，子类按需实现）。"""
        raise NotImplementedError(f"{self.DRIVE_TYPE} 不支持创建临时分享")

    def delete_share(self, share_id: str) -> Dict[str, Any]:
        """撤销已创建的临时分享（子类按需实现）。"""
        raise NotImplementedError(f"{self.DRIVE_TYPE} 不支持撤销临时分享")
