from __future__ import annotations

from concurrent.futures import CancelledError, FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import contextmanager, nullcontext
import logging
import math
import os
import random
import threading
import time
from typing import Any, Callable
from uuid import uuid4

from cachetools import TTLCache
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.errors import not_found
from app.core.net_safety import scrub_sensitive_text
from app.core.settings import settings
from app.db.session import (
    SessionLocal,
    after_session_commit,
    isolated_short_session,
    session_from_db,
    sqlite_session_holds_write_lock,
)
from app.extensions.adapters.preview_budget import DirectoryBudget
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.share_preview_batch_cache import SharePreviewBatchCache
from app.schemas.task_browse import SharePreviewBatchIn, SharePreviewBatchItemOut, SharePreviewBatchOut
from app.services.drive_account_roles import get_account_role, is_non_ingest_role
from app.services.drama_share_expiry import (
    classify_transient_preview_error as _classify_transient_preview_error,
    normalize_share_expiry,
    refresh_cached_expiry,
    share_response_status,
)
from app.services.invalid_share_links import (
    confirmed_invalid_share as _should_persist_invalid_share_link,
    fits_shareurl_column,
    incomplete_preview_message,
    upsert_invalid_share_link,
)
from app.services.share_preview_tree import (
    ShareListingError,
    incomplete_response,
    is_archive_name,
    main_episode_pairs as main_episode_pairs,
    preview_failure_message,
    resolve_latest_video as _auto_resolve_latest_video,
)
from app.services.outbound_probe_coordinator import CircuitOpenError, OutboundBusyError, outbound_probe_coordinator
from app.services.share_preview_batch_cache import (
    get_cached_preview_batch_item as get_cached_preview_batch_item,
    get_negative_preview_rows,
    purge_old_preview_batch_cache as purge_old_preview_batch_cache,
    upsert_preview_batch_cache,
)
from app.services.share_preview_outcome import (
    AccountScope,
    PreviewCandidate,
    PreviewKey,
    digest,
    failed_preview,
    is_confirmed_zero_video_preview,
    is_preview_usable_for_binding,
    preview_cache_key as _preview_cache_key,
    preview_from_probe,
)

logger = logging.getLogger(__name__)

_share_preview_batch_cache = TTLCache(
    maxsize=max(1, int(getattr(settings, "tasks_share_preview_batch_cache_max_entries", 2000) or 2000)),
    ttl=max(1, int(getattr(settings, "tasks_share_preview_batch_cache_ttl_seconds", 300) or 300)),
)
_share_preview_batch_cache_lock = threading.Lock()
_share_preview_batch_cache_seq = 0


def _is_stale_cached_preview_item(item: SharePreviewBatchItemOut) -> bool:
    if (item.preview_complete is not True or item.preview_state in {"unavailable", "incomplete"}
            or incomplete_preview_message(item.message)):
        return True
    if not item.ok:
        return not _should_persist_invalid_share_link(item.message)
    latest = item.latest_video
    name = latest.get("name") if isinstance(latest, dict) else getattr(latest, "name", None)
    return is_archive_name(str(name or "")) or any(is_archive_name(n) for n in item.sample_names)


def cache_clear() -> None:
    with _share_preview_batch_cache_lock:
        _share_preview_batch_cache.clear()


def is_shareurl_confirmed_zero_video_in_cache(
    shareurl: str,
    *,
    account_name: str | None = None,
) -> bool:
    """Zero-I/O check: True only if a non-expired completed preview scan confirmed 0 video files."""
    url = str(shareurl or "").strip()
    if not url:
        return False
    requested = str(account_name or "").strip() or None
    from app.services.resource_share_identity import normalize_share_identity

    target_ident = normalize_share_identity(url)
    now = time.time()
    with _share_preview_batch_cache_lock:
        entries = list(_share_preview_batch_cache.items())
    matches: list[tuple[tuple[float, int], Any]] = []
    for key, entry in entries:
        if not isinstance(entry, tuple) or len(entry) not in (2, 3):
            continue
        hit, expires = entry[0], entry[1]
        raw_ts = entry[2] if len(entry) == 3 else (0.0, -1)
        ts_key = raw_ts if isinstance(raw_ts, tuple) else (float(raw_ts or 0.0), 0)
        if expires is not None and now >= expires:
            continue
        hit_url = str(getattr(hit, "shareurl", "") or "").strip()
        if hit_url != url:
            if target_ident is None or normalize_share_identity(hit_url) != target_ident:
                continue
        if requested is not None and getattr(key, "requested_account_scope", None) not in (None, requested):
            continue
        matches.append((ts_key, hit))
    if not matches:
        return False
    matches.sort(key=lambda pair: pair[0], reverse=True)
    return is_confirmed_zero_video_preview(matches[0][1])


