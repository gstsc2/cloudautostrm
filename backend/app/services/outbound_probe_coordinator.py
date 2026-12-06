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

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait as futures_wait
from dataclasses import dataclass
import logging
import math
import threading
import time
from typing import Any, Callable, Sequence, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

DEFAULT_MAX_WORKERS = 8
DEFAULT_DOMAIN_LIMITS: dict[str, int] = {
    "tmdb": 4,
    "search_provider": 4,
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


class CircuitOpenError(RuntimeError):
    """当目标外部源处于熔断冷却窗口内且未强制半开试探时快速抛出的异常。"""

    def __init__(self, source_key: str, remaining_seconds: float, reason: str = "") -> None:
        self.source_key = str(source_key or "")
        self.remaining_seconds = max(0.0, float(remaining_seconds or 0.0))
        self.reason = str(reason or "").strip()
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
    total_calls: int = 0
    total_failures: int = 0
    fast_skips: int = 0
    half_open_probe_in_flight: bool = False


@dataclass
class _SingleFlightSlot:
    event: threading.Event
    has_result: bool = False
    result: Any = None
    error: BaseException | None = None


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
        self._lock = threading.Lock()
        self._executor_lock = threading.Lock()
        self._executor: ThreadPoolExecutor | None = ThreadPoolExecutor(
            max_workers=self._max_workers,
            thread_name_prefix="outbound-probe",
        )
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
        err_text = str(error or "").strip()[:300]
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
        return {
            "source_key": st.source_key,
            "state": st.state,
            "consecutive_failures": st.consecutive_failures,
            "cooldown_remaining_s": rem_s,
            "cooldown_reason": st.cooldown_reason if st.state == "open" else "",
            "last_error": st.last_error,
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

    def reset_source(self, source_key: str | None = None) -> None:
        with self._lock:
            if source_key is None:
                self._sources.clear()
                return
            key = str(source_key or "").strip()
            if key:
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
    ) -> T:
        claimed_half_open = self._acquire_circuit_slot(source_key, force_half_open=force_half_open)
        settled = False
        try:
            with self._lock:
                dom, sem = self._get_domain_sem_locked(domain)
            sem.acquire()
            with self._lock:
                self._domain_active[dom] = self._domain_active.get(dom, 0) + 1
            try:
                result = fn()
            except BaseException as exc:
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
                    error=str(exc),
                    status_code=int(status_code) if isinstance(status_code, int) else None,
                    retry_after_seconds=float(retry_after) if retry_after is not None else None,
                    cooldown_seconds=cooldown_seconds,
                    failure_threshold=failure_threshold,
                )
                settled = True
                raise
            finally:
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
    ) -> T:
        """执行带熔断器、Single-Flight 去重与分域并发限流的出网调用。"""
        dom = str(domain or "default").strip() or "default"
        src = str(source_key or "unknown").strip() or "unknown"
        req = str(request_key or "").strip()

        if not (single_flight and req):
            return self._run_with_domain_and_circuit(
                domain=dom,
                source_key=src,
                fn=fn,
                cooldown_seconds=cooldown_seconds,
                failure_threshold=failure_threshold,
                force_half_open=force_half_open,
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
            if slot is None:
                slot = _SingleFlightSlot(event=threading.Event())
                self._single_flight[sf_key] = slot
                is_leader = True
            else:
                self._single_flight_hits += 1

        if not is_leader:
            wait_ok = slot.event.wait(timeout=timeout_seconds)
            if not wait_ok:
                raise TimeoutError(f"Single-Flight wait timeout for {dom}/{src}")
            if slot.error is not None:
                raise slot.error
            return slot.result

        try:
            res = self._run_with_domain_and_circuit(
                domain=dom,
                source_key=src,
                fn=fn,
                cooldown_seconds=cooldown_seconds,
                failure_threshold=failure_threshold,
                force_half_open=force_half_open,
            )
            slot.result = res
            slot.has_result = True
            return res
        except BaseException as exc:
            slot.error = exc
            raise
        finally:
            with self._lock:
                cur = self._single_flight.get(sf_key)
                if cur is slot:
                    self._single_flight.pop(sf_key, None)
            slot.event.set()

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
        force_half_open: bool = False,
    ) -> list[tuple[int, Any, Exception | None]]:
        """在有界探测线程池内并发执行一组 (source_key, fn)，按输入下标保序返回 [(idx, res, exc), ...]。"""
        if not tasks:
            return []
        ex = self._get_executor()
        fut_to_idx: dict[Future[Any], int] = {}

        def _invoke(src_key: str, task_fn: Callable[[], Any]) -> Any:
            if wrap_execute:
                return self.execute(
                    domain=domain,
                    source_key=src_key,
                    fn=task_fn,
                    single_flight=False,
                    force_half_open=force_half_open,
                )
            return task_fn()

        for idx, (src_key, task_fn) in enumerate(tasks):
            fut = ex.submit(_invoke, src_key, task_fn)
            fut_to_idx[fut] = idx

        pending = set(fut_to_idx.keys())
        deadline = (time.monotonic() + float(timeout_seconds)) if (timeout_seconds is not None and float(timeout_seconds) > 0) else None
        results: dict[int, tuple[int, Any, Exception | None]] = {}

        while pending:
            wait_step: float | None = None
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                wait_step = rem
            done_set, pending = futures_wait(pending, timeout=wait_step, return_when=FIRST_COMPLETED)
            for fut in done_set:
                idx = fut_to_idx[fut]
                try:
                    val = fut.result()
                    results[idx] = (idx, val, None)
                except Exception as exc:
                    results[idx] = (idx, None, exc)
            if deadline is not None and time.monotonic() >= deadline:
                break

        for fut in pending:
            idx = fut_to_idx[fut]
            fut.cancel()
            results[idx] = (idx, None, TimeoutError(f"outbound probe timeout after {timeout_seconds}s"))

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
        with self._executor_lock:
            ex = self._executor
            self._executor = None
        if ex is not None:
            try:
                ex.shutdown(wait=wait, cancel_futures=True)
            except Exception as exc:
                logger.debug("outbound_probe_coordinator shutdown warning: %s", exc)


outbound_probe_coordinator = OutboundProbeCoordinator()
