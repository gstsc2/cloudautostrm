"""Policy management, storage evidence and playback telemetry."""
from collections import Counter
from ipaddress import ip_network
from threading import Lock
from time import monotonic
from weakref import WeakKeyDictionary

from sqlalchemy import func, select

from app.core.errors import bad_request
from app.db.session import sqlite_session_holds_write_lock
from app.models import DriveAccount, MediaReplica, PlaybackRecord
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as File
from . import policy_store
from .proxy_detection import detect_proxy


_OUTCOME_CACHE = WeakKeyDictionary()
_OUTCOME_LOCK = Lock()


def outcome_metrics(db):
    from app.services import pro_engine_bridge

    stats = getattr(pro_engine_bridge.module("pan123"), "get_pan123_probe_stats", None)
    probes = stats()["inconclusive_total"] if stats else 0
    rec = PlaybackRecord
    # Separate scalar subqueries let SQLite use its fast count and max paths.
    key = db.execute(select(
        select(func.max(rec.id)).scalar_subquery(),
        select(func.count()).select_from(rec).scalar_subquery(),
    )).one()
    bind = db.get_bind()
    if sqlite_session_holds_write_lock(db):
        # Do not publish uncommitted writes to other readers.
        bind = db.get_transaction()
    with _OUTCOME_LOCK:
        hit = _OUTCOME_CACHE.get(bind)
        if hit and hit[0] == key and hit[1] > monotonic():
            return dict(hit[2], pan123_inconclusive_probes=probes)

    records = db.execute(select(
        rec.method, rec.file_path, rec.route, rec.client_ip, rec.created_at, rec.seed_source_drive,
        rec.status_code, rec.resolve_reason, rec.resolve_ok, rec.stream_ms, rec.error_stage, rec.error_reason,
    ).order_by(rec.id.desc()).limit(10000))
    metrics = _count_outcomes(records)
    with _OUTCOME_LOCK:
        _OUTCOME_CACHE[bind] = (key, monotonic() + 15, metrics)
    return dict(metrics, pan123_inconclusive_probes=probes)


def _count_outcomes(records):
    counts = Counter()
    from .outcome_sessions import sessions
    for record in sessions(records):
        code = int(record.status_code or 0)
        stream_ms = int(record.stream_ms or 0)
        reason = record.resolve_reason or ""
        counts["total"] += 1
        counts["delivered"] += int(code in (302, 307) or reason in ("link_resolved", "redirect_issued", "playback_confirmed")
                                    or (code in (200, 206) and stream_ms > 0))
        confirmed = bool((reason == "playback_confirmed" and 200 <= code < 300) or (reason not in (
            "redirect_issued", "upstream_error", "client_aborted", "playback_failed", "playback_unknown",
            "admission_denied")
            and bool(record.resolve_ok) and stream_ms > 0 and 200 <= code < 300))
        counts["confirmed"] += int(confirmed)
        counts["feedback"] += int(confirmed or reason in ("playback_failed", "client_aborted"))
        counts["unknown"] += int(not confirmed and (reason in ("redirect_issued", "playback_unknown") or code in (302, 307)))
        counts["policy"] += int(reason == "admission_denied")
        counts["upstream"] += int(reason == "upstream_error" or record.error_stage == "upstream")
        counts["timeout"] += int(code in (408, 504) or "timeout" in str(record.error_reason or "").lower())
    metrics = {name + "_rate": counts[key] / counts["total"] if counts["total"] else None
            for name, key in (("link_delivery", "delivered"), ("confirmed_playback", "confirmed"),
                              ("feedback_coverage", "feedback"), ("unknown", "unknown"),
                              ("policy_reject", "policy"), ("upstream_error", "upstream"), ("timeout", "timeout"))}
    return metrics


