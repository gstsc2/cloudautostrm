"""资源搜索单源调度（Single-Flight 预算解耦、中性非熔断保护与错误归因）。"""

from __future__ import annotations

from concurrent.futures import CancelledError
import hashlib
import json
import re
import threading
import time
from typing import Any

from app.core.net_safety import humanize_adapter_error
from app.core.subscription_http import trace_fetch
from app.services.outbound_probe_coordinator import (
    CircuitOpenError,
    NeutralProbeError,
    OutboundBusyError,
    current_flight_cancel_event,
    outbound_probe_coordinator,
)
from app.services.resource_search_providers import ProviderResult, SearchProvider

DEFAULT_SEARCH_DEADLINE_SEC = 15.0
DEFAULT_DEEP_SEARCH_DEADLINE_SEC = 25.0


def provider_flight_config_sig(cfg: dict[str, Any], outbound_cfg: dict[str, Any] | None) -> str:
    """US-P0-02: 将源配置与代理摘要纳入 Single-Flight req_key，避免改源/改代理后串台。"""
    raw = json.dumps([cfg, outbound_cfg or {}], sort_keys=True, default=str).encode()
    return hashlib.sha256(raw).hexdigest()



def extract_provider_failure_meta(result: ProviderResult) -> tuple[int | None, float | None]:
    sc = getattr(result, "status_code", None)
    ra = getattr(result, "retry_after_seconds", None)
    err_txt = str(result.error or "")
    err_cls = str(result.error_class or "")
    if ra is None and (err_cls == "RateLimited" or "429" in err_txt or "FloodWait" in err_txt):
        m = re.search(r"(\d+)\s*s", err_txt)
        if m:
            try:
                ra = float(m.group(1))
            except (TypeError, ValueError):
                ra = 60.0
        else:
            ra = 60.0
    if sc is None and "429" in err_txt:
        sc = 429
    return sc, ra


def is_non_circuit_provider_error(result: ProviderResult) -> bool:
    err_cls = str(result.error_class or "")
    err_txt = str(result.error or "")
    if err_cls in {"InvalidConfig", "AuthFailed", "Busy", "LocalQuotaPaused"}:
        return True
    if any(tok in err_txt for tok in ("未配置", "尚未勾选", "未绑定", "站点地址不合法")):
        return True
    return False


def circuit_skip_result(ce: CircuitOpenError) -> ProviderResult:
    remain_sec = max(1.0, ce.remaining_seconds)
    if remain_sec < 60.0:
        msg = f"连续失败已熔断跳过（约 {int(round(remain_sec))} 秒后重试）"
    else:
        remain_min = max(1, int(remain_sec / 60) + 1)
        msg = f"连续失败已熔断跳过（约 {remain_min} 分钟后重试）"
    if "出站代理" in ce.reason:
        msg = ce.reason
    return ProviderResult(error=msg, error_class="CircuitOpen")


def dispatch_provider_search(
    provider: SearchProvider,
    *,
    keyword: str,
    deep: int,
    dt_filter: str | None,
    effective_target_drives: set[str],
    force_bypass_scopes: bool,
    force: bool,
    tmdb_id_val: int | None,
    media_type_val: str | None,
    season_val: int | None,
    cfg: dict[str, Any],
    outbound_cfg: dict[str, Any] | None,
    deadline: float | None,
    default_budget: float,
    eff_budget: float,
    cancel_event: threading.Event | None,
    started: dict[str, float],
    circuit_fail_threshold: int,
    probe_failure_cls: type[Exception],
) -> tuple[str, ProviderResult]:
    """执行单源 Single-Flight 调度，与短预算调用方解耦并严守中性错误不洗白熔断。"""
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError()
    if deadline is not None and time.monotonic() >= deadline:
        return provider.key, ProviderResult(error="本轮搜索总耗时已到上限，已跳过该源", error_class="Busy")

    cfg_sig = provider_flight_config_sig(cfg, outbound_cfg)
    req_key = (
        f"q={keyword.lower()}&d={int(deep)}&dt={dt_filter or ''}"
        f"&dts={','.join(sorted(effective_target_drives))}&f={int(force_bypass_scopes)}"
        f"&tid={tmdb_id_val or ''}&mt={media_type_val or ''}&s={season_val or ''}&cfg={cfg_sig}"
    )
    flight_budget = max(default_budget, eff_budget)

    def _invoke() -> ProviderResult:
        flight_cancel = current_flight_cancel_event()
        if flight_cancel is not None and flight_cancel.is_set():
            raise CancelledError()
        flight_deadline = time.monotonic() + flight_budget
        call_cfg = dict(
            cfg,
            _outbound_proxy_cfg=outbound_cfg,
            _cancel_event=flight_cancel,
            _deadline=flight_deadline,
        )
        if force_bypass_scopes:
            call_cfg["drive_scopes"] = []
        call_cfg.update(_tmdb_id=tmdb_id_val, _media_type=media_type_val)
        started[provider.key] = time.monotonic()
        with trace_fetch() as trace:
            res = provider.search(
                keyword,
                deep,
                drive_type=dt_filter,
                drive_types=sorted(effective_target_drives),
                config=call_cfg,
            )
            res.status_code = res.status_code or trace.status
        if flight_cancel is not None and flight_cancel.is_set():
            raise CancelledError()
        res.elapsed_ms = round((time.monotonic() - started[provider.key]) * 1000)
        if res.error:
            if is_non_circuit_provider_error(res):
                raise NeutralProbeError(res.error, result=res, error_class=res.error_class or "Busy")
            sc, ra = extract_provider_failure_meta(res)
            raise probe_failure_cls(res, status_code=sc, retry_after_seconds=ra)
        return res

    try:
        rem_timeout = max(0.0, deadline - time.monotonic()) if deadline is not None else None
        res = outbound_probe_coordinator.execute(
            domain="search_provider",
            source_key=provider.key,
            request_key=req_key,
            single_flight=True,
            timeout_seconds=rem_timeout,
            failure_threshold=circuit_fail_threshold,
            force_half_open=bool(force),
            fn=_invoke,
            cancel_event=cancel_event,
        )
        return (provider.key, res)
    except CircuitOpenError as ce:
        return provider.key, circuit_skip_result(ce)
    except OutboundBusyError as obe:
        msg = str(obe or "")
        err = (
            "当前搜索较忙，并发通道已满，请稍后重试"
            if any(tok in msg for tok in ("并发槽位", "slot", "通道已满", "较忙"))
            else "本轮搜索总耗时已到上限，已跳过该源"
        )
        return provider.key, ProviderResult(error=err, error_class="Busy")
    except NeutralProbeError as ne:
        out = ne.result if isinstance(ne.result, ProviderResult) else ProviderResult(
            error=str(ne), error_class=ne.error_class or "Busy"
        )
        return (provider.key, out)
    except CancelledError:
        raise
    except probe_failure_cls as pf:
        return (provider.key, pf.result)
    except Exception as exc:
        elapsed = (time.monotonic() - started[provider.key]) * 1000 if provider.key in started else None
        return provider.key, ProviderResult(
            error=humanize_adapter_error(exc),
            error_class=type(exc).__name__,
            elapsed_ms=elapsed,
        )