def _share_preview_batch_cache_get(
    *, shareurl: str, account_name: str | None = None, key: PreviewKey | None = None,
) -> SharePreviewBatchItemOut | None:
    key = key or _preview_cache_key(shareurl, account_name)
    with _share_preview_batch_cache_lock:
        entry = _share_preview_batch_cache.get(key)
        if entry is None:
            return None
        if not isinstance(entry, tuple) or len(entry) not in (2, 3):
            _share_preview_batch_cache.pop(key, None)
            return None
        hit, expires = entry[0], entry[1]
        if (expires is not None and time.time() >= expires) or _is_stale_cached_preview_item(hit):
            _share_preview_batch_cache.pop(key, None)
            return None
    result = hit.model_copy(deep=True)
    refresh_cached_expiry(result)
    return result


def _share_preview_batch_cache_set(
    *, shareurl: str, item: SharePreviewBatchItemOut, neg_expires_ts: float | None = None,
    account_name: str | None = None, key: PreviewKey | None = None,
) -> None:
    if _is_stale_cached_preview_item(item):
        return
    key = key or _preview_cache_key(shareurl, account_name)
    snapshot = item.model_copy(deep=True)
    global _share_preview_batch_cache_seq
    with _share_preview_batch_cache_lock:
        _share_preview_batch_cache_seq += 1
        now = time.time()
        ts = (now, _share_preview_batch_cache_seq)
        expires = None
        if not snapshot.ok:
            expires = now + _share_preview_batch_cache.ttl
            if neg_expires_ts is not None:
                expires = min(expires, neg_expires_ts)
            prior = _share_preview_batch_cache.get(key)
            if prior and prior[1] is not None and prior[1] > now:
                expires = min(expires, prior[1])
        _share_preview_batch_cache[key] = (snapshot, expires, ts)


class _SharePreviewTransientError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


# v2.37.1: 分享链接批量预览分盘并发上限与提交节流抖动（防 115/夸克/UC 6 并发打爆风控）
_DRIVE_PREVIEW_MAX_WORKERS: dict[str, int] = {
    "115": 1,
    "quark": 2,
    "uc": 2,
    "cloud189": 2,
    "aliyun": 2,
    "123pan": 2,
    "cloud139": 2,
    "guangya": 2,
}
_DRIVE_PREVIEW_SLOTS = {name: threading.BoundedSemaphore(cap) for name, cap in _DRIVE_PREVIEW_MAX_WORKERS.items()}
_DRIVE_PREVIEW_PACING: dict[str, tuple[float, float]] = {
    "115": (0.65, 1.05),
    "quark": (0.25, 0.45),
    "uc": (0.25, 0.45),
    "cloud189": (0.15, 0.30),
    "aliyun": (0.20, 0.35),
}
_DEFAULT_PREVIEW_PACING: tuple[float, float] = (0.15, 0.30)


def _resolve_preview_workers(drive_type: str, requested: int | None, url_count: int) -> int:
    drv = str(drive_type or "").strip().lower()
    cap = _DRIVE_PREVIEW_MAX_WORKERS.get(drv, 2)
    req = int(requested) if requested is not None else cap
    return max(1, min(req, cap, max(1, int(url_count))))


def _safe_preview_error(e: Exception) -> str:
    return scrub_sensitive_text(f"{type(e).__name__}: {e}")


