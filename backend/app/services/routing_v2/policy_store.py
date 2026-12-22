"""Immutable revisions. The caller owns the transaction and commits before pushing."""
from contextlib import contextmanager
import hashlib
import json
import logging
import threading
from weakref import WeakKeyDictionary

from sqlalchemy import event, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer, load_only

from app.core.errors import conflict
from app.core.net_safety import set_trusted_proxy_cidrs_override
from app.core.cloud115_identity import physical_115_fields
from app.core.routing_identity import HARD_STATES, identity, min_positive
from app.core.routing_v2_contracts import (
    AccountTopology, CompiledPolicySnapshot, DrivePack, PROVIDER_CAPABILITIES, RoutingPolicyV2, _compile_drive,
    compile_routing_policy_v2, effective_history_minutes,
)
from app.models import DriveAccount, DL302Setting, MediaReplica
from app.models.dl2_strict_lease import Dl2StrictLease
from app.models.routing_v2 import RoutingPolicyRevision as Revision
from app.models.system_config import SystemConfig
from app.services.backup_restore_parts.generational_state import suppress_generation_first_write_hook
from app.services.community_rules_bundle import get_compiled_community_rules, get_drive_risk_hints


def lock_policy(db):
    """Take SQLite's writer reservation before reading any revision or epoch."""
    if db.get_bind().dialect.name == "sqlite":
        conn = db.connection()
        if not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            # Also upgrade an explicitly opened deferred transaction.
            db.execute(Revision.__table__.update().where(Revision.revision == 1)
                       .values(authority_epoch=Revision.authority_epoch, updated_at=Revision.updated_at))


FLEET_LEASE_KEY = "edge_proxy_allocations_v2"


def lock_fleet_quota(db):
    """Serialize configuration and grants until the caller's outer commit.

    A revision can be absent or superseded while waiting. The lease key is
    stable, and SQLite reserves the writer even before its first grant.
    """
    lock_policy(db)
    stmt = select(SystemConfig).where(SystemConfig.config_key == FLEET_LEASE_KEY)
    if db.get_bind().dialect.name == "mysql":
        from sqlalchemy.dialects.mysql import insert

        # Atomic first use, without replacing another writer's encrypted grants.
        create = insert(SystemConfig).values(config_key=FLEET_LEASE_KEY, config_json="{}")
        db.execute(create.on_duplicate_key_update(config_key=FLEET_LEASE_KEY))
    return db.scalar(stmt.with_for_update().execution_options(populate_existing=True))


def max_epoch(db, current):
    return max(current.authority_epoch, db.scalar(select(func.max(Revision.authority_epoch))) or 1)


def latest(db, *, lock=False, refresh=False):
    if lock:
        lock_policy(db)
    stmt = select(Revision).options(defer(Revision.legacy_json)).order_by(Revision.revision.desc()).limit(1)
    if lock:
        stmt = stmt.with_for_update()
    if lock or refresh:
        stmt = stmt.execution_options(populate_existing=True)
    return db.scalar(stmt)


# Six bounded attempts fit the dataplane's 10s batch deadline, including jitter.
LEDGER_LOCK_WAIT_MS = 1200
LEDGER_COMMIT_SECONDS = 10


@contextmanager
def ledger_lock_budget(db):
    """Bound the initial writer wait, without changing the pool's busy timeout."""
    conn = db.connection()
    if conn.dialect.name != "sqlite":
        yield
        return
    previous = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
    # Leave time for a rollback and an authenticated refusal even on a 2s RPC.
    if previous <= LEDGER_LOCK_WAIT_MS:
        yield
        return
    try:
        conn.exec_driver_sql(f"PRAGMA busy_timeout = {LEDGER_LOCK_WAIT_MS}")
        yield
    finally:
        conn.exec_driver_sql(f"PRAGMA busy_timeout = {int(previous)}")


