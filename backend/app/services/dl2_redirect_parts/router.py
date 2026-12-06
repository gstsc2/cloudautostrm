"""自研 `/dl2/` 多账号权重路由、播放策略缓存、内外网判断与连续 401/403 鉴权告警状态机。"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import logging
import os
import threading
import time
from typing import Any

from sqlalchemy.orm import Session

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.services.dl2_redirect_parts.primitives import (
    DL2_DRIVE_TYPE_TO_KEY,
    _URL_SCRUB_RE,
    dl2_stats,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- v2.38.1: 播放侧多号权重负载均衡 + 智能最优选路 + 缓存精准路由

_DL2_ROUTE_POLICY_LOCK = threading.Lock()
_DL2_ROUTE_POLICY_CACHE: tuple[float, str, bool] = (0.0, "priority", True)

_VIP_LIMIT_TOKENS: tuple[str, ...] = (
    "filetoolarge",
    "非会员",
    "开通会员",
    "超级会员",
    "会员限制",
    "code=254",
    "code\":254",
    "size limit",
    "oversize",
    "限速",
)
_RATE_OR_AUTH_COOLDOWN_TOKENS: tuple[str, ...] = (
    "401",
    "403",
    "429",
    "unauthorized",
    "forbidden",
    "too many requests",
    "rate limit",
    "风控",
    "频控",
    "限流",
    "cookie失效",
    "登录失效",
    "重新登录",
)


_DL2_PLAYBACK_OPTS_CACHE: tuple[float, dict[str, Any]] = (0.0, {})
_DL2_PLAYBACK_OPTS_BIND_KEY: str = ""
_DL2_ROUTE_POLICY_BIND_KEY: str = ""


def _db_bind_key(db: Session | None) -> str:
    if db is None:
        return ""
    get_bind_fn = getattr(db, "get_bind", None)
    if not callable(get_bind_fn):
        return ""
    bind_obj = get_bind_fn()
    if bind_obj is None:
        return ""
    url_obj = getattr(bind_obj, "url", None)
    return str(url_obj) if url_obj is not None else str(id(bind_obj))


def invalidate_dl2_routing_policy_cache() -> None:
    global _DL2_ROUTE_POLICY_CACHE, _DL2_PLAYBACK_OPTS_CACHE, _DL2_PLAYBACK_OPTS_BIND_KEY, _DL2_ROUTE_POLICY_BIND_KEY
    with _DL2_ROUTE_POLICY_LOCK:
        _DL2_ROUTE_POLICY_CACHE = (0.0, "priority", True)
        _DL2_PLAYBACK_OPTS_CACHE = (0.0, {})
        _DL2_PLAYBACK_OPTS_BIND_KEY = ""
        _DL2_ROUTE_POLICY_BIND_KEY = ""


def get_dl2_playback_options(db: Session | None) -> dict[str, Any]:
    """读取夸克取链模式、外网多码率转码开关、内网网段与 /dl/ 可选 Token（3s 轻量缓存）。"""
    global _DL2_PLAYBACK_OPTS_CACHE, _DL2_PLAYBACK_OPTS_BIND_KEY
    now = time.monotonic()
    bind_key = _db_bind_key(db)
    stale_cached: dict[str, Any] = {}
    with _DL2_ROUTE_POLICY_LOCK:
        exp, cached = _DL2_PLAYBACK_OPTS_CACHE
        same_bind = (not bind_key) or (not _DL2_PLAYBACK_OPTS_BIND_KEY) or (bind_key == _DL2_PLAYBACK_OPTS_BIND_KEY)
        if same_bind and now < exp and cached:
            return dict(cached)
        if same_bind and cached:
            stale_cached = dict(cached)

    opts: dict[str, Any] = {
        "quark_download_api": "auto",
        "quark_intranet_transport": "auto",
        "quark_play_mode": "download",
        "quark_wan_streaming_enabled": False,
        "quark_lan_default_quality": "4k",
        "quark_wan_default_quality": "super",
        "quark_streaming_fallback": "fallback_raw",
        "dl2_url_token": "",
        "token_state": "empty",
        "intranet_cidrs": [],
    }
    loaded_ok = db is None
    if db is not None:
        try:
            from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

            cfg = load_dl302_config(get_or_create_dl302_setting(db))
            opts["quark_download_api"] = str(cfg.get("quark_download_api") or "auto").strip().lower()
            opts["quark_intranet_transport"] = str(cfg.get("quark_intranet_transport") or "auto").strip().lower()
            opts["quark_play_mode"] = str(cfg.get("quark_play_mode") or "download").strip().lower()
            opts["quark_wan_streaming_enabled"] = bool(cfg.get("quark_wan_streaming_enabled", False))
            opts["quark_lan_default_quality"] = str(cfg.get("quark_lan_default_quality") or "4k").strip().lower()
            opts["quark_wan_default_quality"] = str(cfg.get("quark_wan_default_quality") or "super").strip().lower()
            opts["quark_streaming_fallback"] = str(cfg.get("quark_streaming_fallback") or "fallback_raw").strip().lower()
            opts["dl2_url_token"] = str(cfg.get("dl2_url_token") or "").strip()
            opts["token_state"] = "configured" if opts["dl2_url_token"] else "empty"
            opts["intranet_cidrs"] = list(cfg.get("intranet_cidrs") or [])
            loaded_ok = True
        except Exception as exc:
            logger.warning("dl2 load playback options failed, preserving previous cache to avoid fail-open: %s", exc)
            if stale_cached:
                return stale_cached
            opts["token_state"] = "unknown"
            return opts

    if loaded_ok:
        with _DL2_ROUTE_POLICY_LOCK:
            _DL2_PLAYBACK_OPTS_CACHE = (now + 3.0, dict(opts))
            if bind_key:
                _DL2_PLAYBACK_OPTS_BIND_KEY = bind_key
    return opts


def is_ip_intranet(ip_str: str | None, cidrs: list[str] | tuple[str, ...] | None) -> bool:
    """判断客户端 IP 是否属于配置的局域网 CIDR（支持解包双栈 IPv4-mapped IPv6，无合法 IP 时默认按内网放行）。"""
    import ipaddress

    raw = str(ip_str or "").strip()
    if not raw or raw in {"testclient", "localhost"}:
        return True
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    cidr_list = list(cidrs or [])
    if not cidr_list:
        return bool(addr.is_private or addr.is_loopback or addr.is_link_local)
    for item in cidr_list:
        try:
            if addr in ipaddress.ip_network(str(item).strip(), strict=False):
                return True
        except ValueError as exc:
            logger.debug("ignore invalid intranet cidr=%r err=%s", item, exc)
            continue
    return False


def get_dl2_routing_policy(db: Session | None) -> tuple[str, bool]:
    """读取 302 播放选路策略 (priority/weighted_rr/smart) 与缓存命中优先开关（3s 轻量缓存）。"""
    global _DL2_ROUTE_POLICY_CACHE, _DL2_ROUTE_POLICY_BIND_KEY
    now = time.monotonic()
    bind_key = _db_bind_key(db)
    with _DL2_ROUTE_POLICY_LOCK:
        exp, cached_strategy, cached_prefer = _DL2_ROUTE_POLICY_CACHE
        same_bind = (not bind_key) or (not _DL2_ROUTE_POLICY_BIND_KEY) or (bind_key == _DL2_ROUTE_POLICY_BIND_KEY)
        if same_bind and now < exp:
            return cached_strategy, cached_prefer

    strategy = "priority"
    prefer_cached = True
    if db is not None:
        try:
            from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

            cfg = load_dl302_config(get_or_create_dl302_setting(db))
            raw_s = str(cfg.get("dl2_route_strategy") or "priority").strip().lower()
            if raw_s in ("priority", "weighted_rr", "smart"):
                strategy = raw_s
            prefer_cached = bool(cfg.get("dl2_prefer_cached_account", True))
        except Exception as exc:
            logger.debug("dl2 load routing policy failed, fallback priority: %s", exc)

    with _DL2_ROUTE_POLICY_LOCK:
        _DL2_ROUTE_POLICY_CACHE = (now + 3.0, strategy, prefer_cached)
        if bind_key:
            _DL2_ROUTE_POLICY_BIND_KEY = bind_key
    return strategy, prefer_cached


def get_account_dl2_weight(account: DriveAccount) -> int:
    """从 DriveAccount.config_json 读取播放分流权重（0~100，默认 100；0 表示仅作故障备胎）。"""
    try:
        cfg = AdapterRegistry.parse_config_json(
            str(getattr(account, "drive_type", "") or ""),
            getattr(account, "config_json", None),
            getattr(account, "cookie", None),
        )
        raw = cfg.get("dl2_weight") if isinstance(cfg, dict) else None
        if raw in (None, ""):
            return 100
        return max(0, min(100, int(raw)))
    except Exception as exc:
        logger.debug("dl2 parse account dl2_weight failed id=%s: %s", getattr(account, "id", None), exc)
        return 100


@dataclass
class _AccountRouteState:
    account_id: int
    account_name: str = ""
    drive_key: str = ""
    configured_weight: int = 100
    resolve_ms_window: deque[float] = field(default_factory=lambda: deque(maxlen=20))
    outcomes: deque[bool] = field(default_factory=lambda: deque(maxlen=20))
    ewma_resolve_ms: float = 0.0
    success_count: int = 0
    error_count: int = 0
    selected_count: int = 0
    failover_in_count: int = 0
    consecutive_errors: int = 0
    cooldown_until: float = 0.0
    vip_limited_until: float = 0.0
    last_error: str | None = None
    last_selected_at: float = 0.0
    last_cooldown_log_at: float = 0.0


class _Dl2AccountRouter:
    """v2.38.1: 播放侧多账号平滑加权轮询（SWRR）与智能最优健康选路路由器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[int, _AccountRouteState] = {}
        # (drive_key, pool_signature) -> {account_id: current_weight}
        self._swrr: dict[tuple[str, tuple[int, ...]], dict[int, float]] = {}

    def reset(self) -> None:
        with self._lock:
            self._states.clear()
            self._swrr.clear()

    def is_in_cooldown(self, account_id: int) -> bool:
        now = time.monotonic()
        with self._lock:
            st = self._states.get(int(account_id))
            return bool(st is not None and st.cooldown_until > now)

    def _get_or_create_unlocked(self, account_id: int, account_name: str = "", drive_key: str = "", weight: int = 100) -> _AccountRouteState:
        st = self._states.get(account_id)
        if st is None:
            st = _AccountRouteState(
                account_id=account_id,
                account_name=account_name,
                drive_key=drive_key,
                configured_weight=weight,
            )
            self._states[account_id] = st
        else:
            if account_name:
                st.account_name = account_name
            if drive_key:
                st.drive_key = drive_key
            st.configured_weight = weight
        return st

    def _error_rate_unlocked(self, st: _AccountRouteState) -> float:
        if not st.outcomes:
            return 0.0
        fails = sum(1 for ok in st.outcomes if not ok)
        return round(fails / len(st.outcomes), 4)

    def _health_score_unlocked(self, st: _AccountRouteState, now: float, *, file_size_hint: int = 0) -> float:
        if st.cooldown_until > now:
            return 5.0
        err_rate = self._error_rate_unlocked(st)
        score = 100.0 * max(0.15, 1.0 - err_rate * 0.85)
        if st.ewma_resolve_ms > 0:
            # 300ms 基准：越快越靠近 100，>1500ms 逐步降权
            lat_factor = min(1.15, max(0.35, 350.0 / max(st.ewma_resolve_ms, 100.0)))
            score *= min(1.0, lat_factor)
        if file_size_hint >= 500 * 1024 * 1024 and st.vip_limited_until > now:
            score *= 0.1
        return round(max(1.0, min(100.0, score)), 1)

    def _effective_smart_weight_unlocked(self, st: _AccountRouteState, base_weight: int, now: float, *, file_size_hint: int = 0) -> float:
        err_rate = self._error_rate_unlocked(st)
        eff = float(max(1, base_weight)) * max(0.15, 1.0 - err_rate * 0.85)
        if st.ewma_resolve_ms > 0:
            lat_mult = min(1.6, max(0.25, 300.0 / max(st.ewma_resolve_ms, 80.0)))
            eff *= lat_mult
        if file_size_hint >= 500 * 1024 * 1024 and st.vip_limited_until > now:
            eff *= 0.05
        return max(0.5, eff)

    def _pick_swrr_unlocked(
        self,
        drive_key: str,
        pool: list[tuple[DriveAccount, float]],
    ) -> list[DriveAccount]:
        if len(pool) <= 1:
            return [a for a, _ in pool]
        sig = tuple(sorted(int(a.id) for a, _ in pool))
        key = (drive_key, sig)
        cw_map = self._swrr.setdefault(key, {})
        # 清理失效键
        valid_ids = set(sig)
        for k in list(cw_map.keys()):
            if k not in valid_ids:
                cw_map.pop(k, None)
        total_w = sum(max(0.1, w) for _, w in pool)
        best_acc: DriveAccount | None = None
        best_cw = -1e18
        for acc, eff_w in pool:
            aid = int(acc.id)
            cw = float(cw_map.get(aid, 0.0)) + max(0.1, eff_w)
            cw_map[aid] = cw
            if cw > best_cw:
                best_cw = cw
                best_acc = acc
        assert best_acc is not None
        best_id = int(best_acc.id)
        cw_map[best_id] = float(cw_map.get(best_id, 0.0)) - total_w
        rest = [acc for acc, _ in sorted(pool, key=lambda x: (-x[1], int(x[0].id))) if int(acc.id) != best_id]
        return [best_acc] + rest

    def order_candidates(
        self,
        drive_key: str,
        accounts: list[DriveAccount],
        *,
        strategy: str = "priority",
        prefer_cached: bool = True,
        cached_ids: set[int] | None = None,
        file_size_hint: int = 0,
        record_selection: bool = True,
    ) -> list[DriveAccount]:
        """按「缓存精准命中亲和 → 权重分层 → 选路策略（固定主备/平滑加权轮询/智能最优）」排出尝试顺序。"""
        if not accounts:
            return []

        now = time.monotonic()
        weights = {int(a.id): get_account_dl2_weight(a) for a in accounts}

        def _order_group(group: list[DriveAccount]) -> list[DriveAccount]:
            if len(group) <= 1:
                return list(group)
            active_pool = [a for a in group if weights[int(a.id)] > 0]
            backup_pool = [a for a in group if weights[int(a.id)] == 0]
            if not active_pool:
                return list(backup_pool)

            if strategy == "priority":
                return active_pool + backup_pool

            healthy: list[tuple[DriveAccount, float]] = []
            demoted_vip: list[tuple[DriveAccount, float]] = []
            cooling: list[tuple[DriveAccount, float]] = []

            for acc in active_pool:
                aid = int(acc.id)
                st = self._get_or_create_unlocked(aid, str(getattr(acc, "name", "") or ""), drive_key, weights[aid])
                if st.cooldown_until > now:
                    cooling.append((acc, float(weights[aid])))
                elif strategy == "smart" and file_size_hint >= 500 * 1024 * 1024 and st.vip_limited_until > now:
                    eff = self._effective_smart_weight_unlocked(st, weights[aid], now, file_size_hint=file_size_hint)
                    demoted_vip.append((acc, eff))
                else:
                    eff = (
                        self._effective_smart_weight_unlocked(st, weights[aid], now, file_size_hint=file_size_hint)
                        if strategy == "smart"
                        else float(weights[aid])
                    )
                    healthy.append((acc, eff))

            ordered_active: list[DriveAccount] = []
            if healthy:
                ordered_active.extend(self._pick_swrr_unlocked(drive_key, healthy))
            if demoted_vip:
                ordered_active.extend(self._pick_swrr_unlocked(f"{drive_key}:vip", demoted_vip))
            if cooling:
                ordered_active.extend([a for a, _ in sorted(cooling, key=lambda x: -x[1])])
            return ordered_active + backup_pool

        with self._lock:
            for acc in accounts:
                aid = int(acc.id)
                self._get_or_create_unlocked(aid, str(getattr(acc, "name", "") or ""), drive_key, weights[aid])

            if prefer_cached and cached_ids:
                hit_group = [a for a in accounts if int(a.id) in cached_ids]
                miss_group = [a for a in accounts if int(a.id) not in cached_ids]
                if hit_group and miss_group:
                    ordered = _order_group(hit_group) + _order_group(miss_group)
                else:
                    ordered = _order_group(accounts)
            else:
                ordered = _order_group(accounts)

            if record_selection and ordered:
                top = ordered[0]
                st = self._get_or_create_unlocked(int(top.id), str(getattr(top, "name", "") or ""), drive_key, weights[int(top.id)])
                st.selected_count += 1
                st.last_selected_at = time.time()
            return ordered

    def record_outcome(
        self,
        account_id: int,
        account_name: str,
        drive_key: str,
        *,
        ok: bool,
        resolve_ms: float = 0.0,
        error_text: str = "",
        was_failover: bool = False,
        weight: int = 100,
    ) -> None:
        now = time.monotonic()
        cooldown_log_payload: dict[str, Any] | None = None
        with self._lock:
            st = self._get_or_create_unlocked(int(account_id), account_name, drive_key, weight)
            st.outcomes.append(bool(ok))
            if ok:
                st.success_count += 1
                if was_failover:
                    st.failover_in_count += 1
                st.consecutive_errors = 0
                st.cooldown_until = 0.0
                if resolve_ms > 0:
                    st.resolve_ms_window.append(float(resolve_ms))
                    st.ewma_resolve_ms = (
                        float(resolve_ms)
                        if st.ewma_resolve_ms <= 0
                        else round(st.ewma_resolve_ms * 0.65 + float(resolve_ms) * 0.35, 2)
                    )
            else:
                st.error_count += 1
                st.consecutive_errors += 1
                low = str(error_text or "").lower()
                st.last_error = str(error_text or "")[:160] or None
                if any(tok in low for tok in _VIP_LIMIT_TOKENS):
                    st.vip_limited_until = max(st.vip_limited_until, now + 600.0)
                if any(tok in low for tok in _RATE_OR_AUTH_COOLDOWN_TOKENS):
                    cool_s = min(600.0, 120.0 * (2 ** min(3, st.consecutive_errors - 1)))
                    st.cooldown_until = max(st.cooldown_until, now + cool_s)
                    if now - st.last_cooldown_log_at >= 600.0:
                        st.last_cooldown_log_at = now
                        cooldown_log_payload = {
                            "account_id": int(account_id),
                            "account_name": st.account_name or account_name or f"#{account_id}",
                            "drive_type": st.drive_key or drive_key or "drive",
                            "cool_s": int(cool_s),
                            "consecutive_errors": int(st.consecutive_errors),
                            "error_text": st.last_error or "播放触发限流或鉴权冷却",
                        }
        if cooldown_log_payload is not None:
            def _emit_cooldown_log(data: dict[str, Any]) -> None:
                from app.services.drive_accounts import write_drive_account_log

                write_drive_account_log(
                    action="dl2_cooldown",
                    status="failed",
                    account_id=data["account_id"],
                    account_name=data["account_name"],
                    drive_type=data["drive_type"],
                    stage="dl2_play",
                    trigger="auto",
                    error_class="Dl2Cooldown",
                    error_message=data["error_text"],
                    summary_override=f"[{data['drive_type']}] {data['account_name']} 触发 302 播放冷却 {data['cool_s']}s（连续失败 {data['consecutive_errors']} 次）：{data['error_text'][:120]}",
                    extra={"cooldown_seconds": data["cool_s"], "consecutive_errors": data["consecutive_errors"]},
                )

            from app.services.background_jobs import background_job_manager

            background_job_manager.submit_ephemeral(
                lambda payload=cooldown_log_payload: _emit_cooldown_log(payload),
                name=f"dl2-cooldown-log-{account_id}",
            )

    def snapshot(
        self,
        *,
        strategy: str = "priority",
        prefer_cached: bool = True,
        db_accounts: list[DriveAccount] | None = None,
    ) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            seen_ids: set[int] = set()
            items: list[dict[str, Any]] = []
            if db_accounts:
                for acc in db_accounts:
                    aid = int(acc.id)
                    dtype = str(getattr(acc, "drive_type", "") or "").strip()
                    dkey = DL2_DRIVE_TYPE_TO_KEY.get(dtype, dtype)
                    w = get_account_dl2_weight(acc)
                    st = self._get_or_create_unlocked(aid, str(getattr(acc, "name", "") or ""), dkey, w)
                    seen_ids.add(aid)
                    items.append(self._serialize_state_unlocked(st, now))
            for aid, st in self._states.items():
                if aid not in seen_ids:
                    items.append(self._serialize_state_unlocked(st, now))
            items.sort(key=lambda x: (str(x["drive_key"]), -int(x["weight"]), int(x["account_id"])))
            return {
                "strategy": strategy,
                "prefer_cached_account": bool(prefer_cached),
                "accounts": items,
            }

    def _serialize_state_unlocked(self, st: _AccountRouteState, now: float) -> dict[str, Any]:
        avg_ms = (
            round(sum(st.resolve_ms_window) / len(st.resolve_ms_window), 1)
            if st.resolve_ms_window
            else (round(st.ewma_resolve_ms, 1) if st.ewma_resolve_ms > 0 else None)
        )
        cool_rem = max(0, int(round(st.cooldown_until - now))) if st.cooldown_until > now else 0
        vip_rem = max(0, int(round(st.vip_limited_until - now))) if st.vip_limited_until > now else 0
        return {
            "account_id": st.account_id,
            "account_name": st.account_name,
            "drive_key": st.drive_key,
            "weight": st.configured_weight,
            "selected_count": st.selected_count,
            "success_count": st.success_count,
            "error_count": st.error_count,
            "failover_in_count": st.failover_in_count,
            "error_rate": self._error_rate_unlocked(st),
            "avg_resolve_ms": avg_ms,
            "health_score": self._health_score_unlocked(st, now),
            "in_cooldown": cool_rem > 0,
            "cooldown_remaining_s": cool_rem,
            "vip_limited": vip_rem > 0,
            "vip_limited_remaining_s": vip_rem,
            "last_error": st.last_error,
        }


