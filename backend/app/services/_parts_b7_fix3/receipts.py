"""Tie each successful transfer batch to its live destination rows before a wash."""
from typing import NamedTuple

from app.extensions.adapters._parts_a1b.native_pages import task_matches
from app.extensions.adapters._parts_a1b.ownership import valid_id
from app.extensions.runtime.drama_orchestrator.common import get_fid, get_name, is_dir
from app.services.lsdir_engine.completeness import require_complete


def _regular_file(row, *, allow_untyped=False):
    if is_dir(row) or row.get("type_unknown"):
        return False
    evidence = False
    for key in ("dir", "is_dir", "isdir", "isFolder"):
        if key in row:
            if str(row[key]).lower() not in {"0", "false"}:
                return False
            evidence = True
    for key in ("kind", "type", "file_type"):
        kind = str(row.get(key, "")).lower()
        if kind in {"folder", "directory", "dir", "drive#folder"} or key == "file_type" and kind == "0":
            return False
        evidence |= kind in {"file", "drive#file"} or key == "file_type" and kind == "1"
    return evidence or (allow_untyped and not row.keys() & {"kind", "type", "file_type"})


class LandingPending(RuntimeError):
    """The provider acknowledged a save but at least one new ID is not visible yet."""


def verify_rows(listing, parent, expected, *, allow_untyped=False):
    require_complete(listing)
    missing = set(expected)
    for row in listing["data"]["list"]:
        fid = get_fid(row).strip()
        if fid not in expected:
            continue
        name, size, job = expected[fid]
        if fid not in missing:
            raise RuntimeError("转存回执对应多个文件")
        missing.remove(fid)
        if any(key in row and str(row[key]) != str(parent) for key in (
                "parent_fid", "pdir_fid", "parent_id", "parent_file_id", "parentFileId", "pid")):
            raise RuntimeError("转存文件父目录不符")
        if not size or size <= 0 or str(row.get("size", row.get("file_size"))) != str(size):
            raise RuntimeError("转存文件大小与源文件不符，无法确认保存结果")
        if (not _regular_file(row, allow_untyped=allow_untyped)
                or not name or get_name(row) != name
                or not task_matches(row, job)):
            raise RuntimeError("转存文件类型、名称或任务编号不符")
    if missing:
        raise LandingPending("转存回执中的文件未全部落盘")


class Landing(NamedTuple):
    parent: str
    origin: str
    target: str
    size: int
    job: str
    directory: str


def _verify_parent(runner, directory, expected):
    from app.services.lsdir_engine.scan_checkpoint_state import _resolve_dir_fid

    parent = _resolve_dir_fid(runner.adapter, directory, raise_on_error=True, live_dirs_only=True)
    if not parent or parent != expected:
        raise RuntimeError("新文件落盘目录已变化")
    return parent


def verify_plan(runner, proofs):
    """Recheck all destinations together before the first destructive hook."""
    groups = {}
    seen = set()
    directories = {}
    for original, proof in proofs.items():
        fid = runner._renamed_fids_map.get(original, original)
        if not valid_id(fid) or fid in seen:
            raise RuntimeError("洗版计划中出现无效或重复的目标文件")
        seen.add(fid)
        name = proof.target if original in runner._renamed_fids_map else proof.origin
        if directories.setdefault(proof.directory, proof.parent) != proof.parent:
            raise RuntimeError("洗版计划中的同一目录对应多个父目录标识")
        groups.setdefault(proof.parent, {})[fid] = name, proof.size, proof.job
    for parent, expected in groups.items():
        verify_rows(runner._ls_dir(parent), parent, expected)
    # Listing the old FID still succeeds after a directory has been moved.
    if not callable(getattr(runner.adapter, "get_fids", None)):
        return False
    for directory, parent in directories.items():
        _verify_parent(runner, directory, parent)
    return True


def verify_transferred(runner, saved, plan, parent, relative, *, quota_hit, trial, allow_rename_retry):
    # A short batch was padded in place by the caller. Never slide later IDs
    # over holes or bind receipts to the unsubmitted suffix after quota failure.
    pairs = [(fid, item) for fid, item in zip(saved, plan) if fid]
    if not pairs or len(saved) > len(plan) or (trial and not quota_hit and len(pairs) != len(plan)):
        raise RuntimeError("转存回执不完整")
    ids, items = map(list, zip(*pairs))
    ordinary = not trial and not quota_hit and not any(getattr(item, "replace_target", None) is not None for item in plan)
    if ordinary and len(ids) != len(plan) and not callable(getattr(runner.adapter, "ls_dir", None)):
        return True  # Legacy partial receipt only. No proof is issued for recycling.
    try:
        runner._verify_saved_files(ids, items, parent, relative)
    except LandingPending:
        if trial and runner.task_data.get("_trial_operation") is not None:
            return False  # Keep the exact native receipt for later reconciliation.
        if not (ordinary and allow_rename_retry and not runner._handoff_rename()
                and getattr(runner.adapter, "DRIVE_TYPE", "") == "quark"
                and all(item.origin_name != item.target_name for item in items)):
            raise
        # Quark may expose the new ID only after rename. The rename stage
        # checks that exact ID and size. This path never produces wash proof.
        runner._pending_rename = True
        return False
    return True


def verify_after_rename(runner, saved, plan, parent):
    pairs = [(fid, item) for fid, item in zip(saved, plan) if fid]
    runner._rename_by_fids(saved_fids=[fid for fid, _ in pairs], plan=[item for _, item in pairs],
                           dest_root_fid=parent)
    expected = {fid: (item.target_name, item.file_size, runner._receipt_jobs[fid]) for fid, item in pairs}
    verify_rows(runner._ls_dir(parent), parent, expected, allow_untyped=True)
    runner._renamed_fids_map.update({fid: fid for fid in expected})
    runner.transfer_count += len(expected)


def verify_saved(runner, saved, plan, parent, relative, jobs):
    if (not saved or len(saved) != len(plan) or len(set(saved)) != len(saved)
            or not all(map(valid_id, saved)) or set(saved).intersection(str(i.fid) for i in plan)):
        raise RuntimeError("转存回执不完整或重复")
    folder = getattr(getattr(runner, "destinations", None), "folders", {}).get(relative)
    expected = {fid: (item.origin_name, item.file_size, jobs.get(fid, "")) for fid, item in zip(saved, plan)}
    if folder and any(get_fid(row).strip() in expected for row in folder.items):
        raise RuntimeError("转存回执指向目标目录中已有的文件")
    verify_rows(runner._ls_dir(parent), parent, expected)
    directory, _ = runner._compose_saved_full_path(dest_relative_path=relative, file_name="")
    return {fid: Landing(str(parent), item.origin_name, item.target_name, item.file_size, jobs.get(fid, ""), directory)
            for fid, item in zip(saved, plan)}


def verify_upgrade(runner, fid, directory, name, size):
    receipts = getattr(runner, "_verified_receipts", {})
    proof = receipts.get(fid)
    if proof is None:
        for original, renamed in getattr(runner, "_renamed_fids_map", {}).items():
            if renamed == fid and original in receipts:
                proof = receipts[original]
                break
    if not proof or directory != proof.directory or name not in (proof.origin, proof.target) or size != proof.size:
        raise RuntimeError("缺少本次转存的完整落盘回执")
    parent = _verify_parent(runner, directory, proof.parent)
    verify_rows(runner._ls_dir(parent), parent, {fid: (name, size, proof.job)})
    return parent
