"""v2.58.0 (P3-1 + API-1): BFS 波次扫盘、错误退避、PROTOCOL_DRIFT 拦截与断崖冻结落库执行器。"""

from __future__ import annotations

from collections import deque
import logging
import random
import threading
import time
from typing import Any

from app.extensions.runtime.drive_op import (
    DriveErrorKind,
    account_health_gatekeeper,
    classify_drive_error,
    infer_adapter_channel,
)
from app.services.drive_account_lsdir_cache import is_path_excluded
from app.services.drive_accounts import utc_naive_now
from app.services.lsdir_engine.cliff_guard import record_and_alert_protocol_drift
from app.services.lsdir_engine.pipeline import (
    DirBatchBuffer,
    PendingDirPersist,
    fetch_dir_wave,
    persist_dir_batch_in_single_tx,
)
from app.services.lsdir_engine.scan_checkpoint_state import (
    ScanTargetPrep,
    finalize_scan_states,
    persist_scan_checkpoint_if_full,
)

logger = logging.getLogger(__name__)


def _scan_facade():
    from app.services import drive_account_lsdir_scan

    return drive_account_lsdir_scan


def run_bfs_scan_waves(
    *,
    account_id: int,
    drive_type: str,
    adapter: Any,
    adapter_cfg: Any,
    eff_scan: Any,
    scan_pacer: Any,
    health_key: str,
    eff_account_name: str,
    acc_write_key: str,
    prep: ScanTargetPrep,
    lsdir_scope: dict[str, Any],
    stats: Any,
    progress_hook: Any = None,
    cancel_event: threading.Event | None = None,
    prune_unchanged_dirs: bool = False,
    force_empty_overwrite: bool = False,
    testing_fast: bool = False,
) -> Any:
    """执行 BFS 波次拉取、攒批落盘、PROTOCOL_DRIFT / 断崖冻结保护、死信回炉与收尾落态。"""
    scan_mod = _scan_facade()
    TargetPathSpec = scan_mod.TargetPathSpec
    DirectoryScanError = scan_mod.DirectoryScanError
    _LocalDbPersistError = scan_mod._LocalDbPersistError

    queue = prep.queue
    visited_paths = prep.visited_paths
    static_signature = lsdir_scope.get("static_signature")
    channel = infer_adapter_channel(adapter, adapter_cfg if isinstance(adapter_cfg, dict) else None)

    current_rps = eff_scan.rps
    active_concurrency = eff_scan.concurrency
    backoffs = (0.01, 0.02, 0.03) if testing_fast else scan_mod._LSDIR_RETRY_BACKOFFS
    local_db_backoffs = (0.01, 0.01) if testing_fast else scan_mod._LOCAL_DB_BACKOFFS
    consecutive_failures = 0
    local_db_consecutive = 0
    db_requeue_counts: dict[tuple[str, bool], int] = {}
    aba_dirty_dirs: list[str] = []

    batch_buffer = DirBatchBuffer(
        max_dirs=1 if testing_fast else eff_scan.batch_commit_dirs,
        max_items=eff_scan.batch_commit_items,
    )
    dead_letter_dirs: list[tuple[str, Any, tuple[str, bool], str]] = []
    dead_letter_round = 0
    dead_letter_active_keys: set[tuple[str, bool]] = set()
    final_failed_queue: deque[tuple[str, Any]] = deque()

    def _persist_cp() -> dict[str, Any] | None:
        return persist_scan_checkpoint_if_full(
            account_id=account_id,
            drive_type=drive_type,
            prep=prep,
            static_signature=str(static_signature or "") or None,
            stats=stats,
        )

    def _restore_in_flight(
        *,
        extra_items: list[tuple[str, Any, tuple[str, bool]]] | None = None,
    ) -> None:
        if extra_items:
            for e_fid, e_spec, e_vkey in reversed(extra_items):
                visited_paths.pop(e_vkey, None)
                queue.appendleft((str(e_fid), e_spec))
        if dead_letter_dirs:
            for dl_fid, dl_spec, dl_vkey, _dl_err in reversed(dead_letter_dirs):
                visited_paths.pop(dl_vkey, None)
                queue.appendleft((str(dl_fid), dl_spec))
            dead_letter_dirs.clear()
        if final_failed_queue:
            for ff_fid, ff_spec in reversed(list(final_failed_queue)):
                visited_paths.pop((str(ff_fid), bool(ff_spec.is_static)), None)
                queue.appendleft((str(ff_fid), ff_spec))
            final_failed_queue.clear()

    def _record_terminal_failed_dir(pfid_val: str, sp_val: Any, err_obj: Exception | str) -> None:
        stats.failed_dirs += 1
        p_norm = str(sp_val.full_path or "").strip()
        if p_norm and p_norm not in stats.failed_dir_paths and len(stats.failed_dir_paths) < 50:
            stats.failed_dir_paths.append(p_norm)
        visited_paths.pop((str(pfid_val), bool(sp_val.is_static)), None)
        final_failed_queue.append((str(pfid_val), sp_val))
        logger.warning(
            "lsdir scan terminal failed dir account_id=%s drive_type=%s fid=%s path=%s failed_dirs=%s round=%s err=%s",
            account_id,
            drive_type,
            pfid_val,
            p_norm,
            stats.failed_dirs,
            dead_letter_round,
            err_obj,
        )

    def _record_cliff_frozen(frozen_items: list[tuple[PendingDirPersist, int]]) -> None:
        for entry, existing_cnt in frozen_items:
            stats.cliff_frozen_dirs += 1
            p_norm = str(entry.parent_path or "").strip()
            if p_norm and p_norm not in stats.cliff_frozen_paths and len(stats.cliff_frozen_paths) < 50:
                stats.cliff_frozen_paths.append(p_norm)
            reason = (
                f"cliff_drop_frozen: {p_norm} 原有缓存 {existing_cnt} 条突变为 0 条，"
                "已冻结缓存清空并禁删本地 .strm（如确认目录已手动清空，请勾选强制覆写后重扫）"
            )
            _record_terminal_failed_dir(entry.parent_fid, entry.spec, reason)
            record_and_alert_protocol_drift(
                account_key=health_key,
                drive_type=drive_type,
                channel=channel,
                account_name=eff_account_name,
                path=p_norm,
                reason=reason,
            )

    def _enqueue_children(
        persisted_pairs: list[tuple[PendingDirPersist, list[dict[str, Any]]]],
        pruned_child_paths: set[str] | None = None,
    ) -> None:
        nonlocal local_db_consecutive
        local_db_consecutive = 0
        pruned_set = pruned_child_paths or set()
        for entry, norm_items in persisted_pairs:
            stats.scanned_dirs += 1
            stats.cached_items += len(norm_items)
            stats.final_rps = round(current_rps, 3)
            if progress_hook is not None:
                try:
                    progress_hook(stats, entry.parent_path, len(queue))
                except Exception as hook_exc:
                    logger.debug("lsdir scan progress_hook error account_id=%s: %s", account_id, hook_exc)
            if entry.spec.recursive:
                for item in norm_items:
                    if not bool(item.get("is_dir")):
                        continue
                    child_fid = str(item.get("fid") or "").strip()
                    child_path = str(item.get("full_path") or "").strip() or entry.parent_path
                    if not child_fid or is_path_excluded(child_path, entry.spec.excluded_subtrees):
                        continue
                    if prune_unchanged_dirs and not entry.spec.is_static and child_path in pruned_set:
                        stats.mtime_pruned_dirs += 1
                        continue
                    queue.append(
                        (
                            child_fid,
                            TargetPathSpec(
                                full_path=child_path,
                                recursive=True,
                                is_static=entry.spec.is_static,
                                excluded_subtrees=entry.spec.excluded_subtrees,
                            ),
                        )
                    )
            if stats.scanned_dirs % scan_mod._CHECKPOINT_SAVE_INTERVAL == 0:
                _persist_cp()

    def _flush_batch_buffer(
        *,
        force: bool = False,
        extra_unprocessed: list[tuple[str, Any, tuple[str, bool]]] | None = None,
    ) -> bool:
        nonlocal local_db_consecutive
        if len(batch_buffer) == 0:
            return True
        if not force and not batch_buffer.should_flush():
            return True
        pending_entries = batch_buffer.pop_all()
        pruned_paths: set[str] = set()
        cliff_frozen: list[tuple[PendingDirPersist, int]] = []
        try:
            persisted = scan_mod._persist_with_local_db_backoff(
                lambda: persist_dir_batch_in_single_tx(
                    account_id=int(account_id),
                    drive_type=str(drive_type or ""),
                    entries=pending_entries,
                    enable_mtime_prune=bool(prune_unchanged_dirs),
                    acc_write_key=acc_write_key,
                    pruned_paths_out=pruned_paths,
                    force_empty_overwrite=bool(force_empty_overwrite),
                    cliff_frozen_out=cliff_frozen,
                ),
                is_paused=lambda: scan_mod._is_pause_requested(account_id, cancel_event),
                delays=local_db_backoffs,
            )
            if cliff_frozen:
                _record_cliff_frozen(cliff_frozen)
            if not persisted and pending_entries and not cliff_frozen:
                persisted = [(e, []) for e in pending_entries]
            _enqueue_children(persisted, pruned_paths)
            return True
        except _LocalDbPersistError:
            for entry_idx, entry in enumerate(pending_entries):
                single_pruned: set[str] = set()
                single_frozen: list[tuple[PendingDirPersist, int]] = []
                try:
                    one_persisted = scan_mod._persist_with_local_db_backoff(
                        lambda e=entry, sp=single_pruned, sf=single_frozen: persist_dir_batch_in_single_tx(
                            account_id=int(account_id),
                            drive_type=str(drive_type or ""),
                            entries=[e],
                            enable_mtime_prune=bool(prune_unchanged_dirs),
                            acc_write_key=acc_write_key,
                            pruned_paths_out=sp,
                            force_empty_overwrite=bool(force_empty_overwrite),
                            cliff_frozen_out=sf,
                        ),
                        is_paused=lambda: scan_mod._is_pause_requested(account_id, cancel_event),
                        delays=local_db_backoffs,
                    )
                    if single_frozen:
                        _record_cliff_frozen(single_frozen)
                    _enqueue_children(one_persisted, single_pruned)
                except _LocalDbPersistError as single_exc:
                    if bool(getattr(single_exc, "deterministic", False)):
                        _record_terminal_failed_dir(entry.parent_fid, entry.spec, single_exc)
                        continue
                    local_db_consecutive += 1
                    if local_db_consecutive >= scan_mod._MAX_CONSECUTIVE_LOCAL_DB_FAILURES:
                        remaining_batch = [
                            (rem_e.parent_fid, rem_e.spec, rem_e.visited_key)
                            for rem_e in pending_entries[entry_idx:]
                        ]
                        if extra_unprocessed:
                            remaining_batch.extend(extra_unprocessed)
                        _restore_in_flight(extra_items=remaining_batch)
                        if prep.checkpoint_base_path:
                            saved_state = scan_mod.save_lsdir_scan_checkpoint(
                                int(account_id),
                                str(drive_type or ""),
                                base_path=prep.checkpoint_base_path,
                                signature=prep.checkpoint_signature,
                                pending_queue=scan_mod._serialize_queue_for_checkpoint(queue),
                                visited_keys=[[k[0], k[1]] for k in visited_paths],
                                scanned_dirs=stats.scanned_dirs,
                                cached_items=stats.cached_items,
                                failed_dirs=stats.failed_dirs,
                            )
                            scan_mod.mark_lsdir_scan_failed(
                                int(account_id),
                                str(drive_type or ""),
                                base_path=prep.checkpoint_base_path,
                                signature=prep.checkpoint_signature,
                                error=str(single_exc),
                                checkpoint=saved_state.get("checkpoint"),
                            )
                        raise DirectoryScanError(
                            str(entry.parent_fid),
                            f"refresh directory failed fid={entry.parent_fid} path={entry.parent_path}: {single_exc}",
                        ) from single_exc
                    requeued = db_requeue_counts.get(entry.visited_key, 0)
                    if requeued < scan_mod._MAX_LOCAL_DB_REQUEUE_PER_DIR:
                        db_requeue_counts[entry.visited_key] = requeued + 1
                        visited_paths.pop(entry.visited_key, None)
                        queue.append((entry.parent_fid, entry.spec))
                        logger.warning(
                            "lsdir scan local db failure, requeue dir account_id=%s path=%s requeue=%s/%s err=%s",
                            account_id,
                            entry.parent_path,
                            requeued + 1,
                            scan_mod._MAX_LOCAL_DB_REQUEUE_PER_DIR,
                            single_exc,
                        )
                    else:
                        _record_terminal_failed_dir(entry.parent_fid, entry.spec, single_exc)
            return True

    def _handle_manual_pause() -> Any:
        if len(batch_buffer) > 0:
            try:
                _flush_batch_buffer(force=True)
            except Exception as flush_exc:
                logger.warning("lsdir scan flush before pause failed account_id=%s err=%s", account_id, flush_exc)
        _restore_in_flight()
        stats.paused = True
        stats.pending_dirs = len(queue)
        stats.final_rps = round(current_rps, 3)
        saved_state = _persist_cp()
        if prep.checkpoint_base_path:
            scan_mod.mark_lsdir_scan_paused(
                int(account_id),
                str(drive_type or ""),
                base_path=prep.checkpoint_base_path,
                signature=prep.checkpoint_signature,
                checkpoint=(saved_state.get("checkpoint") if isinstance(saved_state, dict) else None),
            )
        logger.info(
            "lsdir scan safely paused account_id=%s drive_type=%s scanned_dirs=%s pending_dirs=%s cached_items=%s",
            account_id,
            drive_type,
            stats.scanned_dirs,
            stats.pending_dirs,
            stats.cached_items,
        )
        return stats

    while queue or len(batch_buffer) > 0 or (dead_letter_dirs and dead_letter_round < scan_mod._DEAD_LETTER_RECOVERY_ROUNDS):
        if scan_mod._is_pause_requested(account_id, cancel_event):
            if dead_letter_dirs:
                for dl_fid, dl_spec, dl_vkey, _dl_err in reversed(dead_letter_dirs):
                    visited_paths.pop(dl_vkey, None)
                    queue.appendleft((dl_fid, dl_spec))
                dead_letter_dirs.clear()
            return _handle_manual_pause()
        if not queue and len(batch_buffer) > 0:
            _flush_batch_buffer(force=True)
            continue
        if not queue and dead_letter_dirs and dead_letter_round < scan_mod._DEAD_LETTER_RECOVERY_ROUNDS:
            dead_letter_round += 1
            retry_batch = list(dead_letter_dirs)
            dead_letter_dirs.clear()
            cooldown_sec = (
                0.0
                if testing_fast
                else scan_mod._DEAD_LETTER_COOLDOWNS[min(dead_letter_round - 1, len(scan_mod._DEAD_LETTER_COOLDOWNS) - 1)]
            )
            logger.info(
                "lsdir scan end-of-scan dead-letter recovery round=%d/%d dirs=%d cooldown=%.1fs account_id=%s",
                dead_letter_round,
                scan_mod._DEAD_LETTER_RECOVERY_ROUNDS,
                len(retry_batch),
                cooldown_sec,
                account_id,
            )
            if cooldown_sec > 0.0:
                sleep_end = time.monotonic() + cooldown_sec
                while time.monotonic() < sleep_end:
                    if scan_mod._is_pause_requested(account_id, cancel_event):
                        for dl_fid, dl_spec, dl_vkey, _dl_err in reversed(retry_batch):
                            visited_paths.pop(dl_vkey, None)
                            queue.appendleft((dl_fid, dl_spec))
                        return _handle_manual_pause()
                    time.sleep(min(0.25, max(0.0, sleep_end - time.monotonic())))
            for dl_fid, dl_spec, dl_vkey, _dl_err in retry_batch:
                visited_paths.pop(dl_vkey, None)
                dead_letter_active_keys.add(dl_vkey)
                queue.append((dl_fid, dl_spec))
            consecutive_failures = 0
            continue

        wave: list[tuple[str, Any, tuple[str, bool]]] = []
        wave_cap = 1 if testing_fast else max(1, active_concurrency)
        while queue and len(wave) < wave_cap:
            pfid, sp = queue.popleft()
            vkey = (str(pfid), bool(sp.is_static))
            if vkey in visited_paths:
                continue
            visited_paths[vkey] = None
            wave.append((pfid, sp, vkey))
        if not wave:
            _flush_batch_buffer(force=True)
            continue

        outcomes = fetch_dir_wave(
            wave,
            concurrency=wave_cap,
            adapter=adapter,
            drive_type=drive_type,
            pacer=scan_pacer,
            health_key=health_key,
            acc_write_key=acc_write_key,
            cancel_event=cancel_event,
            is_paused=lambda: scan_mod._is_pause_requested(account_id, cancel_event),
            extract_items_fn=scan_mod._extract_listing_items,
            testing_fast=testing_fast,
        )

        for idx_o, outcome in enumerate(outcomes):
            if outcome.paused:
                rem_extra = [(rem_o.parent_fid, rem_o.spec, rem_o.visited_key) for rem_o in outcomes[idx_o:]]
                _restore_in_flight(extra_items=rem_extra)
                return _handle_manual_pause()

            parent_fid = outcome.parent_fid
            spec = outcome.spec
            visited_key = outcome.visited_key
            parent_path = spec.full_path

            if outcome.aba_stale:
                stats.aba_skipped_dirs += 1
                if parent_path not in aba_dirty_dirs:
                    aba_dirty_dirs.append(parent_path)
                logger.info(
                    "lsdir scan skipped stale ABA overwrite account_id=%s account=%s path=%s",
                    account_id,
                    eff_account_name,
                    parent_path,
                )
                consecutive_failures = 0
                continue

            if outcome.risk_dir_names:
                stats.failed_dirs += len(outcome.risk_dir_names)
                if parent_path not in stats.failed_dir_paths:
                    stats.failed_dir_paths.append(parent_path)
                account_health_gatekeeper.record_risk_control(
                    health_key,
                    cooldown_sec=eff_scan.profile.risk_cooldown_sec,
                    reason=f"115_risk_dir:{parent_path}",
                )
                logger.warning(
                    "lsdir scan detected 115 risk-controlled dir names=%s account_id=%s path=%s (orphan prune locked)",
                    outcome.risk_dir_names,
                    account_id,
                    parent_path,
                )
                # F-M06: 115 目录仅含 `**` 风控占位项且剥离后为空时直接跳过落盘，保留旧缓存且绝不误触发 cliff_guard 报 PROTOCOL_DRIFT
                if not outcome.raw_items:
                    continue

            if outcome.error is None and outcome.raw_items is not None:
                consecutive_failures = 0
                if visited_key in dead_letter_active_keys:
                    dead_letter_active_keys.discard(visited_key)
                    stats.recovered_failed_dirs += 1
                current_rps = scan_pacer.current_rps
                batch_buffer.add(
                    PendingDirPersist(
                        parent_fid=str(parent_fid),
                        parent_path=parent_path,
                        raw_items=outcome.raw_items,
                        scanned_at=outcome.scanned_at or utc_naive_now(),
                        spec=spec,
                        visited_key=visited_key,
                    )
                )
                if batch_buffer.should_flush():
                    sibling_rem = [
                        (rem_o.parent_fid, rem_o.spec, rem_o.visited_key)
                        for rem_o in outcomes[idx_o + 1 :]
                    ]
                    _flush_batch_buffer(force=True, extra_unprocessed=sibling_rem)
                continue

            dir_exc: Exception | None = outcome.error
            is_fatal_auth = False
            is_protocol_drift = False
            auth_reinit_tried = False
            max_attempts = 1 + len(backoffs)
            recovered_items: list[dict[str, Any]] | None = None
            recovered_at = None

            for attempt in range(max_attempts):
                if dir_exc is None:
                    break
                classified = classify_drive_error(dir_exc, drive_type=drive_type)
                if classified.kind == DriveErrorKind.PROTOCOL_DRIFT:
                    is_protocol_drift = True
                    stats.protocol_drift_events += 1
                    from app.core.net_safety import scrub_sensitive_text

                    record_and_alert_protocol_drift(
                        account_key=health_key,
                        drive_type=drive_type,
                        channel=channel,
                        account_name=eff_account_name,
                        path=parent_path,
                        reason=scrub_sensitive_text(str(dir_exc), max_len=240),
                    )
                    logger.error(
                        "lsdir scan detected protocol_drift account_id=%s drive_type=%s channel=%s path=%s err=%s",
                        account_id,
                        drive_type,
                        channel,
                        parent_path,
                        dir_exc,
                    )
                    break

                if classified.kind == DriveErrorKind.AUTH or scan_mod._is_fatal_auth_error(dir_exc):
                    if not auth_reinit_tried and callable(getattr(adapter, "init", None)):
                        auth_reinit_tried = True
                        try:
                            from app.extensions.runtime.adapter_credential_store import token_refresh_lock_context

                            eff_dt = str(drive_type or "")
                            with token_refresh_lock_context(eff_dt, eff_account_name, wait_seconds=10.0) as latest_cfg:
                                lock_timed_out = isinstance(latest_cfg, dict) and bool(latest_cfg.get("__lock_timeout__"))
                                clean_cfg = (
                                    {k: v for k, v in latest_cfg.items() if k != "__lock_timeout__"}
                                    if isinstance(latest_cfg, dict)
                                    else None
                                )
                                scan_mod.AdapterFactory.clear_cache(
                                    drive_type=eff_dt or None,
                                    account_name=eff_account_name or None,
                                )
                                rebuilt = None
                                if clean_cfg:
                                    rebuilt_cookie = scan_mod.AdapterRegistry.serialize_config(eff_dt, clean_cfg)
                                    rebuilt = scan_mod.AdapterFactory.create_adapter(
                                        eff_dt,
                                        rebuilt_cookie,
                                        config=clean_cfg,
                                        account_name=eff_account_name,
                                    )
                                if rebuilt is not None:
                                    adapter = rebuilt
                                if not lock_timed_out and callable(getattr(adapter, "init", None)):
                                    adapter.init()
                            retry_out = fetch_dir_wave(
                                [(parent_fid, spec, visited_key)],
                                concurrency=1,
                                adapter=adapter,
                                drive_type=drive_type,
                                pacer=scan_pacer,
                                health_key=health_key,
                                acc_write_key=acc_write_key,
                                cancel_event=cancel_event,
                                is_paused=lambda: scan_mod._is_pause_requested(account_id, cancel_event),
                                extract_items_fn=scan_mod._extract_listing_items,
                                testing_fast=testing_fast,
                            )[0]
                            if retry_out.error is None and retry_out.raw_items is not None:
                                recovered_items = retry_out.raw_items
                                recovered_at = retry_out.scanned_at
                                dir_exc = None
                                break
                            dir_exc = retry_out.error
                            continue
                        except Exception as reinit_exc:
                            logger.warning(
                                "lsdir scan adapter re-init failed account_id=%s path=%s err=%s",
                                account_id,
                                parent_path,
                                reinit_exc,
                            )
                    is_fatal_auth = True
                    break

                if classified.kind == DriveErrorKind.RISK_CONTROL:
                    account_health_gatekeeper.record_risk_control(
                        health_key,
                        cooldown_sec=classified.retry_after or eff_scan.profile.risk_cooldown_sec,
                        reason=str(dir_exc)[:160],
                    )
                    active_concurrency = 1
                    current_rps = scan_pacer.record_rate_limit(
                        retry_after=classified.retry_after,
                        cooldown_floor=eff_scan.profile.rate_limit_cooldown_sec,
                    )
                    stats.rate_limited_events += 1
                    break

                if (
                    classified.kind in (DriveErrorKind.RATE_LIMIT, DriveErrorKind.TRANSIENT)
                    or scan_mod._is_rate_limit_or_transient_error(dir_exc)
                ) and attempt < len(backoffs):
                    stats.rate_limited_events += 1
                    if classified.kind == DriveErrorKind.RATE_LIMIT:
                        active_concurrency = 1
                        account_health_gatekeeper.record_rate_limit(
                            health_key,
                            cooldown_sec=classified.retry_after or eff_scan.profile.rate_limit_cooldown_sec,
                            reason=str(dir_exc)[:160],
                        )
                    current_rps = scan_pacer.record_rate_limit(
                        retry_after=classified.retry_after,
                        cooldown_floor=0.0 if testing_fast else 3.0,
                    )
                    stats.final_rps = round(current_rps, 3)
                    delay = (
                        classified.retry_after
                        if (not testing_fast and classified.retry_after is not None and classified.retry_after <= 60.0)
                        else backoffs[attempt] * (1.0 if testing_fast else random.uniform(0.85, 1.15))
                    )
                    logger.warning(
                        "lsdir scan rate-limited/transient account_id=%s drive_type=%s path=%s attempt=%s/%s next_rps=%.2f sleep=%.2fs err=%s",
                        account_id,
                        drive_type,
                        parent_path,
                        attempt + 1,
                        max_attempts,
                        current_rps,
                        delay,
                        dir_exc,
                    )
                    sleep_end = time.monotonic() + delay
                    while time.monotonic() < sleep_end:
                        if scan_mod._is_pause_requested(account_id, cancel_event):
                            rem_extra = [
                                (rem_o.parent_fid, rem_o.spec, rem_o.visited_key)
                                for rem_o in outcomes[idx_o:]
                            ]
                            _restore_in_flight(extra_items=rem_extra)
                            return _handle_manual_pause()
                        time.sleep(min(0.2, max(0.0, sleep_end - time.monotonic())))
                    retry_out = fetch_dir_wave(
                        [(parent_fid, spec, visited_key)],
                        concurrency=1,
                        adapter=adapter,
                        drive_type=drive_type,
                        pacer=scan_pacer,
                        health_key=health_key,
                        acc_write_key=acc_write_key,
                        cancel_event=cancel_event,
                        is_paused=lambda: scan_mod._is_pause_requested(account_id, cancel_event),
                        extract_items_fn=scan_mod._extract_listing_items,
                        testing_fast=testing_fast,
                    )[0]
                    if retry_out.paused:
                        rem_extra = [
                            (rem_o.parent_fid, rem_o.spec, rem_o.visited_key)
                            for rem_o in outcomes[idx_o:]
                        ]
                        _restore_in_flight(extra_items=rem_extra)
                        return _handle_manual_pause()
                    if retry_out.error is None and retry_out.raw_items is not None:
                        recovered_items = retry_out.raw_items
                        recovered_at = retry_out.scanned_at
                        dir_exc = None
                        break
                    dir_exc = retry_out.error
                    continue
                break

            if dir_exc is None and recovered_items is not None:
                consecutive_failures = 0
                if visited_key in dead_letter_active_keys:
                    dead_letter_active_keys.discard(visited_key)
                    stats.recovered_failed_dirs += 1
                batch_buffer.add(
                    PendingDirPersist(
                        parent_fid=str(parent_fid),
                        parent_path=parent_path,
                        raw_items=recovered_items,
                        scanned_at=recovered_at or utc_naive_now(),
                        spec=spec,
                        visited_key=visited_key,
                    )
                )
                if batch_buffer.should_flush():
                    sibling_rem = [
                        (rem_o.parent_fid, rem_o.spec, rem_o.visited_key)
                        for rem_o in outcomes[idx_o + 1 :]
                    ]
                    _flush_batch_buffer(force=True, extra_unprocessed=sibling_rem)
                continue

            if dir_exc is not None:
                if len(batch_buffer) > 0:
                    sibling_rem_err = [
                        (rem_o.parent_fid, rem_o.spec, rem_o.visited_key)
                        for rem_o in outcomes[idx_o:]
                    ]
                    _flush_batch_buffer(force=True, extra_unprocessed=sibling_rem_err)
                consecutive_failures += 1
                is_root_first_fail = (
                    stats.scanned_dirs == 0
                    and len(queue) == 0
                    and not prep.resumed_lsdir_base
                )
                must_abort = (
                    is_fatal_auth
                    or is_protocol_drift
                    or consecutive_failures >= scan_mod._MAX_CONSECUTIVE_DIR_FAILURES
                    or is_root_first_fail
                )
                if must_abort:
                    rem_extra = [
                        (rem_o.parent_fid, rem_o.spec, rem_o.visited_key)
                        for rem_o in outcomes[idx_o:]
                    ]
                    _restore_in_flight(extra_items=rem_extra)
                    if prep.checkpoint_base_path:
                        saved_state = scan_mod.save_lsdir_scan_checkpoint(
                            int(account_id),
                            str(drive_type or ""),
                            base_path=prep.checkpoint_base_path,
                            signature=prep.checkpoint_signature,
                            pending_queue=scan_mod._serialize_queue_for_checkpoint(queue),
                            visited_keys=[[k[0], k[1]] for k in visited_paths],
                            scanned_dirs=stats.scanned_dirs,
                            cached_items=stats.cached_items,
                            failed_dirs=stats.failed_dirs,
                        )
                        scan_mod.mark_lsdir_scan_failed(
                            int(account_id),
                            str(drive_type or ""),
                            base_path=prep.checkpoint_base_path,
                            signature=prep.checkpoint_signature,
                            error=str(dir_exc),
                            checkpoint=saved_state.get("checkpoint"),
                        )
                    if spec.is_static:
                        scan_mod.mark_static_scan_failed(
                            int(account_id),
                            str(drive_type or ""),
                            static_path=spec.full_path,
                            signature=str(static_signature or "") or None,
                            error=str(dir_exc),
                        )
                    raise DirectoryScanError(
                        str(parent_fid),
                        f"refresh directory failed fid={parent_fid} path={parent_path}: {dir_exc}",
                    ) from dir_exc

                if dead_letter_round < scan_mod._DEAD_LETTER_RECOVERY_ROUNDS:
                    dead_letter_dirs.append((str(parent_fid), spec, visited_key, str(dir_exc)))
                    logger.warning(
                        "lsdir scan queued failed dir for end-of-scan recovery account_id=%s drive_type=%s fid=%s path=%s pending_recovery=%s consecutive=%s err=%s",
                        account_id,
                        drive_type,
                        parent_fid,
                        parent_path,
                        len(dead_letter_dirs),
                        consecutive_failures,
                        dir_exc,
                    )
                else:
                    _record_terminal_failed_dir(str(parent_fid), spec, dir_exc)

    if len(batch_buffer) > 0:
        _flush_batch_buffer(force=True)

    return finalize_scan_states(
        account_id=account_id,
        drive_type=drive_type,
        prep=prep,
        lsdir_scope=lsdir_scope,
        stats=stats,
        final_failed_queue=final_failed_queue,
        aba_dirty_dirs=aba_dirty_dirs,
        current_rps=current_rps,
    )
