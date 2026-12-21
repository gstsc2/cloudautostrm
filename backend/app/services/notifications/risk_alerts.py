"""Playback signals use bounded local state. Only a worker reads account data or sends alerts."""
from collections import Counter, OrderedDict, deque
from contextlib import asynccontextmanager, contextmanager
from hashlib import sha256
from ipaddress import ip_address
import logging
import re
from threading import Lock
import time

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.net_safety import scrub_sensitive_text
from app.core.playback_contract import DL2_DRIVE_TYPE_TO_KEY
from app.db.session import session_scope
from app.models.drive_account import DriveAccount
from app.services import audit
from app.services.background_jobs import background_job_manager
from app.services.notifications import sender
from app.services.system_config_store import TypedConfigStore

logger = logging.getLogger(__name__)


class RiskAlertConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = True
    bypass_quiet_hours_for_critical: bool = False
    cooldown_seconds: int = Field(1800, ge=0, le=86400)
    ip_conflict_window_seconds: int = Field(300, ge=1, le=3600)
    ip_conflict_threshold: int = Field(3, ge=1, le=1000)
    surge_window_seconds: int = Field(600, ge=1, le=3600)
    surge_threshold: int = Field(5, ge=1, le=1000)
    failure_window_seconds: int = Field(300, ge=1, le=3600)
    failure_min_samples: int = Field(10, ge=1, le=10000)
    failure_rate_pct: float = Field(35, gt=0, le=100)


_store = TypedConfigStore("playback_risk_alert_config", RiskAlertConfig)
_config = RiskAlertConfig()
_lock = Lock()
_windows = OrderedDict()
_cooldowns = OrderedDict()
_egress = OrderedDict()
_pending_freezes = Counter()
_FREEZE = "playback_risk_freeze"
_CONFLICT = "playback_115_ip_conflict"
_SURGE = "playback_123_50006_surge"
_SPIKE = "playback_failure_spike"
_ADVICE = {
    _FREEZE: "系统已自动将该账号临时隔离出播放池，期间由其余健康子号或灾备源承接。请到「网盘账号」检查今日流量和登录状态，冻结期内请勿频繁手动重扫。",
    _CONFLICT: "115 单账号在 120 分钟内仅允许同一公网出口播放。异地同时观看时，请到「设置 → 302 播放与反代 → 分流工作台」绑定播放子号或开启受控服务器中转。局域网反代请核对可信反代网段配置。",
    _SURGE: "123 网盘原文件直链触发边缘节点拦截。若写入频次已达上限，请到「分流工作台」为主号挂载 1~2 个 123 播放子号分摊秒传配额，或临时切换为外网服务器中转。",
    _SPIKE: "请打开「系统诊断 → 播放链路自检」检查异常账号与上游连通性。若单盘出现区域故障，可在「分流工作台」开启跨盘容灾。",
}


def _configure(config):
    global _config
    with _lock:
        if _config != config:
            _windows.clear()
            _cooldowns.clear()
            _egress.clear()
            _config = config
    return config


def get_config(db):
    return _store.load(db)


def save_config(db, config, user_id, ip):
    _store.save(db, config)
    audit.write_audit_log(db, actor_user_id=user_id, action="notify.risk_alerts.update",
                          target_type="system_config", target_id=_store.key, ip=ip, success=True)
    db.commit()
    return _configure(config)


@asynccontextmanager
async def lifespan(app):
    # Load once at startup, never on the first playback request.
    try:
        with session_scope(auto_commit=False) as db:
            _configure(get_config(db))
    except SQLAlchemyError as exc:
        logger.warning("Risk alert settings unavailable at startup (%s)", type(exc).__name__)
    yield


def _remember(mapping, key, value):
    mapping[key] = value
    mapping.move_to_end(key)
    if len(mapping) > 1024:
        mapping.popitem(last=False)


class _Window:
    """One bucket per occupied second. Each bucket is added and subtracted once."""
    def __init__(self):
        self.buckets = deque()
        self.counts = Counter()
        self.alerted = False

    def add(self, now, seconds, *labels):
        tick = int(now)
        while self.buckets and self.buckets[0][0] <= tick - seconds:
            for label, n in self.buckets.popleft()[1].items():
                self.counts[label] -= n
                if not self.counts[label]:
                    del self.counts[label]
        if not self.buckets or self.buckets[-1][0] != tick:
            self.buckets.append((tick, Counter()))
        for label in ("total", *labels):
            self.counts[label] += 1
            self.buckets[-1][1][label] += 1
        return self.counts


def _reached(key, now, seconds, threshold):
    # Only the Nth most recent occurrence can change the threshold decision.
    recent = _windows.get(key)
    if recent is None:
        recent = deque(maxlen=threshold)
    recent.append(now)
    _remember(_windows, key, recent)
    return len(recent) == threshold and recent[0] > now - seconds