def state_fields(db, request=None):
    from app.services.playback_records import playback_request_window

    row = policy_store.ensure_policy_v2_initialized(db)
    saved = policy_store.policy_for_row(db, row)
    snap = policy_store.snapshot_fields(db, include_replica_summary=True)
    compiled = snap["policy_v2"]
    from app.services.core_client import get_core_mode
    return dict(core_mode=get_core_mode(), policy_v2=saved.model_dump(mode="json"), compiled_policy=compiled,
        saved_revision=row.revision, applied_go_revision=row.applied_go_revision,
        **policy_store.sync_fields(db, row, snap["effective_policy_digest"]), readiness_summary={
            "ready_replicas": snap["replica_summary"]["ready_replicas"], "warnings": compiled["warnings"]},
        playback_requests_24h=db.scalar(select(func.count()).select_from(PlaybackRecord).where(
            PlaybackRecord.created_at.between(*playback_request_window(24)))),
        outcome_metrics=outcome_metrics(db), provider_capabilities=snap["provider_capabilities"],
        proxy_detection=detect_proxy(request, saved.deployment.trusted_proxy_cidrs, db=db))


_PERSONAL_NAS_DEFAULT_PROXY_DRIVES = ("quark", "uc", "guangya", "xunlei", "baidu")


def _normalize_cidr_list(raw_list: list[str], *, label: str) -> list[str]:
    normalized: list[str] = []
    for raw in raw_list:
        if not isinstance(raw, str):
            raise bad_request("VALIDATION_ERROR", f"{label}格式无效：{raw}")
        item = raw.strip()
        if not item:
            continue
        try:
            net = ip_network(item, strict=False)
        except ValueError as exc:
            raise bad_request("VALIDATION_ERROR", f"{label}格式无效：{item}") from exc
        if net.prefixlen == 0:
            raise bad_request("VALIDATION_ERROR", f"禁止填写全网段通配{label}：{item}")
        normalized.append(str(net))
    return list(dict.fromkeys(normalized))


def get_basic_deployment_state(db, request=None) -> dict:
    """个人标准版与 Pro 共用的基础播放环境状态（仅含部署模式、基础中转与可信反代，不含多账号拓扑）。"""
    row = policy_store.ensure_policy_v2_initialized(db)
    saved = policy_store.policy_for_row(db, row)
    dep = saved.deployment
    snap = policy_store.snapshot_fields(db)
    return {
        "environment": dep.environment,
        "verified_home_egress": bool(dep.verified_home_egress),
        "lan_bandwidth_exempt": bool(dep.proxy.lan_bandwidth_exempt),
        "lan_exempt_cidrs": list(dep.lan_exempt_cidrs),
        "trusted_proxy_cidrs": list(dep.trusted_proxy_cidrs),
        "proxy": dep.proxy.model_dump(mode="json"),
        "saved_revision": int(row.revision),
        "applied_go_revision": int(row.applied_go_revision),
        **policy_store.sync_fields(db, row, snap["effective_policy_digest"]),
        "proxy_detection": detect_proxy(request, dep.trusted_proxy_cidrs, db=db),
    }