dl2_account_router = _Dl2AccountRouter()


_AUTH_ALERT_LOCK = threading.Lock()
_AUTH_FAIL_TIMESTAMPS: dict[int, deque[float]] = {}
_AUTH_LAST_ALERT_AT: dict[int, float] = {}
_AUTH_ALERT_WINDOW_SEC = 600.0  # 10 分钟窗口内连续 >=3 次 401/403 触发告警
_AUTH_ALERT_THRESHOLD = 3


def _auth_alert_cooldown_sec() -> float:
    raw = os.getenv("DL2_AUTH_ALERT_COOLDOWN_SEC", "21600")
    try:
        return max(60.0, float(str(raw or "21600").strip()))
    except ValueError:
        return 21600.0


def reset_dl2_auth_alert_state() -> None:
    with _AUTH_ALERT_LOCK:
        _AUTH_FAIL_TIMESTAMPS.clear()
        _AUTH_LAST_ALERT_AT.clear()


def record_dl2_auth_success(account_id: int) -> None:
    aid = int(account_id or 0)
    if aid <= 0:
        return
    with _AUTH_ALERT_LOCK:
        _AUTH_FAIL_TIMESTAMPS.pop(aid, None)


def _dispatch_dl2_auth_alert_async(account_id: int, account_name: str, drive_key: str, detail: str) -> None:
    def _worker() -> None:
        try:
            from app.db.session import SessionLocal
            from app.services import operation_logs
            from app.services.notifications import sender as notify_sender

            title = f"网盘播放凭据疑似失效（{drive_key} · {account_name or f'#{account_id}'}）"
            safe_detail = _URL_SCRUB_RE.sub("[redacted-url]", str(detail or "").strip())[:180]
            content = (
                f"/dl2/{drive_key}/ 通道在 10 分钟内连续多次触发鉴权失败（401/403），"
                f"请前往「网盘账号」检查并刷新账号「{account_name or f'#{account_id}'}」的 Cookie / 登录态。\n"
                f"最近错误：{safe_detail or '上游鉴权拒绝'}"
            )
            with SessionLocal() as fresh_db:
                operation_logs.write_operation_log(
                    fresh_db,
                    module="dl2",
                    action="auth_alert",
                    status="warning",
                    trigger="runtime",
                    target_type="drive_account",
                    target_id=str(account_id),
                    target_name=account_name or f"#{account_id}",
                    summary=title,
                    detail={"drive": drive_key, "detail": safe_detail},
                )
                notify_sender.send_runtime(fresh_db, title, content)
                fresh_db.commit()
        except Exception as exc:
            logger.debug("dl2 auth alert dispatch failed account_id=%s err=%s", account_id, exc)

    from app.services.background_jobs import background_job_manager

    background_job_manager.submit_ephemeral(_worker, name=f"dl2-auth-alert-{account_id}")