def _claim(key, now):
    if now < _cooldowns.get(key, 0):
        return False
    _remember(_cooldowns, key, now + _config.cooldown_seconds)
    return True


def _subnet(raw):
    try:
        value = ip_address(str(raw)[:64])
    except ValueError:
        return "未知"
    if value.version == 6 and value.ipv4_mapped:
        value = value.ipv4_mapped
    if value.version == 4:
        return scrub_sensitive_text(".".join(str(value).split(".")[:2]) + ".*.*")
    return scrub_sensitive_text(":".join(ip_address(value.packed).exploded.split(":")[:3]) + ":*")


def _drive(raw):
    key = str(raw or "")[:32].strip().lower()
    return DL2_DRIVE_TYPE_TO_KEY.get(key, key if key in DL2_DRIVE_TYPE_TO_KEY.values() else "全局")


def _send(bind, event, aid, ctx, bypass):
    if not _config.enabled:
        return
    with session_scope(bind=getattr(bind, "engine", bind)) as db:
        db.info["notification_worker"] = True
        if aid:
            name = db.scalar(select(DriveAccount.name).where(DriveAccount.id == aid))
            label = scrub_sensitive_text(name, max_len=64)
            ctx["account_name"] = label if re.fullmatch(r"[\w \-#（）()]+", label) else f"账号 #{aid}"
        ctx = {key: scrub_sensitive_text(value) if isinstance(value, str) else value for key, value in ctx.items()}
        sender.send_runtime(db, "播放告警", ctx["reason"], event_key=event, ctx=ctx,
                            bypass_dedup=True, bypass_aggregate=True, bypass_quiet_hours=bypass)


def _submit(bind, event, aid, drive, reason, **fields):
    recovery = fields.get("status") == "已恢复"
    ctx = dict(reason=scrub_sensitive_text(reason, max_len=512), drive_type=drive, node_name="",
               action_advice="起播已恢复，无需处理。" if recovery else _ADVICE[event], **fields)
    bypass = _config.bypass_quiet_hours_for_critical and not recovery
    try:
        background_job_manager.submit_ephemeral(lambda: _send(bind, event, aid, ctx, bypass), name=event)
    except Exception as exc:
        logger.warning("Risk alert submission failed (%s)", type(exc).__name__)


@contextmanager
def remote_freeze(aid):
    # The synchronous Go RPC may call ledger-commit back before returning its ACK.
    with _lock:
        _pending_freezes[aid] += 1
    try:
        yield
    finally:
        with _lock:
            _pending_freezes[aid] -= 1
            if not _pending_freezes[aid]:
                del _pending_freezes[aid]


def on_freeze(aid, drive, seconds, reason, bind=None, *, ledger=False):
    if not _config.enabled or aid <= 0 or seconds <= 0:
        return
    drive = _drive(drive)
    text = scrub_sensitive_text(str(reason or "")[:512])
    key = (_FREEZE, aid, sha256(text.encode()).digest())
    with _lock:
        if ledger and _pending_freezes[aid]:
            return
        if not _claim(key, time.monotonic()):
            return
    # Never render provider-supplied free text, filenames, URLs or environment paths.
    label = "准入账本记录风控冻结" if ledger else "网盘服务触发风控"
    low_text = text.lower()
    for code, description in (
        ("5113", "账号今日播放流量已用完（5113）"),
        ("quota_exhausted", "账号今日播放流量已用完"),
        ("自用下载流量不足", "账号今日播放流量已用完"),
        ("50006", "123 网盘节点拦截直链（50006）"),
        ("replicarecoveryfailed", "临时副本恢复失败"),
        ("upstream_rate_limit", "网盘接口请求过频（限流）"),
        ("rate_limit", "网盘接口请求过频（限流）"),
        ("429", "网盘接口请求过频（限流）"),
        ("unauthorized", "账号登录状态已失效"),
        ("401", "账号登录状态已失效（401）"),
        ("403", "网盘拒绝播放访问（403）"),
    ):
        if code in low_text:
            label = description
            break
    _submit(bind, _FREEZE, aid, drive, label, freeze_seconds=int(seconds))
    if drive == "123" and ("50006" in text or "replicarecoveryfailed" in text.lower()):
        on_replica(aid, bind, failed=True)