def save_basic_deployment_state(
    db,
    *,
    environment: str,
    verified_home_egress: bool | None = None,
    lan_bandwidth_exempt: bool | None = None,
    lan_exempt_cidrs: list[str] | None = None,
    trusted_proxy_cidrs: list[str] | None = None,
    proxy_enabled_drives: list[str] | None = None,
    proxy_max_streams: int | None = None,
    proxy_max_mbps: int | None = None,
    request=None,
) -> dict:
    """标准版个人 NAS / 小带宽 VPS 基础部署模式保存（不触碰多账号拓扑与分流规则，走同一份 policy_v2 真相源）。"""
    from app.core.routing_v2_contracts import Deployment, Proxy
    from app.services import core_client

    if lan_bandwidth_exempt is not None and not isinstance(lan_bandwidth_exempt, bool):
        raise bad_request("VALIDATION_ERROR", "局域网免限速开关必须为布尔值")
    if verified_home_egress is not None and not isinstance(verified_home_egress, bool):
        raise bad_request("VALIDATION_ERROR", "家庭出口校验开关必须为布尔值")
    if isinstance(proxy_max_streams, bool) or isinstance(proxy_max_mbps, bool):
        raise bad_request("VALIDATION_ERROR", "本机中转带宽与并发路数必须为整数")

    policy_store.lock_fleet_quota(db)
    row = policy_store.latest(db, lock=True) or policy_store.ensure_policy_v2_initialized(db)
    saved = policy_store.policy_for_row(db, row)
    cur_dep = saved.deployment
    env = str(environment or "").strip()
    if env not in ("home_nas", "cloud_vps", "cloud_vps_proxy"):
        raise bad_request("VALIDATION_ERROR", f"不支持的部署环境: {env}")

    cidrs = list(cur_dep.trusted_proxy_cidrs)
    if trusted_proxy_cidrs is not None:
        cidrs = _normalize_cidr_list(trusted_proxy_cidrs, label="可信反代地址")
    exempt_cidrs = list(cur_dep.lan_exempt_cidrs)
    if lan_exempt_cidrs is not None:
        exempt_cidrs = _normalize_cidr_list(lan_exempt_cidrs, label="家庭局域网网段")

    if env == "cloud_vps":
        next_proxy = Proxy(enabled_drives=[], max_streams=0, max_mbps=0, lan_bandwidth_exempt=False)
        next_home = False
    else:
        default_drives = list(_PERSONAL_NAS_DEFAULT_PROXY_DRIVES)
        if proxy_enabled_drives is not None:
            drives = list(dict.fromkeys(str(x).strip() for x in proxy_enabled_drives if str(x).strip()))
        elif cur_dep.environment == env or cur_dep.proxy.enabled_drives:
            # 保留用户已保存的中转盘列表（包括显式清空或纯边缘模式），绝不意外改写。
            drives = list(cur_dep.proxy.enabled_drives)
        else:
            drives = default_drives

        if not drives and proxy_max_streams is None and proxy_max_mbps is None:
            streams, mbps = 0, 0
        else:
            switching_from_pure_302 = cur_dep.environment == "cloud_vps"
            cur_streams = int(cur_dep.proxy.max_streams or 0)
            cur_mbps = int(cur_dep.proxy.max_mbps or 0)
            default_streams = (8 if env == "home_nas" else 4) if switching_from_pure_302 else cur_streams
            default_mbps = (300 if env == "home_nas" else 100) if switching_from_pure_302 else cur_mbps
            streams = int(proxy_max_streams) if proxy_max_streams is not None else default_streams
            mbps = int(proxy_max_mbps) if proxy_max_mbps is not None else default_mbps
        if (streams == 0) != (mbps == 0):
            raise bad_request("VALIDATION_ERROR", "开启本机中转时带宽与并发路数均须大于 0；本机不承担中转请将两项同时设为 0")
        if env == "home_nas":
            if lan_bandwidth_exempt is not None:
                next_lan_exempt = lan_bandwidth_exempt
            elif cur_dep.environment == "home_nas":
                next_lan_exempt = bool(cur_dep.proxy.lan_bandwidth_exempt)
            else:
                next_lan_exempt = True
            next_home = bool(cur_dep.verified_home_egress if verified_home_egress is None else verified_home_egress)
        else:
            next_lan_exempt = False
            next_home = False
        next_proxy = Proxy(
            enabled_drives=drives,
            max_streams=streams,
            max_mbps=mbps,
            lan_bandwidth_exempt=next_lan_exempt,
        )

    try:
        next_dep = Deployment(
            environment=env,
            expected_viewers=cur_dep.expected_viewers,
            trusted_proxy_cidrs=cidrs,
            lan_exempt_cidrs=exempt_cidrs,
            verified_home_egress=next_home,
            proxy=next_proxy,
        )
        updated = saved.model_copy(update={"deployment": next_dep})
        validate_final(db, updated, previous=saved)
        policy_store.save_policy_v2(db, updated, expected_revision=row.revision)
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", str(exc)) from exc
    db.commit()
    core_client.invalidate_local_routing_policy_cache()
    core_client.push_runtime_snapshot_best_effort(db=db)
    core_client.schedule_edge_invalidation(event="policy_changed", clear_all=False)
    return get_basic_deployment_state(db, request=request)


