"""v2.46.1: 网盘统一运行时中间件层（对标 OpenList internal/op + rclone lib/pacer + QMediaSync 风控护盾）。

核心职责（零业务层反向依赖，纯 extensions/runtime 基础设施）：
1. 结构化错误分类器（Auth / RateLimit / RiskControl / NotFound / Transient）与 HTTP Retry-After 解析；
2. 非阻塞优先级 AIMD Pacer（锁外 sleep，302 播放高优抢占后台扫盘，杜绝锁内 sleep 卡死播放）；
3. 账号级全局风控熔断器（AccountHealthGatekeeper）：任一入口触发限流/115 `**` 风控，全局协同冷静；
4. 通用 SingleFlight 请求合并（防并发 ls_dir / resolve 缓存击穿）；
5. Emby/Jellyfin `ffprobe` 扫库风暴护盾（仅限流无头探测 UA，真人播放器零阻拦）；
6. 适配器 requests.Session 连接池加固工具。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
import logging
import random
import threading
import time
from typing import Any, Callable, Iterator, TypeVar

from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)

T = TypeVar("T")

PRIORITY_PLAYBACK = 0
PRIORITY_INTERACTIVE = 1
PRIORITY_BACKGROUND = 2

_tls = threading.local()


class DriveErrorKind(str, Enum):
    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    RISK_CONTROL = "risk_control"
    NOT_FOUND = "not_found"
    TRANSIENT = "transient"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ClassifiedDriveError:
    kind: DriveErrorKind
    message: str
    status_code: int | None = None
    retry_after: float | None = None
    retryable: bool = False


_AUTH_TOKENS = (
    "401",
    "unauthorized",
    "cookie失效",
    "cookie 失效",
    "cookie已失效",
    "登录失效",
    "登录已失效",
    "未登录",
    "token expired",
    "invalid token",
    "invalid_token",
    "请重新登录",
    "account_unavailable",
)

_RISK_TOKENS = (
    "风控",
    "验证码",
    "captcha",
    "code=40501",
    "errno=40501",
    "账号异常",
    "安全验证",
    "risk_control",
)

_RATE_LIMIT_TOKENS = (
    "429",
    "too many requests",
    "rate limit",
    "ratelimit",
    "exceedmaxconcurrency",
    "paramflowexception",
    "frequency",
    "频繁",
    "限流",
    "请求过于频繁",
    "稍后再试",
    "请稍候",
    "code=99",
    "errno=99",
    "code=31000",
)

_NOT_FOUND_TOKENS = (
    "404",
    "not found",
    "不存在",
    "已删除",
    "file_not_found",
    "folder_not_found",
)

_TRANSIENT_TOKENS = (
    "timeout",
    "timed out",
    "connection",
    "reset by peer",
    "temporarily",
    "busy",
    "502",
    "503",
    "504",
    "eof occurred",
    "broken pipe",
    "remote disconnected",
)


def parse_retry_after(raw_value: Any, *, max_seconds: float = 300.0) -> float | None:
    """解析 HTTP Retry-After 响应头（支持秒数与 HTTP-date 格式）。"""
    if raw_value is None:
        return None
    text = str(raw_value).strip()
    if not text:
        return None
    try:
        sec = float(text)
        if sec > 0:
            return min(max_seconds, sec)
        return None
    except ValueError as exc:
        logger.debug("parse_retry_after float fallback text=%r err=%s", text[:40], exc)
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        if delta > 0:
            return min(max_seconds, delta)
    except (TypeError, ValueError, OverflowError) as exc:
        logger.debug("parse_retry_after http-date skipped text=%r err=%s", text[:40], exc)
        return None
    return None


def is_115_risk_dir_name(name: str | None) -> bool:
    """识别 115 风控目录名（如 `**` 或被 115 打星锁定的目录名）。"""
    cleaned = str(name or "").strip()
    if not cleaned:
        return False
    if cleaned == "**" or (len(cleaned) >= 2 and set(cleaned) == {"*"}):
        return True
    return False


def classify_drive_error(
    exc_or_msg: Any,
    *,
    status_code: int | None = None,
    retry_after: Any = None,
    drive_type: str = "",
) -> ClassifiedDriveError:
    """统一将异常、HTTP 状态或适配器错误文本归一化为结构化 DriveError。"""
    _ = drive_type
    msg = str(exc_or_msg or "").strip()
    lower = msg.lower()
    parsed_ra = parse_retry_after(retry_after)
    code = int(status_code) if status_code is not None else None

    if code == 401 or any(tok in lower for tok in _AUTH_TOKENS):
        return ClassifiedDriveError(DriveErrorKind.AUTH, msg, status_code=code, retryable=False)
    if any(tok in lower for tok in _RISK_TOKENS):
        return ClassifiedDriveError(
            DriveErrorKind.RISK_CONTROL,
            msg,
            status_code=code,
            retry_after=parsed_ra or 120.0,
            retryable=False,
        )
    if code == 429 or any(tok in lower for tok in _RATE_LIMIT_TOKENS):
        return ClassifiedDriveError(
            DriveErrorKind.RATE_LIMIT,
            msg,
            status_code=code,
            retry_after=parsed_ra,
            retryable=True,
        )
    if code == 404 or any(tok in lower for tok in _NOT_FOUND_TOKENS):
        return ClassifiedDriveError(DriveErrorKind.NOT_FOUND, msg, status_code=code, retryable=False)
    if code in (500, 502, 503, 504) or any(tok in lower for tok in _TRANSIENT_TOKENS):
        return ClassifiedDriveError(
            DriveErrorKind.TRANSIENT,
            msg,
            status_code=code,
            retry_after=parsed_ra,
            retryable=True,
        )
    return ClassifiedDriveError(DriveErrorKind.UNKNOWN, msg, status_code=code, retryable=False)


# ----------------------------------------------------------------
#  线程局部上下文（优先级车道 + 扫盘统一接管限流防双睡）
# ----------------------------------------------------------------


def get_current_drive_priority() -> int:
    return int(getattr(_tls, "priority", PRIORITY_INTERACTIVE))


def is_adapter_throttle_bypassed() -> bool:
    return bool(getattr(_tls, "bypass_adapter_throttle", False))


@contextmanager
def drive_op_priority(priority: int = PRIORITY_INTERACTIVE) -> Iterator[None]:
    prev = getattr(_tls, "priority", PRIORITY_INTERACTIVE)
    _tls.priority = int(priority)
    try:
        yield
    finally:
        _tls.priority = prev


@contextmanager
def bypass_adapter_throttle() -> Iterator[None]:
    """供扫盘引擎独立令牌桶接管限流时使用，避免与适配器内层 _throttle_request 叠睡。"""
    prev = bool(getattr(_tls, "bypass_adapter_throttle", False))
    _tls.bypass_adapter_throttle = True
    try:
        yield
    finally:
        _tls.bypass_adapter_throttle = prev


# ----------------------------------------------------------------
#  非阻塞优先级 AIMD Pacer（锁内仅预约时间槽，锁外 sleep）
# ----------------------------------------------------------------


class PriorityDrivePacer:
    """对标 rclone lib/pacer 的单账号自适应限流器：

    - 锁内只做 O(1) 时间槽预约，**绝不持锁 sleep**；
    - 高优车道（302 播放）使用轻量化间隔且直接插队，不被后台扫盘阻塞；
    - 后台车道支持 AIMD（连续成功缓慢回升，遇限流折半降速并遵循 Retry-After）。
    """

    def __init__(
        self,
        *,
        base_rps: float = 1.0,
        min_rps: float = 0.1,
        max_rps: float = 4.0,
        jitter_ratio: float = 0.15,
    ) -> None:
        self._lock = threading.Lock()
        self.base_rps = max(0.05, float(base_rps))
        self.min_rps = max(0.03, min(float(min_rps), self.base_rps))
        self.max_rps = max(self.base_rps, float(max_rps))
        self.current_rps = self.base_rps
        self.jitter_ratio = max(0.0, min(0.4, float(jitter_ratio)))
        self._next_bg_slot = 0.0
        self._next_hi_slot = 0.0
        self._cooldown_until = 0.0
        self._consecutive_ok = 0

    def update_target_rps(self, *, base_rps: float, max_rps: float | None = None) -> None:
        with self._lock:
            self.base_rps = max(0.05, float(base_rps))
            if max_rps is not None:
                self.max_rps = max(self.base_rps, float(max_rps))
            else:
                self.max_rps = max(self.max_rps, self.base_rps)
            if self.current_rps > self.max_rps:
                self.current_rps = self.max_rps

    def acquire(
        self,
        *,
        priority: int = PRIORITY_BACKGROUND,
        cancel_event: threading.Event | None = None,
        min_interval_override: float | None = None,
    ) -> bool:
        """预约令牌槽并在锁外等待；若被 cancel_event 中断则返回 False。"""
        with self._lock:
            now = time.monotonic()
            if priority == PRIORITY_PLAYBACK:
                # v2.54.0: 播放高优车道保底防瞬时毫秒尖峰，同时尊重活跃 429 冷却（封顶 2s 防长堵，配合路由器切备号）
                gap = max(0.05, min(0.25, float(min_interval_override or 0.08)))
                cool_floor = min(self._cooldown_until, now + 2.0) if self._cooldown_until > now else now
                target = max(now, self._next_hi_slot, cool_floor)
                self._next_hi_slot = target + gap
                # 同时将后台下一槽位轻微延后，给播放让道
                if self._next_bg_slot < target + gap:
                    self._next_bg_slot = target + gap
            else:
                eff_rps = max(self.min_rps, self.current_rps)
                base_iv = float(min_interval_override) if min_interval_override is not None else (1.0 / eff_rps)
                if self.jitter_ratio > 0:
                    iv = base_iv * random.uniform(1.0 - self.jitter_ratio, 1.0 + self.jitter_ratio)
                else:
                    iv = base_iv
                floor_t = max(now, self._next_bg_slot, self._cooldown_until)
                target = floor_t
                self._next_bg_slot = target + iv

        # 锁外睡眠，彻底消除持锁阻塞
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return False
            remaining = target - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(0.2, remaining))

    def record_success(self) -> float:
        with self._lock:
            self._consecutive_ok += 1
            if self._consecutive_ok >= 10 and self.current_rps < self.base_rps:
                self._consecutive_ok = 0
                self.current_rps = min(self.base_rps, round(self.current_rps * 1.15, 4))
            return self.current_rps

    def record_rate_limit(self, *, retry_after: float | None = None, cooldown_floor: float = 5.0) -> float:
        with self._lock:
            self._consecutive_ok = 0
            self.current_rps = max(self.min_rps, round(self.current_rps * 0.5, 4))
            wait_sec = max(float(cooldown_floor), float(retry_after or 0.0))
            wait_sec = min(300.0, wait_sec)
            now = time.monotonic()
            self._cooldown_until = max(self._cooldown_until, now + wait_sec)
            return self.current_rps

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            return {
                "base_rps": round(self.base_rps, 3),
                "current_rps": round(self.current_rps, 3),
                "cooldown_remaining_sec": round(max(0.0, self._cooldown_until - now), 2),
            }


_PACER_LOCK = threading.Lock()
_PACERS: dict[str, PriorityDrivePacer] = {}


def get_drive_pacer(
    key: str,
    *,
    base_rps: float = 1.0,
    min_rps: float = 0.1,
    max_rps: float = 4.0,
    jitter_ratio: float = 0.15,
) -> PriorityDrivePacer:
    norm = str(key or "default").strip() or "default"
    with _PACER_LOCK:
        pacer = _PACERS.get(norm)
        if pacer is None:
            pacer = PriorityDrivePacer(
                base_rps=base_rps,
                min_rps=min_rps,
                max_rps=max_rps,
                jitter_ratio=jitter_ratio,
            )
            _PACERS[norm] = pacer
        return pacer


def reset_drive_pacers() -> None:
    with _PACER_LOCK:
        _PACERS.clear()


# ----------------------------------------------------------------
#  账号级全局风控熔断门神（AccountHealthGatekeeper）
# ----------------------------------------------------------------


@dataclass
class _AccountHealthState:
    cooldown_until: float = 0.0
    state: str = "healthy"  # healthy | rate_limited | risk_control
    last_reason: str = ""
    rate_limit_hits: int = 0
    risk_hits: int = 0
    updated_at: float = 0.0


class AccountHealthGatekeeper:
    """全进程共享账号风控熔断器：任一模块触发限流/风控，协同冷却后台任务防连环封号。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[str, _AccountHealthState] = {}

    def record_rate_limit(self, account_key: str, *, cooldown_sec: float = 30.0, reason: str = "") -> None:
        key = str(account_key or "").strip()
        if not key:
            return
        now = time.monotonic()
        wait = max(3.0, min(300.0, float(cooldown_sec or 30.0)))
        with self._lock:
            st = self._states.setdefault(key, _AccountHealthState())
            st.rate_limit_hits += 1
            st.state = "risk_control" if st.state == "risk_control" and st.cooldown_until > now else "rate_limited"
            st.cooldown_until = max(st.cooldown_until, now + wait)
            st.last_reason = str(reason or "rate_limited")[:200]
            st.updated_at = now

    def record_risk_control(self, account_key: str, *, cooldown_sec: float = 180.0, reason: str = "") -> None:
        key = str(account_key or "").strip()
        if not key:
            return
        now = time.monotonic()
        wait = max(30.0, min(600.0, float(cooldown_sec or 180.0)))
        with self._lock:
            st = self._states.setdefault(key, _AccountHealthState())
            st.risk_hits += 1
            st.state = "risk_control"
            st.cooldown_until = max(st.cooldown_until, now + wait)
            st.last_reason = str(reason or "risk_control")[:200]
            st.updated_at = now

    def record_success(self, account_key: str) -> None:
        key = str(account_key or "").strip()
        if not key:
            return
        now = time.monotonic()
        with self._lock:
            st = self._states.get(key)
            if st is not None and st.cooldown_until <= now:
                st.state = "healthy"
                st.updated_at = now

    def get_cooldown_remaining(self, account_key: str) -> float:
        key = str(account_key or "").strip()
        if not key:
            return 0.0
        now = time.monotonic()
        with self._lock:
            st = self._states.get(key)
            if st is None:
                return 0.0
            rem = st.cooldown_until - now
            if rem <= 0:
                if st.state != "healthy":
                    st.state = "healthy"
                return 0.0
            return rem

    def snapshot(self) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            for k, st in self._states.items():
                rem = max(0.0, st.cooldown_until - now)
                out[k] = {
                    "state": st.state if rem > 0 else "healthy",
                    "cooldown_remaining_sec": round(rem, 2),
                    "rate_limit_hits": st.rate_limit_hits,
                    "risk_hits": st.risk_hits,
                    "last_reason": st.last_reason,
                }
        return out

    def reset(self) -> None:
        with self._lock:
            self._states.clear()


