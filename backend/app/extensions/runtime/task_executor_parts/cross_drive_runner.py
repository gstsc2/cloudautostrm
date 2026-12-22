"""Run a backup share on its own adapter, without recursively entering TaskExecutor."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import time
from uuid import uuid4

from app.core.settings import settings
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.drama_executor import SkipTask
from app.services import account_selector
from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
from app.services.drama_cross_drive import backup_urls, valid_saved_fid
from app.services.drama_cross_progress import covered_pairs, reconcile_trial, trial_dispatched
from app.services.drama_run_policy import pending_trial
from app.services.drama_share_expiry import classify_share_failure, is_invalid_share
from app.services.ingest_account_guard import IngestAccountError, verify_ingest_account
from app.services.media_parser import is_video_filename
from app.services.task_savepath_snapshot import is_whole_episode

from .cross_drive_commit import binding_version, persist_trial, SwitchConflict, apply_committed, commit_switch, invalidate_backup, prepare
from .drama_links_runner import SHARE_LINK_STAGES, record_link_counts


def can_try(task, data, persist):
    from app.services.drama_share_repair_gates import manual_search_locked
    if manual_search_locked(task):
        return False
    if data.get("startfid"):
        data["_anchor_primary"] = task.shareurl
    return bool(persist and "selected_fids" not in (data.get("extra") or {}) and backup_urls(task))


def _trial_data(executor, task, data, url, dest):
    trial = deepcopy(data)
    trial.update(
        shareurl=url, shareurls=[url], startfid=None, account_name=dest.name, savepath=dest.path,
        drive_type=dest.drive, _runtime_drive_type=dest.drive, _runtime_account_id=dest.account_id,
        _runtime_account_name=dest.name, _cross_drive_trial=True, transferred_history=[],
        quality_saved_ep_keys=set(), library_existing_episodes=set(), library_existing_episodes_detailed={},
        manual_full_upgrade=False, extra={**deepcopy(dest.extra), "update_subdir_resave_mode": "none"},
    )
    trial["_cross_drive_pairs"] = executor._read_with_session(
        lambda db: covered_pairs(db, task, trial_account=dest.account_id)
    )
    if policy := trial.get("effective_quality_policy"):
        mode = {"upgrade": "fast", "wait_then_upgrade": "wait_quality"}.get(policy.mode, policy.mode)
        trial["effective_quality_policy"] = replace(policy, mode=mode, old_file_action="keep")
    executor._apply_ingest_ownership_to_task_data(trial)
    return trial


def _confirmed(tree, operation):
    if getattr(tree, "_partial_reason", None) or not trial_dispatched(operation):
        return False
    seen = set()
    for item in getattr(tree, "_transferred_history_entries", ()) or ():
        if not isinstance(item, dict) or not valid_saved_fid(item.get("saved_fid"), item.get("fid")):
            return False
        fid = str(item["saved_fid"]).strip()
        name = item.get("origin_name") or item.get("target_name") or ""
        if fid in seen or not is_video_filename(name) or not is_whole_episode(name) or (
                item.get("target_name") and not is_whole_episode(item["target_name"])):
            return False
        seen.add(fid)
    return len(seen) == len(operation["files"])


def _landing_proof(executor, task, snapshot, url, dest, tree, operation, receipt):
    """Reconcile physical replicas and preview identity outside the commit transaction."""
    from app.schemas.task_browse import SharePreviewBatchIn
    from app.services._parts_b7_fix2.binding import verified_preview
    from app.services.drama_gap_fill_library import matches_library_work
    from app.services.drama_share_repair_gates import resolve_effective_target_season
    from app.services.resource_share_identity import extract_explicit_target_season
    from app.services.share_preview_batch import preview_share_batch
    from .cross_drive_commit import landing_identity

    entries = receipt.get("entries") or []
    if (receipt.get("state") != "landed" or not entries or not _confirmed(tree, operation)
            or operation.get("binding") != binding_version(snapshot)):
        return None
    history = {e["saved_fid"]: e for e in tree._transferred_history_entries}
    if len(entries) != len(history) or any(
            history.get(e["saved_fid"], {}).get("origin_name") != e["origin_name"] for e in entries):
        return None
    season = resolve_effective_target_season(task, extract_explicit_target_season(task))
    if any(season is not None and e["season"] != season for e in entries):
        return None
    payload = SharePreviewBatchIn(shareurls=[url], account_name=dest.name)
    out, _ = executor._read_with_session(lambda db: preview_share_batch(db, payload))
    names = {e["origin_name"] for e in entries}
    if not any(item.shareurl == url and verified_preview(
            item, task.taskname, media_type=task.tmdb_media_type or "tv", season=season,
            tmdb_id=task.tmdb_id, landed=names) for item in out.items):
        return None
    if not all(matches_library_work(task, name) for name in names):
        return None
    tree._transferred_history_entries = [{**history[e["saved_fid"]], **e} for e in entries]
    return landing_identity(snapshot, url, dest, entries)


def _attempt(executor, lease, manager, task, data, url, dest, log, operation, persist):
    generations = getattr(manager, "account_generations", None)
    if generations is not None and generations.get(dest.name) != (dest.account_id, dest.epoch):
        raise SwitchConflict("备用账号的登录信息已更改，已保留任务设置，请重新运行")
    trial = _trial_data(executor, task, data, url, dest)
    adapter = manager.get_adapter(dest.name)
    if (adapter is None or getattr(adapter, "account_name", None) != dest.name
            or str(getattr(adapter, "DRIVE_TYPE", "")).lower() != dest.drive):
        raise RuntimeError("备用账号与链接不匹配")
    paths = [dest.path] + (["/来自：分享"] if dest.drive == "uc" else [])
    lease.enter_context(acquire_account_write(
        normalize_account_key(dest.name), paths=paths, owner=f"drama:{task.id}", wait_seconds=120.0,
    ))
    deadline = time.monotonic() + float(getattr(settings, "drama_task_max_run_seconds", 300) or 300)
    try:
        with account_selector.acquire_inflight(dest.name):
            if not adapter.is_active:
                adapter.init()
            if not adapter.is_active:
                raise RuntimeError("备用账号登录失败")
            trial["_account_generation"] = (dest.account_id, dest.epoch)
            executor._read_with_session(lambda db: verify_ingest_account(
                db, adapter, dest.name, dest.drive, trial["_account_generation"]
            ))
            trial["_trial_operation"] = operation
            trial["_persist_trial"] = persist
            from app.services.drama_writer_scope import transfer_sequence
            with transfer_sequence(task.id, adapter) as guarded:
                tree = executor._execute_drama_task(guarded, trial, log)
            if operation.get("batches") and (
                    not trial_dispatched(operation) or any(s != "confirmed" for s in operation["batch_states"])
                    or len(operation.get("confirmed_fids", [])) != len(operation["files"])):
                raise TimeoutError("备用账号尚未确认全部转存回执")
            trial.pop("_trial_operation", None)
            trial.pop("_persist_trial", None)
            if time.monotonic() >= deadline:
                raise TimeoutError
            return tree, adapter, trial
    finally:
        AdapterFactory.clear_cache(drive_type=dest.drive, account_name=dest.name)


def _switch(executor, lease, manager, task, data, log):
    from treelib import Tree
    from app.services import drama_share_repair_gates as repair_gates
    from .cross_drive_commit import _locked_task, _snapshot

    data["_cross_drive_attempted"] = True
    log.set_stage("cross_drive_backup")
    snapshot, candidates = executor._read_with_session(lambda db: prepare(db, task, backup_urls(task)))
    if not candidates:
        raise SkipTask("没有可用的备用账号或对应保存目录。请检查账号授权和自定义路径，已保留原任务设置")
    extra = repair_gates._parse_extra_json(snapshot.get("extra_json"))
    state = repair_gates._parse_extra_json(extra.get("auto_search")).get("repair_state") or {}
    pending = state.get("pending_transfer") if isinstance(state, dict) else None
    if isinstance(pending, dict) and pending:
        op = pending.get("operation") or {}
        if op.get("binding") != binding_version(snapshot):
            raise SkipTask("试存期间作品或任务绑定已变化，请人工核验")
        candidates = [(u, d) for u, d in candidates if op.get("target_account_id") == d.account_id
                      and op.get("credential_epoch") == d.epoch and op.get("target_path") == d.path
                      and pending.get("share_key") == repair_gates.canonical_share_key(u)]
        if not candidates or int(pending.get("reconcile_attempts", 0)) >= 5:
            raise SkipTask("上次试存仍待对账，账号、路径已变化或达到核验上限，请人工核验")
    tried, dead = set(), set()
    for url, dest in candidates:
        if url in dead:
            continue
        log.set_stage("cross_drive_backup")
        tried.add(url)
        operation = dict(id=uuid4().hex, binding=binding_version(snapshot), target_account_id=dest.account_id, credential_epoch=dest.epoch,
                         target_path=dest.path, expected_slots=[], files=[])

        try:
            if isinstance(pending, dict) and pending:
                # 网络读取在事务外。只有完整且属于本次计划的文件才能恢复提交。
                adapter = manager.get_adapter(dest.name)
                generation = (dest.account_id, dest.epoch)
                generations = getattr(manager, "account_generations", None)
                if generations is not None and generations.get(dest.name) != generation:
                    raise SkipTask("备用账号登录已变化，请核验挂起的试存")
                try:
                    executor._read_with_session(lambda db: verify_ingest_account(
                        db, adapter, dest.name, dest.drive, generation))
                    if not adapter.is_active:
                        adapter.init()
                    receipt = reconcile_trial(adapter, dest, op) if adapter.is_active and trial_dispatched(op) else {}
                except Exception as exc:
                    log.line(f"目标目录暂不可核验（{type(exc).__name__}）")
                    receipt = {}
                tree = Tree()
                tree.create_node(task.taskname, "root")
                entries = receipt.get("entries") or []
                tree._transferred_history_entries = entries
                tree._transfer_count = len(entries)
                for entry in entries:
                    tree.create_node(entry["target_name"], parent="root")
                proof = _landing_proof(executor, task, snapshot, url, dest, tree, op, receipt)
                if receipt.get("state") == "landed" and not proof:
                    receipt = {}

                def _recover(db):
                    row = _locked_task(db, snapshot)
                    res = repair_gates.reconcile_or_dispatch_transfer(
                        db, row, candidate_url=url, target_path=dest.path, operation=op, reconcile_only=True,
                        dispatch_fn=lambda: {"ok": False}, reconcile_fn=lambda _: receipt,
                    )
                    current = _snapshot(row)
                    # 在同一事务中完成清单销账、版本校验、切换和历史写入，提交失败时保留挂起单。
                    updated = repair_gates._parse_extra_json(row.extra_json)
                    if res["status"] == "reconciled_ready":
                        config = updated["auto_search"]
                        config["repair_state"] = repair_gates.build_repair_stage_state(
                            candidate_found=True, resource_ready=True, binding_switched=True,
                            existing=config["repair_state"], detail={"reconciled": True},
                        )
                        repair_gates.update_task_repair_stage(row, config["repair_state"])
                        db.flush()
                        current = _snapshot(row)
                    refreshed = replace(dest, extra={**dest.extra, "auto_search": updated["auto_search"]})
                    if res["status"] == "reconciled_ready":
                        current = commit_switch(db, executor, current, url, refreshed, tree, proof=proof)
                    return res, current, refreshed

                trial = _trial_data(executor, task, data, url, dest)
                trial["_account_generation"] = generation
                result, snapshot, dest = executor._write_with_session(_recover)
                if result["status"] == "reconciled_ready":
                    apply_committed(task, data, snapshot, trial)
                    record_link_counts(task, len(tried), 1)
                    log.line("已核验上次试存落地，恢复提交，未重复转存")
                    return "drama", tree, adapter, dest.name
                if result["status"] != "confirmed_absent":
                    raise SkipTask("备用链接转存结果未知，保持对账挂起，未重新派发")
            original_extra = snapshot["extra_json"]
            persisted = False

            def persist():
                nonlocal snapshot, persisted
                snapshot = executor._write_with_session(lambda db: persist_trial(db, snapshot, url, operation))
                persisted = True

            try:
                tree, adapter, trial = _attempt(executor, lease, manager, task, data, url, dest, log, operation, persist)
                executor._read_with_session(lambda db: verify_ingest_account(
                    db, adapter, dest.name, dest.drive, trial["_account_generation"]
                ))
                proof = _landing_proof(executor, task, snapshot, url, dest, tree, operation,
                                       reconcile_trial(adapter, dest, operation))
            except SwitchConflict:
                raise
            except IngestAccountError as exc:
                raise SwitchConflict(f"备用账号状态已变化：{exc}") from exc
            except Exception as exc:
                if not operation.get("batches"):
                    raise
                # A preflight failure before the first durable write has no pending request.
                if not persisted:
                    raise SkipTask("未能确认试存派发，已保留原任务设置") from exc
                executor._write_with_session(lambda db: persist_trial(db, snapshot, url, operation, timeout=True))
                raise SkipTask("备用链接转存未确认，已登记对账挂起并保留原任务设置") from exc
        except SkipTask:
            lease.close()
            raise
        except SwitchConflict:
            raise
        except TimeoutError as exc:
            raise SkipTask("备用链接转存超时，已保留原任务设置") from exc
        except Exception as exc:
            lease.close()
            if operation.get("batches") and (isinstance(exc, TimeoutError) or classify_share_failure(str(exc)).category == "timeout"):
                raise SkipTask("试存回执超时，已停止本轮派发") from exc
            if log.stage in SHARE_LINK_STAGES and is_invalid_share(str(exc)):
                reason = f"阶段={log.stage}：{exc}"
                snapshot = executor._write_with_session(lambda db: invalidate_backup(db, snapshot, url, reason))
                dead.add(url)
            log.line(f"备用链接转存失败（{type(exc).__name__}），已保留原任务设置")
            continue
        if not proof:
            lease.close()
            if operation.get("batches"):
                raise SkipTask("试存未确认，等待对账")
            log.line("未确认有新视频保存成功，已保留原任务设置")
            continue
        saved = executor._write_with_session(lambda db: commit_switch(
            db, executor, snapshot, url, dest, tree, proof=proof, original_extra=original_extra))
        apply_committed(task, data, saved, trial)
        record_link_counts(task, int(getattr(task, "_runtime_link_total", 0) or 0) + len(tried), 1)
        log.line("已确认新视频保存成功，已切换备用链接和保存账号")
        return "drama", tree, adapter, dest.name
    raise SkipTask("备用链接未能确认新视频落盘，已保留原任务设置")


def transfer_with_backups(executor, *, banned, **kwargs):
    task, data, log = kwargs["task"], kwargs["task_data"], kwargs["log"]
    extra = data.get("extra") or {}
    if pending_trial(extra) and "selected_fids" not in extra:
        if not can_try(task, data, kwargs["persist_execution"]):
            raise SkipTask("上次跨盘试存待对账，请先核验目标账号与备链")
        lease = kwargs["write_lease"]
        lease.close()
        try:
            return _switch(executor, lease, kwargs["account_manager"], task, data, log)
        except SwitchConflict as exc:
            raise SkipTask(str(exc)) from exc
    try:
        if banned:
            log.set_stage("shareurl_ban")
            raise SkipTask(f"分享链接异常已封禁：{task.shareurl_ban}")
        if kwargs["adapter"] is None:
            log.set_stage("validate_account")
            raise RuntimeError("原账号不可用")
        return executor._run_transfer_with_account_failover(**kwargs)
    except Exception as exc:
        from app.services.share_preview_outcome import ZERO_VIDEO_EXEC_MESSAGE
        zero_video_banned = bool(
            isinstance(exc, SkipTask)
            and task.shareurl_ban
            and log.stage == "fetch_share_items"
            and str(exc) == ZERO_VIDEO_EXEC_MESSAGE
        )
        if not can_try(task, data, kwargs["persist_execution"]) or (isinstance(exc, SkipTask) and not banned and not zero_video_banned):
            raise
        eligible_stages = SHARE_LINK_STAGES | {"shareurl_ban", "validate_account"}
        if log.stage not in eligible_stages and not account_selector.is_account_level_error(exc):
            raise
        primary_stage = log.stage
        primary_error = exc if primary_stage in SHARE_LINK_STAGES and is_invalid_share(str(exc)) else None
    lease = kwargs["write_lease"]
    lease.close()
    try:
        return _switch(executor, lease, kwargs["account_manager"], task, data, log)
    except SwitchConflict as exc:
        raise SkipTask(str(exc)) from exc
    except Exception as exc:
        if primary_error is not None:
            log.line(f"备用链接未能切换（{type(exc).__name__}），保留主链接失效原因")
            log.set_stage(primary_stage)
            raise primary_error
        log.set_stage("cross_drive_backup")
        raise
