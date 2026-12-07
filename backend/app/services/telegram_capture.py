"""v2.36.0: Telegram 资源捕获与自动转存/115 磁力离线统一处理引擎。

同时服务于两大入口：
1. Telegram Bot（私聊丢链接/磁力 + 允许的群组/频道消息自动捕获）；
2. Telegram 个人账号 MTProto 监控器（实时监听任意已加入的公开/私密群组与频道）。
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
import random
import re
import threading
import time
from typing import Any
from urllib.parse import unquote
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import not_found
from app.models.drive_account import DriveAccount
from app.services.system_config_store import read_config_raw, write_config_raw
from app.models.task import Task
from app.services import operation_logs
from app.services.background_jobs import BackgroundJobExecutorProxy, background_job_manager
from app.services.offline_downloads import extract_info_hash, submit_offline_task
from app.services.tasks import create_task

logger = logging.getLogger(__name__)

CAPTURE_CONFIG_KEY = "telegram_capture_config"
CAPTURE_HISTORY_KEY = "telegram_capture_history"
_MAX_HISTORY_ITEMS = 200

_MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[a-zA-Z0-9]{32,40}[^\s\"'<>）)】]*", re.IGNORECASE)

_SHARE_URL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("115", re.compile(r"https?://(?:115\.com|115cdn\.com|anxia\.com)/s/[a-zA-Z0-9]+(?:\?[^\s\"'<>）)】]*)?", re.IGNORECASE)),
    ("quark", re.compile(r"https?://pan\.quark\.cn/s/[a-zA-Z0-9]+(?:\?[^\s\"'<>）)】]*)?", re.IGNORECASE)),
    ("cloud189", re.compile(r"https?://cloud\.189\.cn/(?:t/[a-zA-Z0-9]+|web/share\?[^\s\"'<>）)】]+)", re.IGNORECASE)),
    ("uc", re.compile(r"https?://drive\.uc\.cn/s/[a-zA-Z0-9]+(?:\?[^\s\"'<>）)】]*)?", re.IGNORECASE)),
    ("aliyun", re.compile(r"https?://(?:www\.)?(?:alipan\.com|aliyundrive\.com)/s/[a-zA-Z0-9]+(?:\?[^\s\"'<>）)】]*)?", re.IGNORECASE)),
    ("123pan", re.compile(r"https?://(?:www\.)?(?:123pan\.com|123pan\.cn|123684\.com|123865\.com|123912\.com)/s/[a-zA-Z0-9\-]+(?:\?[^\s\"'<>）)】]*)?", re.IGNORECASE)),
    ("cloud139", re.compile(r"https?://(?:yun|caiyun)\.139\.com/[^\s\"'<>）)】]+", re.IGNORECASE)),
    ("baidu", re.compile(r"https?://pan\.baidu\.com/s/[a-zA-Z0-9_\-]+(?:\?[^\s\"'<>）)】]*)?", re.IGNORECASE)),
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
        cfg["share_account_map"] = {
            str(k).strip().lower(): str(v).strip()
            for k, v in raw["share_account_map"].items()
            if str(k).strip() and str(v).strip()
        }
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


_TITLE_LABEL_PREFIX_RE = re.compile(r"^(?:名称|片名|剧名|资源名称|资源名|标题|分享)\s*[:：]\s*")


def _infer_title_from_text(text: str, url: str) -> str:
    if url.lower().startswith("magnet:?"):
        dn_m = re.search(r"[?&]dn=([^&]+)", url)
        if dn_m:
            decoded = unquote(dn_m.group(1)).strip()
            if decoded:
                return decoded[:160]
    for line in str(text or "").splitlines():
        clean = re.sub(r"https?://\S+|magnet:\?\S+", "", line).strip(" -|•·#[]【】()")
        clean = _TITLE_LABEL_PREFIX_RE.sub("", clean).strip(" -|•·#[]【】()")
        if len(clean) >= 2:
            return clean[:120]
    return "Telegram 捕获资源"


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
                "title": _infer_title_from_text(raw, url),
            }
        )

    # 2. 网盘分享链接
    for drive_type, pattern in _SHARE_URL_PATTERNS:
        for m in pattern.finditer(raw):
            url = m.group(0).rstrip(".,;!?）)】]")
            # 尝试从链接后 48 字符内提取提取码
            tail = raw[m.end() : m.end() + 48]
            if "pwd=" not in url.lower() and "password=" not in url.lower():
                pm = _PWD_HINT_RE.search(tail)
                if pm:
                    pwd = pm.group(1)
                    sep = "&" if "?" in url else "?"
                    if drive_type == "115":
                        url = f"{url}{sep}password={pwd}"
                    else:
                        url = f"{url}{sep}pwd={pwd}"
            canon = url.split("?")[0].rstrip("/").lower()
            key = f"{drive_type}:{canon}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            found.append(
                {
                    "drive_type": drive_type,
                    "url": url,
                    "dedup_key": key,
                    "title": _infer_title_from_text(raw, url),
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


def _pick_share_account(db: Session, drive_type: str, account_map: dict[str, str]) -> DriveAccount | None:
    preferred_name = str((account_map or {}).get(drive_type) or "").strip()
    accounts = list(
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.drive_type == drive_type, DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.is_default.desc(), DriveAccount.priority.asc(), DriveAccount.id.asc())
        )
        .scalars()
        .all()
    )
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
_TG_LAST_RUN_AT: float = 0.0
_TG_MIN_INTERVAL_S = 1.5
_TG_MAX_INTERVAL_S = 3.0
_TG_MAX_QUEUED_TASKS = 50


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


def _dispatch_single_link(
    db: Session,
    *,
    link: dict[str, str],
    cfg: dict[str, Any],
    source: str,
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
        try:
            task = create_task(
                db,
                task_type="offline",
                taskname=title[:240],
                shareurl=url,
                savepath=str(cfg.get("offline_savepath") or "/离线下载"),
                account_name=str(cfg.get("offline_account_name") or "").strip() or None,
                enabled=True,
                force=True,
            )
            res = submit_offline_task(db, task, trigger=f"tg:{source}")
            if res.get("ok"):
                return {
                    "status": "submitted",
                    "task_id": int(task.id),
                    "account_name": str(res.get("account_name") or ""),
                    "message": f"已提交 115 离线下载（任务 #{task.id}）",
                }
            return {
                "status": "failed",
                "task_id": int(task.id),
                "account_name": str(res.get("account_name") or ""),
                "message": str(res.get("error") or "离线提交失败"),
            }
        except Exception as exc:
            return {"status": "failed", "task_id": None, "account_name": "", "message": str(exc)}

    # 网盘分享链接
    acc = _pick_share_account(db, dtype, cfg.get("share_account_map") or {})
    if acc is None:
        return {
            "status": "skipped",
            "task_id": None,
            "account_name": "",
            "message": f"未配置已启用的 {dtype} 网盘账号",
        }
    try:
        task = create_task(
            db,
            task_type="drama",
            taskname=title[:240],
            shareurl=url,
            savepath=str(cfg.get("share_savepath") or "/转存目录"),
            account_name=acc.name,
            enabled=False,
            force=True,
        )
        db.flush()
        if bool(cfg.get("auto_execute_share", True)):
            _run_share_task_async(int(task.id))
            return {
                "status": "saving",
                "task_id": int(task.id),
                "account_name": acc.name,
                "message": f"已创建转存任务 #{task.id}（{acc.name}）并触发立即转存",
            }
        return {
            "status": "queued",
            "task_id": int(task.id),
            "account_name": acc.name,
            "message": f"已加入待转存任务 #{task.id}（{acc.name}）",
        }
    except Exception as exc:
        return {"status": "failed", "task_id": None, "account_name": acc.name, "message": str(exc)}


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

    history = _load_history(db)
    known_keys = {str(h.get("dedup_key") or "") for h in history if h.get("status") in ("submitted", "saving", "queued")}

    results: list[dict[str, Any]] = []
    new_records: list[dict[str, Any]] = []
    processed = 0

    for link in links:
        if not dry_run and link["dedup_key"] in known_keys:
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

        disp = _dispatch_single_link(db, link=link, cfg=cfg, source=source, dry_run=dry_run)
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
            known_keys.add(link["dedup_key"])
            if disp["status"] in ("submitted", "saving", "queued"):
                processed += 1

    if not dry_run and new_records:
        _save_history(db, new_records + history)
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
    disp = _dispatch_single_link(db, link=link, cfg=cfg, source="manual_retry", dry_run=False)
    rec["status"] = disp["status"]
    rec["task_id"] = disp.get("task_id")
    rec["account_name"] = disp.get("account_name") or ""
    rec["message"] = disp.get("message") or ""
    rec["retried_at"] = _now_iso()
    history[idx] = rec
    _save_history(db, history)
    return rec