def _load_candidate_accounts_by_drive(
    db: Session,
    drive_types: list[str],
    *,
    specified_account: str | None,
    scopes: dict[str, AccountScope] | None = None,
) -> tuple[dict[str, list[str]], dict[str, str]]:
    rows = db.scalars(select(DriveAccount).where(
        DriveAccount.enabled.is_(True), DriveAccount.drive_type.in_(drive_types),
    )).all()
    requested = str(specified_account or "").strip()
    grouped = {dt: [] for dt in drive_types}
    for row in rows:
        role = get_account_role(row)
        if requested:
            if row.name != requested:
                continue
        elif is_non_ingest_role(role):
            continue
        grouped[row.drive_type].append((row, role))

    out, errors = {}, {}
    for dt, candidates in grouped.items():
        candidates.sort(key=lambda pair: (
            not pair[0].is_default, pair[0].runtime_status != "active", pair[0].id,
        ))
        if scopes is not None:
            scopes[dt] = AccountScope(
                digest([(r.id, r.name) for r, _ in candidates]),
                tuple(int(r.credential_epoch or 0) for r, _ in candidates),
                digest([(role, r.config_json, r.is_default, r.priority) for r, role in candidates]),
            )
        if requested and not candidates:
            errors[dt] = _safe_preview_error(not_found("DRIVE_ACCOUNT_NOT_FOUND", "指定账号不存在或不可用"))
        else:
            out[dt] = [r.name for r, _ in candidates]
    return out, errors


class _PreviewTimer:
    """One monotonic deadline covers initialization, queueing, locks and all retries."""

    def __init__(self, deadline=None, limit=None, *, started=None):
        self.created_at = time.monotonic() if started is None else started
        caps = [deadline] if deadline is not None else []
        if limit is not None:
            caps.append(self.created_at + limit)
        self.deadline = min(caps, default=None)
        self.request_id = uuid4().hex
        self.cancel_event = threading.Event()
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True
        self.cancel_event.set()

    def elapsed(self) -> float:
        return max(0.0, time.monotonic() - self.created_at)

    def remaining(self) -> float | None:
        return None if self.deadline is None else max(0.0, self.deadline - time.monotonic())

    def expired(self) -> bool:
        return self.cancelled or self.cancel_event.is_set() or self.remaining() == 0

    @contextmanager
    def request(self, lock):
        while not self.expired():
            remaining = self.remaining()
            if lock.acquire(timeout=min(0.05, remaining) if remaining is not None else 0.05):
                break
        else:
            raise TimeoutError("候选预览排队超时")
        try:
            if self.expired():
                raise TimeoutError("候选预览超时")
            yield
        finally:
            lock.release()


def _run_upstream_share_preview(
    *,
    url: str,
    timer: _PreviewTimer | None = None,
    candidate_names: list[str],
    drive_type: str,
    get_ready_adapter: Callable[[str], Any],
    get_adapter_call_lock: Callable[[str], threading.Lock],
) -> tuple[bool, str | None, str | None, str | None, dict | None, dict[str, Any]]:
    timer = timer or _PreviewTimer()
    budget = DirectoryBudget(timer.expired)
    failures: list[tuple[str, bool]] = []
    for name in candidate_names:
        if budget.truncated or not budget.remaining or timer.expired():
            budget.truncated = True
            break
        try:
            lock = get_adapter_call_lock(name)
            with timer.request(lock):
                adapter = get_ready_adapter(name)
                if adapter is None:
                    failures.append((f"账号 {name}: 不可用", False))
                    continue
            pwd_id, passcode, start_fid, _ = adapter.extract_url(url)
            if not pwd_id:
                failures.append(("无法解析分享链接", False))
                break
            with timer.request(lock):
                response = budget.token(adapter, pwd_id, passcode or "", drive_type)
            if budget.truncated or incomplete_response(response):
                budget.truncated = True
                break
            data = response.get("data")
            token = data.get("stoken") if isinstance(data, dict) else None
            if not token or response.get("success") is False or share_response_status(response):
                error = preview_failure_message(response, "获取分享 token 失败")
                failures.append((f"账号 {name}: {scrub_sensitive_text(error)}", _should_persist_invalid_share_link(error)))
                continue
            with timer.request(lock):
                parent, latest, stats = _auto_resolve_latest_video(
                    adapter, pwd_id, token, start_fid or "", budget=budget,
                )
        except Exception as exc:
            confirmed = isinstance(exc, ShareListingError) and _should_persist_invalid_share_link(str(exc))
            failures.append((f"账号 {name}: {_safe_preview_error(exc)}", confirmed))
            continue
        if timer.expired():
            break
        stats["share_title"] = next((str(data[k]).strip() for k in ("title", "share_title", "share_name", "name")
                                     if data.get(k)), None)
        stats["share_metadata"] = normalize_share_expiry(drive_type, data)
        return True, None, name, parent, latest, stats

    # A later 404 cannot override an earlier timeout or permission failure.
    confirmed = bool(failures) and all(dead for _, dead in failures)
    if timer.expired():
        message, confirmed = "候选预览超时", False
    elif budget.truncated:
        message, confirmed = "分享目录预览预算超限", False
    elif confirmed:
        message = failures[0][0]
    else:
        message = next((msg for msg, dead in failures if not dead), "没有可用账号")
        if _should_persist_invalid_share_link(message):
            message = "分享预览不完整，请稍后重试"
        transient, status, retry = _classify_transient_preview_error(message)
        if transient and not any(dead for _, dead in failures):
            raise _SharePreviewTransientError(message, status_code=status, retry_after_seconds=retry)
    return False, message, None, None, None, {"preview_complete": confirmed}


