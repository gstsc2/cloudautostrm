"""Plan and reclaim registered CAS replicas. Preview and execution share one inventory and policy."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
import math
import time
from pathlib import Path
import threading

from sqlalchemy import and_, case, func, or_, select

from app.core.net_safety import scrub_sensitive_text
from app.core.settings import settings
from app.db.session import session_scope
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.dl2_strict_lease import Dl2StrictLease
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_replica import MediaReplica, compute_origin_path_hash, normalize_replica_rel_path as _path
from app.models.playback_record import PlaybackRecord
from app.models.routing_v2 import ReplicaOperationJob
from app.services import cas_asset_ops as ops, core_client, drive_trash, pro_engine_bridge
from app.services.cas_asset_ops import gc_int, gc_source_pair, gc_source_path, gc_source_timestamp as _ts
from app.services.delete_protection import find_protected_delete_conflicts
from app.services.dl302_settings import (
    extract_dl302_cache_base_paths, extract_dl302_strm_scan_base_paths, get_dl302_setting_readonly, load_dl302_config,
)
from app.services.drive_account_roles import extract_account_role_fields
from app.services.drive_accounts import extract_capacity_metrics, resolve_drive_account_profile
from app.services.system_config_store import read_config_raw, write_config_raw

_CONFIG = "cas_replica_gc_config"
_HISTORY = "cas_replica_gc_history_v1"
_RUN_LOCK = threading.Lock()
_CONFIG_LOCK = threading.Lock()
_WATERMARK_LOCK = threading.Lock()
_WATERMARK_LAST: dict[int, float] = {}
_DEFAULTS = dict(enabled=False, schedule_interval_hours=6, cold_unplayed_days=30, max_cas_space_gb=0,
                 max_drive_usage_pct=0, protect_recent_play_hours=6, protect_hot_play_7d_min_count=3,
                 per_account_policies={})
_COUNTERS = ("candidate_count", "reclaimable_bytes", "deleted_count", "freed_bytes", "dormant_count",
             "failed_count", "skipped_protected", "skipped_hot", "blocked_unsafe_drives",
             "skipped_unresurrectable", "skipped_unmanaged", "skipped_disabled", "skipped_lease")


def _integer(value, low, high, key):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{key} 必须为 {low} 至 {high} 之间的整数")
    return value


def _policy(raw):
    if not isinstance(raw, dict):
        raise ValueError("策略必须为对象")
    out = dict(raw)
    if not isinstance(out.get("enabled", True), bool):
        raise ValueError("enabled 必须为布尔值")
    for key, lo, hi in (("schedule_interval_hours", 1, 168), ("cold_unplayed_days", 0, 3650),
                        ("protect_hot_play_7d_min_count", 1, 1000000), ("max_drive_usage_pct", 0, 98),
                        ("protect_recent_play_hours", 0, 87600)):
        if key in out:
            _integer(out[key], lo, hi, key)
    if "protect_recent_play_hours" in out:
        out["protect_recent_play_hours"] = max(6, out["protect_recent_play_hours"])
    if 0 < out.get("max_drive_usage_pct", 0) < 50:
        raise ValueError("网盘水位应为 0 或 50 至 98")
    cap = out.get("max_cas_space_gb", 0)
    if type(cap) not in (int, float) or not 0 <= cap <= 2**40 or not math.isfinite(cap):
        raise ValueError("容量上限无效")
    return out


def _config(raw):
    cfg = {**_DEFAULTS, **_policy({} if raw is None else raw)}
    policies = cfg["per_account_policies"]
    if not isinstance(policies, dict) or any(str(gc_int(k)) != k or not gc_int(k) for k in policies):
        raise ValueError("目标账号编号无效")
    cfg["per_account_policies"] = {k: _policy(v) for k, v in policies.items()}
    return cfg


def get_cas_replica_gc_config(*, session_bind=None):
    with session_scope(bind=session_bind, auto_commit=False) as db:
        return _config(read_config_raw(db, _CONFIG, strict=True))


def save_cas_replica_gc_config(payload: dict, *, session_bind=None):
    with _CONFIG_LOCK, session_scope(bind=session_bind) as db:
        current = _config(read_config_raw(db, _CONFIG, strict=True))
        updated = _config({**current, **payload})
        for key, policy in updated["per_account_policies"].items():
            updated["per_account_policies"][key] = {**current["per_account_policies"].get(key, {}), **policy}
        write_config_raw(db, _CONFIG, updated)
    return updated


def _history_item(row):
    return {**{k: gc_int(row.get(k)) for k in _COUNTERS},
            "ts": str(row.get("ts") or "")[:40], "trigger": str(row.get("trigger") or "")[:30],
            "dry_run": row.get("dry_run") is not False, "ok": row.get("ok") is True,
            "by_account": [{k: gc_int(a.get(k)) for k in ("account_id", "candidate_count", "reclaimable_bytes",
                                                          "deleted_count", "freed_bytes", "used", "total")}
                           for a in (row.get("by_account") if isinstance(row.get("by_account"), list) else [])
                           if isinstance(a, dict)]}


def _ledger(db):
    raw = read_config_raw(db, _HISTORY)
    if not isinstance(raw, dict):
        raw = {}
    rows = raw.get("runs")
    return {"last_scheduled": str(raw.get("last_scheduled") or "")[:40],
            "runs": [_history_item(r) for r in rows[:80] if isinstance(r, dict)] if isinstance(rows, list) else []}


def get_cas_replica_gc_history(*, limit=20, session_bind=None):
    with session_scope(bind=session_bind, auto_commit=False) as db:
        rows = _ledger(db)["runs"]
    return {"items": rows[:max(1, min(80, gc_int(limit)))], "total": len(rows)}


def _record(result, bind):
    with session_scope(bind=bind) as db:
        ledger = _ledger(db)
        ledger["runs"] = [_history_item(result), *ledger["runs"][:79]]
        if result["trigger"] == "scheduled" and not result["dry_run"]:
            ledger["last_scheduled"] = result["ts"]
        write_config_raw(db, _HISTORY, ledger)


def _node(acc, cfg, rapid, override):
    role = extract_account_role_fields(AdapterRegistry.parse_config_json(acc.drive_type, acc.config_json, acc.cookie))
    can_trash, reason, _ = drive_trash.get_drive_safe_trash_capability(acc.drive_type)
    safe = can_trash and acc.drive_type not in ops._BLOCKED_REMOTE_DELETE_DRIVES
    used, total, ratio = extract_capacity_metrics(resolve_drive_account_profile(acc))
    policy = {k: cfg[k] for k in _DEFAULTS if k not in {"schedule_interval_hours", "per_account_policies"}}
    policy.update({"enabled": True, **cfg["per_account_policies"].get(str(acc.id), {})})
    if override is not None:
        policy["cold_unplayed_days"] = override
    return dict(account_id=acc.id, account_name=acc.name, drive_type=acc.drive_type, enabled=acc.enabled,
                account_role=role["account_role"], supports_rapid_upload=acc.drive_type in rapid,
                safe_trash_supported=safe, blocked_delete_reason="" if safe else reason,
                cas_replica_count=0, cas_bytes=0, legacy_casx_count=0, legacy_casx_bytes=0,
                drive_used_bytes=used, drive_total_bytes=total, drive_usage_pct=round(100*ratio, 2) if ratio is not None else None,
                cold_reclaimable_count=0, cold_reclaimable_bytes=0, effective_gc_policy=policy), role


@dataclass
class _Registration:
    row: MediaReplica
    last: float
    titles: set = field(default_factory=set)
    manifests: set = field(default_factory=set)
    unsafe: bool = False
    pin: float = 0


@dataclass
class _Inventory:
    root: str
    nodes: dict
    playable: set
    bases: dict
    last_play_id: int = 0
    replicas: dict = field(default_factory=dict)
    origins: set = field(default_factory=set)
    manifests: dict = field(default_factory=dict)
    skipped: Counter = field(default_factory=Counter)
    summary: Counter = field(default_factory=Counter)


def _pending_release(account, runs):
    """Do not repeatedly evict against a stale drive capacity sample."""
    total = 0
    for run in runs:
        if run["dry_run"]:
            continue
        for row in run["by_account"]:
            if row["account_id"] != account["account_id"]:
                continue
            if (row["used"], row["total"]) != (account["drive_used_bytes"], account["drive_total_bytes"]):
                return total
            total += row["freed_bytes"]
    return total


def _snapshot(bind, cfg, override):
    rapid = core_client.cas_rapid_drive_types()
    with session_scope(bind=bind, auto_commit=False) as db:
        dl = load_dl302_config(get_dl302_setting_readonly(db))
        inv = _Inventory(str(dl.get("cas_root_dir") or "/cas").strip() or "/cas", {}, set(), {})
        runs = _ledger(db)["runs"]
        for acc in db.scalars(select(DriveAccount).order_by(DriveAccount.id)):
            inv.nodes[acc.id], role = _node(acc, cfg, rapid, override)
            inv.nodes[acc.id]["pending_release_bytes"] = _pending_release(inv.nodes[acc.id], runs)
            inv.bases[acc.id] = {_path(b) for b in (*extract_dl302_cache_base_paths(acc),
                                                   *extract_dl302_strm_scan_base_paths(acc)) if _path(b)}
            policy = role["master_playback_policy_explicit"] or dl.get("dl2_default_master_policy")
            if acc.enabled and not (role["account_role"] == "master" and policy == "master_storage_only"):
                inv.playable.add(acc.id)
        for r in db.scalars(select(MediaReplica).where(MediaReplica.state == "active").execution_options(yield_per=500)):
            pair = r.replica_account_id, r.replica_fid
            inv.origins.add((r.origin_account_id, "path", _path(r.origin_rel_path).casefold()))
            if r.source_fid:
                inv.origins.add((r.origin_account_id, "fid", r.source_fid))
            if not ops._is_remote_path_within_cas_root(r.replica_path, inv.root):
                inv.skipped["skipped_unmanaged"] += 1
                inv.origins.add((pair[0], "fid", pair[1]))
                continue
            if pair in inv.replicas:
                inv.replicas[pair].unsafe = True
                continue
            inv.replicas[pair] = _Registration(r, max(_ts(r.created_at), _ts(r.last_accessed_at)),
                                               pin=_ts(r.pinned_until))
    return inv


def _index_manifest(inv, path, data):
    srcs = [s for s in data["sources"] if isinstance(s, dict)]
    excluded = {gc_int(i) for i in (data.get("excluded_account_ids") or [])}
    live = {gc_source_pair(s) for s in srcs if ops.gc_source_live(s, inv.playable - excluded)}
    inv.summary["total_manifests"] += 1
    if len(live) > 1:
        inv.summary["active_multi_source_count"] += 1
    elif live:
        inv.summary["single_source_count"] += 1
    elif ops.is_dormant_manifest(data):
        inv.summary["dormant_resurrectable_count"] += 1
    valid = ops.has_gc_fingerprint(data)
    hashes = data.get("hashes") if isinstance(data.get("hashes"), dict) else {}
    origin = next((s for s in srcs if s.get("role") == "origin"), {})
    oid = gc_int(data.get("origin_account_id") or origin.get("account_id"))
    rel = _path(data.get("rel_path") or path.name[:-4])
    orig_path = _path(data.get("origin_rel_path") or gc_source_path(origin) or rel)
    inv.origins.add((oid, "path", orig_path.casefold()))
    for src in srcs:
        pair = aid, fid = gc_source_pair(src)
        remote = gc_source_path(src)
        role = str(src.get("role") or "").strip().lower()
        if role in ("origin", "source", "original", "master", "primary"):
            inv.origins.update(((aid, "fid", fid), (aid, "path", _path(remote).casefold())))
            continue
        if not aid or not fid:
            continue
        registered = role in {"rapid_replica", "cas_backup", "legacy_casx_converted"} or src.get("rapid_uploaded") is True
        item = inv.replicas.get(pair)
        if not item and not registered and not valid:
            continue
        if not ops._is_remote_path_within_cas_root(remote, inv.root):
            if item and remote:
                item.unsafe = True
            if not item:
                inv.skipped["skipped_unmanaged"] += 1
                continue
        node = inv.nodes.get(aid, {})
        drive = src.get("drive_type") or node.get("drive_type")
        if item is None:
            r = MediaReplica(id=0, replica_account_id=aid, replica_drive_type=drive, replica_fid=fid,
                             replica_path=remote, origin_account_id=oid, origin_rel_path=orig_path,
                             file_size=gc_int(data.get("size") or hashes.get("size")), state="active")
            stamp = _ts(data.get("created_at")) or _ts(data.get("updated_at")) or path.stat().st_mtime
            item = inv.replicas[pair] = _Registration(r, stamp)
        size = gc_int(data.get("size") or hashes.get("size"))
        if (src.get("reused") is True or (remote and _path(remote) != _path(item.row.replica_path))
                or drive != item.row.replica_drive_type
                or (size and size != item.row.file_size)):
            item.unsafe = True
        item.last = max(item.last, _ts(src.get("last_accessed_at")), _ts(src.get("created_at")),
                        _ts(src.get("materialized_at")), _ts(data.get("last_played_at")), _ts(data.get("last_accessed_at")))
        item.pin = max(item.pin, _ts(src.get("lease_until")))
        item.titles.update((rel, orig_path))
        item.manifests.add(path)
        inv.manifests[path] = (valid, live, path.stat().st_mtime_ns)


def _aliases(inv, item):
    r = item.row
    paths = {p for p in (*item.titles, _path(r.origin_rel_path), _path(r.replica_path)) if p}
    for base in inv.bases.get(r.origin_account_id, ()):
        paths.update(p.removeprefix(base + "/") if p.startswith(base + "/") else base + "/" + p
                     for p in tuple(paths) if p == _path(r.origin_rel_path) or p in item.titles)
    paths.update(p + ".cas" for p in tuple(paths))
    paths.update(p.relative_to(Path(settings.resolved_app_data_dir).resolve() / "cas_store").as_posix()
                 for p in item.manifests)
    return paths


def _activity(db, now):
    heat = defaultdict(int)
    last = defaultdict(float)
    play = PlaybackRecord
    stmt = select(play.file_path, func.max(play.created_at),
                  func.sum(case((play.created_at >= now - timedelta(days=7), 1), else_=0))).where(
        play.status_code.between(200, 399), play.resolve_ok.is_not(False), play.file_path.is_not(None)
    ).group_by(play.file_path)
    for path, stamp, count in db.execute(stmt.execution_options(yield_per=500)):
        key = _path(path).removeprefix("dl2/cas/")
        heat[key] += count
        last[key] = max(last[key], _ts(stamp))
    return last, heat


def _leases(db, now):
    lease = Dl2StrictLease
    pairs = set(db.execute(select(lease.account_id, lease.path_hash).where(or_(
        lease.replica_protect_until > now,
        and_(lease.state.in_(("active", "reserved")), lease.lease_hold_until > now)))))
    job = ReplicaOperationJob
    jobs = set(db.execute(select(job.source_account_id, job.source_fid).where(job.lease_until > now)))
    return pairs, jobs


def _leased(leases, item, paths, now):
    pairs, jobs = leases
    r = item.row
    aid = r.replica_account_id
    if item.pin > now.timestamp() or (aid, r.replica_fid) in jobs or (r.origin_account_id, r.source_fid) in jobs:
        return True
    if not pairs:
        return False
    hashes = {compute_origin_path_hash(p) for p in paths} | {r.origin_path_hash or ""}
    return any((a, h) in pairs or (a, h[:32]) in pairs or (a, "") in pairs
               for a in (aid, r.origin_account_id) for h in hashes)


def _db_only_has_origin(db, r):
    cache = DriveAccountLsdirCache
    if not r.origin_account_id or not r.origin_rel_path:
        return False
    stmt = select(cache.id).where(cache.account_id == r.origin_account_id,
                                 cache.full_path == "/" + _path(r.origin_rel_path), cache.is_dir.is_(False))
    if r.source_fid:
        stmt = stmt.where(cache.fid == r.source_fid)
    return db.scalar(stmt.limit(1)) is not None


def _unsafe(inv, item, node):
    r = item.row
    aid, fid = r.replica_account_id, r.replica_fid
    remote = _path(r.replica_path)
    return (item.unsafe or not node or node["drive_type"] != r.replica_drive_type
            or (r.id or 0) <= 0 or r.replica_role != "cas_backup"
            or r.materialized_via in ("family_cloud", "manual_mirror")
            or (aid, "fid", fid) in inv.origins or (aid, "path", remote.casefold()) in inv.origins
            or remote.lower().endswith(".cas") or fid in ("0", "root", "/")
            or not ops._is_remote_path_within_cas_root(r.replica_path, inv.root))


def _collect_candidates(db, inv, now, targets):
    inv.last_play_id = db.scalar(select(func.max(PlaybackRecord.id))) or 0
    last, heat = _activity(db, now)
    leases = _leases(db, now)
    by_account = defaultdict(list)
    enabled = {k: n["enabled"] for k, n in inv.nodes.items()}
    for pair, item in inv.replicas.items():
        aid, fid = pair
        r = item.row
        node = inv.nodes.get(aid)
        if _unsafe(inv, item, node):
            inv.skipped["skipped_unmanaged"] += 1
            continue
        size = gc_int(r.file_size)
        node["cas_replica_count"] += 1
        node["cas_bytes"] += size
        if "_legacy_casx" in _path(r.replica_path).split("/"):
            node["legacy_casx_count"] += 1
            node["legacy_casx_bytes"] += size
        policy = node["effective_gc_policy"]
        if targets is not None and aid not in targets:
            continue
        if not size:
            inv.skipped["skipped_unresurrectable"] += 1
            continue
        if not policy["enabled"] or not node["enabled"]:
            inv.skipped["skipped_disabled"] += 1
            continue
        if not node["safe_trash_supported"]:
            inv.skipped["blocked_unsafe_drives"] += 1
            continue
        aliases = _aliases(inv, item)
        item.last = max(item.last, max((last.get(p, 0) for p in aliases), default=0))
        age = now.timestamp() - item.last
        if _leased(leases, item, aliases, now):
            inv.skipped["skipped_lease"] += 1
            continue
        if not item.last or age < 3600 * policy["protect_recent_play_hours"]:
            inv.skipped["skipped_protected"] += 1
            continue
        if (not item.manifests and (r.origin_account_id not in inv.playable or not _db_only_has_origin(db, r))):
            inv.skipped["skipped_unresurrectable"] += 1
            continue
        snap, _ = ops.evaluate_remote_replica_for_delete(r, eff_cas_root=inv.root, acc_enabled_map=enabled,
                                                         reason="lru", enforce_cas_root_block=True)
        if not snap:
            inv.skipped["skipped_unmanaged"] += 1
            continue
        hot = sum(heat.get(p, 0) for p in aliases) >= policy["protect_hot_play_7d_min_count"]
        days = policy["cold_unplayed_days"]
        if not hot and days and age >= days * 86400:
            snap["reason"] = "cold"
        snap.update(last_activity_at=datetime.fromtimestamp(item.last, timezone.utc).isoformat(), hot=hot)
        by_account[aid].append((hot, item.last, fid, snap))
    return by_account


def _budget(node):
    policy = node["effective_gc_policy"]
    cap = int(policy["max_cas_space_gb"] * 1024**3)
    quota = node["cas_bytes"] - cap * 9 // 10 if cap and node["cas_bytes"] > cap else 0
    hard = node["cas_bytes"] - cap if cap else 0
    pct = policy["max_drive_usage_pct"]
    total = node["drive_total_bytes"] or 0
    used = (node["drive_used_bytes"] or 0) - node["pending_release_bytes"]
    disk = max(0, used - total * pct // 100) if pct and total > 0 else 0
    return max(quota, disk), max(hard, disk)


def _select(inv, grouped, limit):
    chosen = {}
    for aid in sorted(grouped):
        node = inv.nodes[aid]
        needed, hard = _budget(node)
        freed = 0
        for hot, _, fid, snap in sorted(grouped[aid]):
            if len(chosen) >= limit:
                return chosen
            if hot and freed >= hard:
                inv.skipped["skipped_hot"] += 1
                continue
            if snap["reason"] != "cold" and (freed >= needed or not snap["file_size"]):
                continue
            pair = aid, fid
            refs = inv.replicas[pair].manifests
            if any(not (live - chosen.keys() - {pair})
                   for _, live, _ in (inv.manifests[path] for path in refs)):
                inv.skipped["skipped_unresurrectable"] += 1
                continue
            chosen[pair] = snap
            freed += snap["file_size"]
            if snap["reason"] == "cold":
                node["cold_reclaimable_count"] += 1
                node["cold_reclaimable_bytes"] += snap["file_size"]
    return chosen


def _plan(bind, cfg, now, targets=None, override=None, limit=math.inf):
    inv = _snapshot(bind, cfg, override)
    for path in ops.gc_manifest_paths(Path(settings.resolved_app_data_dir) / "cas_store"):
        data = ops.read_gc_manifest(path)
        if data:
            _index_manifest(inv, path, data)
    with session_scope(bind=bind, auto_commit=False) as db:
        grouped = _collect_candidates(db, inv, now, targets)
        for aid, entries in grouped.items():
            conflicts = find_protected_delete_conflicts(db, account_id=aid, paths=[e[-1]["replica_path"] for e in entries])
            blocked = {_path(c["path"]) for c in conflicts}
            cached = DriveAccountLsdirCache
            mismatches = set()
            for start in range(0, len(entries), 400):
                fids = [e[2] for e in entries[start:start+400]]
                for fid, path, folder in db.execute(select(cached.fid, cached.full_path, cached.is_dir).where(
                        cached.account_id == aid, cached.fid.in_(fids))):
                    if folder or (aid, fid) not in inv.replicas or _path(path) != _path(inv.replicas[aid, fid].row.replica_path):
                        mismatches.add(fid)
            grouped[aid] = [e for e in entries if e[2] not in mismatches and _path(e[-1]["replica_path"]) not in blocked]
            inv.skipped["skipped_unmanaged"] += len(entries) - len(grouped[aid])
    return inv, _select(inv, grouped, limit)


def get_cas_topology(*, session_bind=None):
    cfg = get_cas_replica_gc_config(session_bind=session_bind)
    inv, _ = _plan(session_bind, cfg, datetime.now(timezone.utc))
    nodes = list(inv.nodes.values())
    summary = {k: inv.summary[k] for k in ("total_manifests", "active_multi_source_count", "single_source_count",
                                          "dormant_resurrectable_count")}
    for key, field_name in (("total_managed_replicas", "cas_replica_count"), ("total_managed_bytes", "cas_bytes"),
                            ("legacy_casx_replicas", "legacy_casx_count"), ("legacy_casx_bytes", "legacy_casx_bytes")):
        summary[key] = sum(n[field_name] for n in nodes)
    return {"summary": summary, "nodes": nodes}


def _claim(inv, snap, bind, now):
    """Recheck identity and pins, then fence concurrent playback pins before the remote call."""
    from sqlalchemy import update

    aid, fid = snap["replica_account_id"], snap["replica_fid"]
    item = inv.replicas[aid, fid]
    if snap["replica_id"] != item.row.id or _unsafe(inv, item, inv.nodes.get(aid)):
        return False
    for path in item.manifests:
        if path.is_symlink() or path.stat().st_mtime_ns != inv.manifests[path][2]:
            return False
    with session_scope(bind=bind) as db:
        account = db.get(DriveAccount, aid)
        if not account or not account.enabled or account.drive_type != snap["replica_drive_type"]:
            return False
        root = load_dl302_config(get_dl302_setting_readonly(db)).get("cas_root_dir") or "/cas"
        if root != inv.root or not ops._is_remote_path_within_cas_root(snap["replica_path"], root):
            return False
        aliases = _aliases(inv, item)
        if _leased(_leases(db, now), item, aliases, now):
            return False
        recent = select(PlaybackRecord.file_path).where(PlaybackRecord.id > inv.last_play_id,
            PlaybackRecord.status_code.between(200, 399), PlaybackRecord.resolve_ok.is_not(False))
        if any(_path(p).removeprefix("dl2/cas/") in aliases for p in db.scalars(recent)):
            return False
        cache = DriveAccountLsdirCache
        for path, folder in db.execute(select(cache.full_path, cache.is_dir).where(
                cache.account_id == aid, cache.fid == fid)):
            if folder or _path(path) != _path(snap["replica_path"]):
                return False
        if not item.manifests and not _db_only_has_origin(db, item.row):
            return False
        rep = MediaReplica
        changed = db.execute(update(rep).where(
            rep.id == snap["replica_id"], rep.state == "active", rep.replica_role == "cas_backup",
            rep.replica_account_id == aid, rep.replica_fid == fid,
            rep.replica_path == snap["replica_path"], rep.last_accessed_at <= item.row.last_accessed_at,
            rep.file_size == item.row.file_size, rep.content_hash == item.row.content_hash,
            rep.source_fid == item.row.source_fid, rep.source_version == item.row.source_version,
            rep.origin_account_id == item.row.origin_account_id, rep.origin_rel_path == item.row.origin_rel_path,
            rep.materialized_via == item.row.materialized_via, rep.replica_drive_type == item.row.replica_drive_type,
            or_(rep.pinned_until.is_(None), rep.pinned_until <= now),
        ).values(state="evicting"))
        return changed.rowcount == 1


def _execute(inv, plan, result, bind, now):
    from sqlalchemy import update

    core_client.require_inprocess("CAS 副本回收")
    done = []
    claimed = set()

    def revalidate(snap):
        if not _claim(inv, snap, bind, now):
            return False
        claimed.add(snap["replica_id"])
        return True

    def completed(snap):
        claimed.discard(snap["replica_id"])
        done.append((snap["replica_account_id"], snap["replica_fid"]))

    try:
        _, _, errors, _ = ops.execute_safe_remote_cas_deletes(
            None, list(plan.values()), trigger="cas_replica_gc", reason="CAS 副本按策略回收", eff_cas_root=inv.root,
            session_bind=bind, scrub_err=lambda e, **kw: scrub_sensitive_text(str(e), **kw),
            evict_account_path=None, on_remote_deleted=completed, revalidate=revalidate)
        result["errors"] = errors
        result["failed_count"] = len(errors)
    finally:
        if claimed:
            with session_scope(bind=bind) as db:
                db.execute(update(MediaReplica).where(MediaReplica.id.in_(claimed),
                           MediaReplica.replica_role == "cas_backup", MediaReplica.state == "evicting").values(state="active"))
    paths = defaultdict(list)
    files = set()
    for pair in done:
        paths[pair[0]].append(plan[pair]["replica_path"])
        files.update(inv.replicas[pair].manifests)
    if done:
        state = core_client.evict_gc_reclaimed_sources_to_dormant(
            done, session_bind=bind, cas_root_dir=inv.root, paths_by_account=paths, manifest_paths=files,
            playable_ids=inv.playable)
        result["dormant_count"] = state["dormant_count"]
        result["failed_count"] += state["failed_count"]
    return set(done)


def notify_space_high(account_ids):
    from app.services import workflow_engine

    if not account_ids:
        return
    try:
        if not workflow_engine.is_event_subscribed("replica_space_high") or workflow_engine.in_workflow():
            return
        with _WATERMARK_LOCK:
            stamp = time.monotonic()
            for aid in list(_WATERMARK_LAST):
                if stamp - _WATERMARK_LAST[aid] >= 1800:
                    del _WATERMARK_LAST[aid]
            fresh = set(account_ids) - _WATERMARK_LAST.keys()
            _WATERMARK_LAST.update(dict.fromkeys(fresh, stamp))
        if fresh:
            workflow_engine.dispatch_workflow_event("replica_space_high", {"issues_count": len(fresh)})
    except Exception as exc:
        logging.getLogger(__name__).warning("副本水位联动失败：%s", type(exc).__name__)


def _run(bind, cfg, now, targets, override, limit, dry_run, trigger):
    inv, plan = _plan(bind, cfg, now, targets, override, limit)
    result = {k: inv.skipped[k] for k in _COUNTERS}
    result.update(ts=now.isoformat(), dry_run=dry_run, trigger=trigger, items=[], errors=[])
    accounts = {}
    done = set() if dry_run or not plan else _execute(inv, plan, result, bind, now)
    for pair, snap in plan.items():
        row = accounts.setdefault(pair[0], dict(account_id=pair[0], candidate_count=0, reclaimable_bytes=0,
                                                deleted_count=0, freed_bytes=0,
                                                used=inv.nodes[pair[0]]["drive_used_bytes"],
                                                total=inv.nodes[pair[0]]["drive_total_bytes"]))
        row["candidate_count"] += 1
        row["reclaimable_bytes"] += snap["file_size"]
        row["deleted_count"] += int(pair in done)
        row["freed_bytes"] += snap["file_size"] if pair in done else 0
        result["items"].append(dict(snap, deleted=pair in done))
    result["by_account"] = list(accounts.values())
    for name in ("candidate_count", "reclaimable_bytes", "deleted_count", "freed_bytes"):
        result[name] = sum(a[name] for a in accounts.values())
    result["ok"] = not result["failed_count"]
    if dry_run:
        return result, set()
    _record(result, bind)
    high = {aid for aid, node in inv.nodes.items()
            if (targets is None or aid in targets) and node["enabled"]
            and node["effective_gc_policy"]["enabled"] and _budget(node)[0] > 0}
    return result, high


def run_cas_replica_gc(*, dry_run=True, target_account_ids=None, override_cold_days=None, limit=500,
                       trigger="manual", session_bind=None, now_utc=None, override_max_space_gb=None):
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run 必须为布尔值")
    _integer(limit, 1, 5000, "limit")
    if override_cold_days is not None:
        _integer(override_cold_days, 0, 3650, "override_cold_days")
    targets = None
    if target_account_ids is not None:
        if not isinstance(target_account_ids, list) or not target_account_ids:
            raise ValueError("请选择目标账号")
        targets = {_integer(v, 1, 2**63-1, "target_account_ids") for v in target_account_ids}
    cap = None
    if override_max_space_gb is not None:
        cap = _integer(override_max_space_gb, 0, 100000, "override_max_space_gb")
    if trigger in {"scheduled", "workflow", "ai_agent"} and not pro_engine_bridge.is_pro_active():
        return {
            "ok": True, "skipped": True, "reason": "pro_required",
            "message": "CAS 冷门副本自动回收属于 Pro 进阶能力，当前版本已跳过",
        }
    with _RUN_LOCK:
        cfg = get_cas_replica_gc_config(session_bind=session_bind)
        if cap is not None:
            cfg["max_cas_space_gb"] = cap
            for policy in cfg["per_account_policies"].values():
                policy["max_cas_space_gb"] = cap
        now = now_utc or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        if trigger == "scheduled":
            if not cfg["enabled"]:
                return {"skipped": True, "reason": "disabled"}
            with session_scope(bind=session_bind, auto_commit=False) as db:
                previous = _ts(_ledger(db)["last_scheduled"])
            if now.timestamp() - previous < cfg["schedule_interval_hours"] * 3600:
                return {"skipped": True, "reason": "not_due"}
        try:
            result, high = _run(session_bind, cfg, now, targets, override_cold_days, limit, dry_run, trigger)
        except Exception:
            if not dry_run:
                _record(dict(ts=now.isoformat(), trigger=trigger, dry_run=False, ok=False, failed_count=1), session_bind)
            raise
    if not dry_run and trigger != "workflow":
        notify_space_high(high)
    return result