def _revision(policy, previous=None, legacy=None):
    body = json.dumps(policy.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return Revision(revision=policy.revision, checksum=hashlib.sha256(body.encode()).hexdigest(),
                    policy_json=body, legacy_json=json.dumps(legacy or {}, default=str),
                    applied_go_revision=previous.applied_go_revision if previous else 0,
                    authority_epoch=previous.authority_epoch if previous else 1, go_snapshot_error="")


def _fields(row):
    return {c.name: getattr(row, c.name) for c in row.__table__.columns}


def _aliases(cfg, previous=""):
    return {str(value or "").strip() for value in (cfg.get("identity_key"), cfg.get("account_identity_key"), previous)}


def import_topology(db, global_policy, *, migrate=False):
    from app.services.routing_orchestration import _load_raw_account_config_dict
    from app.services.drive_account_roles import extract_account_role_fields

    topology = []
    bindings = []
    previous = latest(db) if migrate else None
    aliases = {n.account_id: n.identity_key for n in RoutingPolicyV2.model_validate_json(
        previous.policy_json).account_topology if n.drive_type == "115"} if previous else {}
    original = {}
    for acc in db.scalars(select(DriveAccount).order_by(DriveAccount.id)):
        if acc.drive_type not in PROVIDER_CAPABILITIES:
            continue
        from app.core.errors import ApiError
        try:
            cfg = _load_raw_account_config_dict(acc)
        except ApiError as exc:
            original[acc.id] = {"disabled_reason": exc.code}
            topology.append(AccountTopology(account_id=acc.id, drive_type=acc.drive_type, role="storage", enabled=False))
            continue
        if acc.drive_type == "115":
            uid = physical_115_fields(acc.cookie, cfg)["uid"]
            key = identity("115", acc.id, uid=uid)
            bindings.append((acc.id, key, _aliases(cfg, aliases.get(acc.id))))
            cfg.update(uid=uid, identity_key=key)
        fields = extract_account_role_fields(cfg)
        original[acc.id] = {k: val for k, val in cfg.items() if k in fields or k in (
            "dl2_weight", "dl2_max_qps", "dl2_daily_redirect_limit", "strict_lease_max_ips",
            "ip_switch_cooldown_sec", "account_group", "cold_miss_master_temp_allow", "always_proxy")}
        mp = fields["master_playback_policy_explicit"] or (
            global_policy["default_master_policy"] if fields["account_role"] == "master" else "master_fallback_only")
        role = {"sub_player": "playback", "cas_backup": "cas_backup",
                "master": "storage" if mp == "master_storage_only" else "storage_and_playback"}
        topology.append(AccountTopology(
            account_id=acc.id, drive_type=acc.drive_type, enabled=acc.enabled,
            cold_miss_master_temp_allow=bool(cfg.get("cold_miss_master_temp_allow")) and mp == "master_storage_only" and fields["account_role"] == "master",
            role=role.get(fields["account_role"], "storage_and_playback"), sources=fields["master_account_ids"],
            master_playback_policy=mp, offload_mode=fields["offload_mode"],
            replica_limit_gib=fields["replica_quota_gb"], replica_cache_dir=fields["replica_cache_dir"],
            max_qps=max(0, float(cfg.get("dl2_max_qps") or 0)), daily_redirect_limit=max(0, int(cfg.get("dl2_daily_redirect_limit") or 0)),
            custom_max_egress=max(0, int(cfg.get("strict_lease_max_ips") or 0)),
            custom_ip_history_min=(max(0, int(cfg.get("ip_switch_cooldown_sec") or 0)) + 59) // 60,
            always_proxy=cfg.get("always_proxy") is True,
            identity_key=str(cfg.get("identity_key") or cfg.get("account_identity_key") or "").strip().casefold(),
            uid=str(cfg.get("uid") or cfg.get("user_id") or "")))
    if migrate:
        from .ledger_service import bind_115_history
        bind_115_history(db, bindings)
    known = {node.account_id for node in topology}
    for node in topology:
        if set(node.sources) - known:
            node.enabled = False
            node.sources = [aid for aid in node.sources if aid in known]
    return topology, original


def ensure_policy_v2_initialized(db):
    """Import once. Preserve legacy routing metadata privately, never export credentials."""
    current = latest(db)
    if current:
        return current
    from app.services.dl302_settings import parse_dl302_config_kv
    from app.services.routing_orchestration import _extract_routing_policy_from_kv
    from .ledger_service import import_lease

    setting = db.scalar(select(DL302Setting))
    kv = parse_dl302_config_kv(setting.config_kv if setting else "")
    global_policy = _extract_routing_policy_from_kv(kv)
    proxy_requested = (str(kv.get("Pan123Transport", "")).lower() in {"proxy", "wan_proxy"}
                       or str(kv.get("QuarkIntranetTransport", "")).lower() == "proxy")
    topology, original = import_topology(db, global_policy, migrate=True)
    policy = RoutingPolicyV2(account_topology=topology, deployment={
        "trusted_proxy_cidrs": global_policy["trusted_proxy_cidrs"]})
    compile_routing_policy_v2(policy)
    leases = list(db.scalars(select(Dl2StrictLease)))
    legacy = {"legacy_proxy_requested": proxy_requested, "global_policy": global_policy, "accounts": original,
              "replicas": [_fields(rep) for rep in db.scalars(select(MediaReplica))],
              "leases": [_fields(lease) for lease in leases]}
    row = _revision(policy, legacy=legacy)
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
            for lease in leases:
                import_lease(db, lease)
    except IntegrityError:
        concurrent = latest(db, lock=True)
        if concurrent is None:
            raise
        return concurrent
    return row


def load_policy_v2(db):
    return policy_for_row(db, ensure_policy_v2_initialized(db))


_proxy_policy_lock = threading.Lock()
_proxy_revisions = WeakKeyDictionary()


def _publish_proxy_policy(db, revision, cidrs):
    # A slow heartbeat must not restore trust after a newer revision revoked it.
    engine = db.get_bind().engine
    with _proxy_policy_lock:
        if revision >= _proxy_revisions.get(engine, 0):
            set_trusted_proxy_cidrs_override(cidrs)
            _proxy_revisions[engine] = revision


def _observe_proxy_policy(db, policy):
    # A snapshot built inside a save must not publish an uncommitted whitelist.
    if not db.info.get("pending_proxy_cidrs"):
        _publish_proxy_policy(db, policy.revision, policy.deployment.trusted_proxy_cidrs)


def _commit_proxy_policy(db):
    tx = db.get_nested_transaction() or db.get_transaction()
    pending = db.info.get("pending_proxy_cidrs", {})
    if tx not in pending:
        return
    revision, cidrs = pending.pop(tx)
    if tx.parent is None:
        from app.services.playback_sync import invalidate_runtime_generation
        invalidate_runtime_generation()
        _publish_proxy_policy(db, revision, cidrs)
    else:
        pending[tx.parent] = (revision, cidrs)


def _discard_proxy_policy(db, tx):
    db.info.get("pending_proxy_cidrs", {}).pop(tx, None)


def policy_for_row(db, row):
    policy = RoutingPolicyV2.model_validate_json(row.policy_json)
    bind_physical_accounts(policy, db.scalars(select(DriveAccount)))
    _observe_proxy_policy(db, policy)
    return policy


def account_key(acc, aid, drive):
    from app.services.routing_orchestration import _load_raw_account_config_dict
    if acc and acc.drive_type == drive:
        cfg = _load_raw_account_config_dict(acc)
        if drive == "115":
            cfg.update(physical_115_fields(acc.cookie, cfg))
        key = str(cfg.get("identity_key") or cfg.get("account_identity_key") or "").strip()
        return identity(drive, aid, key, cfg.get("uid") or cfg.get("user_id"))
    return identity(drive, aid)


def bind_physical_accounts(policy, accounts, *, migrate_db=None):
    bindings = []
    from app.services.routing_orchestration import _load_raw_account_config_dict

    from app.services.drive_account_roles import extract_account_role_fields

    by_id = {a.id: a for a in accounts}
    for node in policy.account_topology:
        acc = by_id.get(node.account_id)
        if not acc or acc.drive_type != node.drive_type:
            continue
        # Older saved policies lack both role fields (and always_proxy). Preserve explicit legacy
        # choices on reads and the first save without overriding V2 edits.
        missing = {"master_playback_policy", "offload_mode", "always_proxy"} - node.model_fields_set
        physical = node.drive_type == "115"
        from app.core.errors import ApiError

        try:
            cfg = _load_raw_account_config_dict(acc)
        except ApiError:
            node.enabled = False
            continue
        if missing:
            roles = extract_account_role_fields(cfg)
            if "master_playback_policy" in missing and roles["master_playback_policy_explicit"]:
                node.master_playback_policy = roles["master_playback_policy_explicit"]
            if "offload_mode" in missing:
                node.offload_mode = roles["offload_mode"]
            if "always_proxy" in missing and cfg.get("always_proxy") is True:
                node.always_proxy = True
        if not physical and ("identity_key" in cfg or "account_identity_key" in cfg or not (node.identity_key or node.uid)):
            node.identity_key = str(cfg.get("identity_key") or cfg.get("account_identity_key") or "").strip().casefold()
            node.uid = str(cfg.get("uid") or cfg.get("user_id") or "")
        if physical:
            fields = physical_115_fields(acc.cookie, cfg)
            key = identity("115", acc.id, uid=fields["uid"])
            bindings.append((acc.id, key, _aliases(cfg, node.identity_key)))
            node.uid, node.identity_key = fields["uid"], key
    if migrate_db is not None:
        from .ledger_service import bind_115_history
        bind_115_history(migrate_db, bindings)
    return policy


_WRITE_FIELDS = ("write_per_min", "write_per_hour")
_ROUTING_FIELDS = (*_WRITE_FIELDS, "recent_ip_history_min")


def _global_write_limits(db):
    from app.services.account_write_coordinator import get_explicit_env_write_budgets
    from app.services.routing_orchestration import read_playback_write_budget_from_db

    saved = read_playback_write_budget_from_db(db)
    return {key: value if value is not None else env
            for key, value, env in zip(_WRITE_FIELDS, saved, get_explicit_env_write_budgets())}


def _history_default(drive, pack, hints):
    minutes = getattr(pack, "recent_ip_history_min", None)
    if minutes is None:
        minutes = hints.get(drive, {}).get("recent_ip_history_min", PROVIDER_CAPABILITIES[drive].recent_ip_history_min)
    return effective_history_minutes(drive, minutes)


def routing_defaults(db, packs, hints):
    """Operator settings override signed defaults, always within provider limits."""
    global_limits = _global_write_limits(db) if db is not None else {}
    updates = {}
    for drive, cap in PROVIDER_CAPABILITIES.items():
        pack, values = packs.get(drive), hints.get(drive, {})
        changes = {}
        for key in _WRITE_FIELDS:
            value = getattr(pack, key, None) or global_limits.get(key) or values.get(key)
            if value is not None:
                changes[key] = min(value, getattr(cap, key))
        changes["recent_ip_history_min"] = _history_default(drive, pack, hints)
        updates[drive] = changes
    return updates


def effective_drive_capabilities(db, policy, *, hints=None, base=None):
    if hints is None:
        hints = get_drive_risk_hints()
    defaults = routing_defaults(db, policy.drive_packs, hints)
    if base is None:
        base = {k: _compile_drive(k, policy.drive_packs.get(k, DrivePack())) for k in defaults}
    return {k: cap.model_copy(update=defaults[k]) for k, cap in base.items()}


def effective_account_limits(policy, aid, drive, *, node=None, cap=None):
    if node is None:
        node = next((a for a in policy.account_topology if a.account_id == aid), None)
    if cap is None:
        minutes = _history_default(drive, policy.drive_packs.get(drive), get_drive_risk_hints())
        cap = PROVIDER_CAPABILITIES[drive]
    else:
        minutes = cap.recent_ip_history_min
    history = effective_history_minutes(drive, minutes, node.custom_ip_history_min if node else 0)
    return node, history, min_positive(cap.max_concurrent_egress_default, node.custom_max_egress if node else 0)


_ledger_templates = WeakKeyDictionary()
_template_lock = threading.Lock()


def _template_key(row, accounts):
    # Adapter writebacks may change a physical UID without bumping credential_epoch.
    # Keep neither ORM instances nor raw credentials in the process cache.
    def digest(value):
        return hashlib.sha256((value or "").encode()).digest()

    return (row.revision, row.authority_epoch, digest(row.policy_json), tuple(
        (a.id, a.drive_type, a.enabled, a.runtime_status, a.credential_epoch,
         digest(a._cookie_stored), digest(a._config_json_stored)) for a in accounts))


def _ledger_template(db, row, accounts):
    from app.db.session import after_session_commit

    engine = db.get_bind().engine
    key = _template_key(row, accounts)
    with _template_lock:
        previous = _ledger_templates.get(engine)
    if previous and previous[0] == key:
        return CompiledPolicySnapshot.model_validate_json(previous[1])
    result = _compile_accounts(db, row, accounts, set(), migrate=True)
    # Only a committed migration can suppress subsequent legacy history scans.
    # Cache one immutable base per engine. Apply live rules and budgets below.
    template = (key, result.model_dump_json())

    def publish():
        with _template_lock:
            _ledger_templates[engine] = template

    after_session_commit(db, publish)
    return result


def _compile_accounts(db, row, accounts, blocked, *, migrate):
    policy = RoutingPolicyV2.model_validate_json(row.policy_json)
    bind_physical_accounts(policy, accounts, migrate_db=db if migrate else None)
    drives = {a.account_id: a.drive_type for a in policy.account_topology}
    blocked.update(a.id for a in db.dirty if isinstance(a, DriveAccount) and a.drive_type != drives.get(a.id))
    return compile_routing_policy_v2(policy, account_auth={
        a.id: a.id not in blocked and a.enabled and drives.get(a.id) == a.drive_type for a in accounts},
        runtime_state={a.id: str(a.runtime_status or "").strip().lower() not in HARD_STATES for a in accounts})


def compiled(db, row, *, migration_warning=True, hints=None, migrate=False):
    # Read a fresh ORM view without erasing the caller's pending edits. A pending
    # disable takes effect immediately. Enabling still requires a flushed DB row.
    blocked = {a.id for a in db.deleted if isinstance(a, DriveAccount)}
    blocked.update(a.id for a in db.dirty if isinstance(a, DriveAccount) and (
        not a.enabled or str(a.runtime_status or "").strip().lower() in HARD_STATES))
    accounts = db.scalars(select(DriveAccount).options(load_only(
        DriveAccount.id, DriveAccount.name, DriveAccount.drive_type, DriveAccount.enabled,
        DriveAccount.runtime_status, DriveAccount.credential_epoch, DriveAccount._cookie_stored,
        DriveAccount._config_json_stored)).order_by(DriveAccount.id)
        .execution_options(identity_token=object(), autoflush=False)).all()
    if migrate and not blocked and not any(isinstance(a, DriveAccount) for a in db.dirty):
        result = _ledger_template(db, row, accounts)
    else:
        result = _compile_accounts(db, row, accounts, blocked, migrate=migrate)
    result.effective_drives = effective_drive_capabilities(db, result, hints=hints, base=result.effective_drives)
    for node in result.account_topology:
        _, minutes, limit = effective_account_limits(result, node.account_id, node.drive_type,
            node=node, cap=result.effective_drives[node.drive_type])
        eff = result.effective_accounts[node.account_id]
        eff.ip_history_min, eff.max_egress = minutes, limit
    if migration_warning and row.revision == 1 and json.loads(row.legacy_json).get("legacy_proxy_requested"):
        result.warnings.append("Legacy media proxy settings are inactive under cloud_vps. "
                               "Select cloud_vps_proxy and configure drives and budgets to enable proxying.")
    return result


def read_only_compiled(db):
    """Before initialisation, project the actual legacy accounts without writing a revision."""
    row = latest(db)
    if row is None:
        from app.services.dl302_settings import parse_dl302_config_kv
        from app.services.routing_orchestration import _extract_routing_policy_from_kv
        settings = db.scalar(select(DL302Setting))
        legacy = _extract_routing_policy_from_kv(parse_dl302_config_kv(settings.config_kv if settings else ""))
        topology, _ = import_topology(db, legacy)
        row = _revision(RoutingPolicyV2(account_topology=topology))
    return compiled(db, row, migration_warning=False)


def save_policy_v2(db, policy, *, expected_revision):
    lock_policy(db)
    ensure_policy_v2_initialized(db)
    current = latest(db, lock=True)
    if expected_revision != current.revision:
        raise conflict("VALIDATION_ERROR", "Routing policy revision conflict")
    policy = RoutingPolicyV2.model_validate(policy).model_copy(update={"revision": expected_revision + 1})
    bind_physical_accounts(policy, db.scalars(select(DriveAccount)), migrate_db=db)
    compile_routing_policy_v2(policy)
    row = _revision(policy, current)
    row.authority_epoch = max_epoch(db, current)
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError as exc:
        raise conflict("VALIDATION_ERROR", "Routing policy revision conflict") from exc
    from .replica_jobs import reactivate_blocked_replica_jobs
    reactivate_blocked_replica_jobs(db)
    if not event.contains(db, "after_commit", _commit_proxy_policy):
        event.listen(db, "after_commit", _commit_proxy_policy)
        event.listen(db, "after_transaction_end", _discard_proxy_policy)
    tx = db.get_nested_transaction() or db.get_transaction()
    db.info.setdefault("pending_proxy_cidrs", {})[tx] = (row.revision, tuple(policy.deployment.trusted_proxy_cidrs))
    return row


def touch_policy_revision(db):
    """Advance policy_v2 revision in-transaction when edge node proxy quota/scope changes."""
    lock_policy(db)
    current = latest(db, lock=True)
    if current is None:
        return None
    policy = RoutingPolicyV2.model_validate_json(current.policy_json).model_copy(
        update={"revision": current.revision + 1}
    )
    row = _revision(policy, current, legacy=json.loads(current.legacy_json or "{}"))
    row.authority_epoch = max_epoch(db, current)
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError as exc:
        raise conflict("VALIDATION_ERROR", "Routing policy revision conflict") from exc
    if not event.contains(db, "after_commit", _commit_proxy_policy):
        event.listen(db, "after_commit", _commit_proxy_policy)
        event.listen(db, "after_transaction_end", _discard_proxy_policy)
    tx = db.get_nested_transaction() or db.get_transaction()
    db.info.setdefault("pending_proxy_cidrs", {})[tx] = (row.revision, tuple(policy.deployment.trusted_proxy_cidrs))
    return row


RULES_PENDING = "内置防风控规则已更新，等待播放引擎同步确认"
_digest_lock = threading.Lock()
_applied_digests = WeakKeyDictionary()


def observe_digest(bind, digest):
    with _digest_lock:
        _applied_digests[bind.engine] = digest or ""


def sync_fields(db, row, expected):
    from app.services.playback_sync import dataplane_configured

    with _digest_lock:
        applied = _applied_digests.get(db.get_bind().engine)
    synced = (applied == expected) if applied is not None else not dataplane_configured()
    return dict(effective_policy_digest=expected, applied_effective_policy_digest=applied or "",
                effective_rules_synced=synced, go_snapshot_error=row.go_snapshot_error if synced else RULES_PENDING,
                go_snapshot_synced=synced and row.revision == row.applied_go_revision and not row.go_snapshot_error)


def acknowledge(db, snapshot, response):
    # The locked refresh replaces pending revision edits. Track them first and leave unrelated work alone.
    edited = [obj for obj in db.dirty if isinstance(obj, Revision)]
    if edited:
        db.flush(edited)
    # SQLite may issue a no-op UPDATE for the lock. Never autoflush caller writes under suppression.
    with db.no_autoflush, suppress_generation_first_write_hook():
        row = latest(db, lock=True)
        if not row or row.revision != snapshot["policy_revision"] or row.checksum != snapshot["checksum"]:
            return False
        ack = response or {}
        applied = (
            ack.get("ok", True) is True and ack.get("applied", True) is True
            and ack.get("protocol_version", 2) == 2 and ack.get("applied_go_revision") == row.revision
            and ack.get("checksum") == row.checksum
            and ("effective_policy_digest" not in ack
                 or ack["effective_policy_digest"] == snapshot.get("effective_policy_digest"))
        )
        if applied:
            if ack.get("effective_policy_digest"):
                observe_digest(db.get_bind(), ack["effective_policy_digest"])
            row.applied_go_revision = row.revision
            row.go_snapshot_error = ""
        else:
            observe_digest(db.get_bind(), "")
            row.go_snapshot_error = RULES_PENDING
        db.flush([row])  # The caller commits after suppression ends.
        return applied


def rules_inputs():
    try:
        rules = get_compiled_community_rules()
        return rules.version, rules.drive_risk_hints
    except Exception as exc:
        logging.getLogger(__name__).debug("Routing defaults unavailable: %s", type(exc).__name__)
        return "", {}


def compute_effective_policy_digest(row, snapshot, *, rules=None):
    version, hints = rules if rules is not None else rules_inputs()
    if not isinstance(snapshot, dict):
        snapshot = snapshot.model_dump(mode="json", include={"effective_drives", "effective_accounts"})
    snapshot = snapshot.get("policy_v2", snapshot)
    data = dict(policy_revision=row.revision, checksum=row.checksum,
                effective_drives=snapshot["effective_drives"], effective_accounts=snapshot["effective_accounts"],
                active_rules_version=version, drive_risk_hints={drive: dict(values) for drive, values in hints.items()})
    body = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(body.encode()).hexdigest()[:32]


def snapshot_fields(db, *, include_replica_summary: bool = False):
    row = ensure_policy_v2_initialized(db)
    rules = rules_inputs()
    snapshot = compiled(db, row, hints=rules[1])
    _observe_proxy_policy(db, snapshot)
    body = snapshot.model_dump(mode="json")
    providers = {k: cap.model_dump(mode="json") for k, cap in PROVIDER_CAPABILITIES.items()}
    for drive, cap in snapshot.effective_drives.items():
        pack = snapshot.drive_packs.get(drive)
        for key in _ROUTING_FIELDS:
            if getattr(pack, key, None) is None:
                providers[drive][key] = getattr(cap, key)
    fields = {
        "policy_v2": body,
        "authority_epoch": row.authority_epoch,
        "effective_policy_digest": compute_effective_policy_digest(row, body, rules=rules),
        "policy_revision": row.revision, "checksum": row.checksum,
        "provider_capabilities": providers,
        "credential_epochs": {str(a.id): int(a.credential_epoch or 0) + 1
                              for a in db.execute(select(DriveAccount.id, DriveAccount.credential_epoch))},
    }
    if include_replica_summary:
        from .replica_state import ready_replicas
        fields["replica_summary"] = {"ready_replicas": sum(1 for _ in ready_replicas(db, snapshot))}
    return fields
