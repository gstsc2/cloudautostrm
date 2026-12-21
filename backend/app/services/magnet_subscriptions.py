"""v2.36.0: 115 磁力搜索订阅源与自动离线下载调度服务。

能力闭环：
- 用户可创建多条「磁力搜索订阅」（关键词、来源 `torznab`/`magnet_rss`/`pansou`、包含/排除正则、体积上下限、目标 115 账号与保存目录、是否自动启用广告过滤）；
- 每次手动执行或定时调度自动检索各磁力源 → 正则/体积筛选 → 按 `info_hash` 幂等去重 → 自动创建 `offline` 任务并提交 115 离线下载；
- 115 离线完成后由 `poll_offline_tasks` 自动触发广告文件过滤并唤醒监控整理入库。
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import json
import logging
import re
import threading
import time
from typing import Any, Iterator
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import ApiError, bad_request, not_found
from app.core.net_safety import humanize_adapter_error, safe_compile_regex, scrub_sensitive_text
from app.db.session import isolated_short_session, session_scope
from app.models.task import Task
from app.services import operation_logs
from app.services.offline_downloads import (
    extract_info_hash,
    get_offline_state,
    reconcile_offline_task_remote,
    resolve_default_offline_savepath,
    resolve_offline_account,
    submit_offline_task,
)
from app.services.resource_search import ensure_default_sources
from app.services.resource_search_dispatch import DEFAULT_SEARCH_DEADLINE_SEC, dispatch_provider_search
from app.services.resource_search_providers import ProviderResult, get_provider
from app.services.system_config_store import read_config_raw, write_config_raw
from app.services.tasks import create_task

logger = logging.getLogger(__name__)

MAGNET_SUBS_CONFIG_KEY = "magnet_subscriptions"
_MAX_SUBMITTED_HASHES = 500


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_subs(db: Session) -> list[dict[str, Any]]:
    data = read_config_raw(db, MAGNET_SUBS_CONFIG_KEY)
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return [x for x in data["items"] if isinstance(x, dict)]
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    return []


def _save_subs(db: Session, items: list[dict[str, Any]]) -> None:
    write_config_raw(db, MAGNET_SUBS_CONFIG_KEY, {"items": items})


def _validate_regex(pattern: str, field_name: str) -> str:
    p = str(pattern or "").strip()
    if not p:
        return ""
    if len(p) > 200:
        raise bad_request("MAGNET_SUB_INVALID", f"{field_name} 长度不能超过 200 字符")
    try:
        safe_compile_regex(p, max_length=200)
    except (re.error, ValueError) as exc:
        raise bad_request("MAGNET_SUB_INVALID", f"{field_name} 正则语法无效或不安全：{exc}") from exc
    return p


def _normalize_sub_fields(payload: dict[str, Any], *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(existing) if existing else {
        "id": f"msub-{uuid.uuid4().hex[:12]}",
        "name": "",
        "keyword": "",
        "enabled": True,
        "source_keys": ["torznab", "magnet_rss"],
        "include_regex": "",
        "exclude_regex": "",
        "min_size_mb": 0.0,
        "max_size_mb": 0.0,
        "account_name": "",
        "savepath": "/离线下载",
        "ad_filter_enabled": True,
        "max_per_run": 5,
        "last_run_at": None,
        "last_matched": 0,
        "last_submitted": 0,
        "last_error": None,
        "submitted_hashes": [],
        "created_at": _now_iso(),
    }
    if "name" in payload and payload["name"] is not None:
        base["name"] = str(payload["name"]).strip()
    if "keyword" in payload and payload["keyword"] is not None:
        base["keyword"] = str(payload["keyword"]).strip()
    if not base["keyword"]:
        raise bad_request("MAGNET_SUB_INVALID", "订阅搜索关键词不能为空")
    if not base["name"]:
        base["name"] = base["keyword"]
    if "enabled" in payload and payload["enabled"] is not None:
        base["enabled"] = bool(payload["enabled"])
    if "source_keys" in payload and isinstance(payload["source_keys"], list):
        keys = [str(k).strip() for k in payload["source_keys"] if str(k).strip()]
        base["source_keys"] = keys or ["torznab", "magnet_rss"]
    if "include_regex" in payload and payload["include_regex"] is not None:
        base["include_regex"] = _validate_regex(payload["include_regex"], "包含正则")
    if "exclude_regex" in payload and payload["exclude_regex"] is not None:
        base["exclude_regex"] = _validate_regex(payload["exclude_regex"], "排除正则")
    if "min_size_mb" in payload and payload["min_size_mb"] is not None:
        base["min_size_mb"] = max(0.0, float(payload["min_size_mb"]))
    if "max_size_mb" in payload and payload["max_size_mb"] is not None:
        base["max_size_mb"] = max(0.0, float(payload["max_size_mb"]))
    if "account_name" in payload and payload["account_name"] is not None:
        base["account_name"] = str(payload["account_name"]).strip()
    if "savepath" in payload and payload["savepath"] is not None:
        sp = "/" + str(payload["savepath"]).strip().strip("/")
        base["savepath"] = sp if sp != "/" else "/离线下载"
    if "ad_filter_enabled" in payload and payload["ad_filter_enabled"] is not None:
        base["ad_filter_enabled"] = bool(payload["ad_filter_enabled"])
    if "max_per_run" in payload and payload["max_per_run"] is not None:
        base["max_per_run"] = max(1, min(50, int(payload["max_per_run"])))
    base["updated_at"] = _now_iso()
    return base


def _public_sub(item: dict[str, Any]) -> dict[str, Any]:
    out = dict(item)
    hashes = out.pop("submitted_hashes", [])
    out["submitted_count"] = len(hashes) if isinstance(hashes, list) else 0
    return out


def list_magnet_subscriptions(db: Session) -> list[dict[str, Any]]:
    return [_public_sub(x) for x in _load_subs(db)]


def create_magnet_subscription(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    items = _load_subs(db)
    sub = _normalize_sub_fields(payload)
    items.insert(0, sub)
    _save_subs(db, items)
    return _public_sub(sub)


def update_magnet_subscription(db: Session, sub_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    items = _load_subs(db)
    idx = next((i for i, x in enumerate(items) if str(x.get("id")) == str(sub_id)), None)
    if idx is None:
        raise not_found("MAGNET_SUB_NOT_FOUND", f"未找到磁力订阅 {sub_id}")
    items[idx] = _normalize_sub_fields(payload, existing=items[idx])
    _save_subs(db, items)
    return _public_sub(items[idx])


def delete_magnet_subscription(db: Session, sub_id: str) -> bool:
    items = _load_subs(db)
    kept = [x for x in items if str(x.get("id")) != str(sub_id)]
    if len(kept) == len(items):
        raise not_found("MAGNET_SUB_NOT_FOUND", f"未找到磁力订阅 {sub_id}")
    _save_subs(db, kept)
    return True


class _MagnetProbeFailure(RuntimeError):
    def __init__(
        self,
        result: ProviderResult,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(str(result.error or "magnet provider failed"))
        self.result = result
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


@contextmanager
def _subscription_read(db: Session | None) -> Iterator[Session]:
    # A caller with pending uncommitted changes keeps its own transactional view; otherwise use short session.
    if db is None:
        with session_scope() as sdb:
            yield sdb
        return
    if db.in_transaction():
        with nullcontext(db) as sdb:
            yield sdb
        return
    with isolated_short_session(db) as sdb:
        yield sdb


@contextmanager
def _subscription_write(db: Session | None) -> Iterator[Session]:
    """短写会话：若外部未持事务（或 db=None），提交并释放写锁后再做下一次外网 I/O。"""
    if db is None:
        with session_scope() as sdb:
            yield sdb
        return
    if db.in_transaction():
        with nullcontext(db) as sdb:
            yield sdb
        return
    with isolated_short_session(db) as sdb:
        try:
            yield sdb
            sdb.commit()
        except Exception:
            sdb.rollback()
            raise


def _persist_magnet_source_tokens(db: Session | None, new_tokens: dict[str, str]) -> None:
    if not new_tokens:
        return
    try:
        with _subscription_write(db) as wdb:
            rows = ensure_default_sources(wdb)
            for key, token in new_tokens.items():
                row = rows.get(key)
                if row is None:
                    continue
                try:
                    cfg = json.loads(row.config_json or "{}")
                    if not isinstance(cfg, dict):
                        cfg = {}
                except Exception:
                    cfg = {}
                cfg["token"] = token
                row.config_json = json.dumps(cfg, ensure_ascii=False)
            wdb.flush()
    except Exception as exc:
        logger.debug("magnet_sub persist new_token skipped: %s", type(exc).__name__)


def _search_magnet_candidates(
    db: Session | None,
    *,
    keyword: str,
    source_keys: list[str],
    cancel_event: threading.Event | None = None,
    deadline_sec: float | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    from app.core.outbound import load_outbound_proxy_config

    with _subscription_read(db) as rdb:
        outbound_cfg = load_outbound_proxy_config(rdb)
        configs = {k: row.config_json for k, row in ensure_default_sources(rdb).items() if row.enabled}

    candidates: list[dict[str, Any]] = []
    errors: list[str] = []
    seen_hashes: set[str] = set()
    new_tokens: dict[str, str] = {}
    kw_clean = str(keyword or "").strip()
    eff_budget = max(1.0, float(deadline_sec)) if deadline_sec is not None else DEFAULT_SEARCH_DEADLINE_SEC
    deadline = time.monotonic() + eff_budget
    started: dict[str, float] = {}

    for key in source_keys:
        provider = get_provider(key)
        if provider is None or key not in configs:
            continue
        try:
            cfg = json.loads(configs[key] or "{}")
            if not isinstance(cfg, dict):
                cfg = {}
        except Exception as exc:
            logger.debug("magnet_sub parse source config failed key=%s: %s", key, exc)
            cfg = {}

        try:
            _k, res = dispatch_provider_search(
                provider,
                keyword=kw_clean,
                deep=0,
                dt_filter="magnet",
                effective_target_drives={"magnet"},
                force_bypass_scopes=False,
                force=False,
                tmdb_id_val=None,
                media_type_val=None,
                season_val=None,
                cfg=cfg,
                outbound_cfg=outbound_cfg,
                deadline=deadline,
                default_budget=DEFAULT_SEARCH_DEADLINE_SEC,
                eff_budget=eff_budget,
                cancel_event=cancel_event,
                started=started,
                circuit_fail_threshold=3,
                probe_failure_cls=_MagnetProbeFailure,
            )
        except Exception as exc:
            err_line = f"{key}: {scrub_sensitive_text(humanize_adapter_error(exc))}"
            if err_line not in errors:
                errors.append(err_line)
            continue

        if res.new_token:
            new_tokens[key] = str(res.new_token)

        if res.error:
            if str(res.error_class or "") == "CircuitOpen":
                clean_msg = scrub_sensitive_text(res.error)
                err_line = f"{key}: {clean_msg}" if "熔断冷却中" in clean_msg else f"{key}: 熔断冷却中（{clean_msg}）"
            else:
                err_line = f"{key}: {scrub_sensitive_text(humanize_adapter_error(res.error))}"
            if err_line not in errors:
                errors.append(err_line)
        for it in res.items:
            url = str(it.get("shareurl") or "").strip()
            if not url.lower().startswith("magnet:?"):
                continue
            ih = extract_info_hash(url) or url.split("&")[0].lower()
            if ih in seen_hashes:
                continue
            seen_hashes.add(ih)
            item_copy = dict(it)
            item_copy["info_hash"] = ih
            item_copy["source_key"] = key
            candidates.append(item_copy)

    if new_tokens:
        _persist_magnet_source_tokens(db, new_tokens)
    return candidates, errors


def _filter_candidates(candidates: list[dict[str, Any]], sub: dict[str, Any]) -> list[dict[str, Any]]:
    inc_re = re.compile(sub["include_regex"], re.IGNORECASE) if sub.get("include_regex") else None
    exc_re = re.compile(sub["exclude_regex"], re.IGNORECASE) if sub.get("exclude_regex") else None
    min_b = int(float(sub.get("min_size_mb") or 0) * 1024 * 1024)
    max_b = int(float(sub.get("max_size_mb") or 0) * 1024 * 1024)
    known = set(sub.get("submitted_hashes") or [])

    matched: list[dict[str, Any]] = []
    for item in candidates:
        title = str(item.get("taskname") or "")
        ih = str(item.get("info_hash") or "")
        size_b = int(item.get("size_bytes") or 0)
        if ih and ih in known:
            continue
        if inc_re and not inc_re.search(title):
            continue
        if exc_re and exc_re.search(title):
            continue
        if min_b > 0 and size_b > 0 and size_b < min_b:
            continue
        if max_b > 0 and size_b > 0 and size_b > max_b:
            continue
        matched.append(item)
    return matched


def _find_existing_offline_task(db: Session, *, info_hash: str, shareurl: str) -> Task | None:
    ih = str(info_hash or "").strip().lower()
    rows = db.execute(select(Task).where(Task.task_type == "offline").order_by(Task.id.desc())).scalars().all()
    for row in rows:
        if shareurl and str(row.shareurl or "").strip() == shareurl:
            return row
        if ih:
            st = get_offline_state(row)
            st_ih = str(st.get("info_hash") or "").strip().lower()
            url_ih = extract_info_hash(str(row.shareurl or "")).strip().lower()
            if ih == st_ih or ih == url_ih:
                return row
    return None


def _task_extra_dict(task: Task) -> dict[str, Any]:
    try:
        extra = json.loads(task.extra_json or "{}")
        return extra if isinstance(extra, dict) else {}
    except (TypeError, ValueError) as exc:
        logger.debug("magnet_sub parse task extra_json failed task=%s: %s", getattr(task, "id", None), exc)
        return {}


def _ensure_task_extra_flags(
    task: Task,
    *,
    ad_filter_enabled: bool,
    magnet_sub_id: str,
    preserve_owner: bool = False,
) -> None:
    extra = _task_extra_dict(task)
    extra["ad_filter_enabled"] = bool(ad_filter_enabled)
    if not preserve_owner:
        extra["magnet_sub_id"] = str(magnet_sub_id)
    task.extra_json = json.dumps(extra, ensure_ascii=False)


def _reuse_existing_offline_task(
    wdb: Session,
    existing: Task,
    *,
    target_account_name: str,
    resolved_savepath: str,
    ad_filter_enabled: bool,
    sub_id: str,
) -> tuple[int, str, bool]:
    st_status = str(get_offline_state(existing).get("status") or "pending").strip().lower()
    if st_status in ("downloading", "submitted", "running", "completed"):
        return int(existing.id), "already_active", False
    existing_sub_id = str(_task_extra_dict(existing).get("magnet_sub_id") or "").strip()
    existing_account = str(existing.account_name or "").strip()
    # GLM-LINK-02: 已存在且非当前订阅创建的手动/他属任务（已有明确 account_name）严禁无条件覆盖用户账号
    preserve_owner = bool(existing_account and existing_sub_id != str(sub_id))
    if not preserve_owner:
        existing.account_name = target_account_name
    if not existing.savepath:
        existing.savepath = resolved_savepath
    _ensure_task_extra_flags(
        existing,
        ad_filter_enabled=ad_filter_enabled,
        magnet_sub_id=sub_id,
        preserve_owner=preserve_owner,
    )
    wdb.flush()
    return int(existing.id), "reused", True


def _prepare_magnet_candidate_task(
    db: Session | None,
    *,
    sub: dict[str, Any],
    cand: dict[str, Any],
    target_account_name: str,
    resolved_savepath: str,
) -> tuple[int | None, str, bool]:
    """短写事务中查重/复用/创建离线 Task，返回 `(task_id, action, needs_reconcile)`。"""
    magnet_url = str(cand["shareurl"])
    title = str(cand.get("taskname") or sub["name"])[:240]
    ih = str(cand.get("info_hash") or extract_info_hash(magnet_url)).strip().lower()
    ad_filter_enabled = bool(sub.get("ad_filter_enabled", True))
    sub_id = str(sub["id"])

    with _subscription_write(db) as wdb:
        existing = _find_existing_offline_task(wdb, info_hash=ih, shareurl=magnet_url)
        if existing is not None:
            return _reuse_existing_offline_task(
                wdb,
                existing,
                target_account_name=target_account_name,
                resolved_savepath=resolved_savepath,
                ad_filter_enabled=ad_filter_enabled,
                sub_id=sub_id,
            )

        try:
            with wdb.begin_nested():
                task = create_task(
                    wdb,
                    task_type="offline",
                    taskname=title,
                    shareurl=magnet_url,
                    savepath=resolved_savepath,
                    account_name=target_account_name,
                    enabled=True,
                    force=False,
                    extra={"ad_filter_enabled": ad_filter_enabled, "magnet_sub_id": sub_id},
                )
                wdb.flush()
            return int(task.id), "created", False
        except (ApiError, IntegrityError) as exc:
            if isinstance(exc, IntegrityError) or exc.code == "TASK_DUPLICATE_SHAREURL":
                dup = _find_existing_offline_task(wdb, info_hash=ih, shareurl=magnet_url)
                if dup is not None:
                    return _reuse_existing_offline_task(
                        wdb,
                        dup,
                        target_account_name=target_account_name,
                        resolved_savepath=resolved_savepath,
                        ad_filter_enabled=ad_filter_enabled,
                        sub_id=sub_id,
                    )
            raise


def _submit_magnet_candidate_detached(
    db: Session | None,
    *,
    task_id: int,
    target_account_name: str,
    info_hash: str,
    needs_reconcile: bool,
    trigger: str,
) -> dict[str, Any]:
    """在独立短会话内先对账（如需）再提交 115 离线，绝不跨多条候选长持 SQLite 写锁。"""
    with _subscription_write(db) as wdb:
        task = wdb.get(Task, int(task_id))
        if task is None:
            return {"ok": False, "task_id": int(task_id), "error": "离线任务不存在"}
        if needs_reconcile and info_hash:
            try:
                eff_account_name = str(task.account_name or "").strip() or target_account_name
                account = resolve_offline_account(wdb, eff_account_name)
                reconciled = reconcile_offline_task_remote(wdb, task, account=account, info_hash=info_hash)
                if reconciled is not None:
                    return reconciled
            except Exception as rec_exc:
                logger.debug("magnet_sub reconcile_offline_task_remote skipped task=%s: %s", task_id, type(rec_exc).__name__)
        return submit_offline_task(wdb, task, trigger=f"magnet_sub:{trigger}")


def run_magnet_subscription(
    db: Session | None,
    sub_id: str,
    *,
    dry_run: bool = False,
    trigger: str = "manual",
) -> dict[str, Any]:
    with _subscription_read(db) as rdb:
        sub = next((x for x in _load_subs(rdb) if str(x.get("id")) == str(sub_id)), None)
    if sub is None:
        raise not_found("MAGNET_SUB_NOT_FOUND", f"未找到磁力订阅 {sub_id}")

    candidates, errors = _search_magnet_candidates(
        db,
        keyword=str(sub.get("keyword") or ""),
        source_keys=list(sub.get("source_keys") or ["torznab", "magnet_rss"]),
    )
    matched = _filter_candidates(candidates, sub)
    limit = int(sub.get("max_per_run") or 5)
    selected = matched[:limit]

    submitted: list[dict[str, Any]] = []
    known_hashes = list(sub.get("submitted_hashes") or [])

    if not dry_run:
        target_account_name = ""
        resolved_savepath = str(sub.get("savepath") or "/离线下载")
        can_dispatch = True
        if selected:
            try:
                with _subscription_read(db) as rdb:
                    acc = resolve_offline_account(rdb, str(sub.get("account_name") or "").strip() or None)
                    target_account_name = str(acc.name)
                    raw_sp = str(sub.get("savepath") or "").strip()
                    if not raw_sp or raw_sp in ("/", "/离线下载"):
                        resolved_savepath = resolve_default_offline_savepath(rdb, acc)
                    else:
                        resolved_savepath = "/" + raw_sp.strip("/")
            except Exception as acc_exc:
                can_dispatch = False
                errors.append(scrub_sensitive_text(humanize_adapter_error(acc_exc)))

        if can_dispatch:
            for cand in selected:
                magnet_url = str(cand["shareurl"])
                title = str(cand.get("taskname") or sub["name"])[:240]
                ih = str(cand.get("info_hash") or extract_info_hash(magnet_url)).strip().lower()
                try:
                    task_id, action, needs_reconcile = _prepare_magnet_candidate_task(
                        db,
                        sub=sub,
                        cand=cand,
                        target_account_name=target_account_name,
                        resolved_savepath=resolved_savepath,
                    )
                    if action == "already_active":
                        if ih and ih not in known_hashes:
                            known_hashes.append(ih)
                        continue
                    sres = _submit_magnet_candidate_detached(
                        db,
                        task_id=int(task_id or 0),
                        target_account_name=target_account_name,
                        info_hash=ih,
                        needs_reconcile=needs_reconcile,
                        trigger=trigger,
                    )
                    if sres.get("ok"):
                        if ih and ih not in known_hashes:
                            known_hashes.append(ih)
                        entry = {"task_id": int(task_id or 0), "title": title, "info_hash": ih, "ok": True}
                        if sres.get("reconciled"):
                            entry["reconciled"] = True
                        submitted.append(entry)
                    else:
                        safe_err = scrub_sensitive_text(humanize_adapter_error(str(sres.get("error") or "离线提交失败")))
                        errors.append(f"{title[:40]}: {safe_err}")
                        submitted.append({"task_id": int(task_id or 0), "title": title, "info_hash": ih, "ok": False, "error": safe_err})
                except Exception as exc:
                    safe_exc = scrub_sensitive_text(humanize_adapter_error(exc))
                    errors.append(f"{title[:40]}: {safe_exc}")
                    submitted.append({"title": title, "info_hash": ih, "ok": False, "error": safe_exc})

        clean_errors = [scrub_sensitive_text(str(e)) for e in errors if str(e).strip()]
        dedup_errors = list(dict.fromkeys(e for e in clean_errors if e))
        errors = dedup_errors
        err_summary = scrub_sensitive_text("; ".join(dedup_errors[:3]), max_len=240) if dedup_errors else None

        with _subscription_write(db) as wdb:
            items = _load_subs(wdb)
            idx = next((i for i, x in enumerate(items) if str(x.get("id")) == str(sub_id)), None)
            if idx is None:
                raise not_found("MAGNET_SUB_NOT_FOUND", "磁力订阅已删除")
            cur_sub = dict(items[idx])
            prev_error = str(cur_sub.get("last_error") or "").strip()
            merged_hashes = list(cur_sub.get("submitted_hashes") or [])
            for h in known_hashes:
                if h and h not in merged_hashes:
                    merged_hashes.append(h)
            cur_sub["submitted_hashes"] = merged_hashes[-_MAX_SUBMITTED_HASHES:]
            cur_sub["last_run_at"] = _now_iso()
            cur_sub["last_matched"] = len(matched)
            cur_sub["last_submitted"] = sum(1 for s in submitted if s.get("ok"))
            cur_sub["last_error"] = err_summary
            if err_summary and cur_sub["last_submitted"] == 0 and prev_error == err_summary:
                cur_sub["consecutive_error_count"] = int(cur_sub.get("consecutive_error_count") or 1) + 1
            elif err_summary and cur_sub["last_submitted"] == 0:
                cur_sub["consecutive_error_count"] = 1
            else:
                cur_sub["consecutive_error_count"] = 0
            items[idx] = cur_sub
            write_config_raw(wdb, MAGNET_SUBS_CONFIG_KEY, {"items": items}, commit=False)
            sub = cur_sub

            suppress_dup_alert = bool(
                trigger == "scheduler"
                and err_summary
                and cur_sub["last_submitted"] == 0
                and prev_error == err_summary
            )
            if suppress_dup_alert:
                logger.debug(
                    "magnet_sub repeated consecutive failure alert suppressed sub=%s count=%s err=%s",
                    cur_sub["id"],
                    cur_sub["consecutive_error_count"],
                    err_summary,
                )
            else:
                try:
                    operation_logs.write_operation_log(
                        wdb,
                        module="magnet_subscription",
                        action="run",
                        status="success" if not dedup_errors or cur_sub["last_submitted"] > 0 else "failed",
                        trigger=trigger,
                        target_type="magnet_subscription",
                        target_id=str(cur_sub["id"]),
                        target_name=str(cur_sub["name"]),
                        summary=f"磁力订阅「{cur_sub['name']}」命中 {len(matched)} 条，提交 115 离线 {cur_sub['last_submitted']} 条",
                        detail={"matched": len(matched), "submitted": submitted, "errors": dedup_errors[:5]},
                    )
                except Exception as exc:
                    logger.debug("write magnet_sub oplog failed: %s", exc)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "subscription": _public_sub(sub),
        "total_candidates": len(candidates),
        "matched_count": len(matched),
        "submitted_count": sum(1 for s in submitted if s.get("ok")),
        "preview_items": selected if dry_run else submitted,
        "errors": [scrub_sensitive_text(str(e)) for e in errors if str(e).strip()],
    }


def poll_magnet_subscriptions(db: Session, *, trigger: str = "scheduler") -> dict[str, Any]:
    with _subscription_read(db) as rdb:
        items = _load_subs(rdb)
    enabled_ids = [str(x["id"]) for x in items if x.get("enabled")]
    ran = 0
    total_submitted = 0
    for sid in enabled_ids:
        try:
            res = run_magnet_subscription(db, sid, dry_run=False, trigger=trigger)
            ran += 1
            total_submitted += int(res.get("submitted_count") or 0)
        except Exception as exc:
            logger.warning("poll magnet subscription %s failed: %s", sid, scrub_sensitive_text(str(exc)))
    if db.in_transaction():
        db.commit()
    return {"ok": True, "ran": ran, "submitted": total_submitted}
