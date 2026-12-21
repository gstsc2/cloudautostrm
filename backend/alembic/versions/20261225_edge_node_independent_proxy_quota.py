"""Add independent per-node proxy quota columns and smooth legacy share backfill."""
from __future__ import annotations

import hashlib
import json

from alembic import op
import sqlalchemy as sa


revision = "20261225_edge_node_independent_proxy_quota"
down_revision = "20261224_epoch_precision"
branch_labels = None
depends_on = None

_TABLE = "edge_gateway_nodes"
_POLICY_TABLE = "routing_policy_revisions"


def _legacy_shares(node_ids: list[str], max_streams: int, max_mbps: int) -> dict[str | None, tuple[int, int]]:
    # Mirror v3.5.1 runtime._shares order: enabled stream_headers edges first,
    # then origin (None). When budgets are sparse (e.g. max_streams=1), the sole
    # stream stays on the first edge just like v3.5.1, and any half-zero share's
    # orphan unit folds into the first positive recipient so total sum is exact.
    keys: list[str | None] = [*node_ids, None]
    n = len(keys)
    raw = {
        key: [
            max_streams // n + int(index < max_streams % n),
            max_mbps // n + int(index < max_mbps % n),
        ]
        for index, key in enumerate(keys)
    }
    first_pos = next((k for k in keys if raw[k][0] > 0 and raw[k][1] > 0), None)
    if first_pos is None:
        return {k: ((max_streams, max_mbps) if k == keys[0] else (0, 0)) for k in keys}
    extra_s = 0
    extra_m = 0
    for key in keys:
        s, m = raw[key]
        if (s == 0) != (m == 0):
            extra_s += s
            extra_m += m
            raw[key] = [0, 0]
    raw[first_pos][0] += extra_s
    raw[first_pos][1] += extra_m
    return {key: (vals[0], vals[1]) for key, vals in raw.items()}


