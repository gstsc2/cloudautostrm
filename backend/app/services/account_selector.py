"""F-044: 多账号负载均衡、自动冷却与失败切换（Failover）调度器。

设计原则：
- 零数据库迁移：inflight 并发计数、冷却截止时间与连续失败计数保存在进程内线程安全字典；
- 单账号场景行为与历史版本完全一致；
- 同类型多账号按 (priority, inflight, -free_ratio, is_default_rank, id) 选优，并发任务自然分摊；
- 指定账号处于 inactive / 冷却期 / 排除集时，自动回落同类型健康账号并写 operation_logs(module="account_select", action="fallback")；
- 账号级失败（401/403/429/空间不足/登录失效/限流）首次冷却 5 分钟，连续失败 ≥3 次冷却 30 分钟，成功后清零。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import threading
import time
from typing import Any, Iterator

from sqlalchemy import select
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

DEFAULT_COOLDOWN_S = 300.0
EXTENDED_COOLDOWN_S = 1800.0
EXTENDED_COOLDOWN_THRESHOLD = 3


@dataclass
class _AccountRuntimeState:
    inflight: int = 0
    cooldown_until_mono: float = 0.0
    cooldown_until_utc: datetime | None = None
    consecutive_failures: int = 0
    last_error_kind: str | None = None


_LOCK = threading.Lock()
_STATES: dict[str, _AccountRuntimeState] = {}

_AUTH_ERR_TOKENS = (
    "401",
    "403",
    "unauthorized",
    "unauthenticated",
    "forbidden",
    "invalid token",
    "token expired",
    "refreshtokenexpired",
    "accesstokeninvalid",
    "cookie失效",
    "cookie 失效",
    "cookie已过期",
    "登录失效",
    "登录已过期",
    "登录过期",
    "未登录",
    "认证失败",
    "重新登录",
)
_RATE_LIMIT_TOKENS = (
    "429",
    "too many requests",
    "rate limit",
    "ratelimit",
    "限流",
    "风控",
    "频控",
    "过于频繁",
    "请求频繁",
)
_QUOTA_ERR_TOKENS = (
    "quota",
    "no space",
    "space full",
    "insufficient storage",
    "空间不足",
    "容量不足",
    "容量已满",
    "存储空间不足",
)


def reset_runtime_state() -> None:
    """仅供单元测试重置进程内调度状态。"""
    with _LOCK:
        _STATES.clear()


def compute_free_ratio(used_space: int | None, total_space: int | None) -> float:
    """计算可用空间占比（0.0~1.0）；未知容量返回 0.5 中性值。"""
    try:
        if used_space is not None and total_space is not None and int(total_space) > 0:
            ratio = 1.0 - (float(used_space) / float(total_space))
            return round(max(0.0, min(1.0, ratio)), 4)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.5
    return 0.5


def extract_free_ratio_from_profile_json(profile_json: str | None) -> float:
    if not profile_json:
        return 0.5
    try:
        data = json.loads(profile_json)
    except Exception:
        return 0.5
    if not isinstance(data, dict):
        return 0.5
    return compute_free_ratio(data.get("used_space"), data.get("total_space"))


def is_account_level_error(exc_or_msg: BaseException | str | None) -> str | None:
    """判定异常是否为账号级错误（可触发冷却与备用账号 failover）。"""
    if exc_or_msg is None:
        return None
    if isinstance(exc_or_msg, BaseException):
        text = f"{type(exc_or_msg).__name__}: {exc_or_msg}".lower()
    else:
        text = str(exc_or_msg).lower()
    if any(tok in text for tok in _AUTH_ERR_TOKENS):
        return "auth"
    if any(tok in text for tok in _RATE_LIMIT_TOKENS):
        return "rate_limit"
    if any(tok in text for tok in _QUOTA_ERR_TOKENS):
        return "quota"
    return None


def _get_or_create_state_locked(name: str) -> _AccountRuntimeState:
    key = str(name or "").strip()
    st = _STATES.get(key)
    if st is None:
        st = _AccountRuntimeState()
        _STATES[key] = st
    return st


def is_in_cooldown(account_name: str, *, now_mono: float | None = None) -> bool:
    key = str(account_name or "").strip()
    if not key:
        return False
    now = time.monotonic() if now_mono is None else float(now_mono)
    with _LOCK:
        st = _STATES.get(key)
        if st is None:
            return False
        if st.cooldown_until_mono > now:
            return True
        if st.cooldown_until_mono > 0.0:
            st.cooldown_until_mono = 0.0
            st.cooldown_until_utc = None
        return False


def get_account_runtime_state(account_name: str, *, now_mono: float | None = None) -> dict[str, Any]:
    key = str(account_name or "").strip()
    now = time.monotonic() if now_mono is None else float(now_mono)
    with _LOCK:
        st = _STATES.get(key)
        if st is None:
            return {
                "inflight": 0,
                "cooldown_until": None,
                "cooldown_remaining_s": 0.0,
                "in_cooldown": False,
                "consecutive_failures": 0,
                "last_error_kind": None,
            }
        remaining = max(0.0, st.cooldown_until_mono - now)
        if remaining <= 0.0 and st.cooldown_until_mono > 0.0:
            st.cooldown_until_mono = 0.0
            st.cooldown_until_utc = None
        return {
            "inflight": max(0, int(st.inflight)),
            "cooldown_until": st.cooldown_until_utc.isoformat() if remaining > 0.0 and st.cooldown_until_utc else None,
            "cooldown_remaining_s": round(remaining, 1),
            "in_cooldown": remaining > 0.0,
            "consecutive_failures": int(st.consecutive_failures),
            "last_error_kind": st.last_error_kind,
        }


def snapshot_all_runtime_states() -> dict[str, dict[str, Any]]:
    now = time.monotonic()
    with _LOCK:
        keys = list(_STATES.keys())
    return {k: get_account_runtime_state(k, now_mono=now) for k in keys}


def record_outcome(
    account_name: str,
    *,
    ok: bool,
    error_kind: str | None = None,
    cooldown_seconds: float | None = None,
) -> dict[str, Any]:
    """记录一次账号执行结果：成功清零失败与冷却；失败按连续次数冷却 5m / 30m。"""
    key = str(account_name or "").strip()
    if not key:
        return get_account_runtime_state("")
    now_mono = time.monotonic()
    now_utc = datetime.now(timezone.utc)
    with _LOCK:
        st = _get_or_create_state_locked(key)
        if ok:
            st.consecutive_failures = 0
            st.cooldown_until_mono = 0.0
            st.cooldown_until_utc = None
            st.last_error_kind = None
        else:
            st.consecutive_failures = int(st.consecutive_failures) + 1
            st.last_error_kind = str(error_kind or "error")[:32]
            if cooldown_seconds is not None:
                cd = max(0.0, float(cooldown_seconds))
            elif st.consecutive_failures >= EXTENDED_COOLDOWN_THRESHOLD:
                cd = EXTENDED_COOLDOWN_S
            else:
                cd = DEFAULT_COOLDOWN_S
            st.cooldown_until_mono = now_mono + cd
            st.cooldown_until_utc = now_utc + timedelta(seconds=cd)
    return get_account_runtime_state(key, now_mono=now_mono)


@contextmanager
def acquire_inflight(account_name: str) -> Iterator[None]:
    """跟踪某账号正在执行的并发任务数（退出自动递减）。"""
    key = str(account_name or "").strip()
    if not key:
        yield
        return
    with _LOCK:
        st = _get_or_create_state_locked(key)
        st.inflight = max(0, int(st.inflight)) + 1
    try:
        yield
    finally:
        with _LOCK:
            st = _STATES.get(key)
            if st is not None:
                st.inflight = max(0, int(st.inflight) - 1)


_FALLBACK_REASON_LABELS: dict[str, str] = {
    "drive_type_mismatch": "网盘类型不匹配",
    "not_found": "账号不存在",
    "disabled": "账号已停用",
    "inactive": "账号未就绪",
    "cooling": "风控冷却中",
    "unavailable": "当前不可用",
    "non_ingest": "仅播放账号不可转存",
    "no_credentials": "缺少有效凭据",
}


def _humanize_fallback_reason(reason: str) -> str:
    raw = str(reason or "").strip()
    if not raw:
        return "当前不可用"
    low = raw.lower()
    if low in _FALLBACK_REASON_LABELS:
        return _FALLBACK_REASON_LABELS[low]
    if low.startswith("cooldown:") or low.startswith("cooling:"):
        return "风控冷却中"
    if low.startswith("status:"):
        return f"状态异常（{raw.split(':', 1)[1]}）"
    return raw


def _write_fallback_oplog(
    db: Session | None,
    *,
    requested_name: str,
    selected_name: str,
    drive_type: str,
    reason: str,
    task_name: str = "",
) -> None:
    try:
        from app.services import operation_logs

        reason_label = _humanize_fallback_reason(reason)
        operation_logs.write_operation_log(
            db,
            module="account_select",
            action="fallback",
            status="partial",
            trigger="auto",
            target_type="drive_account",
            target_id=selected_name,
            target_name=task_name or selected_name,
            summary=f"账号回落：{requested_name}（{reason_label}）→ {selected_name} [{drive_type}]",
            detail={
                "requested_account": requested_name,
                "selected_account": selected_name,
                "drive_type": drive_type,
                "reason": reason,
                "task_name": task_name,
            },
        )
    except Exception as exc:
        logger.debug("记录账号回落日志失败 requested=%s selected=%s err=%s", requested_name, selected_name, exc)


def _task_field(task: Any, key: str, default: Any = None) -> Any:
    if isinstance(task, dict):
        return task.get(key, default)
    return getattr(task, key, default)


def _detect_drive_type_for_task(task: Any) -> str:
    explicit_dt = str(_task_field(task, "drive_type", "") or "").strip().lower()
    shareurl = str(_task_field(task, "shareurl", "") or "").strip()
    if shareurl:
        from app.extensions.runtime.adapter_registry import AdapterRegistry

        detected = AdapterRegistry.detect_drive_type(shareurl)
        if detected:
            return str(detected).strip().lower()
    return explicit_dt


def drive_mismatch_message(account_name: str, account_drive: str | None, share_drive: str | None) -> str:
    from app.extensions.runtime.adapter_registry import AdapterRegistry

    if not account_drive or not share_drive or account_drive == share_drive:
        return ""
    source = AdapterRegistry.get_drive_type_meta(share_drive).get("drive_name") or share_drive
    target = AdapterRegistry.get_drive_type_meta(account_drive).get("drive_name") or account_drive
    return (f"分享链接来自{source}，与所选账号「{account_name}」所属的{target}不匹配。"
            f"请更换为{source}的入库账号，或清空链接并开启自动搜源。")


def _load_db_candidates(db: Session) -> list[dict[str, Any]]:
    from app.models.drive_account import DriveAccount
    from app.services.drive_account_roles import get_account_role

    rows = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.priority.asc(), DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .all()
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        out.append(
            {
                "id": int(row.id),
                "name": str(row.name or "").strip(),
                "drive_type": str(row.drive_type or "").strip().lower(),
                "priority": int(getattr(row, "priority", 100) or 100),
                "is_default": bool(getattr(row, "is_default", False)),
                "runtime_status": str(getattr(row, "runtime_status", "") or "").strip().lower(),
                "free_ratio": extract_free_ratio_from_profile_json(getattr(row, "profile_json", None)),
                "account_role": get_account_role(row),
                "account": row,
            }
        )
    return out


def preferred_accounts(task: Any) -> list[str]:
    # v2.40.0: 任务级多选网盘账号优先级（Task.extra_json.preferred_accounts）
    raw_extra = _task_field(task, "extra", None)
    if not isinstance(raw_extra, dict):
        raw_extra_json = _task_field(task, "extra_json", None)
        if isinstance(raw_extra_json, str) and raw_extra_json.strip():
            try:
                parsed_ex = json.loads(raw_extra_json)
                raw_extra = parsed_ex if isinstance(parsed_ex, dict) else {}
            except Exception as exc:
                logger.debug("account_selector parse extra_json skipped: %s", exc)
                raw_extra = {}
        else:
            raw_extra = {}
    pref_accounts: list[str] = []
    for pa in (raw_extra.get("preferred_accounts") if isinstance(raw_extra, dict) else None) or []:
        s = str(pa or "").strip()
        if s and s not in pref_accounts:
            pref_accounts.append(s)
    return pref_accounts


def select_for_task(
    db: Session | None,
    task: Any,
    *,
    exclude: set[str] | None = None,
    allow_inactive: bool = False,
    allow_non_ingest: bool = False,
    candidates: list[dict[str, Any]] | None = None,
    record_fallback_log: bool = True,
) -> dict[str, Any] | None:
    """为任务选择最合适的同类型健康账号（支持多号负载均衡与指定号回落）。

    返回值：命中的候选 dict（包含 `name`, `drive_type`, `priority`, `free_ratio`, `inflight`,
    以及 `account` 或 `adapter`，若发生回落则包含 `fallback_from` 与 `fallback_reason`），无可用账号返回 None。
    """
    from app.services.drive_account_roles import get_account_role, is_non_ingest_role

    pool = list(candidates) if candidates is not None else (_load_db_candidates(db) if db is not None else [])
    if not pool:
        return None

    exclude_set = {str(x or "").strip() for x in (exclude or set()) if str(x or "").strip()}
    requested_name = str(_task_field(task, "account_name", "") or "").strip()
    task_name = str(_task_field(task, "taskname", "") or "").strip()
    target_dt = _detect_drive_type_for_task(task)
    now_mono = time.monotonic()

    def _inactive_reason(cand: dict[str, Any]) -> str | None:
        name = str(cand.get("name") or "").strip()
        if name in exclude_set:
            return "excluded"
        role = get_account_role(cand)
        if not allow_non_ingest and (is_non_ingest_role(role) or any(
            is_non_ingest_role(get_account_role(obj))
            for obj in (cand.get("account"), cand.get("adapter")) if obj is not None
        )):
            if role == "cas_backup":
                return "cas_backup_role"
            return "non_ingest_role"
        if not allow_inactive:
            rt = str(cand.get("runtime_status") or "").strip().lower()
            if rt in ("inactive", "error", "disabled"):
                return rt
            if not cand.get("pending_init") and "is_active" in cand and not cand.get("is_active"):
                return "inactive"
            if is_in_cooldown(name, now_mono=now_mono):
                return "cooldown"
        return None

    def _score(cand: dict[str, Any]) -> tuple[int, int, float, int, int]:
        name = str(cand.get("name") or "").strip()
        state = get_account_runtime_state(name, now_mono=now_mono)
        inflight = int(state.get("inflight") or 0)
        priority = int(cand.get("priority", 100) or 100)
        free_ratio = float(cand.get("free_ratio") if cand.get("free_ratio") is not None else 0.5)
        default_rank = 0 if bool(cand.get("is_default")) else 1
        cand_id = int(cand.get("id", 0) or 0)
        return (priority, inflight, -free_ratio, default_rank, cand_id)

    def _enrich(cand: dict[str, Any], *, fallback_from: str | None = None, fallback_reason: str | None = None) -> dict[str, Any]:
        name = str(cand.get("name") or "").strip()
        st = get_account_runtime_state(name, now_mono=now_mono)
        res = dict(cand)
        res["inflight"] = int(st.get("inflight") or 0)
        res["cooldown_until"] = st.get("cooldown_until")
        if fallback_from:
            res["fallback_from"] = fallback_from
            res["fallback_reason"] = fallback_reason or "unavailable"
        return res

    fallback_from: str | None = None
    fallback_reason: str | None = None

    pref_accounts = preferred_accounts(task)
    if not target_dt and requested_name:
        target_dt = next((str(c.get("drive_type") or "").lower() for c in pool if c.get("name") == requested_name), "")
    if pref_accounts:
        by_name = {str(c.get("name") or "").strip(): c for c in pool}
        for pname in pref_accounts:
            cand = by_name.get(pname)
            if cand is None:
                continue
            cand_dt = str(cand.get("drive_type") or "").strip().lower()
            if target_dt and cand_dt != target_dt:
                continue
            reason = _inactive_reason(cand)
            if reason is None:
                return _enrich(cand)
            if not fallback_from:
                fallback_from = pname
                fallback_reason = reason

    if requested_name:
        exact = next((c for c in pool if str(c.get("name") or "").strip() == requested_name), None)
        if exact is not None:
            exact_dt = str(exact.get("drive_type") or "").strip().lower()
            if not target_dt:
                target_dt = exact_dt
            if exact_dt == target_dt:
                reason = _inactive_reason(exact)
                if reason is None:
                    return _enrich(exact)
                fallback_from = requested_name
                fallback_reason = reason
                logger.info(
                    "[account_select] 指定账号 '%s' 不可用（%s），尝试回落同类型（%s）健康账号",
                    requested_name,
                    reason,
                    target_dt or "unknown",
                )
            else:
                fallback_from = requested_name
                fallback_reason = "drive_type_mismatch"
                logger.info(
                    "[account_select] 指定账号 '%s' 网盘类型（%s）与目标类型（%s）不匹配，尝试回落同类型健康账号",
                    requested_name,
                    exact_dt or "unknown",
                    target_dt or "unknown",
                )
        else:
            fallback_from = requested_name
            fallback_reason = "not_found"
            logger.warning("指定的账户 '%s' 不存在，尝试自动选择同类型健康账号", requested_name)

    if not target_dt:
        return None

    same_type = [
        c
        for c in pool
        if str(c.get("drive_type") or "").strip().lower() == target_dt
        and (allow_non_ingest or not is_non_ingest_role(c.get("account_role")))
    ]
    if not same_type:
        return None

    eligible = [c for c in same_type if _inactive_reason(c) is None]
    if not eligible:
        return None

    eligible.sort(key=_score)
    chosen = eligible[0]

    if fallback_from and str(chosen.get("name") or "").strip() != fallback_from:
        if record_fallback_log and not allow_inactive:
            _write_fallback_oplog(
                db,
                requested_name=fallback_from,
                selected_name=str(chosen.get("name") or ""),
                drive_type=target_dt,
                reason=fallback_reason or "unavailable",
                task_name=task_name,
            )
        return _enrich(chosen, fallback_from=fallback_from, fallback_reason=fallback_reason)
    return _enrich(chosen)
