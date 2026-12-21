"""五类订阅的拉取结果与有界运行时诊断。业务行与诊断在同一事务写入。"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
from typing import Any

from requests import RequestException
from sqlalchemy import select
from sqlalchemy.orm import lazyload
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import not_found
from app.core.net_safety import humanize_adapter_error, scrub_sensitive_text
from app.core.subscription_http import trace_fetch
from app.db.session import after_session_commit, session_scope
from app.models.system_config import SystemConfig
from app.services.outbound_probe_coordinator import outbound_probe_coordinator

VALID_WITH_DATA = "VALID_WITH_DATA"
VALID_EMPTY_OR_304 = "VALID_EMPTY_OR_304"
TRANSIENT_OR_PARSE_ERROR = "TRANSIENT_OR_PARSE_ERROR"
CONFIG_KEY = "subscription_source_health_v1"
MAX_SOURCES = 64


@dataclass
class Batch:
    items: list[dict[str, Any]] = field(default_factory=list)
    raw: int = 0
    skipped: int = 0
    status: int | None = None
    error: str = ""
    warning: str = ""
    cursor: tuple | None = None
    shares: dict = field(default_factory=dict)


def fetch_batch(fetch) -> Batch:
    batch = Batch()
    with trace_fetch() as trace:
        try:
            fetch(batch)
        except SQLAlchemyError:
            raise
        except Exception as exc:
            message = humanize_adapter_error(exc) if isinstance(exc, RequestException) else str(exc)
            batch.error = scrub_sensitive_text(message, max_len=2000) or type(exc).__name__
            batch.items.clear()
            batch.status = batch.status or getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
        batch.status = batch.status or trace.status
        batch.raw = max(batch.raw, trace.raw_count, len(batch.items))
    return batch


def _persist(db, key, detail):
    # 首次写入也要串行化，避免并发同步覆盖另一源的诊断。
    if db.get_bind().dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
        stmt = insert(SystemConfig).values(config_key=CONFIG_KEY).on_conflict_do_nothing(index_elements=["config_key"])
    else:
        from sqlalchemy.dialects.mysql import insert
        stmt = insert(SystemConfig).values(config_key=CONFIG_KEY).on_duplicate_key_update(config_key=CONFIG_KEY)
    db.execute(stmt)
    row = db.scalar(select(SystemConfig).where(SystemConfig.config_key == CONFIG_KEY)
                    .with_for_update().execution_options(populate_existing=True))
    try:
        records = json.loads(row.config_json or "{}")
        if not isinstance(records, dict):
            raise ValueError("invalid snapshot")
    except ValueError:
        logging.getLogger(__name__).warning("订阅健康快照格式异常，重建运行时快照")
        records = {}
    records.pop(key, None)
    records[key] = detail
    # 除条数外给 MySQL TEXT 的加密、Base64 包装留出空间。
    while len(records) > MAX_SOURCES or len(json.dumps(records, ensure_ascii=False).encode()) > 40000:
        records.pop(next(iter(records)))
    row.config_json = json.dumps(records, ensure_ascii=False)
    db.flush()


def _update_health_fields(row, batch):
    row.consecutive_failures = int(row.consecutive_failures or 0) + 1 if batch.error else 0
    row.last_error = scrub_sensitive_text(batch.error or (batch.warning if batch.items else ""), max_len=2000) or None


def record_health(db, kind, source_id, batch, row=None):
    failed = bool(batch.error)
    valid = 0 if failed else len(batch.items)
    if failed:
        result, reason = TRANSIENT_OR_PARSE_ERROR, "upstream_error"
    elif valid:
        result, reason = VALID_WITH_DATA, "with_data"
    elif batch.status == 304:
        result, reason = VALID_EMPTY_OR_304, "http_304_not_modified"
    else:
        result = VALID_EMPTY_OR_304
        reason = "filtered_zero_match" if batch.raw else "upstream_empty_list"
    if row is not None:
        _update_health_fields(row, batch)
    key = f"subscription:{kind}:{source_id}"
    detail = dict(source_kind=kind, source_id=source_id, last_attempt_at=datetime.now(timezone.utc).isoformat(),
                  last_result_kind=result, last_http_status=batch.status, raw_count=batch.raw, valid_count=valid,
                  reason_code=reason, last_reason=scrub_sensitive_text(batch.error or batch.warning or reason, max_len=240))
    _persist(db, key, detail)
    after_session_commit(db, lambda: outbound_probe_coordinator.record_observation(
        key, detail, failed=failed, limit=MAX_SOURCES,
    ))


def scope(db):
    return nullcontext(db) if db is not None else session_scope()


def run_sync(db, model, sub_id, kind, label, fetch, apply, *, force_half_open: bool = False):
    """手动入口 db=None，读出的标量随会话关闭脱离 ORM。直调保留调用方事务所有权；熔断期默认短路。"""
    key = f"subscription:{kind}:{int(sub_id)}"
    if not force_half_open:
        is_open, remaining_s, open_reason = outbound_probe_coordinator.is_open(key)
        if is_open:
            rem = max(1, int(round(remaining_s)))
            suffix = f"：{scrub_sensitive_text(open_reason, max_len=120)}" if open_reason else ""
            message = f"{label}订阅源连续失败已熔断冷却（约 {rem} 秒后重试）{suffix}"
            return {
                "ok": False,
                "skipped_circuit_open": True,
                "cooldown_remaining_s": rem,
                "error": message,
                "message": message,
            }

    def load(session, *, lock=False):
        row = session.get(model, int(sub_id), with_for_update=lock, options=[lazyload("*")])
        if row is None:
            raise not_found(f"{kind.upper()}_SUB_NOT_FOUND", f"{label}订阅不存在")
        return row

    if db is None:
        with session_scope(auto_commit=False) as reader:
            snapshot = load(reader)
    else:
        snapshot = load(db)
    batch = fetch_batch(lambda b: fetch(snapshot, b))
    with scope(db) as writer:
        row = load(writer, lock=True) if db is None else snapshot
        if db is None and any(getattr(row, c.key) != getattr(snapshot, c.key) for c in model.__table__.columns):
            message = "同步期间订阅已变更，请重新同步"
            return {"ok": False, "error": message, "message": message}
        # apply 序列化返回值时需要最新计数，成功后才登记诊断，避免调用方捕获异常后提交。
        _update_health_fields(row, batch)
        result = apply(writer, row, batch)
        record_health(writer, kind, row.id, batch)
        return result
