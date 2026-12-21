"""Cover per-account billing and active windows. Expiry already has its own index."""
from alembic import op
import sqlalchemy as sa

revision = "20261215_w1_ledger_indexes"
down_revision = "20261215_v330_routing_v2"
branch_labels = None
depends_on = None

_TABLE = "admission_security_ledger"
_INDEXES = {
    "ix_ledger_account_charges": ["account_id", "kind", "created_at", "cost"],
    "ix_ledger_account_windows": ["account_id", "kind", "expires_at_unix", "viewer_egress"],
    "ix_ledger_retention": ["kind", "created_at"],
}


def upgrade():
    existing = {idx["name"] for idx in sa.inspect(op.get_bind()).get_indexes(_TABLE)}
    for name, columns in _INDEXES.items():
        if name not in existing:
            op.create_index(name, _TABLE, columns)


def downgrade():
    existing = {idx["name"] for idx in sa.inspect(op.get_bind()).get_indexes(_TABLE)}
    for name in reversed(_INDEXES):
        if name in existing:
            op.drop_index(name, table_name=_TABLE)