account_health_gatekeeper = AccountHealthGatekeeper()


# ----------------------------------------------------------------
#  通用 SingleFlight 请求合并（对标 OpenList pkg/singleflight）
# ----------------------------------------------------------------


class _FlightSlot:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.exc: BaseException | None = None


class DriveSingleFlight:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[str, _FlightSlot] = {}

    def do(self, key: str, fn: Callable[[], T]) -> T:
        norm = str(key or "")
        with self._lock:
            existing = self._inflight.get(norm)
            if existing is None:
                slot = _FlightSlot()
                self._inflight[norm] = slot
                leader = True
            else:
                slot = existing
                leader = False
        if not leader:
            slot.event.wait()
            if slot.exc is not None:
                raise slot.exc
            return slot.result
        try:
            res = fn()
            slot.result = res
            return res
        except BaseException as exc:
            slot.exc = exc
            raise
        finally:
            with self._lock:
                self._inflight.pop(norm, None)
            slot.event.set()


drive_single_flight = DriveSingleFlight()


# ----------------------------------------------------------------
#  Emby / Jellyfin ffprobe 扫库风暴护盾
# ----------------------------------------------------------------

_PROBE_UA_MARKERS = (
    "lavf/",
    "ffprobe",
    "ffmpeg",
    "mediainfo",
    "embyserver",
    "jellyfin-server",
)
_INTERACTIVE_PLAYER_MARKERS = (
    "infuse",
    "vidhub",
    "senplayer",
    "fileball",
    "potplayer",
    "mpv",
    "kodi",
    "vlc",
    "mozilla/",
    "cfnetwork",
    "exoplayer",
    "ijkplayer",
    "nplayer",
)


