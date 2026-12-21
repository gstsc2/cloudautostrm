"""Item 22 (P2): 统一出网探测、并发治理、Cross-Module Single-Flight 与源级熔断冷却器。

职责：
1. 有界全局探测线程池（max_workers=8）+ 分域并发信号量（tmdb=4, search_provider=4, magnet_rss=2, share_preview=4）；
2. 跨模块 Single-Flight 请求合并（(domain, source_key, request_key)），相同在途查询只发 1 次上游请求；
3. 源级状态机熔断器（closed / open / half_open）：
   - 连续 3 次超时/5xx/网络失败触发冷却熔断（公共源默认 180s，自建源 cloudsaver/pansou/tg_user 默认 60s，上限 300s）；
   - HTTP 429 (Retry-After) 与 Telegram FloodWait(seconds=...) 立即熔断冷却 [10s, 600s]；
   - 熔断窗口内 < 5ms 快速跳过（抛出 CircuitOpenError），支持 force_half_open=True 手动试探恢复；
4. 向 /api/diagnostics/status -> outbound_probes 与 /api/resource-search/health 暴露统一遥测指标。
"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, CancelledError, Future, ThreadPoolExecutor, wait as futures_wait
from dataclasses import dataclass
import logging
import math
import threading
import time
from typing import Any, Callable, Sequence, TypeVar

from app.core.net_safety import humanize_adapter_error, scrub_sensitive_text

logger = logging.getLogger(__name__)

T = TypeVar("T")

DEFAULT_MAX_WORKERS = 8
DEFAULT_DOMAIN_LIMITS: dict[str, int] = {
    "tmdb": 4,
    "search_provider": 4,
    "search_health": 4,
    "magnet_rss": 2,
    "share_preview": 4,
}
SELF_HOSTED_SOURCE_KEYS: frozenset[str] = frozenset({"cloudsaver", "pansou", "tg_user"})
DEFAULT_PUBLIC_COOLDOWN_SECONDS = 180.0
DEFAULT_SELF_HOSTED_COOLDOWN_SECONDS = 60.0
MAX_FAILURE_COOLDOWN_SECONDS = 300.0
MIN_RETRY_AFTER_SECONDS = 10.0
MAX_RETRY_AFTER_SECONDS = 600.0
DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 60.0

_flight_local = threading.local()


def current_flight_cancel_event() -> threading.Event | None:
    """返回当前出网飞行任务绑定的共享取消事件（Single-Flight 场景下与单个短命调用方解耦）。"""
    ev = getattr(_flight_local, "cancel_event", None)
    return ev if isinstance(ev, threading.Event) else None


class OutboundBusyError(TimeoutError):
    """本机并发槽位或单飞等待超时（非上游故障，不记入熔断器，也不洗白熔断状态）。"""


class NeutralProbeError(RuntimeError):
    """非上游故障/非熔断结果（如本机预算耗尽、配置缺失、认证失败、探活 401/403）：
    不记入熔断失败，但也严禁调用 record_success 洗白既有熔断状态。"""

    def __init__(self, message: str = "", *, result: Any = None, error_class: str = "") -> None:
        super().__init__(str(message or ""))
        self.result = result
        self.error_class = str(error_class or "")


_RAW_STACK_MARKERS = (
    "connectionpool(",
    "max retries exceeded",
    "caused by",
    "://",
    "traceback",
    "sslerror",
    "certificate verify failed",
    "connecttimeout",
    "readtimeout",
    "proxyerror",
    "newconnectionerror",
    "remotedisconnected",
    "getaddrinfo failed",
)


def _sanitize_probe_error(err: BaseException | str) -> str:
    """US-P1-03: 协调器落存 last_error / cooldown_reason 前先将底层英文网络异常转为人话中文并脱敏。"""
    raw = str(err or "").strip()
    if not raw:
        return ""
    lower = raw.lower()
    is_net_exc = isinstance(err, BaseException) and any(
        (getattr(type(err), "__module__", "") or "").startswith(pfx)
        for pfx in ("requests", "urllib3", "httpx", "telethon", "http.client", "ssl")
    )
    if is_net_exc or any(tok in lower for tok in _RAW_STACK_MARKERS):
        return scrub_sensitive_text(humanize_adapter_error(err), max_len=240)
    return scrub_sensitive_text(raw, max_len=240)


class CircuitOpenError(RuntimeError):
    """当目标外部源处于熔断冷却窗口内且未强制半开试探时快速抛出的异常。"""

    def __init__(self, source_key: str, remaining_seconds: float, reason: str = "") -> None:
        self.source_key = str(source_key or "")
        self.remaining_seconds = max(0.0, float(remaining_seconds or 0.0))
        self.reason = scrub_sensitive_text(str(reason or ""), max_len=240)
        rem_int = max(1, int(math.ceil(self.remaining_seconds))) if self.remaining_seconds > 0 else 1
        msg = f"{self.source_key} 熔断冷却中（剩余 {rem_int}s"
        if self.reason:
            msg += f"：{self.reason}"
        msg += "）"
        super().__init__(msg)


@dataclass
class _SourceCircuitState:
    source_key: str
    state: str = "closed"  # "closed" | "open" | "half_open"
    consecutive_failures: int = 0
    open_until: float = 0.0
    cooldown_reason: str = ""
    last_error: str = ""
    last_status_code: int | None = None
    observation: dict[str, Any] | None = None
    total_calls: int = 0
    total_failures: int = 0
    fast_skips: int = 0
    half_open_probe_in_flight: bool = False


@dataclass
class _SingleFlightSlot:
    event: threading.Event
    cancel_event: threading.Event
    waiters: list[threading.Event | None]
    has_result: bool = False
    result: Any = None
    error: BaseException | None = None


def _wait_single_flight_slot(
    slot: _SingleFlightSlot,
    *,
    timeout_seconds: float | None,
    cancel_event: threading.Event | None,
) -> bool:
    if cancel_event is None:
        return slot.event.wait(timeout=timeout_seconds)
    wait_deadline = (time.monotonic() + max(0.0, float(timeout_seconds))) if timeout_seconds is not None else None
    while True:
        if cancel_event.is_set():
            raise CancelledError()
        if wait_deadline is not None:
            rem = wait_deadline - time.monotonic()
            if rem <= 0.0:
                return slot.event.is_set()
            step = min(0.05, rem)
        else:
            step = 0.05
        if slot.event.wait(timeout=step):
            return True


def _default_cooldown_for_source(source_key: str, cooldown_seconds: float | None = None) -> float:
    if cooldown_seconds is not None:
        return max(0.05, min(MAX_FAILURE_COOLDOWN_SECONDS, float(cooldown_seconds)))
    key = str(source_key or "").strip().lower()
    if key in SELF_HOSTED_SOURCE_KEYS:
        return DEFAULT_SELF_HOSTED_COOLDOWN_SECONDS
    return DEFAULT_PUBLIC_COOLDOWN_SECONDS


def _format_failure_reason(*, error: str, status_code: int | None, consecutive: int, is_rate_limit: bool) -> str:
    if is_rate_limit:
        if status_code == 429:
            return "触发 HTTP 429 频率限制"
        if error:
            return error[:120]
        return "触发频率限制退避"
    if status_code is not None and status_code >= 500:
        return f"上游 HTTP {status_code} 连续失败 {consecutive} 次"
    err = str(error or "").strip()
    if err:
        return err[:120]
    return f"连续失败 {consecutive} 次"


class OutboundProbeCoordinator:
    """进程级出网探测调度、Single-Flight 与熔断冷却中枢。"""

    def __init__(
        self,
        *,
        max_workers: int = DEFAULT_MAX_WORKERS,
        domain_limits: dict[str, int] | None = None,
    ) -> None:
        self._max_workers = max(1, int(max_workers or DEFAULT_MAX_WORKERS))
        self._lock = threading.RLock()
        self._executor_lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = None
        self._domain_map_executors: dict[str, ThreadPoolExecutor] = {}
        self._domain_flight_executors: dict[str, ThreadPoolExecutor] = {}
        limits = dict(DEFAULT_DOMAIN_LIMITS)
        if domain_limits:
            for k, v in domain_limits.items():
                limits[str(k)] = max(1, int(v))
        self._domain_limits: dict[str, int] = limits
        self._domain_sems: dict[str, threading.BoundedSemaphore] = {
            k: threading.BoundedSemaphore(v) for k, v in limits.items()
        }
        self._domain_active: dict[str, int] = {k: 0 for k in limits}
        self._sources: dict[str, _SourceCircuitState] = {}
        self._single_flight: dict[tuple[str, str, str], _SingleFlightSlot] = {}
        self._single_flight_hits: int = 0
        self._fast_skips_total: int = 0

    def _get_executor(self) -> ThreadPoolExecutor:
        with self._executor_lock:
            if self._executor is None or getattr(self._executor, "_shutdown", False):
                self._executor = ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix="outbound-probe",
                )
            return self._executor

    def _get_domain_map_executor(self, domain: str) -> ThreadPoolExecutor:
        dom = str(domain or "default").strip() or "default"
        with self._lock:
            lim = self._domain_limits.get(dom, 4)
        workers = max(lim * 2, 8) if dom in {"search_provider", "search_health"} else max(lim, 2)
        with self._executor_lock:
            ex = self._domain_map_executors.get(dom)
            if ex is None or getattr(ex, "_shutdown", False):
                ex = ThreadPoolExecutor(
                    max_workers=workers,
                    thread_name_prefix=f"outbound-map-{dom[:12]}",
                )
                self._domain_map_executors[dom] = ex
            return ex

    def _get_domain_flight_executor(self, domain: str) -> ThreadPoolExecutor:
        dom = str(domain or "default").strip() or "default"
        with self._lock:
            lim = self._domain_limits.get(dom, 4)
        with self._executor_lock:
            ex = self._domain_flight_executors.get(dom)
            if ex is None or getattr(ex, "_shutdown", False):
                ex = ThreadPoolExecutor(
                    max_workers=max(1, lim),
                    thread_name_prefix=f"outbound-sf-{dom[:12]}",
                )
                self._domain_flight_executors[dom] = ex
            return ex

    def _get_domain_sem_locked(self, domain: str) -> tuple[str, threading.BoundedSemaphore]:
        dom = str(domain or "default").strip() or "default"
        sem = self._domain_sems.get(dom)
        if sem is None:
            lim = self._domain_limits.get(dom, 4)
            self._domain_limits[dom] = lim
            sem = threading.BoundedSemaphore(lim)
            self._domain_sems[dom] = sem
            self._domain_active.setdefault(dom, 0)
        return dom, sem

    def _get_source_locked(self, source_key: str) -> _SourceCircuitState:
        key = str(source_key or "unknown").strip() or "unknown"
        st = self._sources.get(key)
        if st is None:
            st = _SourceCircuitState(source_key=key)
            self._sources[key] = st
        return st

    def _refresh_expired_open_locked(self, st: _SourceCircuitState, now: float) -> None:
        if st.state == "open" and now >= st.open_until:
            st.state = "half_open"
            st.half_open_probe_in_flight = False

    def _acquire_circuit_slot(self, source_key: str, *, force_half_open: bool) -> bool:
        """检查熔断器状态；返回是否占用 half_open 试探槽位，若处于冷却窗口则抛出 CircuitOpenError。"""
        now = time.monotonic()
        with self._lock:
            st = self._get_source_locked(source_key)
            self._refresh_expired_open_locked(st, now)
            if st.state == "open":
                rem = max(0.0, st.open_until - now)
                if not force_half_open:
                    st.fast_skips += 1
                    self._fast_skips_total += 1
                    raise CircuitOpenError(st.source_key, rem, st.cooldown_reason)
                if st.half_open_probe_in_flight:
                    st.fast_skips += 1
                    self._fast_skips_total += 1
                    raise CircuitOpenError(st.source_key, rem, st.cooldown_reason or "半开试探已在进行中")
                st.state = "half_open"
                st.half_open_probe_in_flight = True
                st.total_calls += 1
                return True

            if st.state == "half_open":
                if st.half_open_probe_in_flight:
                    rem = max(1.0, st.open_until - now) if st.open_until > now else 5.0
                    st.fast_skips += 1
                    self._fast_skips_total += 1
                    raise CircuitOpenError(st.source_key, rem, st.cooldown_reason or "半开试探已在进行中")
                st.half_open_probe_in_flight = True
                st.total_calls += 1
                return True

            st.total_calls += 1
            return False

    def _release_half_open_if_unsettled(self, source_key: str, claimed_half_open: bool) -> None:
        if not claimed_half_open:
            return
        with self._lock:
            st = self._sources.get(source_key)
            if st is not None:
                st.half_open_probe_in_flight = False
                if st.open_until > time.monotonic():
                    st.state = "open"

    def _sanitize_observation(self, value: Any) -> Any:
        if isinstance(value, str):
            return scrub_sensitive_text(value, max_len=300)
        if isinstance(value, dict):
            return {k: self._sanitize_observation(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._sanitize_observation(v) for v in value]
        return value

    def record_observation(self, key: str, detail: dict[str, Any], *, failed: bool, limit: int) -> None:
        """原子发布已完成的订阅请求，独立限制订阅明细数量，不淘汰其他域。"""
        safe_detail = self._sanitize_observation(dict(detail)) if isinstance(detail, dict) else {}
        with self._lock:
            st = self._get_source_locked(key)
            st.total_calls += 1
            st.observation = safe_detail
            if failed:
                self.record_failure(key, error=detail["last_reason"], status_code=detail["last_http_status"])
            else:
                self.record_success(key)
                st.last_error = ""
            observed = [s for s in self._sources.values() if s.observation]
            if len(observed) > limit:
                oldest = min(observed, key=lambda s: s.observation["last_attempt_at"])
                self._sources.pop(oldest.source_key)

    def record_success(self, source_key: str) -> None:
        key = str(source_key or "unknown").strip() or "unknown"
        with self._lock:
            st = self._get_source_locked(key)
            st.consecutive_failures = 0
            st.open_until = 0.0
            st.state = "closed"
            st.cooldown_reason = ""
            st.half_open_probe_in_flight = False

    def record_failure(
        self,
        source_key: str,
        *,
        error: str = "",
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
        cooldown_seconds: float | None = None,
        failure_threshold: int = 3,
    ) -> None:
        key = str(source_key or "unknown").strip() or "unknown"
        now = time.monotonic()
        err_text = _sanitize_probe_error(str(error or ""))
        if status_code is not None and int(status_code) in (400, 401, 403):
            # 参数/鉴权/权限拒绝属于配置或请求侧问题，免计入网络熔断失败，也不洗白既有熔断状态
            with self._lock:
                st = self._get_source_locked(key)
                self._refresh_expired_open_locked(st, now)
                st.half_open_probe_in_flight = False
                if err_text:
                    st.last_error = err_text
                st.last_status_code = int(status_code)
            return
        eff_retry_after = retry_after_seconds
        if eff_retry_after is None and status_code == 429:
            eff_retry_after = DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS

        with self._lock:
            st = self._get_source_locked(key)
            self._refresh_expired_open_locked(st, now)
            was_half_open = st.state == "half_open"
            st.half_open_probe_in_flight = False
            st.total_failures += 1
            st.consecutive_failures += 1
            if err_text:
                st.last_error = err_text
            if status_code is not None:
                st.last_status_code = int(status_code)

            if eff_retry_after is not None:
                dur = max(MIN_RETRY_AFTER_SECONDS, min(MAX_RETRY_AFTER_SECONDS, float(eff_retry_after)))
                st.state = "open"
                st.open_until = now + dur
                st.cooldown_reason = _format_failure_reason(
                    error=err_text,
                    status_code=status_code,
                    consecutive=st.consecutive_failures,
                    is_rate_limit=True,
                )
                logger.warning(
                    "outbound source rate-limited source=%s status=%s cooldown=%.1fs reason=%s",
                    key,
                    status_code,
                    dur,
                    st.cooldown_reason,
                )
                return

            threshold = max(1, int(failure_threshold or 3))
            if was_half_open or st.consecutive_failures >= threshold:
                dur = _default_cooldown_for_source(key, cooldown_seconds=cooldown_seconds)
                st.state = "open"
                st.open_until = now + dur
                st.cooldown_reason = _format_failure_reason(
                    error=err_text,
                    status_code=status_code,
                    consecutive=st.consecutive_failures,
                    is_rate_limit=False,
                )
                logger.warning(
                    "outbound circuit opened source=%s failures=%d cooldown=%.1fs reason=%s",
                    key,
                    st.consecutive_failures,
                    dur,
                    st.cooldown_reason,
                )

    def is_open(self, source_key: str) -> tuple[bool, float, str]:
        key = str(source_key or "unknown").strip() or "unknown"
        now = time.monotonic()
        with self._lock:
            st = self._sources.get(key)
            if st is None:
                return False, 0.0, ""
            self._refresh_expired_open_locked(st, now)
            if st.state == "open" and now < st.open_until:
                return True, max(0.0, st.open_until - now), st.cooldown_reason
            return False, 0.0, ""

    def _source_status_locked(self, st: _SourceCircuitState, now: float) -> dict[str, Any]:
        self._refresh_expired_open_locked(st, now)
        rem_s = int(math.ceil(max(0.0, st.open_until - now))) if st.state == "open" and now < st.open_until else 0
        safe_obs = self._sanitize_observation(st.observation or {})
        return {
            **safe_obs,
            "source_key": st.source_key,
            "state": st.state,
            "consecutive_failures": st.consecutive_failures,
            "cooldown_remaining_s": rem_s,
            "cooldown_reason": scrub_sensitive_text(st.cooldown_reason, max_len=300) if st.state == "open" else "",
            "last_error": scrub_sensitive_text(st.last_error, max_len=300),
            "total_calls": st.total_calls,
            "total_failures": st.total_failures,
            "fast_skips": st.fast_skips,
        }

    def get_source_status(self, source_key: str) -> dict[str, Any]:
        key = str(source_key or "unknown").strip() or "unknown"
        now = time.monotonic()
        with self._lock:
            st = self._sources.get(key)
            if st is None:
                return {
                    "source_key": key,
                    "state": "closed",
                    "consecutive_failures": 0,
                    "cooldown_remaining_s": 0,
                    "cooldown_reason": "",
                    "last_error": "",
                    "total_calls": 0,
                    "total_failures": 0,
                    "fast_skips": 0,
                }
            return self._source_status_locked(st, now)

    def reset_source(self, source_key: str | None = None, *, reason_contains: str | None = None) -> None:
        with self._lock:
            if source_key is None:
                self._sources.clear()
                return
            key = str(source_key or "").strip()
            if key:
                state = self._sources.get(key)
                if reason_contains and (not state or reason_contains not in state.cooldown_reason):
                    return
                self._sources.pop(key, None)

    def reset_all(self) -> None:
        with self._lock:
            self._sources.clear()
            self._single_flight.clear()
            self._single_flight_hits = 0
            self._fast_skips_total = 0

    def _run_with_domain_and_circuit(
        self,
        *,
        domain: str,
        source_key: str,
        fn: Callable[[], T],
        cooldown_seconds: float | None,
        failure_threshold: int,
        force_half_open: bool,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        flight: _SingleFlightSlot | None = None,
    ) -> T:
        def abandoned():
            # A caller may have stopped waiting since the last 50 ms poll.
            # Never charge its late failure to the provider. A second, live
            # waiter still owns the result even if the leader has gone away.
            if flight is not None:
                with self._lock:
                    if all(ev is not None and ev.is_set() for ev in flight.waiters):
                        flight.cancel_event.set()
            return cancel_event is not None and cancel_event.is_set()

        claimed_half_open = self._acquire_circuit_slot(source_key, force_half_open=force_half_open)
        settled = False
        try:
            with self._lock:
                dom, sem = self._get_domain_sem_locked(domain)
            if cancel_event is None and deadline is None:
                sem.acquire()
            else:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise CancelledError()
                    step = 0.05
                    if deadline is not None:
                        rem = deadline - time.monotonic()
                        if rem <= 0.0:
                            raise OutboundBusyError(f"并发槽位等待超时（{dom}/{source_key}）")
                        step = min(step, rem)
                    if sem.acquire(timeout=step):
                        break
            with self._lock:
                self._domain_active[dom] = self._domain_active.get(dom, 0) + 1
            prev_cancel = getattr(_flight_local, "cancel_event", None)
            _flight_local.cancel_event = cancel_event
            try:
                if cancel_event is not None and cancel_event.is_set():
                    raise CancelledError()
                if deadline is not None and time.monotonic() >= deadline:
                    raise OutboundBusyError(f"并发执行预算已到上限（{dom}/{source_key}）")
                result = fn()
                if abandoned():
                    raise CancelledError()
            except (CancelledError, NeutralProbeError, OutboundBusyError):
                raise
            except BaseException as exc:
                if abandoned():
                    raise CancelledError() from exc
                status_code = getattr(exc, "status_code", None)
                retry_after = getattr(exc, "retry_after_seconds", None)
                if retry_after is None:
                    flood_s = getattr(exc, "seconds", None)
                    if flood_s is not None:
                        try:
                            retry_after = float(flood_s)
                        except (TypeError, ValueError):
                            retry_after = None
                self.record_failure(
                    source_key,
                    error=_sanitize_probe_error(exc),
                    status_code=int(status_code) if isinstance(status_code, int) else None,
                    retry_after_seconds=float(retry_after) if retry_after is not None else None,
                    cooldown_seconds=cooldown_seconds,
                    failure_threshold=failure_threshold,
                )
                settled = True
                raise
            finally:
                _flight_local.cancel_event = prev_cancel
                with self._lock:
                    self._domain_active[dom] = max(0, self._domain_active.get(dom, 1) - 1)
                sem.release()

            self.record_success(source_key)
            settled = True
            return result
        finally:
            if not settled:
                self._release_half_open_if_unsettled(source_key, claimed_half_open)

    def execute(
        self,
        *,
        domain: str,
        source_key: str,
        fn: Callable[[], T],
        request_key: str | None = None,
        single_flight: bool = True,
        timeout_seconds: float | None = None,
        cooldown_seconds: float | None = None,
        failure_threshold: int = 3,
        force_half_open: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> T:
        """执行带熔断器、Single-Flight 去重与分域并发限流的出网调用。"""
        dom = str(domain or "default").strip() or "default"
        src = str(source_key or "unknown").strip() or "unknown"
        req = str(request_key or "").strip()

        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()
        if timeout_seconds is not None and float(timeout_seconds) <= 0.0:
            raise OutboundBusyError(f"调用预算已耗尽（{dom}/{src}）")

        if not (single_flight and req):
            dl = (time.monotonic() + float(timeout_seconds)) if timeout_seconds is not None else None
            return self._run_with_domain_and_circuit(
                domain=dom,
                source_key=src,
                fn=fn,
                cooldown_seconds=cooldown_seconds,
                failure_threshold=failure_threshold,
                force_half_open=force_half_open,
                cancel_event=cancel_event,
                deadline=dl,
            )

        # 未强制半开且已处于熔断期时直接 <5ms 快速跳过，不占用 Single-Flight 槽位
        if not force_half_open:
            now = time.monotonic()
            with self._lock:
                st = self._sources.get(src)
                if st is not None:
                    self._refresh_expired_open_locked(st, now)
                    if st.state == "open" and now < st.open_until:
                        st.fast_skips += 1
                        self._fast_skips_total += 1
                        raise CircuitOpenError(st.source_key, max(0.0, st.open_until - now), st.cooldown_reason)

        sf_key = (dom, src, req)
        is_leader = False
        with self._lock:
            slot = self._single_flight.get(sf_key)
            if slot is None or slot.cancel_event.is_set():
                slot = _SingleFlightSlot(event=threading.Event(), cancel_event=threading.Event(), waiters=[cancel_event])
                self._single_flight[sf_key] = slot
                is_leader = True
            else:
                slot.waiters.append(cancel_event)
                self._single_flight_hits += 1

        if is_leader:
            def _run_flight() -> None:
                try:
                    res = self._run_with_domain_and_circuit(
                        domain=dom,
                        source_key=src,
                        fn=fn,
                        cooldown_seconds=cooldown_seconds,
                        failure_threshold=failure_threshold,
                        force_half_open=force_half_open,
                        cancel_event=slot.cancel_event, flight=slot,
                    )
                    slot.result = res
                    slot.has_result = True
                except BaseException as exc:
                    with self._lock:
                        if slot.error is None:
                            slot.error = exc
                finally:
                    with self._lock:
                        if self._single_flight.get(sf_key) is slot:
                            self._single_flight.pop(sf_key, None)
                    slot.event.set()

            def _on_flight_done(done_fut: Future[Any]) -> None:
                if slot.event.is_set():
                    return
                if done_fut.cancelled():
                    exc_val: BaseException = CancelledError()
                else:
                    try:
                        exc_val = done_fut.exception() or CancelledError()
                    except BaseException as cb_exc:
                        exc_val = cb_exc
                with self._lock:
                    if slot.error is None:
                        slot.error = exc_val
                    if self._single_flight.get(sf_key) is slot:
                        self._single_flight.pop(sf_key, None)
                slot.event.set()

            if not slot.event.is_set():
                try:
                    fut = self._get_domain_flight_executor(dom).submit(_run_flight)
                    fut.add_done_callback(_on_flight_done)
                except BaseException as exc:
                    with self._lock:
                        if slot.error is None:
                            slot.error = CancelledError() if slot.cancel_event.is_set() else exc
                        final_err = slot.error
                        slot.waiters.remove(cancel_event)
                        if self._single_flight.get(sf_key) is slot:
                            self._single_flight.pop(sf_key, None)
                    slot.event.set()
                    if final_err is not exc:
                        raise final_err from exc
                    raise

        try:
            wait_ok = _wait_single_flight_slot(
                slot,
                timeout_seconds=timeout_seconds,
                cancel_event=cancel_event,
            )
        finally:
            with self._lock:
                slot.waiters.remove(cancel_event)
                if not slot.waiters and not slot.event.is_set():
                    slot.cancel_event.set()
                    if self._single_flight.get(sf_key) is slot:
                        self._single_flight.pop(sf_key, None)

        if not wait_ok:
            raise OutboundBusyError(f"Single-Flight wait timeout for {dom}/{src}")
        if slot.error is not None:
            raise slot.error
        return slot.result

    def submit(self, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> Future[T]:
        """向有界出网探测池提交异步任务（供 share_preview_batch 等有界并发编排复用）。"""
        return self._get_executor().submit(fn, *args, **kwargs)

    def map_bounded(
        self,
        *,
        domain: str,
        tasks: Sequence[tuple[str, Callable[[], Any]]],
        timeout_seconds: float | None = None,
        wrap_execute: bool = True,
        cancel_event: threading.Event | None = None,
        force_half_open: bool = False,
        soft_deadline_for_result: Callable[[Any], float | None] | None = None,
    ) -> list[tuple[int, Any, Exception | None]]:
        """在有界探测线程池内并发执行一组 (source_key, fn)，按输入下标保序返回 [(idx, res, exc), ...]。"""
        if not tasks:
            return []
        deadline = time.monotonic() + timeout_seconds if timeout_seconds is not None else None
        ex = self._get_domain_map_executor(domain)
        fut_to_idx: dict[Future[Any], int] = {}

        def _invoke(src_key: str, task_fn: Callable[[], Any]) -> Any:
            if deadline is not None and time.monotonic() >= deadline:
                raise OutboundBusyError("outbound probe deadline exceeded")
            if wrap_execute:
                rem = max(0.0, deadline - time.monotonic()) if deadline is not None else None
                return self.execute(
                    domain=domain,
                    source_key=src_key,
                    fn=task_fn,
                    single_flight=False,
                    timeout_seconds=rem,
                    cancel_event=cancel_event,
                    force_half_open=force_half_open,
                )
            return task_fn()

        for idx, (src_key, task_fn) in enumerate(tasks):
            fut = ex.submit(_invoke, src_key, task_fn)
            fut_to_idx[fut] = idx

        pending = set(fut_to_idx.keys())
        soft_deadline = None
        while pending:
            if cancel_event is not None and cancel_event.is_set():
                for fut in pending:
                    fut.cancel()
                raise CancelledError()
            stop = soft_deadline if soft_deadline is not None else deadline
            remaining = None if stop is None else stop - time.monotonic()
            if remaining is not None and remaining <= 0:
                break
            if cancel_event is not None:
                remaining = min(0.05, remaining) if remaining is not None else 0.05
            done, pending = futures_wait(pending, timeout=remaining, return_when=FIRST_COMPLETED)
            if soft_deadline_for_result and soft_deadline is None and pending:
                for fut in done:
                    if not fut.cancelled() and fut.exception() is None:
                        proposed = soft_deadline_for_result(fut.result())
                        if proposed is not None and (deadline is None or proposed < deadline):
                            soft_deadline = proposed
                            break
        results = {}
        for fut, idx in fut_to_idx.items():
            if not fut.done():
                fut.cancel()
                error = (NeutralProbeError("已先返回可用结果", error_class="Busy") if soft_deadline is not None
                         else TimeoutError(f"outbound probe timeout after {timeout_seconds}s"))
                results[idx] = (idx, None, error)
                continue
            try:
                results[idx] = (idx, fut.result(), None)
            except Exception as exc:
                results[idx] = (idx, None, exc)

        return [results[i] for i in range(len(tasks))]

    def stats(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            domains_out = {
                dom: {
                    "limit": int(self._domain_limits.get(dom, 0)),
                    "active": int(self._domain_active.get(dom, 0)),
                }
                for dom in self._domain_limits
            }
            sources_out = {
                key: self._source_status_locked(st, now)
                for key, st in sorted(self._sources.items())
            }
            return {
                "max_workers": self._max_workers,
                "inflight_count": len(self._single_flight),
                "single_flight_hits": int(self._single_flight_hits),
                "fast_skips_total": int(self._fast_skips_total),
                "domains": domains_out,
                "sources": sources_out,
            }

    def shutdown(self, *, wait: bool = False) -> None:
        with self._lock:
            pending_slots = list(self._single_flight.values())
            self._single_flight.clear()
            for slot in pending_slots:
                slot.cancel_event.set()
                if not slot.event.is_set():
                    if slot.error is None:
                        slot.error = CancelledError()
                    slot.event.set()
        with self._executor_lock:
            executors: list[ThreadPoolExecutor] = []
            executors.extend(self._domain_flight_executors.values())
            self._domain_flight_executors.clear()
            executors.extend(self._domain_map_executors.values())
            self._domain_map_executors.clear()
            if self._executor is not None:
                executors.append(self._executor)
                self._executor = None
        for ex in executors:
            try:
                ex.shutdown(wait=wait, cancel_futures=True)
            except Exception as exc:
                logger.debug("outbound_probe_coordinator shutdown warning: %s", exc)


outbound_probe_coordinator = OutboundProbeCoordinator()
