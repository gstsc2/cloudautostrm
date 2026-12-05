"""v2.45.2 回归测试：MySQL 8.0 迁移防坑（20260905 方言引用 + 自引用 DISTINCT 物化 + migrate-to-mysql.sh 去 Go dl302 残留）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import sqlalchemy as sa
from sqlalchemy.dialects import mysql


REPO_FORK = Path(__file__).resolve().parents[2]
MIGRATION_20260905 = REPO_FORK / "backend" / "alembic" / "versions" / "20260905_audit_actor_orphan.py"
MIGRATE_SH = REPO_FORK / "migrate-to-mysql.sh"


def _load_20260905():
    spec = importlib.util.spec_from_file_location("mig_20260905", MIGRATION_20260905)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_20260905_mysql_dialect_sql_uses_no_double_quotes_and_materializes_self_fk(monkeypatch):
    """在模拟 MySQL 8.0 方言下运行 20260905 upgrade()：
    - 绝不出现双引号标识符（MySQL 非 ANSI_QUOTES 会报 1064）；
    - 自引用外键（tbl == rtbl）必须使用 SELECT DISTINCT 派生表阻止 MySQL 8.0 derived_merge 报 1093。
    """
    mod = _load_20260905()
    executed_sql: list[str] = []

    class _FakeBind:
        dialect = mysql.dialect()

        def execute(self, stmt):
            executed_sql.append(str(stmt))
            return SimpleNamespace(rowcount=0)

    class _FakeInspector:
        def has_table(self, name: str) -> bool:
            return name in {"audit_logs", "users", "tree_nodes"}

        def get_table_names(self) -> list[str]:
            return ["audit_logs", "tree_nodes", "users"]

        def get_columns(self, table: str) -> list[dict]:
            if table == "audit_logs":
                return [{"name": "id", "nullable": False}, {"name": "actor_user_id", "nullable": True}]
            if table == "users":
                return [{"name": "id", "nullable": False}]
            if table == "tree_nodes":
                return [{"name": "id", "nullable": False}, {"name": "parent_id", "nullable": True}]
            return []

        def get_foreign_keys(self, table: str) -> list[dict]:
            if table == "audit_logs":
                return [
                    {
                        "constrained_columns": ["actor_user_id"],
                        "referred_table": "users",
                        "referred_columns": ["id"],
                        "options": {"ondelete": "SET NULL"},
                    }
                ]
            if table == "tree_nodes":
                return [
                    {
                        "constrained_columns": ["parent_id"],
                        "referred_table": "tree_nodes",
                        "referred_columns": ["id"],
                        "options": {"ondelete": "SET NULL"},
                    }
                ]
            return []

    fake_bind = _FakeBind()
    monkeypatch.setattr(mod.op, "get_bind", lambda: fake_bind)
    monkeypatch.setattr(mod.sa, "inspect", lambda _b: _FakeInspector())

    mod.upgrade()

    assert executed_sql, "expected cleanup SQL statements"
    for sql in executed_sql:
        assert '"' not in sql, f"MySQL unsafe double-quoted identifier in SQL: {sql}"
    self_ref_sqls = [s for s in executed_sql if "tree_nodes" in s]
    assert self_ref_sqls, "expected self-referencing FK SQL for tree_nodes"
    assert any("SELECT DISTINCT" in s and "AS _fk_ref" in s for s in self_ref_sqls), self_ref_sqls


def test_20260905_sqlite_real_execution_cleans_audit_and_self_fk(tmp_path: Path, monkeypatch):
    """在真实 SQLite 引擎上验证 20260905 能正常清理 audit_logs 孤儿与自引用孤儿外键。"""
    mod = _load_20260905()
    db_file = tmp_path / "orphan_test.db"
    eng = sa.create_engine(f"sqlite:///{db_file}", future=True)
    try:
        with eng.begin() as conn:
            conn.execute(sa.text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
            conn.execute(
                sa.text(
                    "CREATE TABLE audit_logs ("
                    "id INTEGER PRIMARY KEY, "
                    "actor_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL)"
                )
            )
            conn.execute(
                sa.text(
                    "CREATE TABLE tree_nodes ("
                    "id INTEGER PRIMARY KEY, "
                    "parent_id INTEGER, "
                    "FOREIGN KEY(parent_id) REFERENCES tree_nodes(id) ON DELETE SET NULL)"
                )
            )
            conn.execute(sa.text("INSERT INTO users (id) VALUES (1)"))
            conn.execute(sa.text("INSERT INTO audit_logs (id, actor_user_id) VALUES (10, 1), (11, 999)"))
            conn.execute(sa.text("INSERT INTO tree_nodes (id, parent_id) VALUES (1, NULL), (2, 1), (3, 888)"))

            monkeypatch.setattr(mod.op, "get_bind", lambda: conn)
            mod.upgrade()

            audit_rows = conn.execute(sa.text("SELECT id, actor_user_id FROM audit_logs ORDER BY id")).fetchall()
            tree_rows = conn.execute(sa.text("SELECT id, parent_id FROM tree_nodes ORDER BY id")).fetchall()
            assert audit_rows == [(10, 1), (11, None)]
            assert tree_rows == [(1, None), (2, 1), (3, None)]
    finally:
        eng.dispose()


def test_migrate_to_mysql_sh_lf_and_no_legacy_go_dl302():
    """migrate-to-mysql.sh 必须保持 Linux LF 换行且移除已废弃的 Go /app/dl302 强依赖。"""
    raw = MIGRATE_SH.read_bytes()
    assert b"\r\n" not in raw, "migrate-to-mysql.sh must use LF line endings"
    text = raw.decode("utf-8")
    assert "init-store" not in text
    assert "dl302-master-linux" not in text
    assert "alembic upgrade head" in text
    assert "migrate_sqlite_to_mysql.py" in text