def on_admission(aid, drive, viewer, reason, bind=None, *, allowed=False, cdn=False):
    if not _config.enabled or aid <= 0 or _drive(drive) != "115":
        return
    subnet = _subnet(viewer)
    key = (_CONFLICT, aid)
    with _lock:
        now = time.monotonic()
        if allowed:
            if subnet != "未知":
                _remember(_egress, aid, (now, subnet))
            _windows.pop(key, None)
            return
        reason = reason[:64].lower().replace(" ", "_")
        if not cdn and reason not in ("recent_ip_history", "egress_capacity"):
            return
        hits = _config.ip_conflict_threshold
        if not cdn and not _reached(key, now, _config.ip_conflict_window_seconds, hits):
            return
        if not _claim(key, now):
            return
        at, held = _egress.get(aid, (0, "未知"))
    if now - at > 7200:
        held = "未知"
    cause = "上游跨出口拒流（403）" if cdn else f"连续拦截 {hits} 次"
    _submit(bind, _CONFLICT, aid, "115", f"{cause}，当前持锁网段 {held}，新请求网段 {subnet}")


def on_replica(aid, bind=None, *, failed=False):
    if not _config.enabled or aid <= 0:
        return
    key = (_SURGE, aid)
    with _lock:
        now = time.monotonic()
        hits = _config.surge_threshold
        if not failed and not _reached(key, now, _config.surge_window_seconds, hits):
            return
        if not _claim(key, now):
            return
    reason = "临时副本恢复失败，请检查写入配额和秒传状态" if failed else f"错误 50006 已触发 {hits} 次临时副本自愈"
    _submit(bind, _SURGE, aid, "123", reason)


def _failure_sample(bind, drive, aid, code, failed):
    key = (_SPIKE, drive)
    with _lock:
        now, cfg = time.monotonic(), _config
        window = _windows.get(key) or _Window()
        _remember(_windows, key, window)
        labels = []
        if failed:
            labels.extend(("failed", str(code) if code == 403 or 500 <= code < 600 else "upstream_error"))
            if aid > 0 and (aid in window.counts or len(window.counts) < 32):
                labels.append(aid)
        counts = window.add(now, cfg.failure_window_seconds, *labels)
        total, errors = counts["total"], counts["failed"]
        pct = 100 * errors / total
        if window.alerted and total >= 5 and pct < min(5, cfg.failure_rate_pct):
            window.alerted = False
            _cooldowns.pop(key, None)
            status = "已恢复"
        elif total >= cfg.failure_min_samples and pct >= cfg.failure_rate_pct and _claim(key, now):
            window.alerted = True
            status = "失败率过高"
        else:
            return
        snapshot = counts.copy()
    codes = "、".join(f"{k} × {n}" for k, n in snapshot.items() if k not in ("total", "failed") and isinstance(k, str))
    accounts = "、".join(f"#{a}" for a in snapshot if isinstance(a, int))
    reason = f"最近 {cfg.failure_window_seconds} 秒，主要错误 {codes or '无'}，受影响账号 {accounts or '无记录'}"
    _submit(bind, _SPIKE, 0, drive, reason, status=status, sample_total=total, failed_count=errors,
            count=total - errors, failure_rate_pct=round(pct, 2))


def on_outcome(item, bind=None):
    if not _config.enabled or item.is_head or item.method.upper() == "HEAD" or item.status_code == 416:
        return
    statuses = {item.outcome, item.outcome_status}
    if "client_aborted" in statuses or "range_not_satisfiable" in statuses:
        return
    drive = _drive(item.resolved_drive_key or item.drive)
    aid, code = item.account_id, item.status_code
    reason = str(item.risk_reason or "").strip().lower().replace(" ", "_")
    if reason in {"client_aborted", "range_not_satisfiable"}:
        return
    if drive == "115":
        denial = reason if reason in {"recent_ip_history", "egress_capacity", "max_egress_reached"} else ""
        cdn = code == 403 and reason in {"cross_ip", "cross_egress", "viewer_ip_mismatch"}
        if denial or cdn:
            on_admission(aid, drive, item.client_ip, denial, bind, cdn=cdn)
        elif item.ok and 200 <= code < 400 and "admission_denied" not in statuses:
            on_admission(aid, drive, item.client_ip, "", bind, allowed=True)
    if drive == "123":
        if reason in {"replicarecoveryfailed", "recovery_failed", "pan123_50006_recovery_failed"}:
            on_replica(aid, bind, failed=True)
        elif reason in {"50006", "pan123_50006"} and not item.risk_freeze_sec:
            on_replica(aid, bind)
    if item.event_type not in ("", "playback", "revproxy", "webdav") or item.intent != "playback":
        return
    if statuses & {"admission_denied", "playback_unknown", "request_received", "admission_allowed", "link_resolved"}:
        return
    failed = code == 403 or 500 <= code < 600 or "upstream_error" in statuses
    if failed or (item.ok and 200 <= code < 400 and "playback_failed" not in statuses):
        _failure_sample(bind, drive, aid, code, failed)
