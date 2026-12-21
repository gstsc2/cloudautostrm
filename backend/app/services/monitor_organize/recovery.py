"""Durable monitor apply intent and post-action replay. Plan rows retain original names."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import posixpath
from types import SimpleNamespace

from sqlalchemy import or_, select

from app.core.net_safety import scrub_sensitive_text
from app.core.path_utils import media_identity
from app.services.monitor_organize.remote_entries import accepted_code
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_run import MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.services.monitor_organize import applier
from app.services.monitor_organize.execution_boundary import require_plan_scope, storage_generation
from app.services.drive_account_lsdir_cache import compact_lsdir_cache_fid
from app.services.delete_protection import live_cache_fid
from app.services.drama_writer_scope import admit_organize, validate_remote_write, writer_scope

logger = logging.getLogger(__name__)


class _TerminalMismatch(Exception):
    """The durable intent can no longer be applied to this source and target."""


def pending_runs():
    return select(MonitorOrganizeRun).where(
        MonitorOrganizeRun.mode == "apply",
        MonitorOrganizeRun.status != "running",
        or_(MonitorOrganizeRun.stats_json.contains('"apply_intent"'),
            MonitorOrganizeRun.stats_json.contains('"post_actions_pending"')),
    ).order_by(MonitorOrganizeRun.id)


def restore_pending(stats, run):
    # A failed item commit must not overwrite the last durable intent during finalization.
    durable = json.loads(run.stats_json or "{}")
    for key in ("apply_intent", "post_actions_pending", "post_actions_done",
                "post_actions_refresh_ctx", "post_actions"):
        if key in durable:
            stats[key] = durable[key]
        else:
            stats.pop(key, None)


def start_post_actions(db, run, stats, *, replaying):
    if not (stats.get("applied") or stats.get("post_actions_pending")):
        return None
    durable = json.loads(run.stats_json or "{}")
    for key in ("post_actions_done", "post_actions_refresh_ctx", "post_actions"):
        if key in durable:
            stats[key] = durable[key]
    stats["post_actions_pending"] = True
    return PostActionCheckpoints(db, run, stats, replaying=replaying)


class PostActionCheckpoints:
    """每个外部步骤返回后立即保存结果。中断重进时只补未完成的操作。"""

    def __init__(self, db, run, stats, *, replaying=False):
        self.db, self.run, self.stats = db, run, stats
        self.prior = dict(stats.get("post_actions") or {})
        self.done = stats.setdefault("post_actions_done", {})
        self.resuming = bool(replaying or self.done or self.prior)
        self.refresh_ctx = stats.get("post_actions_refresh_ctx") or {}
        if not self.refresh_ctx:
            self._remember_dirs(self.prior.get("strm") or {})
        # 旧版本只有步骤汇总，已送达的通知同样不应重发。
        if (self.prior.get("notify") or {}).get("sent"):
            self.done["notify"] = True
        self.retry_refresh = bool(self.refresh_ctx or self.resuming) and not self.done.get("refresh")

    def _remember_dirs(self, result):
        fields = ("changed_dirs", "removed_dirs", "removed_strm_paths")
        if not any(result.get(k) for k in fields):
            return
        ctx = self.refresh_ctx
        ctx["strm_root_dir"] = ctx.get("strm_root_dir") or result.get("strm_root_dir") or "/strm"
        for key in fields:
            ctx[key] = list(dict.fromkeys([*(ctx.get(key) or ()), *(result.get(key) or ())]))
        self.stats["post_actions_refresh_ctx"] = ctx

    def completed(self, actions):
        results = {step: self.prior.get(step) or {"ok": True} for step in actions if self.done.get(step)}
        if self.refresh_ctx and "refresh" in actions:
            results["strm"] = {**results.get("strm", {}), **self.refresh_ctx, "ok": True}
        return results

    def record(self, step, result):
        if step == "strm":
            self._remember_dirs(result)
        self.done[step] = bool((result.get("ok") is not False and not result.get("failed"))
                               or (step == "notify" and result.get("sent")))
        self.prior[step] = result
        self.stats["post_actions"] = self.prior
        self.run.stats_json = json.dumps(self.stats, ensure_ascii=False, default=str)
        self.db.commit()


def post_actions_finished(summary):
    if not isinstance(summary, dict):
        return True
    for step in ("strm", "nfo", "refresh", "notify"):
        result = summary.get(step)
        if isinstance(result, dict) and (result.get("ok") is False or result.get("failed")):
            return False
    return not summary.get("errors") and summary.get("ok") is not False


def _plan_data(record):
    try:
        data = json.loads(record.plan_json or "{}")
    except (ValueError, TypeError) as exc:
        logger.debug("整理记录格式不完整，无法确认文件来源：%s", exc)
        return {}
    return data if isinstance(data, dict) else {}


def _binding(item, record):
    return {"run": item.run_id, "item": item.id, "source": record.source_id, "record": record.id}


def _remember_local_source(db, run, item):
    record = db.get(MonitorFileRecord, item.file_record_id) if item.file_record_id else None
    if not record or record.source_id != run.source_id or record.fid != item.fid:
        return
    plan = _plan_data(record)
    plan.pop("local_landing", None)
    pending = plan.get("local_intent")
    if isinstance(pending, dict) and pending.get("binding") == _binding(item, record):
        return
    try:
        source = media_identity(item.origin_path)
    except (OSError, ValueError) as exc:
        logger.debug("无法记录原文件信息，保留目标文件：%s", exc)
        return
    plan["local_intent"] = {"binding": _binding(item, record), "source": source}
    record.plan_json = json.dumps(plan, ensure_ascii=False)


def _confirm_local_landing(item, record, outcome, *, replay):
    """仅从实际写入前的记录生成凭据，恢复时不能凭同名、同大小认领现有文件。"""
    plan = _plan_data(record)
    pending = plan.pop("local_intent", None)
    if not isinstance(pending, dict) or pending.get("binding") != _binding(item, record):
        return
    plan.pop("local_landing", None)
    source = pending.get("source")
    try:
        dest = media_identity(outcome.dest_path)
        if (not isinstance(source, dict) or not source.get("st_ino") or not dest["st_ino"]
                or source.get("path") != Path(item.origin_path).as_posix()
                or Path(item.origin_path) == Path(outcome.dest_path)
                or Path(outcome.applied_file_fid) != Path(outcome.dest_path)
                or Path(item.origin_path).exists() or outcome.unverified or outcome.error):
            return
        if source["st_dev"] == dest["st_dev"] or replay:
            if {**source, "path": dest["path"]} != dest:
                return
        elif (source["size"], source["mtime_ns"]) != (dest["size"], dest["mtime_ns"]):
            return
        plan["local_landing"] = {"binding": pending["binding"], "identity": dest}
    except (OSError, ValueError, KeyError) as exc:
        logger.warning("无法核对整理后的文件，后续只允许删除记录：%s", exc)
    finally:
        record.plan_json = json.dumps(plan, ensure_ascii=False)


def monitor_landing(item, record, row, source_id, run_mode):
    """计划、批次、来源及关联文件记录必须一致。路径型编号不能代替本地文件身份。"""
    target = row["target_path"]
    if (run_mode != "apply" or item.status != "applied" or item.error or not item.target_name
            or row["origin_path"] == target or source_id != row["source_id"]):
        return None
    if item.file_record_id and (not record or record.status != "applied" or record.id != item.file_record_id
            or record.source_id != source_id or record.fid != item.fid or record.dest_path != target):
        return None
    if row["storage_kind"] == "cloud":
        return {"path": target, "fid": item.fid}
    if not record or compact_lsdir_cache_fid(target) != item.fid:
        return None
    proof = _plan_data(record).get("local_landing")
    if isinstance(proof, dict) and proof.get("binding") == _binding(item, record):
        return proof.get("identity")
    return None


def record_intent(db, run, stats, item, final_name, ctx, **stage):
    durable = json.loads(run.stats_json or "{}")
    generation = durable.get("storage_generation") or stats.get("storage_generation") or storage_generation(db, ctx.source)
    stats["storage_generation"] = generation
    if getattr(ctx, "is_local", False):
        _remember_local_source(db, run, item)
    # Same transaction as the plan row. A crash cannot leave a renamed file without a binding.
    stats["apply_intent"] = {
        **(stats.get("apply_intent") or {}), **stage,
        "item_id": item.id, "name": final_name, "root": ctx.plan_config.apply_root,
        "source_dir": ctx.source.dir_path, "account": ctx.source.account_name,
        "storage_generation": generation,
    }
    run.stats_json = json.dumps(stats, ensure_ascii=False)
    db.commit()
    backup = stage.get("upgraded_old_backup")
    if backup and not ctx.is_local and (backup.get("red_fid") == backup.get("red_path")
                                        or not applier._is_path_fid(backup.get("red_fid"))):
        from .redundant import cloud_move_receipt

        backup["move_identity"] = cloud_move_receipt(ctx.adapter, backup["red_path"], backup["red_fid"])
        run.stats_json = json.dumps(stats, ensure_ascii=False)
        db.commit()


def source_fid(item, adapter):
    return live_cache_fid(item.fid, item.origin_path, getattr(adapter, "DRIVE_TYPE", ""))


def observe_pending_name(db, run, adapter, root_fid):
    """An ordinary stable-ID rename can be observed without rebuilding its fingerprint."""
    from app.models.monitor_source import MonitorSource

    stats = json.loads(run.stats_json)
    intent = stats["apply_intent"]
    source = db.get(MonitorSource, run.source_id)
    if not source or _pending_generation(stats) != storage_generation(db, source):
        return
    if not root_fid or intent.get("upgraded_old_backup") or intent.get("replace_backups"):
        return
    item = next((i for i in run.items if i.id == intent["item_id"]), None)
    if not item or not item.file_record_id or applier._is_path_fid(source_fid(item, adapter)):
        return
    record = db.get(MonitorFileRecord, item.file_record_id)
    if not record or record.source_id != run.source_id or record.fid != item.fid:
        return
    entries = applier._list_entries(adapter, root_fid)
    current = _lookup(entries, intent["name"])
    if current and _fid(current) == item.fid and not _lookup(entries, item.origin_name):
        record.name = intent["name"]


def _lookup(entries, name):
    return next((entry for entry in entries
                 if not applier._entry_is_dir(entry) and applier._entry_name(entry) == name), None)


def _fid(entry):
    return str(entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id") or "")


def _verify(entry, item, record, path):
    fid = _fid(entry)
    if not fid:
        raise OSError("整理恢复时未取得文件标识")
    original = live_cache_fid(item.fid, item.origin_path, "")
    if fid != original and applier._norm_compare_fid(fid) != path:
        raise _TerminalMismatch("整理恢复时文件标识不匹配")
    if record and record.size and applier._entry_size(entry) not in (0, record.size):
        raise _TerminalMismatch("整理恢复时文件大小不匹配")


def update_identity(db, task_id, item, record, outcome, *, replay=False):
    """先用旧标识记录血缘，再把计划、指纹和人工锁一起切换到最终标识。"""
    from app.models.monitor_organize_override import MonitorOrganizeOverride as Override

    final = (outcome.applied_file_fid or "").replace("\\", "/")
    final = compact_lsdir_cache_fid(final)
    old = item.fid
    if record and outcome.status == "applied" and getattr(record, "plan_json", None):
        _confirm_local_landing(item, record, outcome, replay=replay)
    if not final or final == old:
        return
    if record:
        prior = db.scalar(select(MonitorFileRecord).where(
            MonitorFileRecord.source_id == record.source_id, MonitorFileRecord.fid == final,
            MonitorFileRecord.id != record.id))
        if prior:
            if not outcome.replaced_old_fid:
                raise OSError("目标文件标识已被占用")
            prior.status = "upgraded_replaced"
            prior.fid = compact_lsdir_cache_fid(outcome.old_redundant_fid) or f"replaced:{prior.id}"
            db.flush()
        record.fid = final
    ov = db.scalar(select(Override).where(Override.task_id == task_id, Override.fid == old))
    if ov:
        occupied = db.scalar(select(Override).where(Override.task_id == task_id, Override.fid == final,
                                                    Override.id != ov.id))
        if occupied:
            if not outcome.replaced_old_fid:
                raise OSError("目标已有人工覆写，保留原记录等待确认")
            occupied.fid = compact_lsdir_cache_fid(outcome.old_redundant_fid) or f"replaced:{occupied.id}"
            db.flush()
        ov.fid = final
    item.fid = final


def _restore_old(adapter, backup, entries, dst_dir, name, *, is_local: bool = False):
    """断电可能发生在暂改名后、移入冗余区后，或还原时。只在目标空闲时还原。"""
    red_path = backup["red_path"]
    temp = posixpath.basename(red_path)
    if any(applier._entry_name(e) == name for e in entries):
        return
    staged = _lookup(entries, temp)
    in_red = False
    if not staged:
        parent = applier.path_to_fid(adapter, posixpath.dirname(red_path))
        if not parent:
            raise OSError("无法访问冗余区")
        red = applier._list_entries(adapter, parent, strict=True)
        staged = _lookup(red, temp) or _lookup(red, name)
        if not staged:
            raise OSError("尚未定位待还原的旧版")
        in_red = True
    fid = _fid(staged)
    if not fid or (not applier._is_path_fid(fid) and fid not in (backup["red_fid"], backup["replaced_old_fid"])):
        raise OSError("旧版文件标识不符")
    if backup.get("size") and applier._entry_size(staged) not in (0, backup["size"]):
        raise OSError("旧版文件大小不符")
    if not is_local:
        from .redundant import cloud_move_receipt

        saved_identity = backup.get("move_identity")
        if not isinstance(saved_identity, dict) or not saved_identity:
            raise OSError("缺少旧版备份的对象身份，禁止自动还原")
        staged_dir = posixpath.dirname(red_path) if in_red else (
            applier._norm_compare_fid(dst_dir) if applier._is_path_fid(dst_dir) else posixpath.dirname(red_path)
        )
        staged_path = posixpath.join(staged_dir, applier._entry_name(staged))
        live_identity = cloud_move_receipt(adapter, staged_path, fid)
        if not live_identity or live_identity != saved_identity:
            raise OSError("旧版备份的对象身份已变化，禁止自动还原")
    if staged not in entries:
        resp = adapter.move_files([fid], dst_dir)
        if not isinstance(resp, dict) or not accepted_code(resp.get("code")):
            raise OSError("还原旧版移动失败")
        entries = applier._list_entries(adapter, dst_dir, strict=True)
        staged = _lookup(entries, applier._entry_name(staged))
        if not staged:
            raise OSError("尚未确认旧版已移回")
    if applier._entry_name(staged) != name:
        if _lookup(entries, name):
            raise OSError("旧版目标已被占用")
        resp = adapter.rename(_fid(staged), name)
        if not isinstance(resp, dict) or not accepted_code(resp.get("code")):
            raise OSError("还原旧版改名失败")
    if not _lookup(applier._list_entries(adapter, dst_dir, strict=True), name):
        raise OSError("旧版还原待复核")


def _confirmed_backup(adapter, backup, entries, dst_dir, name, *, is_local: bool = False):
    """跨格式洗版可在新片落盘后、旧片暂改名或进入冗余区时中断。"""
    old_name = backup["orig_name"]
    temporary = posixpath.basename(backup["red_path"])
    parent = applier.path_to_fid(adapter, posixpath.dirname(backup["red_path"]))
    if not parent:
        raise OSError("无法核实冗余目录，保留恢复记录")
    old = _lookup(applier._list_entries(adapter, parent, strict=True), temporary)
    if old_name != name and (_lookup(entries, old_name) or _lookup(entries, temporary)):
        if old:
            raise OSError("旧版原路径或占位路径已被占用，保留恢复记录")
        _restore_old(adapter, backup, entries, dst_dir, old_name, is_local=is_local)
        return None
    if not old or not _fid(old):
        raise OSError("无法核实已隔离的旧版，保留恢复记录")
    fid = _fid(old)
    if applier._is_path_fid(fid):
        if applier._norm_compare_fid(fid) != applier._norm_compare_fid(backup["red_path"]):
            raise OSError("冗余文件路径不符")
    elif fid not in (backup["red_fid"], backup["replaced_old_fid"]):
        raise OSError("冗余文件标识不符")
    if backup.get("size") and applier._entry_size(old) not in (0, backup["size"]):
        raise OSError("冗余文件大小不符")
    return {**backup, "red_fid": fid}


def _recover_item(db, ctx, run, stats, item):
    intent = stats["apply_intent"]
    if (intent["root"] != ctx.plan_config.apply_root or intent["source_dir"] != ctx.source.dir_path
            or intent["account"] != ctx.source.account_name):
        raise _TerminalMismatch("源账号、源目录或整理目标已变更，原整理计划已失效")
    adapter = ctx.adapter
    record = db.get(MonitorFileRecord, item.file_record_id) if item.file_record_id else None
    if record and (record.source_id != run.source_id or record.fid != item.fid):
        # A scan-only job can evict records and SQLite may reuse their primary keys.
        record = None
    name = intent["name"]
    source = posixpath.dirname(item.origin_path.replace("\\", "/"))
    target = applier.norm_join(intent["root"], item.target_dir or "")
    dest = applier.norm_join(target, name)
    src_dir = applier.path_to_fid(adapter, source)
    dst_dir = applier.path_to_fid(adapter, target)
    if not dst_dir:
        raise OSError("整理恢复时无法访问目标目录")
    entries = applier._list_entries(adapter, dst_dir, strict=True)
    if not src_dir and ctx.task.move_sidecars:
        raise OSError("整理恢复时无法核实伴随字幕")
    src_entries = applier._list_entries(adapter, src_dir, strict=True) if src_dir else []
    original = _lookup(src_entries, item.origin_name)
    renamed = _lookup(src_entries, name)
    landed = _lookup(entries, name)
    backup = intent.get("upgraded_old_backup")
    reserved = intent.get("replace_backups", ())
    receipt = dict(reserved=reserved, replaced_old_fid=intent.get("replaced_old_fid"),
                   backup_fid=intent.get("backup_fid"), backup_size=intent.get("backup_size"))
    if not ctx.is_local:
        validate_remote_write()
    if backup and not landed and (original or not renamed):
        if original:
            _verify(original, item, record, applier.norm_join(source, item.origin_name))
        _restore_old(adapter, backup, entries, dst_dir, backup["orig_name"], is_local=ctx.is_local)
        stats["failed"] = sum(i.status == "failed" and i.id != item.id for i in run.items) + 1
        item.status, item.error = "failed", "已还原旧版，等待重新整理"
        if record:
            record.status = "pending"
        if not ctx.is_local:
            from app.services.cache_freshness_coordinator import notify_mutation
            from app.services.monitor_organize.runner import _resolve_source_drive_account_meta
            aid, account, drive = _resolve_source_drive_account_meta(db, ctx.source, is_local=False)
            notify_mutation({"id": aid, "name": account, "drive_type": drive},
                            [target, posixpath.dirname(backup["red_path"])], source="monitor:restore", wake_monitor=False)
        return
    if landed and (backup or reserved) and original and (source != target or name != item.origin_name):
        # Either the stage never started, or compensation already put the old file back.
        if any(applier._entry_name(e) in reserved for e in entries):
            raise OSError("目标与临时备份并存，保留恢复记录等待确认")
        if backup:
            parent = applier.path_to_fid(adapter, posixpath.dirname(backup["red_path"]))
            if not parent or _lookup(applier._list_entries(adapter, parent, strict=True),
                                     posixpath.basename(backup["red_path"])):
                raise OSError("旧版备份仍在冗余区，目标已被占用")
        item.status, item.error = "failed", "原文件仍在，目标已占用，未执行覆盖"
        return
    if source != target and (original or renamed) and any(applier._entry_name(e) == name for e in entries):
        raise _TerminalMismatch("整理恢复时目标已被占用")
    if src_dir and not (original or renamed or landed):
        raise _TerminalMismatch("整理恢复时源目录和目标目录均已找不到视频")
    if original and not (source == target and name == item.origin_name):
        # No rename occurred. Restore a staged old version and let normal scanning retry.
        _verify(original, item, record, applier.norm_join(source, item.origin_name))
        applier.reconcile_replace_backups(adapter, dst_dir, name, entries, source_fid(item, adapter), **receipt)
        return
    if renamed and source != target:
        _verify(renamed, item, record, applier.norm_join(source, name))
        response = adapter.move_files([_fid(renamed)], dst_dir)
        if isinstance(response, dict) and not accepted_code(response.get("code")):
            raise OSError("整理恢复移动失败")
        entries = applier._list_entries(adapter, dst_dir, strict=True)
        landed = _lookup(entries, name)
    if not landed:
        raise OSError("尚未确认视频已落盘")
    _verify(landed, item, record, dest)
    applier.reconcile_replace_backups(adapter, dst_dir, name, entries, source_fid(item, adapter), **receipt)
    if ctx.task.move_sidecars:
        outcomes = applier.move_companion_sidecars(
            adapter, source_dir=source, video_origin_name=item.origin_name, video_target_name=name,
            rel_dir=item.target_dir or "", target_root=intent["root"], in_place=source == target,
            conflict_policy="replace" if ctx.task.conflict_policy == "upgrade" else ctx.task.conflict_policy,
            exts=applier.normalize_sidecar_exts(ctx.task.sidecar_exts), resume=True,
            source_entries_cache={source.rstrip("/") or "/": src_entries},
        )
        if any(o.status == "failed" for o in outcomes):
            raise OSError("伴随字幕恢复失败")
    item.status, item.target_name, item.error = "applied", name, None
    if record:
        record.status, record.dest_path = "applied", dest
        record.processed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    from app.services.monitor_organize import runner, cross_format_wash
    upgraded = []
    aid, account, drive = runner._resolve_source_drive_account_meta(db, ctx.source, is_local=ctx.is_local)
    outcome = applier.ApplyOutcome(status="applied", dest_path=dest, applied_file_fid=_fid(landed),
                                   replaced_old_fid=intent.get("replaced_old_fid", ""))
    if backup:
        backup = _confirmed_backup(adapter, backup, entries, dst_dir, name, is_local=ctx.is_local)
    if backup:
        outcome.old_redundant_path = backup["red_path"]
        outcome.old_redundant_fid = backup["red_fid"]
        outcome.old_origin_name = backup["orig_label"]
        outcome.old_actual_name = backup["orig_name"]
        outcome.old_dest_path = backup["old_dest_path"]
        outcome.replaced_old_fid = backup["replaced_old_fid"]
        outcome.old_size = backup["size"]
        db.info["wash_receipt"] = (backup.get("move_identity"), stats.get("storage_generation"))
        try:
            cross_format_wash.finalize_runner_wash_outcome(
                db, ctx, item=item, result=outcome, acc_id_meta=aid,
                effective_redundant_root=intent.get("redundant_root"), src_size=record.size if record else 0,
                cas_upgraded_paths=upgraded, superseded_fids=set())
        finally:
            db.info.pop("wash_receipt", None)
    outcome.record_lineage(db, aid, item, record)
    if not ctx.is_local and aid:
        from app.services.delete_protection import retire_organize_sources
        policy = "replace" if reserved else ctx.task.conflict_policy
        retire_organize_sources(db, aid, item, outcome, intent.get("original") or {}, policy)
        if reserved:
            upgraded.append(dest)
    update_identity(db, ctx.task.id, item, record, outcome, replay=True)
    stats["applied"] = sum(i.status == "applied" for i in run.items)
    stats["failed"] = sum(i.status == "failed" for i in run.items)
    if not stats.get("workflow_takeover"):
        stats["post_actions_pending"] = True
        # 先前已落盘的文件可能已做过后处理，补入新文件时仍须生成其 STRM 和 NFO。
        done = stats.get("post_actions_done", {})
        for step in ("strm", "nfo", "refresh"):
            done.pop(step, None)
    return (aid, account, drive, ctx.is_local, item.origin_path, dest, upgraded,
            db.info.pop("organize_removed", {}))


def _publish_recovered(change):
    from app.services import core_client, storage_mutation_bus

    aid, account, drive, local, origin, dest, upgraded, removed = change
    if not local and aid:
        for path in dict.fromkeys(upgraded):
            core_client.notify_cas_source_lifecycle_change(event="upgrade_replace", account_id=aid, rel_paths=[path])
        if origin != dest:
            core_client.notify_cas_source_lifecycle_change(event="rename", account_id=aid,
                                                           rel_paths=[origin], new_rel_path=dest)
    storage_mutation_bus.emit_simple_mutation(
        source="monitor_organize:local" if local else "monitor_organize:cloud",
        ops=["move", "rename"], paths=[origin, dest], metadata=removed,
        account_id=aid, account_name=account, drive_type=drive, storage_kind="local" if local else "cloud",
        write_through_done=local, rebuild_strm=False, refresh_media=False)


def _pending_generation(stats):
    generation = stats.get("storage_generation")
    intent = stats.get("apply_intent") or {}
    # Older runs already carried the generation at run level. Never infer it from today's account.
    return generation if intent.get("storage_generation", generation) == generation else None


def replay(db, ctx, log):
    from .runner import _organize_lease

    with _organize_lease(ctx.source, ctx.task):
        replay_under_plan(db, ctx, log)


@writer_scope()
def replay_under_plan(db, ctx, log):
    """Run under the task lock, before scanning can evict or rename the pending record."""
    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key

    for run in db.scalars(pending_runs().where(MonitorOrganizeRun.task_id == ctx.task.id,
                                               MonitorOrganizeRun.source_id == ctx.source.id)):
        stats = json.loads(run.stats_json)
        if stats.get("apply_intent"):
            key = normalize_account_key(ctx.source.account_name, is_local=ctx.is_local)
            try:
                paths = [ctx.source.dir_path, ctx.plan_config.apply_root]
                intent = stats["apply_intent"]
                backup = intent.get("upgraded_old_backup")
                if backup:
                    paths.append(posixpath.dirname(backup["red_path"]))
                item_id = intent["item_id"]
                item = next((i for i in run.items if i.id == item_id), None)
                if not ctx.is_local and item is not None:
                    from app.services.monitor_organize import runner
                    meta = runner._resolve_source_drive_account_meta(db, ctx.source, is_local=False)
                    old_fids = {intent.get("replaced_old_fid"), intent.get("backup_fid"),
                                (backup or {}).get("replaced_old_fid"), (backup or {}).get("red_fid")}
                    displaced = [SimpleNamespace(fid=fid) for fid in old_fids if fid and fid != item.fid]
                    admit_organize(db, meta[0], meta[1], paths, [item, *displaced])
                with acquire_account_write(key, paths=paths,
                                           owner=f"monitor:recovery:{run.id}", wait_seconds=180.0):
                    require_plan_scope(db, ctx.task, run.source_id, _pending_generation(stats), reserve_writer=True)
                    change = None
                    if not ctx.is_local and item is not None:
                        if ctx.account_generation is not None:
                            runner._check_monitor_account(db, ctx.adapter, meta, ctx.account_generation)
                        validate_remote_write()
                    try:
                        if item is None:
                            raise _TerminalMismatch("原整理计划项已删除")
                        with db.begin_nested():
                            change = _recover_item(db, ctx, run, stats, item)
                    except _TerminalMismatch as exc:
                        if item is not None:
                            item.status, item.error = "failed", str(exc)
                            stats["failed"] = sum(i.status == "failed" for i in run.items)
                        if any(stats["apply_intent"].get(k) for k in ("replace_backups", "upgraded_old_backup")):
                            raise OSError("未能确认备份状态，已保留恢复记录") from exc
                        log.append(f"整理批次 #{run.id} 计划项 #{item_id} 恢复终止：{exc}")
                    stats.pop("apply_intent")
                    run.stats_json = json.dumps(stats, ensure_ascii=False)
                    db.commit()
                    if change:
                        _publish_recovered(change)
            except Exception:
                # An ambiguous last move must not suppress refresh for earlier committed items.
                durable = json.loads(run.stats_json)
                if durable.get("post_actions_pending"):
                    _replay_post_actions(db, ctx, run, durable, log)
                raise
        if stats.get("post_actions_pending"):
            _replay_post_actions(db, ctx, run, stats, log)


def _replay_post_actions(db, ctx, run, stats, log):
    from app.services.monitor_organize import runner

    applied = [i for i in run.items if i.status == "applied"]
    if not applied:
        return
    require_plan_scope(db, ctx.task, run.source_id, _pending_generation(stats))
    stats["applied"] = len(applied)
    prior_log = (run.log_text or "").splitlines()
    prior_log.append("恢复中断批次的后置动作")
    runner.run_post_actions_stage(db, ctx, run=run, items=applied, stats=stats,
                                  log=prior_log, skip_post_actions=False, replaying=True)
    if stats.get("post_failed"):
        run.status = "partial"
    run.stats_json = json.dumps(stats, ensure_ascii=False)
    run.log_text = scrub_sensitive_text("\n".join(prior_log), max_len=200000)
    db.commit()
    log.append(f"已重试整理批次 #{run.id} 的后置动作")


def recover_on_startup():
    """Catch up even when a watcher has no further filesystem events."""
    from app.db.session import SessionLocal
    from app.services.monitor_organize import runner

    with SessionLocal() as db:
        jobs = {r.task_id: r.id for r in db.scalars(pending_runs())}
    for task_id, run_id in jobs.items():
        with SessionLocal() as db:
            task = db.get(MonitorOrganizeTask, task_id)
            if not task or not task.enabled or runner.is_task_running(task_id, db=db):
                continue
            try:
                runner.acquire_task_lock(task_id, run_id, db=db)
                try:
                    db.commit()
                    with runner._organize_lease(task.source, task):
                        ctx = runner.load_context(db, task, source=task.source, run_mode="apply", adapter=None, log=[])
                        replay_under_plan(db, ctx, [])
                finally:
                    runner.release_task_lock(task_id, run_id, db=db)
                    db.commit()
            except Exception:
                logger.exception("恢复整理批次失败，保留待重试记录 task=%s", task_id)