def record_dl2_auth_failure(
    account_id: int,
    account_name: str,
    drive_key: str,
    detail: str = "",
    *,
    async_dispatch: bool = True,
) -> bool:
    """v2.35.0: 统计单账号 10 分钟内连续 401/403 次数，达到 3 次触发去重通知（默认 6 小时冷却）。"""
    aid = int(account_id or 0)
    if aid <= 0:
        return False
    now = time.monotonic()
    cooldown = _auth_alert_cooldown_sec()
    should_alert = False
    with _AUTH_ALERT_LOCK:
        bucket = _AUTH_FAIL_TIMESTAMPS.setdefault(aid, deque())
        while bucket and (now - bucket[0]) > _AUTH_ALERT_WINDOW_SEC:
            bucket.popleft()
        bucket.append(now)
        last_sent = _AUTH_LAST_ALERT_AT.get(aid, 0.0)
        if len(bucket) >= _AUTH_ALERT_THRESHOLD and (last_sent <= 0.0 or (now - last_sent) >= cooldown):
            should_alert = True
            _AUTH_LAST_ALERT_AT[aid] = now
            bucket.clear()
    if should_alert:
        dl2_stats.record_auth_alert()
        logger.warning(
            "dl2 consecutive auth failure alert triggered account_id=%s drive=%s detail=%s",
            aid,
            drive_key,
            str(detail or "")[:120],
        )
        try:
            from app.services.edge_gateway import schedule_edge_invalidation

            schedule_edge_invalidation(
                event="account_changed",
                drive_type=drive_key,
                account_id=aid,
                paths=[],
                clear_all=True,
            )
        except Exception as edge_exc:
            logger.debug("edge webhook auth_alert skipped account_id=%s err=%s", aid, edge_exc)
        if async_dispatch:
            _dispatch_dl2_auth_alert_async(aid, str(account_name or ""), drive_key, detail)
    return should_alert