def _preview_one_url_task(
    *,
    drive_type: str,
    url: str,
    candidate_names: list[str],
    drive_sem: threading.BoundedSemaphore,
    timer: _PreviewTimer | None = None,
    key: PreviewKey | None = None,
    account_scope: str | None = None,
    get_ready_adapter: Callable[[str], Any],
    get_adapter_call_lock: Callable[[str], threading.Lock],
    emit_progress=None,
    defer_write=True,
) -> PreviewCandidate:
    timer = timer or _PreviewTimer(limit=5.0)
    key = key or _preview_cache_key(url, account_scope, drive_type=drive_type,
                                    scope=AccountScope(digest(candidate_names), (), digest(None)))

    def probe():
        # Keep the permit on the actual network call even if its last waiter times out.
        try:
            with timer.request(drive_sem):
                return _run_upstream_share_preview(
                    url=url, timer=timer, candidate_names=candidate_names, drive_type=drive_type,
                    get_ready_adapter=get_ready_adapter, get_adapter_call_lock=get_adapter_call_lock,
                )
        except TimeoutError as exc:
            raise OutboundBusyError(str(exc)) from exc

    try:
        result = outbound_probe_coordinator.execute(
            domain="share_preview", source_key=f"share:{drive_type}", request_key=key.request_key,
            single_flight=True, timeout_seconds=timer.remaining(), cancel_event=timer.cancel_event, fn=probe,
        )
        item = preview_from_probe(url, drive_type, result)
    except CircuitOpenError as exc:
        item = failed_preview(url, drive_type, f"分享预览冷却中（剩余 {max(1, math.ceil(exc.remaining_seconds))}s）")
    except (OutboundBusyError, CancelledError, TimeoutError):
        item = failed_preview(url, drive_type, "候选预览超时或并发繁忙")
    except _SharePreviewTransientError as exc:
        item = failed_preview(url, drive_type, str(exc))
    except Exception as exc:
        item = failed_preview(url, drive_type, _safe_preview_error(exc))
    if timer.expired():
        item = failed_preview(url, drive_type, "候选预览超时")
    return PreviewCandidate(timer.request_id, timer.deadline, key, item)


