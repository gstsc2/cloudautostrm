"""v2.36.0: Telegram 资源捕获与自动转存/115 磁力离线统一处理引擎。

同时服务于两大入口：
1. Telegram Bot（私聊丢链接/磁力 + 允许的群组/频道消息自动捕获）；
2. Telegram 个人账号 MTProto 监控器（实时监听任意已加入的公开/私密群组与频道）。
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
import random
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse
import uuid

from sqlalchemy import event, or_, select
from sqlalchemy.orm import Session

from app.core.errors import ApiError, not_found
from app.core.net_safety import humanize_adapter_error, scrub_sensitive_text
from app.db.session import after_session_commit, sqlite_session_holds_write_lock
from app.models.system_config import SystemConfig
from app.models.drive_account import DriveAccount
from app.services.drive_account_roles import get_account_role, is_non_ingest_role
from app.services.drive_type_aliases import drive_type_aliases_for, normalize_drive_type
from app.services.invalid_share_links import canonical_share_key
from app.services.system_config_store import read_config_raw, write_config_raw
from app.models.task import Task
from app.services import operation_logs
from app.services.background_jobs import BackgroundJobExecutorProxy, background_job_manager
from app.services.offline_downloads import (
    extract_info_hash,
    get_offline_state,
    reconcile_offline_task_remote,
    resolve_default_offline_savepath,
    resolve_offline_account,
    submit_offline_task,
)
from app.services.savepath_reanchor import find_account_managed_root, normalize_cloud_path
from app.services.share_preview_outcome import is_preview_usable_for_binding
from app.services.task_share_links import load_share_links
from app.services.tasks import create_task

logger = logging.getLogger(__name__)

CAPTURE_CONFIG_KEY = "telegram_capture_config"
CAPTURE_HISTORY_KEY = "telegram_capture_history"
_MAX_HISTORY_ITEMS = 200

_MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[a-zA-Z0-9]{32,40}[^\s\"'<>）)】]*", re.IGNORECASE)

_SHARE_URL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("115", re.compile(r"https?://(?:[a-z0-9-]+\.)?(?:115\.com|115cdn\.com|anxia\.com|115vod\.com)/s/[a-zA-Z0-9]+(?:\?[^\s\"'<>）)】#]*)?(?:#(?:/list/share/[^\s\"'<>）)】]*|[a-zA-Z0-9]{4,8}))?", re.IGNORECASE)),
    ("quark", re.compile(r"https?://pan\.quark\.cn/s/[a-zA-Z0-9]+(?:\?[^\s\"'<>）)】#]*)?(?:#/list/share/[^\s\"'<>）)】]*)?", re.IGNORECASE)),
    ("cloud189", re.compile(r"https?://(?:(?:[a-z0-9-]+\.)?cloud\.189\.cn/(?:t/[a-zA-Z0-9]+[^\s\"'<>）)】]*|web/share\?[^\s\"'<>）)】]+|share\.html[^\s\"'<>）)】]*#/(?:t|s)/[a-zA-Z0-9]+[^\s\"'<>）)】]*)|content\.21cn\.com/[^\s\"'<>）)】]+)", re.IGNORECASE)),
    ("uc", re.compile(r"https?://(?:drive|fast)\.uc\.cn/s/[a-zA-Z0-9]+(?:\?[^\s\"'<>）)】#]*)?(?:#/list/share/[^\s\"'<>）)】]*)?", re.IGNORECASE)),
    ("aliyun", re.compile(r"https?://(?:www\.)?(?:alipan|aliyundrive)\.(?:com|cn)/(?:s|t)/[a-zA-Z0-9_\-]+(?:/folder/[a-zA-Z0-9_\-]+)?(?:\?[^\s\"'<>）)】#]*)?(?:#/list/share/[^\s\"'<>）)】]*)?", re.IGNORECASE)),
    ("123pan", re.compile(r"https?://(?:(?:www\.)?(?:123pan|123684|123685|123865|123864|123912|123952|123592|123565|123242)\.(?:com|cn)/(?:s|ps)/|(?:[a-zA-Z0-9\-]+\.)?share\.(?:123pan|123684|123685|123865|123864|123912|123952|123592|123565|123242)\.(?:com|cn)/123pan/)[a-zA-Z0-9_\-]+(?:\.html)?(?:\?[^\s\"'<>）)】#]*)?(?:#/list/share/[^\s\"'<>）)】]*)?", re.IGNORECASE)),
    ("cloud139", re.compile(r"https?://(?:yun|caiyun|mcloud)\.139\.com/[^\s\"'<>）)】]+", re.IGNORECASE)),
    ("baidu", re.compile(r"https?://(?:pan|yun)\.baidu\.com/(?:s/[a-zA-Z0-9_\-]+(?:\?[^\s\"'<>）)】#]*)?(?:#(?:/list/share/[^\s\"'<>）)】]*|[a-zA-Z0-9]{4,8}))?|(?:share|wap)/init\?[^\s\"'<>）)】]+)", re.IGNORECASE)),
    ("xunlei", re.compile(r"https?://pan\.xunlei\.com/s/[a-zA-Z0-9_\-]+(?:\?[^\s\"'<>）)】#]*)?(?:#/list/share/[^\s\"'<>）)】]*)?", re.IGNORECASE)),
    ("guangya", re.compile(r"https?://(?:www\.|app\.)?(?:guangyapan\.com|guangya\.cn)/(?:(?:s|share|link|download)/[a-zA-Z0-9_\-]+(?:\?[^\s\"'<>）)】#]*)?|\?[^\s\"'<>）)】#]*share_?id=[a-zA-Z0-9_\-]+[^\s\"'<>）)】#]*)(?:#(?:/list/share/|/share/)[^\s\"'<>）)】]*)?", re.IGNORECASE)),
)

_PWD_HINT_RE = re.compile(r"(?:提取码|访问码|密码|口令|pwd|code)\s*[:：=]?\s*([a-zA-Z0-9]{4,8})", re.IGNORECASE)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_capture_config() -> dict[str, Any]:
    return {
        "auto_save_enabled": True,
        "allowed_chat_ids": [],
        "include_keywords": [],
        "exclude_keywords": [],
        "offline_account_name": "",
        "offline_savepath": "/离线下载",
        "share_savepath": "/转存目录",
        "share_account_map": {},
        "auto_execute_share": True,
        "reply_in_chat": True,
    }


def _normalize_str_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x or "").strip() for x in raw if str(x or "").strip()]
    if isinstance(raw, str):
        return [x.strip() for x in re.split(r"[\r\n,;，；]+", raw) if x.strip()]
    return []


def _normalize_capture_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = default_capture_config()
    if not isinstance(raw, dict):
        return cfg
    if "auto_save_enabled" in raw:
        cfg["auto_save_enabled"] = bool(raw["auto_save_enabled"])
    if "allowed_chat_ids" in raw:
        cfg["allowed_chat_ids"] = _normalize_str_list(raw["allowed_chat_ids"])
    if "include_keywords" in raw:
        cfg["include_keywords"] = _normalize_str_list(raw["include_keywords"])
    if "exclude_keywords" in raw:
        cfg["exclude_keywords"] = _normalize_str_list(raw["exclude_keywords"])
    if raw.get("offline_account_name") is not None:
        cfg["offline_account_name"] = str(raw["offline_account_name"]).strip()
    if raw.get("offline_savepath"):
        sp = "/" + str(raw["offline_savepath"]).strip().strip("/")
        cfg["offline_savepath"] = sp if sp != "/" else "/离线下载"
    if raw.get("share_savepath"):
        sp = "/" + str(raw["share_savepath"]).strip().strip("/")
        cfg["share_savepath"] = sp if sp != "/" else "/转存目录"
    if isinstance(raw.get("share_account_map"), dict):
        normalized_map: dict[str, str] = {}
        for k, v in raw["share_account_map"].items():
            nk = normalize_drive_type(str(k))
            nv = str(v).strip()
            if nk and nv:
                normalized_map[nk] = nv
        cfg["share_account_map"] = normalized_map
    if "auto_execute_share" in raw:
        cfg["auto_execute_share"] = bool(raw["auto_execute_share"])
    if "reply_in_chat" in raw:
        cfg["reply_in_chat"] = bool(raw["reply_in_chat"])
    return cfg


def get_capture_config(db: Session) -> dict[str, Any]:
    loaded = read_config_raw(db, CAPTURE_CONFIG_KEY)
    return _normalize_capture_config(loaded if isinstance(loaded, dict) else {})


def save_capture_config(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    merged = dict(get_capture_config(db))
    merged.update(payload or {})
    normalized = _normalize_capture_config(merged)
    write_config_raw(db, CAPTURE_CONFIG_KEY, normalized, commit=False)
    return normalized


def _load_history(db: Session) -> list[dict[str, Any]]:
    data = read_config_raw(db, CAPTURE_HISTORY_KEY)
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return [x for x in data["items"] if isinstance(x, dict)]
    return []


def _save_history(db: Session, items: list[dict[str, Any]]) -> None:
    write_config_raw(db, CAPTURE_HISTORY_KEY, {"items": items[:_MAX_HISTORY_ITEMS]}, commit=False)


def list_capture_history(db: Session, *, limit: int = 100) -> list[dict[str, Any]]:
    items = _load_history(db)
    return items[: max(1, min(200, int(limit or 100)))]


_DEDUP_STRIP_QUERY_KEYS = frozenset(
    {"pwd", "password", "passcode", "receive_code", "accesscode", "sharepwd", "passwd", "from", "entry", "utm_source", "utm_medium", "utm_campaign"}
)
_UNWRITABLE_RUNTIME_STATUSES = frozenset(
    {"error", "invalid", "expired", "inactive", "disabled", "frozen", "offline", "unauthorized"}
)


def _fallback_share_dedup_key(url: str) -> str:
    """当分享链接无法由 canonical_share_key 解析时，保留非口令查询参数，严禁 split('?')[0] 坍缩异片。"""
    try:
        parsed = urlparse(url)
        kept_qs = [
            (k, v)
            for k, v in parse_qsl(parsed.query or "", keep_blank_values=False)
            if str(k or "").strip().lower() not in _DEDUP_STRIP_QUERY_KEYS
        ]
        kept_qs.sort(key=lambda pair: (pair[0].lower(), pair[1]))
        norm_query = urlencode(kept_qs, doseq=True)
        norm_path = (parsed.path or "").rstrip("/")
        return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), norm_path, "", norm_query, (parsed.fragment or "").strip())).lower()
    except ValueError:
        return str(url or "").strip().rstrip("/").lower()


_TITLE_LABEL_PREFIX_RE = re.compile(r"^(?:名称|片名|剧名|资源名称|资源名|标题|分享)\s*[:：]\s*")


def infer_title_from_text(text: str, url: str) -> str:
    if url.lower().startswith("magnet:?"):
        dn_m = re.search(r"[?&]dn=([^&]+)", url, re.IGNORECASE)
        if dn_m:
            decoded = unquote(dn_m.group(1)).strip()
            if decoded:
                return decoded[:160]
    for line in str(text or "").splitlines():
        clean = re.sub(r"https?://\S+|magnet:\?\S+", "", line, flags=re.IGNORECASE).strip(" -|•·#[]【】()")
        clean = _TITLE_LABEL_PREFIX_RE.sub("", clean).strip(" -|•·#[]【】()")
        if len(clean) >= 2:
            return clean[:120]
    return "Telegram 捕获资源"


def with_share_passcode(url: str, drive_type: str, passcode: str) -> str:
    from app.services.resource_share_identity import extract_passcode_from_url_parts

    if not passcode or extract_passcode_from_url_parts(url):
        return url
    key = "password" if drive_type == "115" else "pwd"
    base, sep, fragment = url.partition("#")
    return f"{base}{'&' if '?' in base else '?'}{key}={passcode}{sep}{fragment}"


def extract_resource_links(text: str) -> list[dict[str, str]]:
    """从任意 Telegram 文本中提取所有磁力链接与 8 大网盘分享链接（自动补齐提取码）。"""
    raw = str(text or "")
    if not raw.strip():
        return []
    found: list[dict[str, str]] = []
    seen_keys: set[str] = set()

    # 1. 磁力链接
    for m in _MAGNET_RE.finditer(raw):
        url = m.group(0).rstrip(".,;!?）)】]")
        ih = extract_info_hash(url) or url.split("&")[0].lower()
        key = f"magnet:{ih}"
        if key in seen_keys:
            continue
        seen_keys.add(key)
        found.append(
            {
                "drive_type": "magnet",
                "url": url,
                "dedup_key": key,
                "title": infer_title_from_text(raw, url),
            }
        )

    # 2. 网盘分享链接
    from app.services.resource_share_identity import sanitize_share_url

    for drive_type, pattern in _SHARE_URL_PATTERNS:
        for m in pattern.finditer(raw):
            url = sanitize_share_url(m.group(0))
            if not url:
                continue
            # 尝试从链接后 48 字符内提取提取码（截断到下一条 URL 前防跨链串码，并插在 #fragment 之前）
            raw_tail = raw[m.end() : m.end() + 48]
            next_url_m = re.search(r"https?://|magnet:\?", raw_tail, re.IGNORECASE)
            tail = raw_tail[: next_url_m.start()] if next_url_m else raw_tail
            if pm := _PWD_HINT_RE.search(tail):
                url = with_share_passcode(url, drive_type, pm.group(1))
            key = canonical_share_key(url) or f"{drive_type}:{_fallback_share_dedup_key(url)}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            found.append(
                {
                    "drive_type": drive_type,
                    "url": url,
                    "dedup_key": key,
                    "title": infer_title_from_text(raw, url),
                }
            )
    return found


def _matches_keywords(text: str, include_kws: list[str], exclude_kws: list[str]) -> tuple[bool, str]:
    hay = str(text or "").lower()
    if exclude_kws:
        for kw in exclude_kws:
            if kw.lower() in hay:
                return False, f"命中排除关键词:{kw}"
    if include_kws:
        if not any(kw.lower() in hay for kw in include_kws):
            return False, "未命中包含关键词"
    return True, ""


def _is_writable_share_account(acc: DriveAccount | None) -> bool:
    if acc is None or not bool(getattr(acc, "enabled", False)):
        return False
    if is_non_ingest_role(get_account_role(acc)):
        return False
    status = str(getattr(acc, "runtime_status", "") or "").strip().lower()
    if status in _UNWRITABLE_RUNTIME_STATUSES:
        return False
    return True


def _pick_share_account(db: Session, drive_type: str, account_map: dict[str, str]) -> DriveAccount | None:
    norm_dt = normalize_drive_type(drive_type) or str(drive_type or "").strip().lower()
    if not norm_dt:
        return None
    norm_map: dict[str, str] = {}
    for k, v in (account_map or {}).items():
        nk = normalize_drive_type(str(k))
        nv = str(v).strip()
        if nk and nv:
            norm_map[nk] = nv
    preferred_name = norm_map.get(norm_dt) or ""
    aliases = drive_type_aliases_for(norm_dt) or {norm_dt}
    accounts = [
        a
        for a in db.execute(
            select(DriveAccount)
            .where(DriveAccount.drive_type.in_(aliases), DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.priority.asc(), DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .all()
        if _is_writable_share_account(a)
    ]
    if not accounts:
        return None
    if preferred_name:
        exact = next((a for a in accounts if a.name == preferred_name), None)
        if exact is not None:
            return exact
    return accounts[0]


# v2.37.1 / v2.50.0: Telegram 捕获转存改单通道有界队列 + 任务间节流 + 去重（归口 BackgroundJobManager）
_TG_SHARE_EXECUTOR = BackgroundJobExecutorProxy(namespace="tg_share_capture", max_workers=1)
_TG_QUEUE_LOCK = threading.Lock()


def _get_tg_share_executor() -> BackgroundJobExecutorProxy:
    global _TG_SHARE_EXECUTOR
    with _TG_QUEUE_LOCK:
        if _TG_SHARE_EXECUTOR is None or getattr(_TG_SHARE_EXECUTOR, "_shutdown", False):
            _TG_SHARE_EXECUTOR = BackgroundJobExecutorProxy(namespace="tg_share_capture", max_workers=1)
        return _TG_SHARE_EXECUTOR


def shutdown_telegram_capture_executor(*, wait: bool = False) -> None:
    """服务退出时优雅关闭 Telegram 捕获转存单通道兼容代理（幂等，关后提交自动懒重建）。"""
    global _TG_SHARE_EXECUTOR
    with _TG_QUEUE_LOCK:
        pool = _TG_SHARE_EXECUTOR
        _TG_SHARE_EXECUTOR = None  # type: ignore[assignment]
    if pool is not None:
        pool.shutdown(wait=wait, cancel_futures=True)
_TG_PENDING_TASK_IDS: set[int] = set()
_TG_RESERVED_TASK_IDS: set[int] = set()
_TG_LAST_RUN_AT: float = 0.0
_TG_MIN_INTERVAL_S = 1.5
_TG_MAX_INTERVAL_S = 3.0
_TG_MAX_QUEUED_TASKS = 50


def _release_reserved_on_tx_end(db: Session, tx) -> None:
    if tx.parent is not None:
        return
    reserved = db.info.pop("_tg_reserved_task_ids", None)
    if reserved:
        with _TG_QUEUE_LOCK:
            for tid in reserved:
                _TG_RESERVED_TASK_IDS.discard(int(tid))


def _schedule_share_task_after_commit(db: Session, task_id: int) -> bool:
    """在事务提交后派发异步转存（避免 flush 未提交前抢跑独立 SessionLocal）；队列满时返回 False 绝不谎报 saving。"""
    tid = int(task_id)
    if not db.in_transaction():
        return bool(_run_share_task_async(tid))

    with _TG_QUEUE_LOCK:
        if tid in _TG_PENDING_TASK_IDS or tid in _TG_RESERVED_TASK_IDS:
            return False
        if len(_TG_PENDING_TASK_IDS | _TG_RESERVED_TASK_IDS) >= _TG_MAX_QUEUED_TASKS:
            logger.warning(
                "telegram capture share queue full (%d), deferring task=%s without marking saving",
                _TG_MAX_QUEUED_TASKS,
                tid,
            )
            return False
        _TG_RESERVED_TASK_IDS.add(tid)

    reserved_set = db.info.setdefault("_tg_reserved_task_ids", set())
    reserved_set.add(tid)
    if not event.contains(db, "after_transaction_end", _release_reserved_on_tx_end):
        event.listen(db, "after_transaction_end", _release_reserved_on_tx_end)

    def _on_commit() -> None:
        with _TG_QUEUE_LOCK:
            _TG_RESERVED_TASK_IDS.discard(tid)
        _run_share_task_async(tid)

    after_session_commit(db, _on_commit)
    return True


def _run_share_task_async(task_id: int) -> bool:
    """将 Telegram 捕获的转存任务排入单通道有界队列（串行执行 + 节流抖动 + 去重）。"""
    tid = int(task_id)
    with _TG_QUEUE_LOCK:
        if tid in _TG_PENDING_TASK_IDS:
            logger.debug("telegram capture skip duplicate queued task=%s", tid)
            return False
        if len(_TG_PENDING_TASK_IDS) >= _TG_MAX_QUEUED_TASKS:
            logger.warning(
                "telegram capture share queue full (%d), dropping task=%s to protect drive account",
                _TG_MAX_QUEUED_TASKS,
                tid,
            )
            return False
        _TG_PENDING_TASK_IDS.add(tid)

    def _worker() -> None:
        global _TG_LAST_RUN_AT
        from app.db.session import SessionLocal
        from app.extensions.runtime.account_manager import DatabaseAccountManager
        from app.extensions.runtime.task_executor import TaskExecutor

        try:
            if os.getenv("XXM_TESTING") != "1":
                now = time.monotonic()
                if _TG_LAST_RUN_AT > 0:
                    interval = random.uniform(_TG_MIN_INTERVAL_S, _TG_MAX_INTERVAL_S)
                    wait_s = interval - (now - _TG_LAST_RUN_AT)
                    if wait_s > 0:
                        time.sleep(wait_s)
            with SessionLocal() as db:
                try:
                    task = db.get(Task, tid)
                    if task is None:
                        logger.warning("telegram capture async share skipped: task=%s not found", tid)
                    else:
                        am = DatabaseAccountManager(db)
                        am.init_for_tasks(
                            [
                                {
                                    "account_name": getattr(task, "account_name", None),
                                    "shareurl": getattr(task, "shareurl", "") or "",
                                }
                            ]
                        )
                        executor = TaskExecutor(db)
                        executor.run_task(
                            task,
                            account_manager=am,
                            init_account_for_task=False,
                            audit_source="telegram_capture",
                        )
                        db.commit()
                except Exception as exc:
                    db.rollback()
                    logger.warning("telegram capture async share execute failed task=%s: %s", tid, exc)
            _TG_LAST_RUN_AT = time.monotonic()
        finally:
            with _TG_QUEUE_LOCK:
                _TG_PENDING_TASK_IDS.discard(tid)

    def _on_queued_cancel() -> None:
        with _TG_QUEUE_LOCK:
            _TG_PENDING_TASK_IDS.discard(tid)

    try:
        background_job_manager.submit(
            "tg_share_capture",
            lambda _ctx: _worker(),
            name=f"TG 捕获转存 #{tid}",
            dedup_key=f"tg_share:{tid}",
            on_duplicate="return_existing",
            max_concurrency=1,
            on_cancel=_on_queued_cancel,
            stoppable=False,
        )
    except Exception:
        with _TG_QUEUE_LOCK:
            _TG_PENDING_TASK_IDS.discard(tid)
        raise
    return True


TG_PREVIEW_SECONDS = 6.0
_MAX_CAPTURE_PREVIEWS = 3
_PREVIEW_SLOTS = threading.BoundedSemaphore(3)
preview_cancel: ContextVar[threading.Event | None] = ContextVar("tg_preview_cancel", default=None)


def bounded_preview(db: Session, deadline: float, probe):
    """慢请求只能持有自己的会话，过期结果不写回调用者。"""
    cancel = preview_cancel.get()
    if time.monotonic() >= deadline or (cancel and cancel.is_set()) or sqlite_session_holds_write_lock(db):
        return None
    engine = db.get_bind().engine

    def run():
        if time.monotonic() >= deadline:
            return None
        with Session(engine, autoflush=False) as reader:
            return probe(reader)

    if not _PREVIEW_SLOTS.acquire(blocking=False):
        logger.info("分享预览繁忙，跳过自动识别")
        return None
    try:
        future = background_job_manager.submit_ephemeral(run, name="分享预览", ignore_errors=False)
    except Exception:
        _PREVIEW_SLOTS.release()
        raise
    if future is None:
        _PREVIEW_SLOTS.release()
        return None
    future.add_done_callback(lambda _: _PREVIEW_SLOTS.release())
    while not (cancel and cancel.is_set()):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            return future.result(timeout=min(remaining, 0.1) if cancel else remaining)
        except TimeoutError:
            if future.done():
                return future.result()
    future.cancel()
    logger.info("已停止等待分享预览")
    return None


def preview_telegram_share(db: Session, url: str, account: str | None, *, identify: bool, deadline: float, preview):
    from app.schemas.task_browse import SharePreviewBatchIn

    payload = SharePreviewBatchIn(shareurls=[url], account_name=account, identify=identify)

    def probe(reader):
        budget = max(0.01, deadline - time.monotonic())
        out, _ = preview(reader, payload, per_item_timeout_s=min(4.0, budget), total_budget_s=budget)
        return next(iter(out.items or []), None)

    return bounded_preview(db, deadline, probe)


@dataclass
class _CapturePlan:
    url: str
    title: str
    account_name: str = ""
    savepath: str = ""
    managed: bool = False
    tmdb: dict[str, Any] = field(default_factory=dict)


def _prepare_share(db: Session, link: dict[str, str], cfg: dict[str, Any]) -> _CapturePlan:
    plan = _CapturePlan(link["url"], link["title"])
    acc = _pick_share_account(db, link["drive_type"], cfg["share_account_map"])
    if acc is None:
        return plan
    plan.account_name = acc.name
    root, _ = find_account_managed_root(
        db, account_name=acc.name, drive_type=acc.drive_type, mode="transfer", strict_account=True,
    )
    managed = normalize_cloud_path(root) if root else ""
    path = cfg.get("share_savepath") or "/转存目录"
    if path in ("/", "/转存目录") and managed and managed != "/":
        path = managed
    plan.savepath = path
    plan.managed = path == managed or path.endswith(("/转存目录", "/待转存目录"))
    return plan


def _enrich_captured_share(db: Session, *, url: str, plan: _CapturePlan, raw_text: str, deadline: float) -> None:
    from app.services.share_preview_batch import preview_share_batch
    from app.services.telegram_bot.handlers_helpers import (
        share_binding, suggest_taskname_from_share_text, task_shareurl,
    )

    item = preview_telegram_share(
        db, url, plan.account_name, identify=True, deadline=deadline, preview=preview_share_batch,
    )
    if not is_preview_usable_for_binding(item):
        return
    fid = getattr(item, "resolved_pdir_fid", None)
    if fid is None:
        fid = getattr(item, "pdir_fid", None)
    if fid is not None:
        plan.url = task_shareurl(url, str(fid))
    given = suggest_taskname_from_share_text(raw_text or plan.title, url)
    given = _TITLE_LABEL_PREFIX_RE.sub("", given)
    binding = share_binding(
        db, given, plan.savepath, managed=plan.managed, name=str(getattr(item, "identified_title", "") or "").strip(),
        year=getattr(item, "identified_year", None), tmdb_id=getattr(item, "identified_tmdb_id", None),
        media_type=getattr(item, "identified_media_type", None), aliases=getattr(item, "identified_aliases", None),
    )
    if not binding:
        plan.title = given or plan.title
        return
    plan.title, plan.savepath = binding.pop("taskname"), binding.pop("savepath")
    plan.tmdb = binding


def _prepare_links(db, links, cfg, text):
    with db.no_autoflush:
        known = _known_keys(db, _load_history(db), links)
        plans = {
            link["dedup_key"]: _prepare_share(db, link, cfg) for link in links
            if link["drive_type"] != "magnet" and link["dedup_key"] not in known
        }
    # 同一事务内连续捕获时，保留调用方尚未提交的写入，跳过网络请求。
    if sqlite_session_holds_write_lock(db):
        return plans
    deadline = time.monotonic() + TG_PREVIEW_SECONDS
    pending = [plan for plan in plans.values() if plan.account_name]
    for plan in pending[:_MAX_CAPTURE_PREVIEWS]:
        if time.monotonic() >= deadline:
            break
        try:
            _enrich_captured_share(db, url=plan.url, plan=plan, raw_text=text, deadline=deadline)
        except Exception as exc:
            logger.warning("分享预览失败，保留原始信息：%s", scrub_sensitive_text(str(exc)))
    return plans


def _link_key(url: str) -> str:
    if url.lower().startswith("magnet:?"):
        return "magnet:" + (extract_info_hash(url) or url.split("&")[0].lower())
    return canonical_share_key(url) or _fallback_share_dedup_key(url)


def _known_keys(db: Session, history: list[dict], links: list[dict]) -> set[str]:
    keys = {row["dedup_key"] for row in history if row.get("dedup_key")
            and row.get("status") in ("pending", "submitted", "saving", "queued", "queue_busy")}
    # 先按分享码筛选，缩短持有写锁时解析备用链接的时间。
    query = select(Task.shareurl, Task.shareurl_list_json)
    codes = {canonical_share_key(link["url"]).partition(":")[2].partition(":")[0] for link in links}
    if 0 < len(codes) <= 16 and all(re.fullmatch(r"[a-zA-Z0-9_-]+", code) for code in codes):
        query = query.where(or_(*(
            column.contains(code, autoescape=True) for code in codes
            for column in (Task.shareurl, Task.shareurl_list_json)
        )))
    for row in db.execute(query):
        if row.shareurl:
            keys.add(_link_key(row.shareurl))
        if row.shareurl_list_json:
            keys.update(_link_key(item["url"]) for item in load_share_links(row))
    return keys


def _locked_history(db: Session) -> list[dict]:
    # 显式开启外层事务，避免 SQLite 把首个保存点的释放当成提交。
    conn = db.connection()
    if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    elif conn.dialect.name in ("mysql", "mariadb"):
        from sqlalchemy.dialects.mysql import insert

        stmt = insert(SystemConfig).values(config_key=CAPTURE_HISTORY_KEY, config_json='{"items":[]}')
        db.execute(stmt.on_duplicate_key_update(config_key=CAPTURE_HISTORY_KEY))
    row = db.scalar(select(SystemConfig).where(SystemConfig.config_key == CAPTURE_HISTORY_KEY)
                    .with_for_update().execution_options(populate_existing=True))
    return _load_history(db) if row is not None else []


def _dispatch_single_link(
    db: Session,
    *,
    link: dict[str, str],
    cfg: dict[str, Any],
    source: str,
    plan: _CapturePlan | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    dtype = link["drive_type"]
    url = link["url"]
    title = link["title"]

    if dry_run:
        return {
            "status": "preview",
            "task_id": None,
            "account_name": cfg.get("offline_account_name") if dtype == "magnet" else "",
            "message": f"[预演] 将提交 {dtype} 资源：{title}",
        }

    if dtype == "magnet":
        configured_name = str(cfg.get("offline_account_name") or "").strip() or None
        offline_acc: DriveAccount | None = None
        try:
            offline_acc = resolve_offline_account(db, configured_name)
        except ApiError:
            if configured_name:
                try:
                    offline_acc = resolve_offline_account(db, None)
                except ApiError:
                    offline_acc = None
        if offline_acc is None:
            return {
                "status": "skipped",
                "task_id": None,
                "account_name": "",
                "message": "未配置可写的离线下载网盘账号（已自动跳过只读播放子号与灾备盘）",
            }
        raw_off_sp = str(cfg.get("offline_savepath") or "").strip()
        eff_off_sp = (
            resolve_default_offline_savepath(db, offline_acc)
            if (not raw_off_sp or raw_off_sp in ("/", "/离线下载"))
            else ("/" + raw_off_sp.strip("/"))
        )
        task = create_task(
            db,
            task_type="offline",
            taskname=title[:240],
            shareurl=url,
            savepath=eff_off_sp,
            account_name=offline_acc.name,
            enabled=True,
        )
        return {
            "status": "pending",
            "task_id": int(task.id),
            "account_name": offline_acc.name,
            "message": "等待提交离线下载",
        }

    if not plan or not plan.account_name:
        return {
            "status": "skipped", "task_id": None, "account_name": "",
            "message": f"未配置已启用且可写的 {dtype} 网盘账号",
        }
    task = create_task(
        db, task_type="drama", taskname=plan.title[:240], shareurl=plan.url, savepath=plan.savepath,
        account_name=plan.account_name, enabled=False, **plan.tmdb,
    )
    db.flush()
    link["title"] = plan.title
    tid, account = int(task.id), plan.account_name
    if not cfg.get("auto_execute_share", True):
        status, message = "queued", f"已加入待转存任务 #{tid}（{account}）"
    elif _schedule_share_task_after_commit(db, tid):
        status, message = "saving", f"已创建转存任务 #{tid}（{account}），即将转存"
    else:
        status, message = "queue_busy", f"转存队列繁忙，已建任务 #{tid}（{account}），请稍后重试"
    return {"status": status, "task_id": tid, "account_name": account, "message": message}


def _write_link(db, *, link, cfg, source, plan):
    try:
        with db.begin_nested():
            return _dispatch_single_link(db, link=link, cfg=cfg, source=source, plan=plan)
    except Exception as exc:
        logger.warning("捕获任务创建失败：%s", scrub_sensitive_text(str(exc)))
        return {
            "status": "failed", "task_id": None, "account_name": plan.account_name if plan else "",
            "message": scrub_sensitive_text(humanize_adapter_error(exc)),
        }


def _submit_pending_magnet(db: Session, rec: dict, *, retry: bool = False) -> None:
    """调用方已提交占位记录。对账及提交期间不持有历史行锁或 SQLite 写锁。"""
    tid = rec["task_id"]
    try:
        task = db.get(Task, tid)
        if task is None or task.task_type != "offline" or _link_key(task.shareurl) != _link_key(rec["url"]):
            raise ValueError("离线任务已删除或链接已更改")
        res = None
        if retry:
            state = get_offline_state(task)
            if state.get("status") in ("submitted", "downloading", "running", "completed"):
                res = {"ok": True}
            elif state.get("info_hash"):
                res = reconcile_offline_task_remote(
                    db, task, account=resolve_offline_account(db, task.account_name), info_hash=state["info_hash"],
                )
        if res is None:
            source = "manual_retry" if retry else rec["source"]
            res = submit_offline_task(db, task, trigger=f"tg:{source}")
    except Exception as exc:
        db.rollback()
        logger.warning("离线任务 #%s 提交失败：%s", tid, scrub_sensitive_text(str(exc)))
        res = {"ok": False, "error": humanize_adapter_error(exc)}

    ok = res.get("ok")
    rec.update(
        status="submitted" if ok else "failed",
        account_name=res.get("account_name") or rec["account_name"],
        message=(f"已提交 115 离线下载（任务 #{tid}）" if ok
                 else scrub_sensitive_text(str(res.get("error") or "离线提交失败"))),
    )
    # 远端调用期间其他会话可能写入捕获记录，必须重新加锁读取再合并。
    history = _locked_history(db)
    for row in history:
        if row.get("id") == rec["id"]:
            row.update(rec)
            _save_history(db, history)
            break
    db.commit()


def process_captured_message(
    db: Session,
    *,
    source: str,
    chat_id: str,
    chat_title: str,
    message_id: str,
    text: str,
    rule_override: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """处理一条 Telegram 文本消息：提取链接 → 关键词过滤 → 去重 → 自动 115 离线或网盘转存。"""
    with db.no_autoflush:
        cfg = get_capture_config(db)
    if isinstance(rule_override, dict):
        merged = dict(cfg)
        for k, v in rule_override.items():
            if v is not None:
                merged[k] = v
        cfg = _normalize_capture_config(merged)

    links = extract_resource_links(text)
    if not links:
        return {"ok": True, "matched_links": 0, "processed": 0, "skipped_reason": "no_links", "results": []}

    kw_ok, kw_reason = _matches_keywords(text, cfg["include_keywords"], cfg["exclude_keywords"])
    if not kw_ok:
        return {"ok": True, "matched_links": len(links), "processed": 0, "skipped_reason": kw_reason, "results": []}

    plans = {} if dry_run else _prepare_links(db, links, cfg, text)
    cancel = preview_cancel.get()
    if cancel and cancel.is_set():
        return {"ok": True, "matched_links": len(links), "processed": 0, "skipped_reason": "cancelled", "results": []}
    results: list[dict[str, Any]] = []
    new_records: list[dict[str, Any]] = []
    unwritten: list[dict[str, Any]] = []
    history = None
    known_keys: set[str] = set()
    # 提取器先返回磁力。先独立完成离线提交，后面的分享任务仍由调用方提交。
    for link in links:
        if not dry_run and history is None:
            history = _locked_history(db)
            known_keys = _known_keys(db, history, links)
        plan = plans.get(link["dedup_key"])
        keys = {link["dedup_key"], _link_key(link["url"]), _link_key(plan.url if plan else link["url"])}
        if not dry_run and keys.intersection(known_keys):
            results.append(
                {
                    "drive_type": link["drive_type"],
                    "url": link["url"],
                    "title": link["title"],
                    "status": "duplicate",
                    "message": "近期已捕获过相同链接，跳过重复提交",
                }
            )
            continue

        if dry_run:
            disp = _dispatch_single_link(db, link=link, cfg=cfg, source=source, dry_run=True)
        else:
            disp = _write_link(db, link=link, cfg=cfg, source=source, plan=plan)
        rec = {
            "id": f"tgc-{uuid.uuid4().hex[:12]}",
            "created_at": _now_iso(),
            "source": source,
            "chat_id": str(chat_id or ""),
            "chat_title": str(chat_title or chat_id or ""),
            "message_id": str(message_id or ""),
            "drive_type": link["drive_type"],
            "title": link["title"],
            "url": link["url"],
            "dedup_key": link["dedup_key"],
            "status": disp["status"],
            "task_id": disp.get("task_id"),
            "account_name": disp.get("account_name") or "",
            "message": disp.get("message") or "",
        }
        results.append(rec)
        if not dry_run:
            new_records.append(rec)
            if disp.get("task_id"):
                known_keys.update(keys)
            if rec["status"] == "pending":
                _save_history(db, [rec, *history])
                db.commit()
                _submit_pending_magnet(db, rec)
                history = None
            else:
                unwritten.append(rec)

    processed = sum(r["status"] in ("submitted", "saving", "queued") for r in new_records)
    if not dry_run and new_records:
        if unwritten:
            _save_history(db, unwritten + (history if history is not None else _locked_history(db)))
        try:
            operation_logs.write_operation_log(
                db,
                module="telegram_capture",
                action=source,
                status="success" if processed > 0 else "warning",
                trigger="telegram",
                target_type="telegram_chat",
                target_id=str(chat_id or ""),
                target_name=str(chat_title or chat_id or ""),
                summary=f"Telegram [{chat_title or chat_id}] 捕获 {len(new_records)} 条链接，自动执行 {processed} 条",
                detail={"results": results[:10]},
            )
        except Exception as exc:
            logger.debug("write telegram_capture oplog failed: %s", exc)
    if not dry_run and processed > 0 and not source.startswith("workflow"):
        from app.services.workflow_engine import dispatch_workflow_event
        after_session_commit(db, lambda: dispatch_workflow_event("tg_capture", {"new_files": processed, "chat_title": chat_title}))

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "matched_links": len(links),
        "processed": processed,
        "results": results,
    }


def retry_capture_item(db: Session, capture_id: str) -> dict[str, Any]:
    history = _load_history(db)
    idx = next((i for i, x in enumerate(history) if str(x.get("id")) == str(capture_id)), None)
    if idx is None:
        raise not_found("TG_CAPTURE_NOT_FOUND", f"未找到捕获记录 {capture_id}")
    rec = history[idx]
    cfg = get_capture_config(db)
    link = {
        "drive_type": str(rec.get("drive_type") or "magnet"),
        "url": str(rec.get("url") or ""),
        "dedup_key": str(rec.get("dedup_key") or ""),
        "title": str(rec.get("title") or "Telegram 捕获资源"),
    }
    plans = _prepare_links(db, [link], cfg, link["title"])
    history = _locked_history(db)
    idx = next((i for i, x in enumerate(history) if str(x.get("id")) == str(capture_id)), None)
    if idx is None:
        raise not_found("TG_CAPTURE_NOT_FOUND", f"未找到捕获记录 {capture_id}")
    rec = history[idx]
    plan = plans.get(link["dedup_key"])
    existing = db.get(Task, rec["task_id"]) if rec.get("task_id") else None
    if rec.get("status") in ("failed", "queue_busy") and existing is not None:
        if existing.task_type == "offline" and link["drive_type"] == "magnet":
            if _link_key(existing.shareurl) != _link_key(link["url"]):
                return {**rec, "message": "原任务链接已更改，无法重试"}
            rec.update(status="pending", message="等待重新提交离线下载", retried_at=_now_iso())
            _save_history(db, history)
            db.commit()
            _submit_pending_magnet(db, rec, retry=True)
            return rec
        if existing.task_type != "drama" or link["drive_type"] == "magnet":
            return {**rec, "message": "原任务类型已更改，无法重试"}
        from app.services.resource_share_identity import normalize_share_identity

        previous = normalize_share_identity(link["url"])
        current = normalize_share_identity(existing.shareurl or "")
        if (not previous or not current or previous[:2] != current[:2]) and existing.shareurl != link["url"]:
            return {**rec, "message": "原任务链接已更改，无法重试"}
        if _schedule_share_task_after_commit(db, rec["task_id"]):
            rec.update(status="saving", message="已重新加入转存队列", retried_at=_now_iso())
            _save_history(db, history)
        return rec
    known = _known_keys(db, history, [link])
    if {link["dedup_key"], _link_key(link["url"]), _link_key(plan.url if plan else link["url"])} & known:
        return {**rec, "status": "duplicate", "message": "已存在相同链接的任务"}
    disp = _write_link(db, link=link, cfg=cfg, source="manual_retry", plan=plan)
    rec["title"] = link["title"]
    rec["status"] = disp["status"]
    rec["task_id"] = disp.get("task_id")
    rec["account_name"] = disp.get("account_name") or ""
    rec["message"] = disp.get("message") or ""
    rec["retried_at"] = _now_iso()
    history[idx] = rec
    _save_history(db, history)
    if rec["status"] == "pending":
        db.commit()
        _submit_pending_magnet(db, rec, retry=True)
    return rec
