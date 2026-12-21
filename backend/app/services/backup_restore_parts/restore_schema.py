"""Prepare the restored database and check its durable identity without creating one on reads."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import URL, create_engine, inspect, select
from sqlalchemy.orm import Session

from app.models.system_config import SystemConfig
from app.services.strm_v2.identity import IDENTITY_CONFIG_KEY, _parse_identity_dict, rotate_restore_generation


def read_generation(db):
    raw = db.scalar(select(SystemConfig.config_json).where(SystemConfig.config_key == IDENTITY_CONFIG_KEY))
    return _parse_identity_dict(raw).get("restore_generation_id")


def _upgrade_sqlite(engine):
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[3] / "alembic"))
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        if context.get_current_heads():
            cfg.attributes["connection"] = connection
            command.upgrade(cfg, "head")
        else:
            # Some existing installations use create_all without an Alembic stamp.
            # Run the additive migration without replaying initial CREATE TABLEs.
            revision = ScriptDirectory.from_config(cfg).get_revision("20261223_v350_beta8_pb_strm")
            with Operations.context(context):
                revision.module.upgrade()


def verify_restored_database(engine, proof):
    if proof == {"assets_only": True}:
        return
    if not proof or not proof.get("expected") or proof["expected"] == proof.get("previous"):
        raise ValueError("缺少恢复代次切换凭证")
    with Session(engine) as db:
        columns = inspect(db.connection()).get_columns("drive_account_lsdir_cache")
        if not {"source_epoch", "seen_gen", "full_path_overflow"} <= {c["name"] for c in columns}:
            raise ValueError("恢复后的目录缓存缺少版本字段")
        if read_generation(db) != proof["expected"]:
            raise ValueError("恢复后的 STRM 数据库代次不匹配")


def rotate_restored_identity(engine, previous):
    with Session(engine) as restored:
        snapshot = read_generation(restored)
        identity = rotate_restore_generation(restored, rotate_instance=False, reason="restore", commit=True)
    if identity.restore_generation_id == snapshot:
        raise ValueError("未切换 STRM 快照代次")
    proof = dict(previous=previous, expected=identity.restore_generation_id)
    verify_restored_database(engine, proof)
    return proof


def prepare_sqlite_snapshot(path):
    engine = create_engine(URL.create("sqlite", database=str(path)))
    try:
        _upgrade_sqlite(engine)
    finally:
        engine.dispose()