def is_media_scanner_probe_ua(user_agent: str | None) -> bool:
    """判断 UA 是否属于 Emby/Jellyfin 后台 ffprobe 扫库探测（真人播放器返回 False 零阻拦）。"""
    ua = str(user_agent or "").strip().lower()
    if not ua:
        return False
    if any(tok in ua for tok in _INTERACTIVE_PLAYER_MARKERS):
        return False
    return any(tok in ua for tok in _PROBE_UA_MARKERS)


class PlaybackProbeShield:
    """针对 Emby/Jellyfin 扫库 ffprobe 的单账号温和限流护盾，防 5 万 STRM 扫库打爆 115。"""

    def __init__(self, *, max_concurrent_per_drive: int = 2, probe_rps: float = 1.5) -> None:
        self._lock = threading.Lock()
        self._sems: dict[str, threading.Semaphore] = {}
        self._max_conc = max(1, int(max_concurrent_per_drive))
        self._probe_rps = max(0.2, float(probe_rps))
        self._throttled_count = 0

    def is_probe_ua(self, user_agent: str | None) -> bool:
        """委托模块级探针 UA 识别函数，兼容实例级调用。"""
        return is_media_scanner_probe_ua(user_agent)

    @contextmanager
    def guard_if_probe(self, *, drive_key: str, user_agent: str | None) -> Iterator[bool]:
        if not is_media_scanner_probe_ua(user_agent):
            yield False
            return
        key = f"probe:{str(drive_key or 'default').strip().lower()}"
        with self._lock:
            sem = self._sems.get(key)
            if sem is None:
                sem = threading.Semaphore(self._max_conc)
                self._sems[key] = sem
            self._throttled_count += 1
        pacer = get_drive_pacer(key, base_rps=self._probe_rps, min_rps=0.2, max_rps=3.0, jitter_ratio=0.1)
        sem.acquire()
        try:
            pacer.acquire(priority=PRIORITY_BACKGROUND)
            yield True
        finally:
            sem.release()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "throttled_probe_requests": self._throttled_count,
                "max_concurrent_per_drive": self._max_conc,
                "probe_rps": self._probe_rps,
            }


playback_probe_shield = PlaybackProbeShield()


def configure_session_pool(session: Any, *, pool_connections: int = 16, pool_maxsize: int = 32) -> None:
    """为适配器 requests.Session 挂载高并发安全连接池（替代默认 pool_maxsize=10）。"""
    if session is None or not hasattr(session, "mount"):
        return
    adapter = HTTPAdapter(pool_connections=int(pool_connections), pool_maxsize=int(pool_maxsize))
    session.mount("https://", adapter)
    session.mount("http://", adapter)