def _run_drive_preview_batch(
    drive_type: str,
    urls: list[str],
    candidate_names: list[str],
    *,
    max_workers: int,
    item_timeout_s: float,
    overall_deadline: float,
    total_budget_s: float,
    get_ready_adapter: Callable[[str], Any],
    get_adapter_call_lock: Callable[[str], threading.Lock],
    emit_progress: Callable[[str], None],
    keys: dict[str, PreviewKey] | None = None,
    started: float | None = None,
    defer_write: bool = False,
) -> tuple[list[SharePreviewBatchItemOut], bool, bool]:
    """Accept a candidate exactly once, before its deadline. Never wait for abandoned probes."""
    workers = _resolve_preview_workers(drive_type, max_workers, len(urls))
    drive_sem = _DRIVE_PREVIEW_SLOTS.setdefault(drive_type.lower(), threading.BoundedSemaphore(2))
    pacing = _DRIVE_PREVIEW_PACING.get(drive_type.lower(), _DEFAULT_PREVIEW_PACING)
    apply_pacing = os.getenv("XXM_TESTING") != "1" and len(urls) > 1
    results = {}
    pending = {}
    next_submit = 0.0
    cursor = 0

    def finish(url, item):
        results[url] = item
        emit_progress(url)

    while pending or cursor < len(urls):
        now = time.monotonic()
        if now >= overall_deadline or not candidate_names:
            reason = "没有可用的网盘账号" if not candidate_names else f"搜索总预算超限（>{total_budget_s:g}s）"
            for future, (url, timer) in pending.items():
                timer.cancel()
                future.cancel()
                finish(url, failed_preview(url, drive_type, reason))
            for url in urls[cursor:]:
                finish(url, failed_preview(url, drive_type, reason))
            break

        while cursor < len(urls) and len(pending) < workers and now >= next_submit:
            url = urls[cursor]
            timer = _PreviewTimer(overall_deadline, item_timeout_s, started=started if cursor < workers else None)
            cursor += 1
            if timer.expired():
                finish(url, failed_preview(url, drive_type, "候选预览初始化超时"))
                continue
            future = outbound_probe_coordinator.submit(
                _preview_one_url_task, drive_type=drive_type, url=url, timer=timer, drive_sem=drive_sem,
                candidate_names=candidate_names, key=keys[url] if keys else None,
                get_ready_adapter=get_ready_adapter, get_adapter_call_lock=get_adapter_call_lock,
            )
            pending[future] = (url, timer)
            next_submit = now + (random.uniform(*pacing) if apply_pacing else 0)

        wake = min((timer.deadline for _, timer in pending.values()), default=overall_deadline)
        if cursor < len(urls) and len(pending) < workers:
            wake = min(wake, next_submit)
        delay = max(0.0, wake - time.monotonic())
        if not pending:
            if cursor < len(urls):
                time.sleep(delay)
            continue
        done, _ = wait(tuple(pending), timeout=delay, return_when=FIRST_COMPLETED)
        for future, (url, timer) in list(pending.items()):
            if future not in done and not timer.expired():
                continue
            del pending[future]
            if timer.expired():
                timer.cancel()
                future.cancel()
                item = failed_preview(url, drive_type, f"候选预览超时（>{item_timeout_s:g}s）")
            else:
                try:
                    candidate = future.result()
                    if (candidate.request_id != timer.request_id or candidate.deadline != timer.deadline
                            or candidate.item.shareurl != url or (keys and candidate.key != keys[url])
                            or timer.expired()):
                        item = failed_preview(url, drive_type, "预览请求已取消或已超时")
                    else:
                        item = candidate.item
                except Exception as exc:
                    item = failed_preview(url, drive_type, _safe_preview_error(exc))
            finish(url, item)

    ordered = [results[url] for url in urls]
    cached = invalid = False
    if not defer_write:
        for item in ordered:
            if item.preview_complete:
                written, banned = _persist_preview_outcome(item, item.shareurl)
                cached |= written
                invalid |= banned
    return ordered, cached, invalid


def _ensure_outer_transaction(db: Session) -> None:
    # In sqlite3 legacy transaction mode, releasing the first savepoint without
    # an explicit BEGIN would commit before the owner can roll back.
    if db.get_bind().dialect.name == "sqlite":
        connection = db.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN")


def _persist_preview_outcome(
    out: SharePreviewBatchItemOut, url: str, *, db: Session | None = None, key: PreviewKey | None = None,
) -> tuple[bool, bool]:
    """One savepoint covers both tables. Publish a detached snapshot only on outer commit."""
    if out.shareurl != url or _is_stale_cached_preview_item(out):
        return False, False
    if db is None:
        with SessionLocal() as session, session.begin():
            return _persist_preview_outcome(out, url, db=session, key=key)
    if not fits_shareurl_column(db, url):
        return False, False
    ttl = int(getattr(settings, "tasks_share_preview_batch_db_cache_ttl_seconds", 21600) or 21600)
    try:
        _ensure_outer_transaction(db)
        with db.begin_nested():
            written = upsert_preview_batch_cache(
                db, shareurl=url, drive_type=out.drive_type, ok=out.ok, message=out.message, ttl_seconds=ttl,
            )
            invalid = not out.ok and upsert_invalid_share_link(
                db, shareurl=url, drive_type=out.drive_type, message=out.message,
            )
            # A successful read can be reused after a no-op DB transaction. Only an
            # actual write contributes to changed, and a rollback drops this callback.
            if written or out.ok:
                snapshot = out.model_copy(deep=True)
                expires = None if out.ok else time.time() + ttl
                after_session_commit(db, lambda: _share_preview_batch_cache_set(
                    shareurl=url, item=snapshot, key=key, neg_expires_ts=expires,
                ))
        return written, invalid
    except Exception as exc:
        logger.warning("Preview write rolled back (%s)", type(exc).__name__)
        return False, False