def _strip_v352_policy_fields_for_downgrade(bind: sa.Connection) -> None:
    inspector = sa.inspect(bind)
    if not inspector.has_table(_POLICY_TABLE):
        return
    revisions = sa.table(
        _POLICY_TABLE,
        sa.column("revision", sa.Integer()),
        sa.column("checksum", sa.String(64)),
        sa.column("policy_json", sa.Text()),
    )
    rows = list(bind.execute(sa.select(revisions.c.revision, revisions.c.policy_json)))
    for row in rows:
        if not row.policy_json:
            continue
        try:
            policy_data = json.loads(row.policy_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(policy_data, dict):
            continue
        dep = policy_data.get("deployment")
        if not isinstance(dep, dict):
            continue
        changed = False
        if "lan_exempt_cidrs" in dep:
            dep.pop("lan_exempt_cidrs", None)
            changed = True
        proxy = dep.get("proxy")
        if isinstance(proxy, dict) and "lan_bandwidth_exempt" in proxy:
            proxy.pop("lan_bandwidth_exempt", None)
            changed = True
        if changed:
            canonical = json.dumps(policy_data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            bind.execute(
                revisions.update()
                .where(revisions.c.revision == row.revision)
                .values(policy_json=canonical, checksum=digest)
            )


def _backfill_existing_multi_node_shares(bind: sa.Connection, *, restore: bool = False) -> None:
    inspector = sa.inspect(bind)
    if not inspector.has_table(_TABLE) or not inspector.has_table(_POLICY_TABLE):
        return

    revisions = sa.table(
        _POLICY_TABLE,
        sa.column("revision", sa.Integer()),
        sa.column("checksum", sa.String(64)),
        sa.column("policy_json", sa.Text()),
    )
    latest_row = bind.execute(
        sa.select(revisions.c.revision, revisions.c.policy_json)
        .order_by(revisions.c.revision.desc())
        .limit(1)
    ).first()
    if latest_row is None or not latest_row.policy_json:
        return

    try:
        policy_data = json.loads(latest_row.policy_json)
    except (TypeError, ValueError):
        return
    if not isinstance(policy_data, dict):
        return

    dep = policy_data.get("deployment")
    if not isinstance(dep, dict) or dep.get("environment") == "cloud_vps":
        return
    proxy = dep.get("proxy")
    if not isinstance(proxy, dict):
        return

    try:
        raw = (proxy.get("max_mbps"), proxy.get("max_streams"))
        if any(type(value) not in (int, str) for value in raw):
            return
        max_mbps, max_streams = map(int, raw)
    except (TypeError, ValueError):
        return
    if min(max_mbps, max_streams) < 0 or (not restore and not min(max_mbps, max_streams)):
        return

    nodes_tbl = sa.table(
        _TABLE,
        sa.column("id", sa.Integer()),
        sa.column("node_id", sa.String(64)),
        sa.column("scope", sa.String(32)),
        sa.column("enabled", sa.Boolean()),
        sa.column("max_proxy_mbps", sa.Integer()),
        sa.column("max_proxy_streams", sa.Integer()),
        sa.column("proxy_policy_revision", sa.BigInteger()),
    )
    stmt = (
        sa.select(
            nodes_tbl.c.id,
            nodes_tbl.c.node_id,
            nodes_tbl.c.max_proxy_mbps,
            nodes_tbl.c.max_proxy_streams,
        )
        .where(nodes_tbl.c.scope == "stream_headers")
        .order_by(nodes_tbl.c.id.asc())
    )
    if not restore:
        stmt = stmt.where(nodes_tbl.c.enabled == sa.true())
    stream_edges = list(bind.execute(stmt))
    if not stream_edges:
        return

    if restore:
        # Refund all stream_headers rows with pinned shares (even if disabled
        # after upgrade) so downgrade never loses original total budget.
        pinned = [r for r in stream_edges if r.max_proxy_mbps is not None and r.max_proxy_streams is not None]
        if not pinned:
            return
        orig_s = max_streams + sum(r.max_proxy_streams for r in pinned)
        orig_m = max_mbps + sum(r.max_proxy_mbps for r in pinned)
        # Clear refunded shares in the same transaction, before MySQL's DDL
        # implicit commit. A retry after interrupted DROP must not refund twice.
        bind.execute(
            nodes_tbl.update()
            .where(nodes_tbl.c.id.in_([r.id for r in pinned]))
            .values(max_proxy_streams=None, max_proxy_mbps=None)
        )
    else:
        if any(r.max_proxy_mbps is not None or r.max_proxy_streams is not None for r in stream_edges):
            return
        shares = _legacy_shares([str(row.node_id) for row in stream_edges], max_streams, max_mbps)
        orig_s, orig_m = shares[None]
        for row in stream_edges:
            edge_s, edge_m = shares[str(row.node_id)]
            # Historical policies had no per-edge ceiling. Keep any excess at
            # origin so even an oversized legacy budget round-trips exactly.
            orig_s += max(0, edge_s - 64)
            # Keep proxy_policy_revision at 0 on initial backfill so rolling back
            # to v3.5.1 never causes StrmEdge to reject an older base revision.
            bind.execute(
                nodes_tbl.update()
                .where(nodes_tbl.c.id == row.id)
                .values(
                    max_proxy_streams=min(edge_s, 64),
                    max_proxy_mbps=edge_m,
                    proxy_policy_revision=0,
                )
            )

    proxy["max_streams"] = orig_s
    proxy["max_mbps"] = orig_m
    canonical = json.dumps(policy_data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    bind.execute(
        revisions.update()
        .where(revisions.c.revision == latest_row.revision)
        .values(policy_json=canonical, checksum=digest)
    )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(_TABLE):
        return
    existing = {col["name"] for col in inspector.get_columns(_TABLE)}
    if "max_proxy_mbps" not in existing:
        op.add_column(_TABLE, sa.Column("max_proxy_mbps", sa.Integer(), nullable=True))
    if "max_proxy_streams" not in existing:
        op.add_column(_TABLE, sa.Column("max_proxy_streams", sa.Integer(), nullable=True))
    if "proxy_policy_revision" not in existing:
        op.add_column(
            _TABLE,
            sa.Column("proxy_policy_revision", sa.BigInteger(), nullable=False, server_default="0"),
        )
    _backfill_existing_multi_node_shares(bind)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(_TABLE):
        _strip_v352_policy_fields_for_downgrade(bind)
        return
    existing = {col["name"] for col in inspector.get_columns(_TABLE)}
    to_drop = [
        col for col in ("proxy_policy_revision", "max_proxy_streams", "max_proxy_mbps")
        if col in existing
    ]
    if {"max_proxy_streams", "max_proxy_mbps"} <= existing:
        _backfill_existing_multi_node_shares(bind, restore=True)
    _strip_v352_policy_fields_for_downgrade(bind)
    if not to_drop:
        return
    with op.batch_alter_table(_TABLE) as batch_op:
        for col in to_drop:
            batch_op.drop_column(col)
