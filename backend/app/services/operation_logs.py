"""F-037 统一运行日志中心服务：跨模块记录、分页查询、汇总统计与过期清理。"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
import time
from typing import Any, Iterator

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.orm import Session, lazyload

from app.db.session import SessionLocal
from app.models.operation_log import OperationLog, OperationLogEntry
from app.models.task import Task

logger = logging.getLogger(__name__)

DRAMA_EVENTS = {
    "drama_auto_search": ("auto_search", "自动搜源"),
    "drama_share_repair": ("share_repair", "自动换链"),
    "drama_magnet_fallback": ("magnet_fallback", "磁力兜底"),
}

OPERATION_MODULES: tuple[tuple[str, str], ...] = (
    ("dl302_strm", "STRM 生成"),
    ("dl302_cas", "CAS 生成"),
    ("dl2", "302 直链播放"),
    ("edge_gateway", "外部边缘网关"),
    ("strm_scrape", "NFO 刮削"),
    ("lsdir_cache", "目录缓存"),
    ("lsdir_scan", "网盘目录扫描"),
    ("drive_lsdir_scan", "网盘全量扫描"),
    ("tmdb_cache", "TMDB 缓存"),
    ("notify", "通知推送"),
    ("subscription", "订阅同步"),
    ("hdhive", "HDHive 签到"),
    ("playback_ingest", "播放采集"),
    ("workflow", "工作流"),
    ("monitor_organize", "监控整理"),
    ("organize_records", "整理记录"),
    ("organize_redundant", "冗余区整理"),
    ("drama", "追剧转存"),
    ("drama_share_repair", "追剧链接修复"),
    ("drama_magnet_fallback", "追剧磁力补存"),
    ("library_migrate", "媒体库迁移"),
    ("drama_quality_policy", "画质与洗版策略"),
    ("drama_auto_search", "任务自动追更"),
    ("resource_search", "资源搜索"),
    ("backup", "备份与配置"),
    ("strm_health", "STRM 巡检"),
    ("strm_rewrite", "STRM 改址"),
    ("strm_sync", "STRM 同步"),
    ("strm_reconcile", "STRM 孤儿对账"),
    ("library_dedup", "媒体库精准去重"),
    ("library_delete", "媒体库文件清理"),
    ("library_repair", "库内重整"),
    ("bluray_migrate", "蓝光目录迁移"),
    ("drive_account", "网盘账号"),
    ("drive_probe", "网盘账号探活"),
    ("account_select", "账号调度"),
    ("drive_trash", "网盘回收站"),
    ("file_manager", "网盘文件管理"),
    ("keyword_sub", "关键词订阅"),
    ("rss_sub", "RSS 订阅"),
    ("tmdb_sub", "TMDB 榜单订阅"),
    ("magnet_subscription", "磁力订阅"),
    ("offline", "离线监控"),
    ("offline_download", "磁力离线"),
    ("offline_downloads", "离线下载任务"),
    ("offline_ad_filter", "离线广告过滤"),
    ("outbound", "出站代理"),
    ("emby_webhook", "Emby 回调联动"),
    ("maintenance", "保留期清理"),
    ("scheduler", "定时调度"),
    ("template", "任务模板"),
    ("reconcile", "三方对账"),
    ("library_health", "库健康周报"),
    ("sync", "网盘同步"),
    ("selfcheck", "系统体检"),
    ("credentials", "凭据安全"),
    ("auth", "登录与会话"),
    ("plugins", "扩展插件"),
    ("webpush", "浏览器推送"),
    ("telegram", "Telegram 通知"),
    ("telegram_capture", "TG 频道捕链"),
    ("system", "系统运行"),
)
OPERATION_MODULE_LABELS = dict(OPERATION_MODULES)


def get_operation_module_label(module: str) -> str:
    key = str(module or "").strip()
    return OPERATION_MODULE_LABELS.get(key, key)


def list_operation_modules(db: Session | None = None) -> list[dict[str, str]]:
    """返回完整运行日志模块下拉选项（静态注册表 + 数据库已出现模块动态合并，去重保序）。"""
    seen: set[str] = set()
    options: list[dict[str, str]] = []
    for code, label in OPERATION_MODULES:
        if code not in seen:
            seen.add(code)
            options.append({"code": code, "label": label})
    if db is not None:
        try:
            db_mods = db.scalars(select(OperationLog.module).distinct().order_by(OperationLog.module.asc())).all()
            for raw_mod in db_mods:
                code = str(raw_mod or "").strip()
                if code and code not in seen:
                    seen.add(code)
                    options.append({"code": code, "label": get_operation_module_label(code)})
        except Exception as exc:
            logger.debug("动态枚举 operation_logs 模块列表失败: %s", exc)
    return options


def _now() -> datetime:
    return datetime.now(timezone.utc)


_DETAIL_JSON_MAX_BYTES = 60000  # 严守 MySQL TEXT 65535 字节硬上限并留余量，且保证 100% 合法 JSON


def safe_load_detail_json(raw: str | None) -> dict[str, Any]:
    """安全解析 OperationLog.detail_json：兼容历史被截残的旧行，绝不抛 JSONDecodeError 致 500。"""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except Exception as exc:
        logger.warning("OperationLog.detail_json 解析失败（可能为历史版本超长截断行）: %s", exc)
        return {"_corrupted": True, "_raw_preview": str(raw)[:512]}


def _json_utf8_len(text: str) -> int:
    return len(text.encode("utf-8", errors="ignore"))


def _shrink_detail_structurally(detail: Any, max_bytes: int) -> str:
    """结构化裁剪大体积 dict/list，保证输出始终为合法 JSON 且不超过 max_bytes。"""
    if isinstance(detail, dict):
        work = dict(detail)
        # 优先对已知大列表字段做二分裁剪，保留摘要与元数据完整
        list_keys = [k for k in ("items", "records", "moves", "entries", "files", "results") if isinstance(work.get(k), list)]
        # 也兜底收集其他任意 list 字段（按元素数量倒序）
        for k, v in sorted(work.items(), key=lambda kv: len(kv[1]) if isinstance(kv[1], list) else -1, reverse=True):
            if isinstance(v, list) and k not in list_keys and len(v) > 0:
                list_keys.append(k)
        for lk in list_keys:
            orig_list = work[lk]
            total_n = len(orig_list)
            lo, hi = 0, total_n
            best_kept = 0
            while lo <= hi:
                mid = (lo + hi) // 2
                work[lk] = orig_list[:mid]
                work["_truncated"] = True
                work[f"_{lk}_total"] = total_n
                work[f"_{lk}_omitted"] = total_n - mid
                cand = json.dumps(work, ensure_ascii=False, default=str)
                if _json_utf8_len(cand) <= max_bytes:
                    best_kept = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            work[lk] = orig_list[:best_kept]
            work["_truncated"] = True
            work[f"_{lk}_total"] = total_n
            work[f"_{lk}_omitted"] = total_n - best_kept
            cand = json.dumps(work, ensure_ascii=False, default=str)
            if _json_utf8_len(cand) <= max_bytes:
                return cand
        # 若去掉大列表仍超限，裁剪超长字符串字段
        for k, v in list(work.items()):
            if isinstance(v, str) and len(v) > 2048:
                work[k] = v[:2048] + "...(truncated)"
                work["_truncated"] = True
        cand = json.dumps(work, ensure_ascii=False, default=str)
        if _json_utf8_len(cand) <= max_bytes:
            return cand
        # 最终保底：保留标量元数据，确保合法 JSON
        compact = {
            k: v
            for k, v in work.items()
            if isinstance(v, (str, int, float, bool)) or v is None
        }
        compact["_truncated"] = True
        cand2 = json.dumps(compact, ensure_ascii=False, default=str)
        if _json_utf8_len(cand2) <= max_bytes:
            return cand2
        return json.dumps({"_truncated": True, "summary": str(compact.get("summary") or "")[:512]}, ensure_ascii=False)
    if isinstance(detail, list):
        total_n = len(detail)
        lo, hi = 0, total_n
        best_json = json.dumps({"_truncated": True, "_total": total_n, "items": []}, ensure_ascii=False)
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = json.dumps(
                {"_truncated": True, "_total": total_n, "_omitted": total_n - mid, "items": detail[:mid]},
                ensure_ascii=False,
                default=str,
            )
            if _json_utf8_len(cand) <= max_bytes:
                best_json = cand
                lo = mid + 1
            else:
                hi = mid - 1
        return best_json
    return json.dumps({"_truncated": True, "value": str(detail)[:4096]}, ensure_ascii=False)


def _safe_json(detail: Any, *, max_bytes: int = _DETAIL_JSON_MAX_BYTES) -> str | None:
    if detail is None:
        return None
    try:
        raw = json.dumps(detail, ensure_ascii=False, default=str)
        if _json_utf8_len(raw) <= max_bytes:
            return raw
        return _shrink_detail_structurally(detail, max_bytes)
    except Exception as exc:
        logger.debug("OperationLog detail_json 序列化异常，回退文本包装: %s", exc)
        return json.dumps({"_serialization_fallback": True, "value": str(detail)[:4096]}, ensure_ascii=False)


_REPAIR_STAGE = "repair_receipt"


def store_repair_detail(row: OperationLog, detail: dict) -> None:
    """Keep the whole batch, including long paths and diagnostic lists, within MySQL TEXT limits."""
    records = detail["records"]
    state = {k: detail[k] for k in ("rolled_back", "rolled_back_at") if k in detail}
    counts = {k: detail.get(k, len(records)) for k in ("expected_count", "recorded_count")}
    detail = {k: v for k, v in detail.items() if k not in state and k not in counts
              and k not in ("receipt_chunks", "receipt_sha256")}
    payload = json.dumps(detail, ensure_ascii=False, default=str, separators=(",", ":"))
    header = {
        **state,
        **counts,
        "receipt_sha256": hashlib.sha256(payload.encode()).hexdigest(),
        "receipt_chunks": 0,
    }
    inline = json.dumps({**detail, **header}, ensure_ascii=False, default=str, separators=(",", ":"))
    chunks = []
    if _json_utf8_len(inline) > _DETAIL_JSON_MAX_BYTES - 256:
        # A Unicode code point uses at most four UTF-8 bytes. Split even a single oversized record safely.
        width = _DETAIL_JSON_MAX_BYTES // 4
        chunks = [payload[i:i + width] for i in range(0, len(payload), width)]
        header.update({key: detail[key] for key in (
            "root", "account_id", "account_name", "dry_run", "moved", "renamed", "failed", "skipped",
        ) if key in detail})
        header["receipt_chunks"] = len(chunks)
        inline = json.dumps(header, ensure_ascii=False)
    if _json_utf8_len(inline) > _DETAIL_JSON_MAX_BYTES:
        raise ValueError("重整批次摘要超出存储限制")
    row.detail_json = inline
    existing = [entry for entry in row.entries if entry.stage == _REPAIR_STAGE]
    for i, message in enumerate(chunks):
        if i < len(existing):
            existing[i].message = message
        else:
            row.entries.append(OperationLogEntry(seq=i + 1, stage=_REPAIR_STAGE, message=message))
    for entry in existing[len(chunks):]:
        row.entries.remove(entry)


def read_repair_detail(row: OperationLog) -> dict:
    """Validate linked rows and legacy truncation markers before any remote operation."""
    header = safe_load_detail_json(row.detail_json)
    count = header.get("receipt_chunks", 0)
    if type(count) is not int or count < 0:
        raise ValueError("重整记录分段数量无效")
    parts = [e for e in row.entries if e.stage == _REPAIR_STAGE]
    if len(parts) != count or any(e.seq != i for i, e in enumerate(parts, 1)):
        raise ValueError("重整记录分段缺失或顺序错误")
    detail = header
    if parts:
        payload = "".join(e.message for e in parts)
        detail = safe_load_detail_json(payload)
    else:
        metadata = {"expected_count", "recorded_count", "receipt_sha256", "receipt_chunks",
                    "rolled_back", "rolled_back_at"}
        payload = json.dumps({k: v for k, v in detail.items() if k not in metadata},
                             ensure_ascii=False, separators=(",", ":"))
    if any(k in header for k in ("receipt_sha256", "receipt_chunks", "expected_count", "recorded_count")):
        if not header.get("receipt_sha256") or hashlib.sha256(payload.encode()).hexdigest() != header["receipt_sha256"]:
            raise ValueError("重整记录校验失败")
        if not {"expected_count", "recorded_count", "receipt_chunks"} <= header.keys():
            raise ValueError("重整记录缺少数量")
    elif "_records_total" not in header and not {"moved", "renamed"} <= header.keys():
        raise ValueError("历史批次缺少可核对的操作总数")
    records = detail.get("records")
    for data in (header, detail):
        if (not isinstance(records, list) or any(data.get(k) for k in (
                "_corrupted", "_truncated", "_records_omitted", "_serialization_fallback"))
                or any(type(data[k]) is not int or data[k] != len(records)
                       for k in ("expected_count", "recorded_count", "_records_total") if k in data)):
            raise ValueError("重整记录数量不符或已截断")
    return {**header, **detail}


class OperationRunHandle:
    """单次模块运行的日志句柄，自动统计耗时并在退出时安全落库。"""

    def __init__(
        self,
        *,
        module: str,
        action: str,
        trigger: str = "manual",
        target_type: str | None = None,
        target_id: str | None = None,
        target_name: str | None = None,
    ) -> None:
        self.module = str(module or "system")[:48]
        self.action = str(action or "run")[:64]
        self.trigger = str(trigger or "manual")[:32]
        self.target_type = str(target_type)[:48] if target_type else None
        self.target_id = str(target_id)[:128] if target_id else None
        self.target_name = str(target_name)[:255] if target_name else None
        self.status = "success"
        self.summary: str | None = None
        self.detail: Any = None
        self.error_message: str | None = None
        self.entries: list[tuple[str, str | None, str]] = []
        self._started_at = _now()
        self._started_mono = time.monotonic()

    def log(self, message: str, *, level: str = "INFO", stage: str | None = None) -> None:
        text = str(message or "").strip()
        if not text:
            return
        self.entries.append((str(level or "INFO").upper()[:16], str(stage)[:64] if stage else None, text))

    def set_result(
        self,
        *,
        status: str,
        summary: str | None = None,
        detail: Any = None,
        error_message: str | None = None,
    ) -> None:
        self.status = str(status or "success")[:16]
        if summary is not None:
            self.summary = str(summary)
        if detail is not None:
            self.detail = detail
        if error_message is not None:
            self.error_message = str(error_message)


def _write_operation_log_once(
    sess: Session,
    *,
    own_session: bool,
    module: str,
    action: str,
    status: str,
    trigger: str,
    target_type: str | None,
    target_id: str | None,
    target_name: str | None,
    summary: str | None,
    detail: Any,
    error_message: str | None,
    duration_ms: int,
    entries: list[tuple[str, str | None, str]] | list[str] | None,
    started_at: datetime | None,
    finished_at: datetime | None,
) -> int:
    now = _now()
    # All search, repair and fallback writers share this path. Preserve an explicit
    # identity when a background job finishes after a task has been replaced.
    if (module in DRAMA_EVENTS and target_type == "task" and str(target_id).isdecimal()
            and (detail is None or isinstance(detail, dict)) and "task_uid" not in (detail or {})):
        task = sess.get(Task, int(target_id), options=[lazyload(Task.executions)])
        if task is not None:
            detail = {**(detail or {}), "task_uid": task.task_uid}
    row = OperationLog(
        module=str(module or "system")[:48],
        action=str(action or "run")[:64],
        target_type=str(target_type)[:48] if target_type else None,
        target_id=str(target_id)[:128] if target_id else None,
        target_name=str(target_name)[:255] if target_name else None,
        trigger=str(trigger or "manual")[:32],
        status=str(status or "success")[:16],
        summary=str(summary)[:4096] if summary else None,
        detail_json=None,
        error_message=str(error_message)[:4096] if error_message else None,
        duration_ms=max(0, int(duration_ms or 0)),
        started_at=started_at or now,
        finished_at=finished_at or now,
    )
    if module == "library_repair" and action == "apply" and isinstance(detail, dict) and isinstance(detail.get("records"), list):
        store_repair_detail(row, detail)
    else:
        row.detail_json = _safe_json(detail)
    sess.add(row)
    sess.flush()

    for idx, item in enumerate(entries or [], start=1):
        if isinstance(item, tuple):
            lvl, stg, msg = item[0], item[1], item[2]
        elif isinstance(item, dict):
            lvl = str(item.get("level") or "INFO")
            stg = str(item.get("stage")) if item.get("stage") else None
            msg = str(item.get("message") or "")
        else:
            lvl, stg, msg = "INFO", None, str(item)
        text = str(msg or "").strip()
        if not text:
            continue
        sess.add(
            OperationLogEntry(
                log_id=row.id,
                seq=idx,
                level=str(lvl or "INFO").upper()[:16],
                stage=str(stg)[:64] if stg else None,
                message=text,
            )
        )
    if own_session:
        sess.commit()
    else:
        sess.flush()
    return int(row.id)


def write_operation_log(
    db: Session | None,
    *,
    module: str,
    action: str,
    status: str = "success",
    trigger: str = "manual",
    target_type: str | None = None,
    target_id: str | None = None,
    target_name: str | None = None,
    summary: str | None = None,
    detail: Any = None,
    error_message: str | None = None,
    duration_ms: int = 0,
    entries: list[tuple[str, str | None, str]] | list[str] | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> int | None:
    """外部事务的失败由调用方处理。只有自建会话可在撞锁时回滚并重试。"""
    from app.db.session import is_lock_error

    if db is not None:
        return _write_operation_log_once(
            db, own_session=False, module=module, action=action, status=status, trigger=trigger,
            target_type=target_type, target_id=target_id, target_name=target_name, summary=summary,
            detail=detail, error_message=error_message, duration_ms=duration_ms, entries=entries,
            started_at=started_at, finished_at=finished_at,
        )

    for attempt in range(3):
        sess = SessionLocal()
        try:
            return _write_operation_log_once(
                sess,
                own_session=True,
                module=module,
                action=action,
                status=status,
                trigger=trigger,
                target_type=target_type,
                target_id=target_id,
                target_name=target_name,
                summary=summary,
                detail=detail,
                error_message=error_message,
                duration_ms=duration_ms,
                entries=entries,
                started_at=started_at,
                finished_at=finished_at,
            )
        except Exception as exc:
            try:
                sess.rollback()
            except Exception as rb_exc:
                logger.debug("operation_logs retry rollback failed: %s", rb_exc)
            if is_lock_error(exc) and attempt < 2:
                time.sleep(0.15 * (attempt + 1))
                continue
            logger.warning("写入运行日志失败 module=%s action=%s: %s", module, action, exc)
            return None
        finally:
            sess.close()
    return None


@contextmanager
def record_operation(
    db: Session | None,
    *,
    module: str,
    action: str,
    trigger: str = "manual",
    target_type: str | None = None,
    target_id: str | None = None,
    target_name: str | None = None,
) -> Iterator[OperationRunHandle]:
    handle = OperationRunHandle(
        module=module,
        action=action,
        trigger=trigger,
        target_type=target_type,
        target_id=target_id,
        target_name=target_name,
    )
    try:
        yield handle
    except Exception as exc:
        handle.status = "failed"
        handle.error_message = str(exc)
        handle.log(f"执行异常：{exc}", level="ERROR", stage="exception")
        raise
    finally:
        elapsed_ms = int((time.monotonic() - handle._started_mono) * 1000)
        write_operation_log(
            db,
            module=handle.module,
            action=handle.action,
            status=handle.status,
            trigger=handle.trigger,
            target_type=handle.target_type,
            target_id=handle.target_id,
            target_name=handle.target_name,
            summary=handle.summary,
            detail=handle.detail,
            error_message=handle.error_message,
            duration_ms=elapsed_ms,
            entries=handle.entries,
            started_at=handle._started_at,
            finished_at=_now(),
        )


def list_operation_logs(
    db: Session,
    *,
    module: str | None = None,
    action: str | None = None,
    status: str | None = None,
    trigger: str | None = None,
    target_id: str | None = None,
    q: str | None = None,
    hours: int | None = None,
    page: int = 1,
    page_size: int = 30,
) -> dict[str, Any]:
    stmt = select(OperationLog)
    module = (module or "").strip()
    if module:
        stmt = stmt.where(OperationLog.module == module)
    actions = {token.strip() for token in (action or "").split(",") if token.strip()}
    if actions:
        # 运行日志通常只存动作名，筛选条件也可能带有模块前缀。
        exact = actions.copy()
        scoped = []
        for token in actions:
            prefix, _, bare = token.partition(".")
            if module:
                if prefix == module and bare:
                    exact.add(bare)
                else:
                    exact.add(f"{module}.{token}")
            elif prefix and bare:
                scoped.append(and_(OperationLog.module == prefix, OperationLog.action == bare))
        stmt = stmt.where(or_(OperationLog.action.in_(exact), *scoped))
    if status and status.strip():
        stmt = stmt.where(OperationLog.status == status.strip())
    if trigger and trigger.strip():
        stmt = stmt.where(OperationLog.trigger == trigger.strip())
    if target_id and target_id.strip():
        stmt = stmt.where(OperationLog.target_id == target_id.strip())
    if hours and hours > 0:
        cutoff = _now() - timedelta(hours=int(hours))
        stmt = stmt.where(OperationLog.started_at >= cutoff)
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                OperationLog.action.ilike(like),
                OperationLog.target_name.ilike(like),
                OperationLog.summary.ilike(like),
                OperationLog.error_message.ilike(like),
            )
        )

    total = int(db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0)
    p = max(1, int(page))
    ps = max(1, min(200, int(page_size)))
    rows = list(
        db.scalars(stmt.order_by(OperationLog.id.desc()).offset((p - 1) * ps).limit(ps)).all()
    )
    return {"total": total, "page": p, "page_size": ps, "items": rows}


def _is_expected_failure_log(row: OperationLog) -> bool:
    """v2.22 R2-123: 判定是否为预期失败（健康探测 probe 或预期 4xx 校验失败），不计入首页 24h 非预期异常口径。"""
    mod = str(getattr(row, "module", "") or "").strip().lower()
    act = str(getattr(row, "action", "") or "").strip().lower()
    if mod in {"probe", "health_probe"} or "probe" in act:
        return True
    detail_raw = str(getattr(row, "detail_json", "") or "").strip()
    if detail_raw:
        try:
            detail = json.loads(detail_raw)
            if isinstance(detail, dict):
                if detail.get("expected_4xx") is True:
                    return True
                for k in ("http_status", "status_code"):
                    st = detail.get(k)
                    if isinstance(st, int) and 400 <= st < 500:
                        return True
        except Exception as exc:
            logger.debug("解析 operation_log detail_json 跳过 id=%s err=%s", getattr(row, "id", None), exc)
    err_msg = str(getattr(row, "error_message", "") or "").strip()
    if err_msg and re.search(r"\b(?:http[\s/:]+)?4[0-4]\d\b", err_msg, re.I):
        return True
    return False


def get_operation_logs_summary(db: Session, *, hours: int = 24) -> dict[str, Any]:
    from app.services import ui_ack

    cutoff = _now() - timedelta(hours=max(1, min(24 * 90, int(hours))))
    rows = list(db.scalars(select(OperationLog).where(OperationLog.started_at >= cutoff)).all())
    ack_state = ui_ack.get_ack_state(db)
    acked_until_id = int(ack_state.get("until_id") or 0)

    by_module: dict[str, dict[str, int]] = {}
    by_status: dict[str, int] = {}
    failed_new = 0
    expected_failed_excluded = 0
    for r in rows:
        is_expected_fail = r.status == "failed" and _is_expected_failure_log(r)
        if is_expected_fail:
            expected_failed_excluded += 1
        else:
            by_status[r.status] = by_status.get(r.status, 0) + 1
            if r.status == "failed" and int(r.id or 0) > acked_until_id:
                failed_new += 1
        bucket = by_module.setdefault(r.module, {"total": 0, "success": 0, "failed": 0, "partial": 0, "skipped": 0})
        bucket["total"] += 1
        if r.status in bucket and not is_expected_fail:
            bucket[r.status] += 1
    modules_out = [
        {
            "key": key,
            "label": label,
            **(by_module.get(key) or {"total": 0, "success": 0, "failed": 0, "partial": 0, "skipped": 0}),
        }
        for key, label in OPERATION_MODULES
    ]
    return {
        "hours": int(hours),
        "total": len(rows),
        "by_status": by_status,
        "failed_new": failed_new,
        "expected_failed_excluded": expected_failed_excluded,
        "scope_detail": "仅统计非预期失败（已排除健康探测 probe 与预期 4xx 错误）",
        "acked_until_id": acked_until_id,
        "acked_at": ack_state.get("until_at"),
        "modules": modules_out,
    }


def purge_operation_logs(db: Session, *, retention_days: int = 30) -> int:
    cutoff = _now() - timedelta(days=max(1, int(retention_days)))
    res = db.execute(delete(OperationLog).where(OperationLog.started_at < cutoff))
    return int(getattr(res, "rowcount", 0) or 0)


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.astimezone(timezone.utc).isoformat()


def _elapsed_ms_since(dt: datetime | None, now_utc: datetime) -> int:
    if dt is None:
        return 0
    aware = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return max(0, int(round((now_utc - aware).total_seconds() * 1000)))


def list_running_operations(db: Session) -> dict[str, Any]:
    """F-076: 零写库实时聚合 5 个运行态来源（内存心跳 / 监控整理 / 工作流 / 库内重整 / 调度器）。"""
    from app.models.monitor_organize_run import MonitorOrganizeRun
    from app.models.monitor_organize_task import MonitorOrganizeTask
    from app.services import library_repair, task_heartbeat

    now_utc = _now()
    items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    # 1. 内存心跳注册表（工作流步骤 / STRM 自动重建 / 定时调度长任务等）
    # 当路由外层 @long_task 与内部细粒度服务同时登记相同 (module, action) 时，优先展示带真实进度的内层心跳，
    # 避免前端 .find() 永远命中外层固定的 "正在执行 (0/0)" 导致进度条卡死。
    hb_snap = task_heartbeat.snapshot_active_tasks()
    raw_hb_tasks = list(hb_snap.get("tasks") or [])
    detailed_pairs: set[tuple[str, str]] = set()
    for t in raw_hb_tasks:
        t_kind = str(t.get("kind") or "")
        if t_kind != "long_task":
            detailed_pairs.add((str(t.get("module") or t_kind or "system"), str(t.get("action") or t.get("stage") or "run")))

    for t in raw_hb_tasks:
        tid = str(t.get("task_id") or "")
        if not tid or tid in seen_keys:
            continue
        t_kind = str(t.get("kind") or "")
        mod = str(t.get("module") or t_kind or "system")
        act = str(t.get("action") or t.get("stage") or "run")
        if t_kind == "long_task" and (mod, act) in detailed_pairs:
            continue
        seen_keys.add(tid)
        raw_prog = t.get("progress")
        prog_text = t.get("progress_text")
        if isinstance(raw_prog, dict):
            prog_obj = {
                "stage": str(raw_prog.get("stage") or t.get("stage") or ""),
                "done": int(raw_prog.get("done") or 0),
                "total": int(raw_prog.get("total") or 0),
                "message": str(raw_prog.get("message") or prog_text or ""),
            }
            if prog_text is None:
                prog_text = prog_obj["message"] or None
        else:
            prog_text = str(raw_prog) if raw_prog else (str(prog_text) if prog_text else None)
            prog_obj = {
                "stage": str(t.get("stage") or ""),
                "done": int(t.get("progress_done") or 0),
                "total": int(t.get("progress_total") or 0),
                "message": prog_text or "",
            }
        items.append(
            {
                "id": tid,
                "source": "heartbeat",
                "module": mod,
                "module_label": OPERATION_MODULE_LABELS.get(mod, mod),
                "action": act,
                "name": str(t.get("name") or tid),
                "started_at": t.get("started_at"),
                "elapsed_ms": int(t.get("elapsed_ms") or round(float(t.get("elapsed_seconds") or 0.0) * 1000)),
                "stage": str(t.get("stage") or ""),
                "progress": prog_obj,
                "progress_text": prog_text,
                "stale": bool(t.get("timed_out") or float(t.get("seconds_since_heartbeat") or 0.0) > 120.0),
                "stoppable": bool(t.get("stoppable")),
                "stop_target": t.get("stop_target"),
            }
        )

    # 2. monitor_organize_runs (status=running)
    try:
        org_rows = list(
            db.scalars(
                select(MonitorOrganizeRun)
                .where(MonitorOrganizeRun.status == "running")
                .order_by(MonitorOrganizeRun.id.desc())
                .limit(20)
            ).all()
        )
        for r in org_rows:
            key = f"monitor_organize_run:{r.id}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            task_row = db.get(MonitorOrganizeTask, int(r.task_id)) if r.task_id else None
            tname = str(getattr(task_row, "name", "") or f"整理任务 #{r.task_id}")
            elapsed_ms = _elapsed_ms_since(r.started_at, now_utc)
            items.append(
                {
                    "id": key,
                    "source": "monitor_organize_runs",
                    "module": "monitor_organize",
                    "module_label": OPERATION_MODULE_LABELS.get("monitor_organize", "监控整理"),
                    "action": str(r.mode or "apply"),
                    "name": tname,
                    "started_at": _iso_utc(r.started_at),
                    "elapsed_ms": elapsed_ms,
                    "stage": str(r.mode or "running"),
                    "progress": None,
                    "stale": elapsed_ms > 600_000,
                    "stoppable": True,
                    "stop_target": f"monitor_organize_run:{r.id}",
                }
            )
    except Exception as exc:
        logger.debug("list_running_operations monitor_organize_runs failed: %s", exc)

    # 3. library_repair 活跃批次
    try:
        rep_state = library_repair.get_repair_state()
        for batch in rep_state.get("active_batches") or []:
            root_path = str(batch.get("root") or "/媒体库")
            key = f"library_repair:{root_path}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            started_str = batch.get("started_at")
            elapsed_ms = 0
            if started_str:
                try:
                    dt = datetime.fromisoformat(str(started_str))
                    elapsed_ms = _elapsed_ms_since(dt, now_utc)
                except Exception:
                    elapsed_ms = 0
            total = int(batch.get("total") or 0)
            items.append(
                {
                    "id": key,
                    "source": "library_repair",
                    "module": "library_repair",
                    "module_label": OPERATION_MODULE_LABELS.get("library_repair", "库内重整"),
                    "action": "apply",
                    "name": f"库内重整 {root_path}",
                    "started_at": started_str,
                    "elapsed_ms": elapsed_ms,
                    "stage": "applying",
                    "progress": {
                        "stage": "applying",
                        "done": 0,
                        "total": total,
                        "message": f"0/{total}" if total > 0 else "",
                    },
                    "progress_text": f"0/{total}" if total > 0 else None,
                    "stale": elapsed_ms > 600_000,
                    "stoppable": False,
                    "stop_target": None,
                }
            )
    except Exception as exc:
        logger.debug("list_running_operations library_repair failed: %s", exc)

    # 5. APScheduler 正在执行的作业（若未在心跳表中登记则补充展示）
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager

        sched = getattr(task_scheduler_manager, "scheduler", None)
        if sched is not None:
            for job in list(sched.get_jobs() or []):
                if getattr(job, "next_run_time", None) is not None:
                    # 仅对明确有正在执行实例的作业补充（APScheduler 内部 _instances 计数 > 0）
                    instances = int(getattr(sched, "_instances", {}).get(job.id, 0) or 0)
                    if instances <= 0:
                        continue
                    key = f"scheduler:{job.id}"
                    if key in seen_keys or f"scheduler:run_{job.id}" in seen_keys:
                        continue
                    seen_keys.add(key)
                    items.append(
                        {
                            "id": key,
                            "source": "apscheduler",
                            "module": "scheduler",
                            "module_label": OPERATION_MODULE_LABELS.get("scheduler", "定时调度"),
                            "action": str(job.id),
                            "name": str(getattr(job, "name", None) or job.id),
                            "started_at": now_utc.isoformat(),
                            "elapsed_ms": 0,
                            "stage": "scheduled_job",
                            "progress": None,
                            "stale": False,
                            "stoppable": False,
                            "stop_target": None,
                        }
                    )
    except Exception as exc:
        logger.debug("list_running_operations apscheduler failed: %s", exc)

    items.sort(key=lambda x: (-int(x.get("elapsed_ms") or 0), str(x.get("id") or "")))
    return {
        "as_of": now_utc.isoformat(),
        "running_count": len(items),
        "items": items,
    }


def _log_unknown_error_code(*, code: str, rid: str | None = None, message: str = "") -> None:
    write_operation_log(
        None,
        module="system",
        action="unknown_error_code",
        status="failed",
        trigger="api",
        target_type="error_code",
        target_id=str(code or "")[:64],
        summary=f"遇到未登记错误码 {code}",
        detail={"code": code, "rid": rid, "message": message},
    )


from app.core.exception_handlers import register_unknown_error_logger as _register_unknown_error_logger  # noqa: E402

_register_unknown_error_logger(_log_unknown_error_code)