def _sync_always_proxy_to_accounts(db, policy):
    import json
    from app.services.routing_orchestration import _load_raw_account_config_dict

    for node in policy.account_topology:
        acc = db.get(DriveAccount, node.account_id)
        if acc is None or acc.drive_type != node.drive_type:
            continue
        cfg = _load_raw_account_config_dict(acc)
        cur = cfg.get("always_proxy") is True
        want = bool(node.always_proxy)
        if cur != want:
            if want:
                cfg["always_proxy"] = True
            else:
                cfg.pop("always_proxy", None)
            acc.config_json = json.dumps(cfg, ensure_ascii=False)


def patch_policy(db, payload, request):
    from app.services import core_client, routing_orchestration
    try:
        row = lock_topology(db, payload.expected_routing_revision, payload.expected_revision, required=True)
        saved = policy_store.policy_for_row(db, row)
        validate_final(db, payload.policy_v2, previous=saved)
        _sync_always_proxy_to_accounts(db, payload.policy_v2)
        policy_store.save_policy_v2(db, payload.policy_v2, expected_revision=payload.expected_revision)
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", str(exc)) from exc
    db.commit()
    core_client.invalidate_local_routing_policy_cache()
    core_client.push_runtime_snapshot_best_effort(db=db)
    core_client.schedule_edge_invalidation(event="policy_changed", clear_all=False)
    return routing_orchestration.get_routing_workbench_state(db, request=request)


def lock_topology(db, legacy_revision, policy_revision, *, required=False):
    from app.core.errors import conflict
    from app.services.routing_orchestration import _assert_expected_revision
    from app.models import DL302Setting
    policy_store.lock_fleet_quota(db)
    current = policy_store.latest(db, lock=True) or policy_store.ensure_policy_v2_initialized(db)
    for model in (DriveAccount, DL302Setting):
        db.scalars(select(model).order_by(model.id).with_for_update().execution_options(populate_existing=True)).all()
    _assert_expected_revision(db, legacy_revision, require_revision=required or legacy_revision is not None)
    if (required or policy_revision is not None) and policy_revision != current.revision:
        raise conflict("ROUTING_REVISION_CONFLICT", "策略版本已变更，请刷新后再保存", detail={"field": "expected_policy_revision"})
    return current


def _has_cross_copy(db, source, targets):
    from sqlalchemy.orm import aliased
    from .content_equivalence import _targets
    from app.models.routing_v2 import ContentEquivalenceLink as Link
    if not targets:
        return False
    other = aliased(File)
    common_hash = select(other.id).where(other.account_id.in_(targets), other.is_dir.is_(False),
        other.content_hash == File.content_hash, other.size == File.size, other.updated_at_remote.is_not(None)).exists()
    linked = select(Link.id).where(Link.source_account_id == source, Link.source_fid == File.fid,
                                  Link.target_account_id.in_(targets)).exists()
    files = select(File).where(File.account_id == source, File.is_dir.is_(False), File.fid != "",
        File.updated_at_remote.is_not(None), ((func.length(File.content_hash) >= 64) & common_hash) | linked)
    return any(target.account_id in targets and target.fid and target.full_path
               for file in db.scalars(files) for target in _targets(db, file))