def _collect_cached_preview_items(db, keys):
    results, missed, hits = {}, [], []
    for url, key in keys.items():
        item = _share_preview_batch_cache_get(shareurl=url, key=key)
        if item is None:
            missed.append(url)
        else:
            results[url] = item
    try:
        rows = get_negative_preview_rows(db, missed)
    except Exception as exc:
        logger.warning("Preview cache lookup failed (%s)", type(exc).__name__)
        rows = {}
    per_drive = {}
    for url in missed:
        key = keys[url]
        row = rows.get(url)
        if row is not None:
            results[url] = failed_preview(url, key.drive_type, row.message, confirmed=True)
            hits.append(url)
        else:
            per_drive.setdefault(key.drive_type, []).append(url)
    return results, per_drive, hits


def _commit_collected(db, results, fresh, hits, keys, account_name):
    """Recheck account generations in the writer's view, without opening a competing SQLite writer."""
    if not fresh and not hits:
        return False
    changed = False
    caller_owned = sqlite_session_holds_write_lock(db)
    try:
        with (nullcontext(db) if caller_owned else session_from_db(db)) as writer:
            scopes = {}
            drives = list(dict.fromkeys(keys[u].drive_type for u in fresh))
            if drives:
                _load_candidate_accounts_by_drive(writer, drives, specified_account=account_name, scopes=scopes)
            for url in fresh:
                key = keys[url]
                current = _preview_cache_key(url, account_name, drive_type=key.drive_type, scope=scopes[key.drive_type])
                if current != key:
                    results[url] = failed_preview(url, key.drive_type, "预览配置已变更，请重试", kind="scope_changed")
                    continue
                written, invalid = _persist_preview_outcome(results[url], url, db=writer, key=key)
                changed |= written or invalid
            if hits:
                try:
                    _ensure_outer_transaction(writer)
                    with writer.begin_nested():
                        count = writer.execute(
                            update(SharePreviewBatchCache)
                            .where(SharePreviewBatchCache.shareurl.in_(hits), SharePreviewBatchCache.ok.is_(False))
                            .values(hit_count=func.coalesce(SharePreviewBatchCache.hit_count, 0) + 1)
                        ).rowcount
                    changed |= count > 0
                except Exception as exc:
                    logger.warning("Preview hit count write rolled back (%s)", type(exc).__name__)
    except Exception as exc:
        logger.warning("Preview batch commit failed (%s)", type(exc).__name__)
        return False
    return changed


def _identify_batch(db, payload, urls, results, deadline, timeout):
    from app.core.deadline import run_with_deadline
    from app.services.share_identify import identify_share_preview

    bind = db.get_bind().engine
    attempts = 0
    for url in urls:
        remaining = deadline - time.monotonic()
        if remaining <= 1.0 or attempts >= 3:
            break
        item = results[url]
        if not is_preview_usable_for_binding(item):
            continue
        attempts += 1

        item_deadline = min(deadline, time.monotonic() + timeout)

        def identify_one(snapshot=item.model_copy(deep=True), expires=item_deadline):
            # 超时后后台请求仍可能运行，不能使用调用方的会话或修改返回值。
            info = {"short_worker_reads": True, "identify_deadline_mono": expires}
            with Session(bind=bind, autoflush=False, info=info) as reader:
                return identify_share_preview(
                    reader, preview_item=snapshot, allow_ai=bool(getattr(payload, "allow_ai", False)),
                    persist_learned=False, write_cache=False, deadline_mono=expires,
                )

        found, error = run_with_deadline(identify_one, deadline_mono=item_deadline)
        if error or not found or not found.can_auto_bind or time.monotonic() >= deadline:
            continue
        if is_preview_usable_for_binding(item):
            item.identified_title = found.title
            item.identified_tmdb_id = found.tmdb_id
            item.identified_media_type = found.media_type
            item.identified_year = found.year
            item.identified_stage = found.stage


