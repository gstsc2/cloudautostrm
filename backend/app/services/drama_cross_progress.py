"""切盘后的覆盖视图。只记录当前落点，旧盘覆盖每次按文件锚点和媒体源重算。"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
import json
import logging
from types import SimpleNamespace

from sqlalchemy import func, select

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drama_episode_progress_index import DramaEpisodeProgressIndex as Legacy
from app.models.drama_episode_slot_v2 import DramaEpisodeProgressIndexV2 as Slot
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as File
from app.models.monitor_organize_task import MonitorOrganizeTask as Job
from app.models.monitor_source import MonitorSource as Source
from app.services.canonical_episode_slot import verified_pairs, work_key
from app.services.drama_cross_drive import json_object, valid_saved_fid
from app.services.library_episode_dedup import _is_excluded_library_path
from app.services.media_parser import is_video_filename
from app.services.savepath_reanchor import is_cloud_path_within


def active_account(task):
    value = json_object(getattr(task, "extra_json", None)).get("cross_drive_account_id")
    return value if type(value) is int and value > 0 else None


def public_extra(extra):
    return {
        k: v for k, v in extra.items()
        if not k.startswith("cross_drive_") and k not in {"pending_upgrade_rename", "gap_fill_v1"}
    }


def edited_extra(task, supplied, changed):
    stored = json_object(task.extra_json)
    cleaned = public_extra(stored if supplied is None else supplied)
    previous = json_object(json_object(stored.get("auto_search")).get("repair_state"))
    if previous.get("pending_transfer"):
        config = json_object(cleaned.get("auto_search"))
        state = json_object(config.get("repair_state"))
        state["pending_transfer"] = previous["pending_transfer"]
        cleaned["auto_search"] = {**config, "repair_state": state}
    if "pending_upgrade_rename" in stored:
        cleaned["pending_upgrade_rename"] = stored["pending_upgrade_rename"]
    if not changed and "gap_fill_v1" in stored:
        cleaned["gap_fill_v1"] = stored["gap_fill_v1"]
    if not changed and active_account(task):
        cleaned.update((k, v) for k, v in stored.items() if k.startswith("cross_drive_"))
    return cleaned


def _media_roots(db, ids):
    from app.services.dl302_settings import normalize_account_posix_paths

    roots = defaultdict(set)
    accounts = {a.name: a for a in db.scalars(select(DriveAccount).where(
        DriveAccount.id.in_(ids), DriveAccount.enabled.is_(True),
    ))}
    for a in accounts.values():
        cfg = AdapterRegistry.parse_config_json(a.drive_type, a.config_json, a.cookie)
        roots[a.id].update((cfg.get("default_transfer_dir"), cfg.get("default_library_root")))
        for key in ("strm_scan_path", "lsdir_cache_path"):
            roots[a.id].update(normalize_account_posix_paths(cfg.get(key)))
    for name, source, target in db.execute(
        select(Source.account_name, Source.dir_path, Job.target_root)
        .outerjoin(Job, (Job.source_id == Source.id) & Job.enabled.is_(True))
        .where(Source.enabled.is_(True), Source.source_type == "account", Source.account_name.in_(accounts))
    ):
        roots[accounts[name].id].update((source, target))
    return roots


def _live_files(db, requested):
    if not requested:
        return set()
    roots = _media_roots(db, list(requested))
    live = set()
    for aid, fids in requested.items():
        if not roots[aid]:
            continue
        keys = list(fids)
        for offset in range(0, len(keys), 400):
            files = db.execute(select(File.fid, File.full_path, File.name).where(
                File.account_id == aid, File.is_dir.is_(False), File.fid.in_(keys[offset:offset + 400]),
            ))
            for fid, path, name in files:
                if (is_video_filename(name) and not _is_excluded_library_path(path)
                        and any(is_cloud_path_within(path, root) for root in roots[aid])):
                    live.add((aid, fid))
    return live


def switch_metadata(db, task_id, dest):
    # v1 以集号覆盖整行，原先属于其他账号的行也可能复用原 id。
    def floor(model):
        return db.scalar(select(func.max(model.id)).where(model.task_id == task_id)) or 0

    return {**public_extra(dest.extra), "cross_drive_account_id": dest.account_id,
            "cross_drive_previous_slot": floor(Slot), "cross_drive_previous_legacy": floor(Legacy)}


def _floor(extra, kind):
    value = extra.get("cross_drive_previous_" + kind)
    return value if type(value) is int and value >= 0 else None


def _refreshed(extra, kind):
    values = extra.get("cross_drive_refreshed_" + kind)
    return {v for v in values if type(v) is int and v > 0} if isinstance(values, list) else set()


def mark_reused_rows(db, task, account_id, entries):
    """只给已确认写入且复用旧主键的行放行，避免依赖数据库时间戳精度。"""
    if not account_id or active_account(task) != account_id:
        return
    extra = json_object(task.extra_json)
    if not (_floor(extra, "slot") or _floor(extra, "legacy")):
        return
    from app.services.drama_slot_v2_entries import SlotBuilder

    builder = SlotBuilder(db, task)
    keys = {"slot": set(), "legacy": set()}
    for item in entries:
        if not isinstance(item, Mapping) or not valid_saved_fid(item.get("fid")):
            continue
        try:
            slot = builder.build(item, account_id)
        except (TypeError, ValueError) as exc:
            logging.getLogger(__name__).debug("未刷新无效集号 task=%s (%s)", task.id, type(exc).__name__)
            continue
        if slot["verification_state"] != "verified":
            continue
        keys["slot"].add((slot["fid"], slot["slot_hash"]))
        for ep in range(slot["episode"], slot["episode_end"] + 1):
            keys["legacy"].add((slot["fid"], slot["season"], ep, slot["content_variant"]))
    for kind, model, fields in (
        ("slot", Slot, (Slot.slot_hash,)),
        ("legacy", Legacy, (Legacy.season, Legacy.episode, Legacy.content_variant)),
    ):
        floor = _floor(extra, kind)
        if not floor or not keys[kind]:
            continue
        rows = db.execute(select(model.id, model.fid, *fields).where(
            model.task_id == task.id, model.account_id == account_id, model.id <= floor,
        ))
        reused = {row.id for row in rows if tuple(row[1:]) in keys[kind]}
        previous = _refreshed(extra, kind)
        if reused - previous:
            extra["cross_drive_refreshed_" + kind] = sorted(previous | reused)
            task.extra_json = json.dumps(extra, ensure_ascii=False)


def cold_entries(db, task):
    """首次切换前从旧任务目录和历史 fid 查找仍在受管目录中的视频。"""
    from app.services.drama_progress_index import extract_progress_entry_from_file
    from app.services.drama_progress_scope import path_anchor
    from app.services.drama_slot_v2_entries import SlotBuilder
    from app.services.task_savepath_snapshot import is_whole_episode

    path = path_anchor(task.savepath)
    if not path or active_account(task) or not task.account_name:
        return None, []
    for model in (Legacy, Slot):
        if db.scalar(select(model.id).where(model.task_id == task.id).limit(1)):
            return None, []
    aid = db.scalar(select(DriveAccount.id).where(
        DriveAccount.name == task.account_name, DriveAccount.enabled.is_(True)))
    if not aid:
        return None, []
    roots = _media_roots(db, [aid])[aid]
    try:
        history = json.loads(task.transferred_history_json or "[]")
    except (TypeError, ValueError) as exc:
        logging.getLogger(__name__).debug("忽略损坏的旧转存记录 task=%s (%s)", task.id, type(exc).__name__)
        history = []
    saved = {str(h["saved_fid"]): h for h in history if isinstance(h, dict)
             and valid_saved_fid(h.get("saved_fid"))} if isinstance(history, list) else {}
    stmt = select(File.id, File.fid, File.name, File.full_path, File.size).where(
        File.account_id == aid, File.is_dir.is_(False))
    files = {f.id: f for f in db.execute(stmt.where(File.full_path.startswith(path + "/", autoescape=True)))}
    keys = list(saved)
    for offset in range(0, len(keys), 400):
        files.update((f.id, f) for f in db.execute(stmt.where(File.fid.in_(keys[offset:offset + 400]))))
    builder = SlotBuilder(db, task)
    entries = []
    for file in files.values():
        if (not valid_saved_fid(file.fid) or not is_video_filename(file.name)
                or not is_whole_episode(file.name) or _is_excluded_library_path(file.full_path)
                or not any(is_cloud_path_within(file.full_path, root) for root in roots)):
            continue
        # 目录就是共享根时，其他剧的同集号不能证明覆盖。
        if file.fid not in saved and (path in roots or not is_cloud_path_within(file.full_path, path)):
            if task.taskname.casefold() not in file.full_path.casefold():
                continue
        history = saved.get(file.fid) or {}
        if any(n and not is_whole_episode(n) for n in (history.get("origin_name"), history.get("target_name"))):
            continue
        raw = extract_progress_entry_from_file(filename=file.name, full_path=file.full_path,
                                               fid=file.fid, file_size=file.size)
        if not raw and file.fid in saved:
            item = saved[file.fid]
            name = item.get("target_name") or item.get("origin_name") or ""
            if is_video_filename(name) and is_whole_episode(name):
                raw = extract_progress_entry_from_file(filename=name, full_path=file.full_path,
                                                       fid=file.fid, file_size=file.size)
            sn, ep = item.get("season", 1), item.get("episode")
            if (not raw and type(sn) is int and sn > 0 and type(ep) is int and ep > 0
                    and (item.get("content_variant") or "main") == "main"):
                raw = dict(season=sn, episode=ep, fid=file.fid, file_size=file.size, content_variant="main")
        if raw and raw["content_variant"] == "main":
            raw.update(source_kind="lsdir_cache", full_path=file.full_path)
            slot = builder.build(raw, aid)
            if slot["verification_state"] == "verified":
                entries.append((raw, SimpleNamespace(**slot)))
    return aid, entries


def preserve_cold_entries(db, task):
    from app.services.drama_progress_index import upsert_drama_episode_progress

    from app.services.drama_writer_scope import guard_callbacks
    guard_callbacks(db, [task.id])
    aid, entries = cold_entries(db, task)
    if entries:
        upsert_drama_episode_progress(db, task_id=task.id, account_id=aid, entries=[raw for raw, _ in entries])


def filter_sources(db, tasks, slots, legacy, *, trial_account=None):
    """仅过滤当前查询的投影，不改槽位、回填门控、哈希或历史。空集仍为已切读。"""
    from app.services.task_savepath_snapshot import is_whole_episode

    # 兼容旧索引只保存了改名后路径，原名中的分段仍须否决。
    for task in tasks:
        tid = task.id
        if tid not in slots and tid not in legacy:
            continue
        try:
            history = json.loads(getattr(task, "transferred_history_json", None) or "[]")
        except (TypeError, ValueError):
            history = []
        if not isinstance(history, list):
            continue
        denied = {str(h["saved_fid"]) for h in history if isinstance(h, dict) and h.get("saved_fid")
                  and any(n and not is_whole_episode(str(n)) for n in (h.get("origin_name"), h.get("target_name")))}
        if denied:
            for view in (slots, legacy):
                if tid in view:
                    view[tid] = [r for r in view[tid] if r.content_variant != "main" or str(r.fid) not in denied]
    scope = {}
    requested = defaultdict(set)
    accounts = {task.id: aid for task in tasks if (aid := trial_account or active_account(task))}
    # 手动改绑会撤销切换标记，保留副本索引。禁用账号的副本仍不能参与进度。
    ordinary = [(view, tid) for view in (slots, legacy) for tid in view if tid not in accounts]
    if ordinary:
        disabled = set(db.scalars(select(DriveAccount.id).where(DriveAccount.enabled.is_(False))))
        if disabled:
            for view, tid in ordinary:
                view[tid] = [row for row in view[tid] if row.account_id not in disabled]
    if not accounts:
        return
    enabled = set(db.scalars(select(DriveAccount.id).where(
        DriveAccount.id.in_(set(accounts.values())), DriveAccount.enabled.is_(True))))
    for task in tasks:
        tid = getattr(task, "id", None)
        current = accounts.get(tid)
        if not current:
            continue
        view, kind = (slots, "slot") if tid in slots else (legacy, "legacy")
        extra = json_object(task.extra_json)
        floor = _floor(extra, kind)
        refreshed = _refreshed(extra, kind)
        fresh = set()
        scope[tid] = (fresh, view, work_key(task))
        for row in view.setdefault(tid, []):
            if not row.account_id or not valid_saved_fid(row.fid):
                continue
            if (not trial_account and current in enabled and row.account_id == current
                    and floor is not None and (row.id > floor or row.id in refreshed)
                    and getattr(row, "source_kind", "transfer") != "backfill"):
                fresh.add(row.id)
            else:
                requested[row.account_id].add(row.fid)
    live = _live_files(db, requested)
    for tid, (fresh, view, work) in scope.items():
        view[tid] = [r for r in view[tid] if getattr(r, "work_key", work) == work
                     and (r.id in fresh or (r.account_id, r.fid) in live)]


def covered_pairs(db, task, *, trial_account=None, allow_current_upgrade=False):
    from app.services.drama_progress_index import query_drama_episode_progress_batch
    from app.services.drama_slot_v2_store import query_slots

    if not trial_account and not active_account(task):
        return set()
    slots = query_slots(db, [task.id])
    legacy = {} if task.id in slots else query_drama_episode_progress_batch(db, [task.id])
    if trial_account and not slots and not legacy:
        _, entries = cold_entries(db, task)
        return verified_pairs([slot for _, slot in entries])
    filter_sources(db, [task], slots, legacy, trial_account=trial_account)
    if allow_current_upgrade:
        current = active_account(task)
        view = slots if task.id in slots else legacy
        view[task.id] = [r for r in view[task.id] if r.account_id != current]
    if task.id in slots:
        return verified_pairs(slots[task.id])
    from app.services.canonical_episode_slot import whole_row
    return {(r.season, r.episode) for r in legacy[task.id]
            if whole_row(r) and r.season > 0 and r.episode > 0 and r.content_variant == "main" and valid_saved_fid(r.fid)}


def already_covered(pairs, target, origin, parent):
    if not pairs or not is_video_filename(origin or target):
        return False
    from app.services.drama_progress_index import extract_progress_entry_from_file

    from app.services.task_savepath_snapshot import is_whole_episode
    if any(n and not is_whole_episode(n) for n in (target, origin)):
        return False
    for name in dict.fromkeys((target, origin)):
        entry = extract_progress_entry_from_file(filename=name, full_path=parent)
        if entry and entry["episode"] and entry["content_variant"] == "main":
            start = entry["episode"]
            end = entry.get("episode_end") or start
            return 0 <= end - start <= 200 and all(
                (entry["season"], ep) in pairs for ep in range(start, end + 1)
            )
    return False


def transfer_timeout(response):
    if isinstance(response, TimeoutError):
        return True
    if isinstance(response, dict):
        if any(str(response.get(k)).strip() in {"408", "504"} for k in ("code", "status", "status_code")):
            return True
        response = " ".join(str(response.get(k) or "") for k in ("message", "msg", "error"))
    return any(token in str(response).lower() for token in ("超时", "timed out", "timeout"))


def fingerprints(item):
    return {k: str(item[k]).strip().lower() for k in ("sha1", "md5", "sha256") if item.get(k)}


def _trial_listing(adapter, fid):
    from app.extensions.runtime.drama_orchestrator.common import get_fid
    from app.services.drive_browse import drive_response_ok
    from app.services.task_savepath_snapshot import _bool_is_dir, _pick_name

    listing = adapter.ls_dir(fid, max_items=0)
    from app.services.lsdir_engine.completeness import require_complete
    require_complete(listing)
    data = listing.get("data") or {}
    items = data.get("list")
    meta = listing.get("metadata") or {}
    if (not drive_response_ok(listing) or not isinstance(items, list)
            or int(meta.get("_total") or data.get("total") or 0) > len(items)
            or any(b.get(k) for b in (listing, data, meta) for k in ("truncated", "has_more", "has_next", "sampled"))):
        raise ValueError("目标目录扫描不完整")
    files = {}
    for item in items:
        if any(k in item and str(item[k]) != str(fid) for k in ("parent_fid", "parent_file_id", "parent_id", "pdir_fid")):
            raise ValueError("转存目标目录不符")
        if _bool_is_dir(item):
            continue
        key, name = get_fid(item), _pick_name(item)
        if not key or not name or str(key) in files:
            raise ValueError("目标文件标识或名称不完整")
        files[str(key)] = (name, int(item.get("size") or item.get("file_size") or 0), fingerprints(item))
    return files


def _trial_pair(name, path):
    from app.services.drama_progress_index import extract_progress_entry_from_file
    from app.services.task_savepath_snapshot import is_whole_episode
    from app.extensions.runtime.drama_orchestrator.season_subdir import explicit_season
    from app.services.drama_variety import season_pack

    if not is_video_filename(name) or not is_whole_episode(name) or season_pack(name):
        return None
    sn = explicit_season(name)
    if sn is None and not season_pack(path):
        sn = explicit_season(path)
    if sn is None or sn <= 0:
        return None
    entry = extract_progress_entry_from_file(filename=name, full_path=path, default_season=sn)
    if (entry and entry.get("content_variant") == "main" and entry.get("season") == sn and entry.get("episode")
            and entry.get("episode_end") in (None, entry["episode"])):
        return [entry["season"], entry["episode"]]
    return None


def validate_trial_plan(plan, path):
    from app.services import drama_variety as variety

    pairs = []
    for item in plan:
        pair = _trial_pair(item.origin_name, path)
        if (not pair or _trial_pair(item.target_name or item.origin_name, path) != pair
                or item.file_size <= 0 or variety.excluded("", path.split("/"))):
            raise ValueError("无法确认整集、源文件尺寸或改名前后集号，停止跨盘试存")
        pairs.append(pair)
    return pairs


def record_trial_plan(operation, folder, plan, relative=""):
    """先登记完整计划，未派发项没有 batch，不能凭同名文件销账。"""
    path = operation["target_path"].rstrip("/") + ("/" + relative.strip("/") if relative else "")
    if not is_cloud_path_within(path, operation["target_path"]):
        raise ValueError("目标目录不在任务范围内")
    pairs = validate_trial_plan(plan, path)
    offset = len(operation["files"])
    for item, pair in zip(plan, pairs):
        operation.get("remaining_sources", {}).pop(str(item.fid), None)
        names = list(dict.fromkeys([item.origin_name, item.target_name or item.origin_name]))
        operation["expected_slots"].append(pair)
        operation["files"].append(dict(names=names, folder=str(folder), relative_dir=relative,
                                       source=str(item.fid), size=item.file_size, hashes=item.fingerprints or {}))
    return offset


def record_trial_batch(operation, adapter, folder, offset, count):
    """首批快照按目录冻结。后续快照只约束本批，不能否定前批的新 FID。"""
    before = sorted(_trial_listing(adapter, folder))
    initial = operation.setdefault("existing", {}).setdefault(str(folder), before)
    snapshots = operation.setdefault("batch_existing", [])
    for item in operation["files"][offset:offset + count]:
        item["batch"] = len(snapshots)
    snapshots.append(before)
    operation.setdefault("batch_states", []).append("prepared")
    operation["batches"] = len(snapshots)
    return set(initial).union(before)


def confirm_trial_batch(operation, saved, count, sources, existing):
    new = set(saved)
    if (len(saved) != count or len(new) != count or not all(map(valid_saved_fid, saved))
            or not new.isdisjoint(sources) or not new.isdisjoint(existing)):
        raise TimeoutError("网盘没有确认新文件已保存，不能用同名旧文件代替")
    if operation is not None:
        confirmed = operation.setdefault("confirmed_fids", [])
        if not new.isdisjoint(confirmed):
            raise TimeoutError("网盘重复返回已保存的文件标识，等待对账")
        confirmed.extend(saved)
        operation["batch_states"][-1] = "confirmed"


def trial_dispatched(operation):
    files = operation.get("files") or []
    snapshots = operation.get("batch_existing") or []
    states = operation.get("batch_states")
    if states is not None:
        if (not isinstance(states, list) or len(states) != len(snapshots)
                or any(state not in ("dispatched", "confirmed") for state in states)):
            return False
    elif not operation.get("job_ids") and not operation.get("confirmed_fids"):
        return False
    return bool(files and len(files) == len(operation.get("expected_slots") or [])
                and not operation.get("remaining_sources") and not operation.get("incomplete")
                and not operation.get("conflict_code")
                and len(snapshots) == operation.get("batches")
                and all(0 <= item.get("batch", -1) < len(snapshots) for item in files))


def _trial_job_status(adapter, job, expected_fids=(), *, drive="quark"):
    from app.extensions.adapters import quark_tasks
    from app.extensions.adapters._parts_a1b.ownership import validate_receipt
    from app.extensions.adapters.base_adapter import AdapterProtocolError

    if not callable(getattr(adapter, "query_task", None)):
        return None
    try:
        body = adapter.query_task(job)
    except (AdapterProtocolError, OSError, ValueError) as exc:
        logging.getLogger(__name__).debug("对账回执异常 (%s)", type(exc).__name__)
        return None
    if quark_tasks.error_code(body) or (drive == "quark" and "status" not in body) or "code" not in body:
        return None
    data = body.get("data")
    from app.extensions.adapters._parts_a1b.native_pages import task_matches
    if not isinstance(data, dict) or not task_matches(body, job):
        return None
    status = quark_tasks.task_status(data)
    if status == 2 and expected_fids:
        if drive == "quark":
            saved = quark_tasks.saved_fids(data)
        else:
            receipt = data.get("save_as")
            if not isinstance(receipt, dict):
                return None
            values = receipt.get("save_as_top_fids")
            if drive == "uc":
                values = receipt.get("save_as_select_top_fids", values)
            try:
                saved = validate_receipt(values)
            except ValueError:
                logging.getLogger(__name__).debug("%s 转存回执缺失或无效，等待对账", drive)
                return None
        if saved != expected_fids:
            return None
    return status


def reconcile_trial(adapter, dest, operation):
    """只读核对目标盘。空目录也可能是异步写入尚未可见，不能自行判定失败。"""
    from app.services.task_savepath_snapshot import _resolve_dir_fid

    unknown = {"state": "pending_reconcile"}
    slots = operation.get("expected_slots") or []
    files = operation.get("files") or []
    if (operation.get("target_account_id") != dest.account_id or operation.get("credential_epoch") != dest.epoch
            or operation.get("target_path") != dest.path or not trial_dispatched(operation)):
        return unknown
    batch_existing = [set(ids) for ids in operation["batch_existing"]]
    confirmed = operation.get("confirmed_fids") or []
    if (not isinstance(confirmed, list) or len(confirmed) > len(files)
            or not all(map(valid_saved_fid, confirmed)) or len(set(confirmed)) != len(confirmed)):
        return unknown
    entries, listings, seen = [], {}, set()
    absent = 0
    for index, (pair, item) in enumerate(zip(slots, files)):
        relative = item["relative_dir"]
        path = dest.path.rstrip("/") + ("/" + relative.strip("/") if relative else "")
        if not is_cloud_path_within(path, dest.path):
            return unknown
        if path not in listings:
            fid = _resolve_dir_fid(adapter, path)
            if not fid or fid != item["folder"]:
                return unknown
            listings[path] = [(f, name, size, hashes, _trial_pair(name, path))
                              for f, (name, size, hashes) in _trial_listing(adapter, fid).items()]
        existing = (operation.get("existing") or {}).get(item["folder"])
        if existing is None or not item.get("size"):
            return unknown
        matches = []
        for f, name, size, hashes, slot in listings[path]:
            if name not in item["names"] and slot != pair:
                continue
            if index < len(confirmed) and f != confirmed[index]:
                continue
            if (name not in item["names"] or slot != pair or f in existing or f in batch_existing[item["batch"]]
                    or not valid_saved_fid(f, item["source"]) or size != item["size"]
                    or any(hashes.get(k) != v for k, v in item["hashes"].items())):
                return unknown
            matches.append((f, name))
        if not matches:
            absent += 1
            continue
        if len(matches) != 1 or matches[0][0] in seen:
            return unknown
        saved, name = matches[0]
        seen.add(saved)
        entries.append(dict(origin_name=item["names"][0], target_name=name, fid=item["source"], saved_fid=saved,
                            relative_dir=relative, file_size=item["size"], season=pair[0], episode=pair[1], content_variant="main"))
    if not seen.issuperset(confirmed):
        return unknown
    if absent:
        # 仅当全批都未落地且原异步作业明确终止，才允许重试。不能以查询超时或空目录代替终态。
        ids = operation.get("job_ids") or []
        if absent == len(files) and dest.drive == "quark" and len(ids) == operation.get("batches") == 1:
            if _trial_job_status(adapter, ids[0]) in (-1, 3):
                return {"state": "confirmed_absent"}
        return unknown
    jobs = operation.get("job_ids") or []
    # 前缀回执已逐项核对，剩余文件不能只凭同名、大小或摘要认领。
    needs_receipt = len(confirmed) < len(entries)
    if needs_receipt or (dest.drive == "quark" and jobs):
        # 旧记录仅在全部批次均为异步时能按顺序还原任务归属。
        batches = operation.get("job_batches", range(operation["batches"]))
        if (not isinstance(jobs, list) or not jobs or not all(isinstance(j, str) and j.strip() for j in jobs)
                or not isinstance(batches, (list, range)) or len(batches) != len(jobs)
                or any(type(b) is not int for b in batches)
                or len(set(batches)) != len(batches) or len(set(jobs)) != len(jobs)):
            return unknown
        by_batch = defaultdict(list)
        for index, (item, entry) in enumerate(zip(files, entries)):
            if needs_receipt and index >= len(confirmed) and item["batch"] not in batches:
                return unknown
            by_batch[item["batch"]].append(entry["saved_fid"])
        for job, batch in zip(jobs, batches):
            if (batch not in by_batch
                    or _trial_job_status(adapter, job, by_batch[batch], drive=dest.drive) != 2):
                return unknown
    return {"state": "landed", "entries": entries}