def has_player(db, snapshot, master):
    from app.core.routing_v2_contracts import is_existing_only
    from . import replica_state
    if not snapshot.effective_accounts[master.account_id].enabled:
        return False
    drive = snapshot.effective_drives[master.drive_type]
    if master.role == "storage" and master.cold_miss_master_temp_allow:
        return True
    for node in snapshot.account_topology:
        if not replica_state.player_for(snapshot, master.account_id, node.account_id):
            continue
        if not is_existing_only(node.offload_mode) and not is_existing_only(drive.seed_mode) and drive.seed_mode != "mirror_required":
            return True
        if next(replica_state.ready_replicas(db, snapshot, master.account_id, node.account_id), None):
            return True
    targets = {n.account_id for n in snapshot.account_topology if n.drive_type != master.drive_type
               and n.role not in {"storage", "cas_backup"} and snapshot.effective_accounts[n.account_id].enabled}
    return _has_cross_copy(db, master.account_id, targets)


def storage_readiness(db):
    snapshot = policy_store.compiled(db, policy_store.ensure_policy_v2_initialized(db))
    return {n.account_id: has_player(db, snapshot, n) for n in snapshot.account_topology
            if n.role in ("storage", "storage_and_playback")}


def _validation_snapshot(policy, accounts):
    from app.core.routing_identity import HARD_STATES
    from app.core.routing_v2_contracts import compile_routing_policy_v2
    # Historical rows contain only the three scalar fields. Their policy already
    # carries the physical bindings from before the account edit.
    if accounts and isinstance(accounts[0], DriveAccount):
        policy_store.bind_physical_accounts(policy, accounts)
        accounts = [(a.id, a.enabled, a.runtime_status) for a in accounts]
    return compile_routing_policy_v2(policy, account_auth={aid: enabled for aid, enabled, _ in accounts},
        runtime_state={aid: str(status or "").strip().lower() not in HARD_STATES for aid, _, status in accounts})


def _apply_promotion_defaults(db, policy, promoted_ids):
    """Check the new bindings with V2 overrides before inheriting a storage-only default."""
    import json
    from app.services.routing_orchestration import _load_raw_account_config_dict

    accounts = db.scalars(select(DriveAccount)).all()
    snapshot = _validation_snapshot(policy, accounts)
    for node in policy.account_topology:
        if node.account_id not in promoted_ids:
            continue
        mode = snapshot.effective_drives[node.drive_type].seed_mode
        if mode not in {"existing_only", "mirror_required"} and (
            node.master_playback_policy != "master_storage_only" or has_player(db, snapshot, node)
        ):
            continue
        acc = db.get(DriveAccount, node.account_id)
        cfg = _load_raw_account_config_dict(acc)
        cfg["master_playback_policy"] = node.master_playback_policy = "master_fallback_only"
        acc.config_json = json.dumps(cfg, ensure_ascii=False)
        node.role = "storage_and_playback"
        node.cold_miss_master_temp_allow = False


def _strict_master(node):
    return node.role == "storage" or (
        node.role == "storage_and_playback" and node.master_playback_policy == "master_storage_only")


def _unserved_masters(db, snapshot):
    for node in snapshot.account_topology:
        if _strict_master(node) and snapshot.effective_accounts[node.account_id].enabled:
            if not has_player(db, snapshot, node):
                yield node


def storage_outages(db, policy, accounts):
    """Only enabled, strict masters without playback qualify for the exemption."""
    if not any(_strict_master(n) for n in policy.account_topology):
        return set()
    snapshot = _validation_snapshot(policy, accounts)
    return {node.account_id for node in _unserved_masters(db, snapshot)}