def preview_share_batch(
    db: Session,
    payload: SharePreviewBatchIn,
    *,
    on_progress: Callable[[int, int, str], None] | None = None,
    max_workers: int = 2,
    per_item_timeout_s: float = 5.0,
    total_budget_s: float | None = 45.0,
) -> tuple[SharePreviewBatchOut, bool]:
    started = time.monotonic()
    urls = list(dict.fromkeys(url.strip() for url in payload.shareurls if url.strip()))
    if not urls:
        return SharePreviewBatchOut(items=[]), False
    budget = min(45.0, total_budget_s) if total_budget_s and total_budget_s > 0 else 45.0
    timeout = min(5.0, per_item_timeout_s) if per_item_timeout_s and per_item_timeout_s > 0 else 5.0
    deadline = started + budget
    drives = {url: AdapterRegistry.detect_drive_type(url) for url in urls}
    types = list(dict.fromkeys(dt for dt in drives.values() if dt))
    account_name = payload.account_name
    scopes = {}
    # Release our lookup connection before starting any remote work. Only the collector sees a Session.
    caller_owned = sqlite_session_holds_write_lock(db)
    with (nullcontext(db) if caller_owned else isolated_short_session(db)) as reader, reader.no_autoflush:
        candidates, errors = _load_candidate_accounts_by_drive(
            reader, types, specified_account=account_name, scopes=scopes,
        )
        keys = {url: _preview_cache_key(url, account_name, drive_type=dt, scope=scopes[dt])
                for url, dt in drives.items() if dt}
        results, per_drive, hits = _collect_cached_preview_items(reader, keys)
        for dt in list(per_drive):
            if not candidates.get(dt):
                for url in per_drive.pop(dt):
                    results[url] = failed_preview(url, dt, errors.get(dt, "没有可用的网盘账号"))
        if per_drive:
            manager = DatabaseAccountManager(reader, no_login=True).manager

    for url, dt in drives.items():
        if not dt:
            results[url] = failed_preview(url, None, "无法识别的网盘分享链接")

    completed = set(results)
    reported = 0

    def report(url=None):
        nonlocal reported
        if url is not None:
            completed.add(url)
        while on_progress and reported < len(urls) and urls[reported] in completed:
            reported += 1
            try:
                on_progress(reported, len(urls), urls[reported - 1])
            except Exception as exc:
                logger.debug("preview_share_batch progress failed (%s)", type(exc).__name__)

    report()
    if per_drive:
        locks = {name: threading.Lock() for dt in per_drive for name in candidates[dt]}

        def get_adapter(name):
            adapter = manager.get_adapter(name)
            if adapter is not None and not (getattr(adapter, "is_active", False) or getattr(adapter, "no_login", False)):
                if not adapter.init():
                    return None
            return adapter

        def collect_drive(dt, progress):
            rows, _, _ = _run_drive_preview_batch(
                dt, per_drive[dt], candidates[dt], max_workers=max_workers, item_timeout_s=timeout,
                overall_deadline=deadline, total_budget_s=budget, get_ready_adapter=get_adapter,
                get_adapter_call_lock=locks.__getitem__, emit_progress=progress,
                keys=keys, started=started, defer_write=True,
            )
            return rows

        if len(per_drive) == 1:
            results.update((item.shareurl, item) for item in collect_drive(next(iter(per_drive)), report))
        else:
            with ThreadPoolExecutor(max_workers=min(len(per_drive), 4), thread_name_prefix="share_prev_drv") as pool:
                for future in as_completed([pool.submit(collect_drive, dt, lambda _: None) for dt in per_drive]):
                    for item in future.result():
                        results[item.shareurl] = item
                        report(item.shareurl)

    probed = {url for group in per_drive.values() for url in group}
    fresh = [url for url in urls if url in probed and results[url].preview_complete]
    changed = _commit_collected(db, results, fresh, hits, keys, account_name)
    if getattr(payload, "identify", False) and not caller_owned and not sqlite_session_holds_write_lock(db):
        _identify_batch(db, payload, urls, results, deadline, timeout)
    return SharePreviewBatchOut(items=[results[url] for url in urls]), changed
