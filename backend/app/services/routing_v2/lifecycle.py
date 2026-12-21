"""Coalesce account edits into one policy revision per outer transaction."""
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request
from app.core.routing_v2_contracts import RoutingPolicyV2
from app.models import DriveAccount
from app.services import core_client
from . import workbench


def _before_commit(db):
    if db.in_nested_transaction() or "routing_before" not in db.info:
        return
    db.flush()
    try:
        workbench.sync_legacy(db, before=db.info["routing_before"], guard=True,
                              previous_accounts=db.info["routing_before_accounts"])
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", str(exc)) from exc


def _after_commit(db):
    if db.in_nested_transaction() or not db.info.get("routing_publish"):
        return
    from app.services.playback_sync import invalidate_runtime_generation
    invalidate_runtime_generation()
    db.info["routing_committed"] = True


def _clear(db, transaction):
    if transaction.parent is not None:
        return
    db.info.pop("routing_before", None)
    db.info.pop("routing_before_accounts", None)
    db.info.pop("routing_before_outages", None)
    db.info.pop("routing_publish", None)
    if db.info.pop("routing_committed", False):
        # The outer transaction has returned its connection before the Go RPC.
        core_client.invalidate_local_routing_policy_cache()
        with Session(bind=db.get_bind().engine) as writer:
            core_client.push_runtime_snapshot_best_effort(db=writer)


def publish_after_commit(db):
    if not event.contains(db, "before_commit", _before_commit):
        event.listen(db, "before_commit", _before_commit)
        event.listen(db, "after_commit", _after_commit)
        event.listen(db, "after_transaction_end", _clear)
    db.info["routing_publish"] = True


def ensure_write_transaction(db):
    conn = db.connection()
    # Legacy sqlite3 transaction mode otherwise commits the first SAVEPOINT
    # independently, leaving a created account behind on policy failure.
    if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN")


def track_account_changes(db):
    if "routing_before" in db.info:
        return
    from . import ledger_service, policy_store
    row = policy_store.latest(db, lock=True)
    nodes = workbench.legacy_nodes(db, migrate=True)
    previous = policy_store.policy_for_row(db, row) if row else RoutingPolicyV2(account_topology=nodes)
    # Keep immutable values across flushes and SAVEPOINTs, never live ORM rows.
    accounts = db.execute(select(DriveAccount.id, DriveAccount.enabled, DriveAccount.runtime_status)).all()
    outages = workbench.storage_outages(db, previous, accounts)
    db.info["routing_before"] = {node.account_id: node for node in nodes}
    db.info["routing_before_accounts"] = accounts
    db.info["routing_before_outages"] = outages
    # Pin pre-migration rows while the old credentials are still available.
    for node in db.info["routing_before"].values():
        ledger_service.bind_old_rows(db, node)
    publish_after_commit(db)


def hard_state_changed(account, status):
    from app.core.routing_identity import HARD_STATES

    return ((str(account.runtime_status or "").strip().lower() in HARD_STATES)
            != (str(status or "").strip().lower() in HARD_STATES))