def validate_final(db, policy, *, previous=None, previous_accounts=None, role_edit_ids=None):
    from app.services.playback_sync import validate_fleet_stream_cap_safe

    validate_identities(db, policy)
    proxy_edited = (
        previous is None
        or policy.deployment.proxy.max_streams != previous.deployment.proxy.max_streams
        or policy.deployment.proxy.max_mbps != previous.deployment.proxy.max_mbps
        or policy.deployment.environment != previous.deployment.environment
    )
    if proxy_edited:
        validate_fleet_stream_cap_safe(
            db,
            origin_proxy=policy.deployment.proxy,
            origin_env=policy.deployment.environment,
        )
    accounts = db.scalars(select(DriveAccount)).all()
    snapshot = _validation_snapshot(policy, accounts)
    # Deleting an account can erase file and replica evidence before commit.
    # Only reuse readiness recorded for this exact pre-edit account snapshot.
    prior_outages = None
    if previous_accounts is not None and previous_accounts is db.info.get("routing_before_accounts"):
        prior_outages = db.info.get("routing_before_outages")
    for node in _unserved_masters(db, snapshot):
        if previous is not None and node.account_id not in (role_edit_ids or ()):
            if prior_outages is None:
                prior_accounts = previous_accounts if previous_accounts is not None else accounts
                prior_outages = storage_outages(db, previous, prior_accounts)
            if node.account_id in prior_outages:
                continue
        acc = db.get(DriveAccount, node.account_id)
        message = f"主号「{acc.name or '未命名账号'}」缺少可用播放子号或已验证跨盘副本"
        if snapshot.effective_drives[node.drive_type].seed_mode in {"existing_only", "mirror_required"}:
            message += "。该网盘的子号只能播放已有副本。副本就绪前，请先将主号策略设为「子号优先、主号兜底」。"
        raise bad_request("ROUTING_MASTER_NO_FALLBACK", message)


def validate_identities(db, policy):
    import logging
    from app.core.errors import ApiError
    from app.services.routing_orchestration import _load_raw_account_config_dict
    seen = set()
    for node in policy.account_topology:
        acc = db.get(DriveAccount, node.account_id)
        if acc is None or acc.drive_type != node.drive_type:
            raise ValueError("unknown account or mismatched drive")
        try:
            cfg = _load_raw_account_config_dict(acc)
        except ApiError as exc:
            logging.getLogger(__name__).warning("Skipping unreadable account config during identity check account=%s code=%s", acc.id, exc.code)
            cfg = {}
        if node.drive_type == "115":
            from app.core.cloud115_identity import physical_115_fields
            fields = physical_115_fields(acc.cookie, cfg)
            node.uid, node.identity_key = fields["uid"], fields["identity_key"]
            continue  # 115 aliases share one physical budget in the compiler.
        identities = {str(cfg.get(k) or "") for k in ("uid", "user_id", "account_identity_key", "identity_key")}
        for identity in identities - {""}:
            key = (node.drive_type, identity)
            if key in seen:
                raise ValueError("duplicate physical identity")
            seen.add(key)


def distribution(db):
    files = dict(db.execute(select(File.account_id, func.count()).where(File.is_dir.is_(False)).group_by(File.account_id)).all())
    replicas = dict(db.execute(select(MediaReplica.replica_account_id, func.count())
        .where(MediaReplica.state == "active").group_by(MediaReplica.replica_account_id)).all())
    sources = dict(db.execute(select(MediaReplica.origin_account_id, func.count())
        .where(MediaReplica.state == "active").group_by(MediaReplica.origin_account_id)).all())
    return {aid: {"files": files.get(aid, 0), "replicas": replicas.get(aid, 0), "sources": sources.get(aid, 0)}
            for aid in set(files) | set(replicas) | set(sources)}


def config_diff(acc, before, after):
    return {"account_id": acc.id, "changes": {key: {"before": before.get(key), "after": value}
            for key, value in after.items() if before.get(key) != value},
            "cleared_fields": {key: before[key] for key in sorted(before.keys() - after.keys())}}


def legacy_nodes(db, *, migrate=False):
    from app.services.dl302_settings import get_dl302_setting_readonly, parse_dl302_config_kv
    from app.services.routing_orchestration import _extract_routing_policy_from_kv
    setting = get_dl302_setting_readonly(db)
    gp = _extract_routing_policy_from_kv(parse_dl302_config_kv(setting.config_kv if setting else ""))
    return policy_store.import_topology(db, gp, migrate=migrate)[0]


