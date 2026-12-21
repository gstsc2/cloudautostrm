"""Keep Unix timestamps precise enough for short leases and file changes."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "20261224_epoch_precision"
down_revision = "20261223_v350_beta8_pb_strm"
branch_labels = None
depends_on = None

_LOCK_TIMES = ("locked_at_epoch", "expires_at_epoch")
_COLUMNS = {
    "drive_account_token_locks": _LOCK_TIMES,
    "monitor_organize_task_locks": _LOCK_TIMES,
    "sync_file_snapshots": ("modified_at",),
}


def _convert(*, widen: bool) -> None:
    bind = op.get_bind()
    if bind.dialect.name != "mysql":
        # SQLite FLOAT already has binary64 precision. Avoid copying these tables.
        return
    inspector = sa.inspect(bind)
    source, target = (mysql.FLOAT, mysql.DOUBLE) if widen else (mysql.DOUBLE, mysql.FLOAT)
    for table, names in _COLUMNS.items():
        if not inspector.has_table(table):
            continue
        for col in inspector.get_columns(table):
            if col["name"] in names and isinstance(col["type"], source):
                op.alter_column(table, col["name"], type_=target(asdecimal=False),
                                existing_type=col["type"], existing_nullable=col["nullable"],
                                existing_server_default=sa.text(col["default"]) if col["default"] is not None else None)


def upgrade() -> None:
    _convert(widen=True)


def downgrade() -> None:
    _convert(widen=False)
