"""Persist TMDB episode orders and localized group payloads."""

from alembic import op
import sqlalchemy as sa

revision = "20261217_v340_episode_groups"
down_revision = "20261216_v340_workflow_panel"
branch_labels = None
depends_on = None

_CACHE = "tmdb_episode_group_cache"
_INDEX = "ix_tmdb_ep_group_cache_expires"


def _columns():
    for table in ("tasks", "monitor_organize_tasks"):
        yield table, sa.Column("episode_order_mode", sa.String(24), nullable=False, server_default="aired")
        yield table, sa.Column("tmdb_episode_group_id", sa.String(64), nullable=True)
    yield "monitor_organize_tasks", sa.Column("work_episode_groups_json", sa.Text(), nullable=True)
    yield "monitor_organize_overrides", sa.Column("episode_order_mode", sa.String(24), nullable=True)
    yield "monitor_organize_overrides", sa.Column("episode_group_id", sa.String(64), nullable=True)


def _has_column(inspector, table, name):
    return any(c["name"] == name for c in inspector.get_columns(table))


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(_CACHE):
        op.create_table(
            _CACHE,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("tmdb_id", sa.Integer(), nullable=False),
            sa.Column("group_id", sa.String(64), nullable=False),
            sa.Column("language", sa.String(16), nullable=False, server_default="zh-CN"),
            sa.Column("payload_json", sa.Text(), nullable=True),
            sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("tmdb_id", "group_id", "language", name="uq_tmdb_ep_group_cache_key"),
        )
    if not any(idx["name"] == _INDEX for idx in inspector.get_indexes(_CACHE)):
        op.create_index(_INDEX, _CACHE, ["expires_at"])
    for table, column in _columns():
        if inspector.has_table(table) and not _has_column(inspector, table, column.name):
            op.add_column(table, column)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table, column in reversed(list(_columns())):
        if inspector.has_table(table) and _has_column(inspector, table, column.name):
            op.drop_column(table, column.name)
    if inspector.has_table(_CACHE):
        op.drop_table(_CACHE)
