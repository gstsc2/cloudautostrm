"""Adapt durable publish receipts to the existing rebuild, sync and event entrypoints."""

import json

from sqlalchemy import select

from app.models.strm_sync_state import StrmSyncState

from . import publisher


def _file_stats(receipt):
    # An accepted source may replace a previous winner. Keep engine counts separately.
    return dict(candidates=receipt["candidates"], generated_files=receipt["candidates"],
                added_files=receipt["accepted"], updated_files=0, unchanged_files=receipt["ignored"],
                removed_files=receipt["quarantined"], skipped_orphans=0, streaming_mode=True,
                changed_dirs=receipt["committed_dirs"], generated_dirs=len(receipt["committed_dirs"]))


def rebuild(db, config, accounts, prefix, hb, progress_cb, incomplete):
    def progress(done):
        hb.beat("write_files", progress=f"已投递 {done} 个文件")
        if progress_cb:
            progress_cb(done, 0, "STRM v2")

    receipt = publisher.publish_projected_stream(
        db, config=dict(config, strm_prefix_url=prefix), accounts=accounts, all_accounts=accounts,
        progress=progress, scan_complete=not incomplete,
    )
    return dict(ok=not receipt["incomplete"], mode=config["strm_mode"], strm_root_dir=config["strm_root_dir"],
                incomplete=receipt["incomplete"], skipped_invalid=receipt["skipped_invalid"],
                total_files=receipt["candidates"], strm_v2=receipt, account_breakdown=receipt["account_breakdown"],
                message=f"STRM v2 已确认 {receipt['candidates']} 个投影", **_file_stats(receipt))


def sync(db, config, accounts, all_accounts, prefix, hb, cancel_event, *, refresh_out, sync_mode, **context):
    from app.services.dl302_strm_parts.sync_stages import StreamPrepOutcome, stage5_finalize_sync_result

    root = context["root_dir"]
    state_query = select(StrmSyncState).where(StrmSyncState.account_id == 0, StrmSyncState.root_dir == root[:255])
    since, previous_scope = None, ""
    if sync_mode == "incremental" and (state := db.scalar(state_query)) is not None:
        # Older result rows may have been truncated by the 32k history cap.
        try:
            prior = json.loads(state.last_result_json or "{}")
        except ValueError:
            prior = {}
        if isinstance(prior, dict) and prior.get("strm_v2_scope"):
            previous_scope = prior["strm_v2_scope"]
            since = state.last_incremental_at
    complete = not (refresh_out.scan_incomplete or refresh_out.refresh_errors or
                    refresh_out.refresh_failed_dirs or refresh_out.cliff_frozen_dirs)
    receipt = publisher.publish_projected_stream(
        db, config=dict(config, strm_prefix_url=prefix), accounts=accounts, all_accounts=all_accounts,
        since=since, previous_scope=previous_scope, cancel_event=cancel_event, scan_complete=complete,
        progress=lambda n: hb.beat("write_files", progress=f"已投递 {n} 个文件"),
    )
    prep = StreamPrepOutcome(
        effective_mode=config["strm_mode"], effective_prune=False, prune_downgraded_reason=None,
        protected_keys=None, prune_predicate=None, pre_unsafe_prune_reasons=[], use_streaming=True,
        sync_stream_entries=None, sync_legacy_tree=None, sync_tree_stats=receipt,
        estimated_candidates=receipt["candidates"], since_dt=since,
    )
    result = stage5_finalize_sync_result(
        db, config=config, accounts=accounts, sync_mode=sync_mode, refresh_out=refresh_out, dry_run=False,
        prep=prep, stats=_file_stats(receipt), write_workers_cfg=1, effective_prune=False,
        prune_downgraded_reason=None, **context,
    )
    result["strm_v2"] = receipt
    result["incomplete"] = receipt["incomplete"]
    result["skipped_invalid"] = receipt["skipped_invalid"]
    if result["ok"] and not context["account_ids"]:
        state = db.scalar(state_query)
        history = dict(result, strm_v2_scope=receipt["scope_key"])
        state.last_result_json = json.dumps(history, ensure_ascii=False, default=str)[:32000]
        db.flush()
    return result


def incremental(db, config, account, ops, result, *, own_transaction):
    # Recheck deletes and both sides of a move against the current cache.
    paths = sorted({path for op in ops if not op.is_dir and op.op in {"upsert", "move", "delete"}
                    for path in (op.full_path, op.old_path) if path})
    if not paths or len(paths) > 512:
        result.update(needs_full_rebuild=bool(paths or any(op.is_dir for op in ops)), skipped=len(ops),
                      reason="strm_v2_verify_required" if not paths else "strm_v2_batch_limit")
        return result
    receipt = publisher.publish_projected_stream(
        db, config=config, accounts=[account], paths=paths, commit_identity=own_transaction,
    )
    result.update(applied=bool(receipt["candidates"] or receipt["retired"]), added=receipt["accepted"],
                  unchanged=receipt["ignored"], skipped_invalid=receipt["skipped_invalid"], incomplete=receipt["incomplete"],
                  changed_dirs=receipt["committed_dirs"], strm_v2=receipt,
                  needs_full_rebuild=any(op.is_dir for op in ops) or receipt["incomplete"]
                  or receipt["candidates"] + receipt["retired"] < len(paths))
    return result
