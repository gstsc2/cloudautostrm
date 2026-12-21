"""Compare the configured migrated DB, then compile v2 DDL for both targets."""
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine
from sqlalchemy.dialects import mysql, sqlite
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db.base import Base
from app.core.settings import settings
from app.models import AdmissionSecurityLedger, ContentEquivalenceLink, ReplicaOperationJob, RoutingPolicyRevision
from app.models.media_replica import MediaReplica
from app.models.routing_v2 import PlaybackTempShare


def main():
    engine = create_engine(settings.database_url)
    with engine.connect() as connection:
        diffs = compare_metadata(MigrationContext.configure(connection), Base.metadata)
        print(f"{connection.dialect.name}: {len(diffs)} diffs")
        for diff in diffs:
            print(diff)
    mysql8 = mysql.dialect()
    mysql8.server_version_info = (8, 0, 0)
    for dialect in (sqlite.dialect(), mysql8):
        for model in (AdmissionSecurityLedger, ContentEquivalenceLink, ReplicaOperationJob, RoutingPolicyRevision,
                      MediaReplica, PlaybackTempShare):
            table = model.__table__
            CreateTable(table).compile(dialect=dialect)
            for index in table.indexes:
                CreateIndex(index).compile(dialect=dialect)
        print(f"{dialect.name}: 6 tables and indexes compiled")
    return int(bool(diffs))


if __name__ == "__main__":
    raise SystemExit(main())