def merge_account_updates(db, policy, updates, before):
    fields = {
        "replica_cache_dir": "replica_cache_dir", "replica_quota_gb": "replica_limit_gib",
        "dl2_max_qps": "max_qps", "dl2_daily_redirect_limit": "daily_redirect_limit",
        "strict_lease_max_ips": "custom_max_egress", "ip_switch_cooldown_sec": "custom_ip_history_min",
        "master_playback_policy": "master_playback_policy", "offload_mode": "offload_mode",
        "always_proxy": "always_proxy",
    }
    changed = {}
    for item in updates:
        aid = int(item.get("account_id") or item.get("id") or 0)
        changed.setdefault(aid, set()).update(fields[k] for k in fields.keys() & item.keys())
    projected = policy.model_copy(deep=True)
    nodes = {n.account_id: n for n in projected.account_topology}
    for node in legacy_nodes(db):
        aid = node.account_id
        keys = changed.get(aid, set())
        if aid in before and before[aid].master_playback_policy != node.master_playback_policy:
            keys.add("master_playback_policy")
        if not keys:
            continue
        if aid not in nodes:
            projected.account_topology.append(node)
            continue
        target = nodes[aid]
        for key in keys:
            setattr(target, key, getattr(node, key))
        if "master_playback_policy" in keys and target.role in {"storage", "storage_and_playback"}:
            target.role = "storage" if node.master_playback_policy == "master_storage_only" else "storage_and_playback"
            if target.role != "storage":
                target.cold_miss_master_temp_allow = False
    return projected


def sync_legacy(db, account_ids=None, *, before=None, guard=True, trusted_proxy_cidrs=None,
                role_edit_ids=None, promoted_ids=(), previous_accounts=None, saved=None):
    """Apply legacy deltas without overwriting independent V2 overrides."""
    from .replica_jobs import reactivate_blocked_replica_jobs

    if saved is None:
        row = policy_store.latest(db, lock=True)
        if row is None:
            # The first import already includes the pending account changes.
            candidate = policy_store.load_policy_v2(db)
            if before is not None:
                saved = candidate.model_copy(update={"account_topology": list(before.values())})
            validate_final(db, candidate, previous=saved, previous_accounts=previous_accounts, role_edit_ids=role_edit_ids)
            reactivate_blocked_replica_jobs(db)
            return
        saved = policy_store.policy_for_row(db, row)
    nodes = legacy_nodes(db)
    previous = {a.account_id: a for a in saved.account_topology}
    known = {node.account_id for node in nodes}
    for i, node in enumerate(nodes):
        prior = previous.get(node.account_id)
        if not prior or prior.drive_type != node.drive_type:
            continue
        if before is not None and node.account_id in before:
            old = before[node.account_id].model_dump()
            changes = {k: v for k, v in node.model_dump().items() if v != old[k]}
            node = prior.model_copy(update=changes)
        elif account_ids is not None and node.account_id not in account_ids:
            node = prior.model_copy()
        if node.role == "storage":
            node.cold_miss_master_temp_allow = prior.cold_miss_master_temp_allow
        else:
            node.cold_miss_master_temp_allow = False
        if set(node.sources) - known:
            node.sources = [aid for aid in node.sources if aid in known]
            node.enabled = False
        nodes[i] = node
    try:
        candidate = saved.model_copy(update={"account_topology": nodes})
        if trusted_proxy_cidrs is not None:
            candidate.deployment = saved.deployment.model_copy(update={"trusted_proxy_cidrs": list(trusted_proxy_cidrs)})
        if promoted_ids:
            _apply_promotion_defaults(db, candidate, promoted_ids)
        validate_final(db, candidate, previous=saved, previous_accounts=previous_accounts, role_edit_ids=role_edit_ids)
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", str(exc)) from exc
    if before is not None and candidate == saved:
        if any(a.enabled and (a.account_id not in before or not before[a.account_id].enabled) for a in nodes):
            reactivate_blocked_replica_jobs(db)
        return
    policy_store.save_policy_v2(db, candidate, expected_revision=saved.revision)
