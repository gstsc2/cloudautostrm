"""Verify a replacement only against the primary link's own successful save receipts."""
import json

from app.models.task import Task
from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.services.drama_cross_drive import valid_saved_fid
from app.services.drama_progress_index import extract_progress_entry_from_file
from app.services.drama_share_repair_gates import retry_library_verify_only
from app.services.drama_start_anchor import binding_version, task_extra
from app.services.drama_writer_scope import guard_callbacks
from app.services.task_savepath_snapshot import is_main_episode_name, matching_snapshot


def verify_replacement(db, tid, data, snapshot_id, *, has_new_files, scan_ok=True):
    receipts = data.get("_primary_landed")
    if not has_new_files or not receipts or not snapshot_id:
        return False
    guard_callbacks(db, [tid])
    row = db.get(Task, tid, with_for_update=True, populate_existing=True)
    if not row or data.get("_transfer_binding") != (
        row.task_uid, row.shareurl, binding_version(row), row.account_name, row.savepath
    ):
        return False
    state = (task_extra(row).get("auto_search") or {}).get("repair_state") or {}
    stages = state.get("stages") or {}
    if not (stages.get("binding_switched") or {}).get("done") or (stages.get("library_verified") or {}).get("done"):
        return False
    snap = matching_snapshot(row, db.get(TaskSavepathSnapshot, snapshot_id))
    if not snap or snap.task_uid != row.task_uid or not snap.drive_account_id or (
            snap.drive_account_id != data.get("_runtime_account_id")):
        return False
    files = json.loads(snap.files_json)
    if not isinstance(files, list) or len(files) != snap.file_count:
        return False
    landed = {(str(f.get("fid") or f.get("saved_fid")), f.get("file_name"), f.get("relative_dir") or "")
              for f in files if isinstance(f, dict)}
    detail = state.get("detail") or {}
    for item in receipts:
        if not isinstance(item, dict) or not valid_saved_fid(item.get("saved_fid")):
            continue
        name = item.get("target_name") or item.get("origin_name")
        if (str(item["saved_fid"]), name, item.get("relative_dir") or "") not in landed:
            continue
        if row.tmdb_media_type != "movie":
            entry = extract_progress_entry_from_file(filename=name, full_path=row.savepath)
            if not entry or entry["content_variant"] != "main" or not is_main_episode_name(name):
                continue
            if any(detail.get(k) is not None and entry.get(k) != detail[k] for k in ("season", "episode")):
                continue
        from app.services.drama_gap_fill_library import query_strm_manifest_confirmed_episodes
        from app.services.drama_progress_evidence import index_replicas
        from app.services.drama_slot_v2_store import query_slots
        from app.services.canonical_episode_slot import replica_hash
        from app.services.drama_migration_contracts import ReplicaEvidence

        generated = confirmed = False
        if scan_ok and row.tmdb_media_type != "movie":
            season, episode = entry["season"], entry["episode"]
            generated = episode in query_strm_manifest_confirmed_episodes(db, row, season=season)
            _, library = index_replicas(query_slots(db, [tid]).get(tid, ()), row)
            confirmed = ReplicaEvidence((season, episode), replica_hash(
                snap.drive_account_id, item["saved_fid"])) in library
        retry_library_verify_only(db, row, verify_fn=lambda: confirmed, cloud_saved=True, strm_generated=generated)
        return True  # Receipt matched. Library confirmation is a separate stage.
    return False


def backup_landed_names(db, row, data, snapshot_id, url, started_at):
    from app.services.drama_share_queue_policy import parse_iso_utc

    if not snapshot_id or data.get("_transfer_binding") != (
        row.task_uid, row.shareurl, binding_version(row), row.account_name, row.savepath
    ):
        return set()
    snap = matching_snapshot(row, db.get(TaskSavepathSnapshot, snapshot_id))
    if (not snap or snap.task_uid != row.task_uid or not snap.drive_account_id
            or snap.drive_account_id != data.get("_runtime_account_id")):
        return set()
    start, captured = parse_iso_utc(started_at), parse_iso_utc(snap.captured_at)
    if not start or not captured or captured < start:
        return set()
    files = json.loads(snap.files_json)
    if not isinstance(files, list) or len(files) != snap.file_count:
        return set()
    landed = {(str(f.get("saved_fid") or f.get("fid")), f.get("file_name"), f.get("relative_dir") or "")
              for f in files if isinstance(f, dict)}
    names = set()
    for receipt in data.get("_backup_landed", {}).get(url, ()):
        if not isinstance(receipt, dict) or not valid_saved_fid(receipt.get("saved_fid")):
            continue
        name = receipt.get("target_name") or receipt.get("origin_name")
        if (str(receipt["saved_fid"]), name, receipt.get("relative_dir") or "") in landed:
            names.add(receipt.get("origin_name") or name)
    return names
