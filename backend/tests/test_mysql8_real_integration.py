"""Priority 1: 真实 MySQL 8.0 专项集成测试（7 大防回归场景，零 Mock 数据库）。

强门控约定（反伪绿）：
- 本地 Windows 未配置真实 MySQL 8.0 时默认 `SKIPPED`；
- 在 CI 或隔离验证环境中设置 `REQUIRE_MYSQL_INTEGRATION=1` 时，若未提供 `TEST_MYSQL_URL` / MySQL `DATABASE_URL` 则立即 `FAILED`，绝不静默跳过伪绿。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import unquote, urlparse, urlunparse
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import delete, select, text
from sqlalchemy.orm import sessionmaker


BACKEND_DIR = Path(__file__).resolve().parents[1]


def _resolve_mysql_url() -> str:
    url = (os.environ.get("TEST_MYSQL_URL") or "").strip()
    if not url:
        cand = (os.environ.get("DATABASE_URL") or "").strip()
        if cand.lower().startswith("mysql"):
            url = cand
    if not url:
        if os.environ.get("REQUIRE_MYSQL_INTEGRATION") == "1":
            pytest.fail("REQUIRE_MYSQL_INTEGRATION=1 但未提供 TEST_MYSQL_URL / mysql DATABASE_URL")
        pytest.skip("未配置真实 MySQL 8.0 连接，本地 Windows 默认跳过")
    return url


def _replace_mysql_db_name(mysql_url: str, new_db_name: str) -> str:
    parsed = urlparse(mysql_url)
    return urlunparse(parsed._replace(path=f"/{new_db_name}"))


@pytest.fixture(scope="module")
def mysql_url() -> str:
    return _resolve_mysql_url()


@pytest.fixture(scope="module")
def mysql_engine(mysql_url: str):
    eng = sa.create_engine(
        mysql_url,
        future=True,
        isolation_level="READ COMMITTED",
        pool_pre_ping=True,
        pool_size=8,
        max_overflow=8,
    )
    try:
        with eng.connect() as conn:
            ver = conn.execute(text("SELECT VERSION()")).scalar()
            assert ver, "Unable to query MySQL VERSION()"
        yield eng
    finally:
        eng.dispose()


@pytest.fixture(scope="module")
def mysql_session_factory(mysql_engine):
    return sessionmaker(bind=mysql_engine, autocommit=False, autoflush=False, future=True)


def _create_temp_drive_account(db, *, drive_type: str = "115"):
    from app.models.drive_account import DriveAccount

    acc = DriveAccount(
        name=f"mysql8_ci_{uuid.uuid4().hex[:10]}",
        drive_type=drive_type,
        cookie="ci_dummy_cookie=1",
        enabled=True,
    )
    db.add(acc)
    db.commit()
    db.refresh(acc)
    return acc


def _cleanup_drive_account(db, account_id: int) -> None:
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache

    db.execute(delete(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == int(account_id)))
    db.execute(delete(DriveAccount).where(DriveAccount.id == int(account_id)))
    db.commit()


def test_mysql8_lsdir_ci_unique_and_variable_length_rename(mysql_session_factory):
    """场景 1（B-10 / P1-R7）：MySQL 8.0 utf8mb4_0900_ai_ci 唯一索引碰撞免疫 + 纯大小写/变长前缀改名零自删。"""
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services.drive_account_lsdir_cache import (
        relocate_lsdir_cache_entry,
        upsert_drive_account_lsdir_items,
    )

    db = mysql_session_factory()
    acc = _create_temp_drive_account(db, drive_type="115")
    try:
        assert db.bind.dialect.name == "mysql"

        # 1) 同批写入大小写、NFC/NFD 重音、德语变长连字碰撞，断言零 1062 Duplicate entry
        upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="115",
            parent_fid="root_ci",
            parent_path="/影视",
            items=[
                {"fid": "d1", "name": "Drama", "is_dir": True},
                {"fid": "d2", "name": "drama", "is_dir": True},
                {"fid": "c1", "name": "Café", "is_dir": True},
                {"fid": "c2", "name": "Cafe\u0301", "is_dir": True},
                {"fid": "s1", "name": "Straße", "is_dir": True},
                {"fid": "s2", "name": "Strasse", "is_dir": True},
            ],
            prune_missing=False,
        )
        db.commit()

        # 跨批再次写入大小写/重音/德语变长异写，验证复用已有碰撞行零 1062
        upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="115",
            parent_fid="root_ci",
            parent_path="/影视",
            items=[
                {"fid": "d2", "name": "DRAMA", "is_dir": True},
                {"fid": "c2", "name": "Café", "is_dir": True},
                {"fid": "s2", "name": "Straße", "is_dir": True},
            ],
            prune_missing=False,
        )
        db.commit()

        # 2) 构建独立子树测试纯大小写改名与变长前缀改名
        _cleanup_drive_account(db, acc.id)
        acc = _create_temp_drive_account(db, drive_type="115")

        upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="115",
            parent_fid="root_m",
            parent_path="/影视",
            items=[
                {"fid": "dir_drama", "name": "drama", "is_dir": True},
                {"fid": "dir_strasse", "name": "Straße", "is_dir": True},
                {"fid": "dir_old_target", "name": "OldTarget", "is_dir": True},
            ],
            prune_missing=False,
        )
        upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="115",
            parent_fid="dir_drama",
            parent_path="/影视/drama",
            items=[{"fid": "f_drama_1", "name": "ep01.mkv", "is_dir": False, "size": 1024}],
            prune_missing=False,
        )
        upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="115",
            parent_fid="dir_strasse",
            parent_path="/影视/Straße",
            items=[{"fid": "dir_strasse_s01", "name": "Season 01", "is_dir": True}],
            prune_missing=False,
        )
        upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="115",
            parent_fid="dir_strasse_s01",
            parent_path="/影视/Straße/Season 01",
            items=[{"fid": "f_strasse_1", "name": "ep01.mkv", "is_dir": False, "size": 2048}],
            prune_missing=False,
        )
        upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="115",
            parent_fid="dir_old_target",
            parent_path="/影视/OldTarget",
            items=[{"fid": "f_stale", "name": "stale.mkv", "is_dir": False, "size": 512}],
            prune_missing=False,
        )
        db.commit()

        # 纯大小写改名：/影视/drama -> /影视/Drama，后代必须完好保留（零自删）
        relocate_lsdir_cache_entry(
            db,
            account_id=acc.id,
            old_full_path="/影视/drama",
            new_full_path="/影视/Drama",
            is_dir=True,
        )
        db.commit()
        paths_after_case = set(
            db.execute(
                select(DriveAccountLsdirCache.full_path).where(DriveAccountLsdirCache.account_id == acc.id)
            )
            .scalars()
            .all()
        )
        assert "/影视/Drama" in paths_after_case
        assert "/影视/Drama/ep01.mkv" in paths_after_case

        # 变长前缀改名：/影视/Straße -> /影视/Strasse_2026，后代全部精确改写
        relocate_lsdir_cache_entry(
            db,
            account_id=acc.id,
            old_full_path="/影视/Straße",
            new_full_path="/影视/Strasse_2026",
            is_dir=True,
        )
        db.commit()
        paths_after_varlen = set(
            db.execute(
                select(DriveAccountLsdirCache.full_path).where(DriveAccountLsdirCache.account_id == acc.id)
            )
            .scalars()
            .all()
        )
        assert "/影视/Strasse_2026" in paths_after_varlen
        assert "/影视/Strasse_2026/Season 01" in paths_after_varlen
        assert "/影视/Strasse_2026/Season 01/ep01.mkv" in paths_after_varlen
        assert "/影视/Straße" not in paths_after_varlen

        # 迁入已存在旧残余目录 /影视/OldTarget，清旧并迁入无 1062
        relocate_lsdir_cache_entry(
            db,
            account_id=acc.id,
            old_full_path="/影视/Strasse_2026",
            new_full_path="/影视/OldTarget",
            is_dir=True,
        )
        db.commit()
        paths_after_merge = set(
            db.execute(
                select(DriveAccountLsdirCache.full_path).where(DriveAccountLsdirCache.account_id == acc.id)
            )
            .scalars()
            .all()
        )
        assert "/影视/OldTarget" in paths_after_merge
        assert "/影视/OldTarget/Season 01/ep01.mkv" in paths_after_merge
        assert "/影视/OldTarget/stale.mkv" not in paths_after_merge
    finally:
        _cleanup_drive_account(db, acc.id)
        db.close()


def test_mysql8_like_escape_protects_sibling_dirs(mysql_session_factory):
    """场景 2（B-12）：真实 MySQL 8.0 SQL LIKE 通配符转义（_ 与 %）绝不误删兄弟目录。"""
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services.drive_account_lsdir_cache import (
        delete_drive_account_lsdir_cache_subtree_by_path,
        upsert_drive_account_lsdir_items,
    )

    db = mysql_session_factory()
    acc = _create_temp_drive_account(db, drive_type="115")
    try:
        upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="115",
            parent_fid="root_like",
            parent_path="/影视",
            items=[
                {"fid": "d_ut", "name": "2024_Temp", "is_dir": True},
                {"fid": "d_ht", "name": "2024-Temp", "is_dir": True},
                {"fid": "d_pct", "name": "100%Real", "is_dir": True},
                {"fid": "d_xr", "name": "100XReal", "is_dir": True},
            ],
            prune_missing=False,
        )
        for pfid, ppath, fid, fname in [
            ("d_ut", "/影视/2024_Temp", "f_a", "a.mkv"),
            ("d_ht", "/影视/2024-Temp", "f_b", "b.mkv"),
            ("d_pct", "/影视/100%Real", "f_c", "c.mkv"),
            ("d_xr", "/影视/100XReal", "f_d", "d.mkv"),
        ]:
            upsert_drive_account_lsdir_items(
                db,
                account_id=acc.id,
                drive_type="115",
                parent_fid=pfid,
                parent_path=ppath,
                items=[{"fid": fid, "name": fname, "is_dir": False, "size": 100}],
                prune_missing=False,
            )
        db.commit()

        delete_drive_account_lsdir_cache_subtree_by_path(db, account_id=acc.id, full_path="/影视/2024_Temp")
        delete_drive_account_lsdir_cache_subtree_by_path(db, account_id=acc.id, full_path="/影视/100%Real")
        db.commit()

        remaining = set(
            db.execute(
                select(DriveAccountLsdirCache.full_path).where(DriveAccountLsdirCache.account_id == acc.id)
            )
            .scalars()
            .all()
        )
        assert "/影视/2024-Temp/b.mkv" in remaining
        assert "/影视/100XReal/d.mkv" in remaining
        assert "/影视/2024_Temp/a.mkv" not in remaining
        assert "/影视/100%Real/c.mkv" not in remaining
    finally:
        _cleanup_drive_account(db, acc.id)
        db.close()


def test_mysql8_upsert_sync_execution_file_and_wide_columns(mysql_session_factory):
    """场景 3：真实 MySQL ON DUPLICATE KEY UPDATE + 中文宽路径/MEDIUMTEXT/SystemConfig/AgentMessage 边界。"""
    from app.extensions.runtime.sync_executor_dl302 import Dl302SyncExecutor
    from app.models.ai_agent import AgentMessage, AgentSession
    from app.models.audit_log import AuditLog
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.models.sync_execution import SyncExecution
    from app.models.sync_execution_file import SyncExecutionFile
    from app.models.sync_task import SyncTask
    from app.models.system_config import SystemConfig

    db = mysql_session_factory()
    acc = _create_temp_drive_account(db, drive_type="115")
    uid = f"ci_{uuid.uuid4().hex[:12]}"
    cfg_key = f"ci_wide_{uuid.uuid4().hex[:10]}"
    task_id: int | None = None
    audit_id: int | None = None
    sess_id: int | None = None
    try:
        # 1) SyncExecutionFile MySQL on_duplicate_key_update 实测
        task = SyncTask(
            uid=uid,
            name=f"MySQL8 Upsert {uid}",
            source_type="drive",
            source_path="/src",
            target_type="drive",
            target_path="/dst",
            mode="one_way",
        )
        db.add(task)
        db.flush()
        task_id = task.id

        exe = SyncExecution(sync_task_id=task.id, status="running")
        db.add(exe)
        db.flush()

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        p1 = {
            "sync_execution_id": exe.id,
            "path": "/影视/电影/测试影片_4K_HDR.mkv",
            "action": "copy",
            "status": "syncing",
            "size": 1024,
            "message": "first",
            "updated_at": now,
            "created_at": now,
        }
        p2 = {
            **p1,
            "status": "success",
            "size": 4096,
            "message": "second_updated",
        }
        db.execute(Dl302SyncExecutor._build_sync_execution_file_upsert_stmt(p1, dialect_name="mysql"))
        db.execute(Dl302SyncExecutor._build_sync_execution_file_upsert_stmt(p2, dialect_name="mysql"))
        db.commit()

        rows = (
            db.execute(
                select(SyncExecutionFile).where(SyncExecutionFile.sync_execution_id == exe.id)
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].status == "success"
        assert rows[0].size == 4096
        assert rows[0].message == "second_updated"

        # 2) DriveAccountLsdirCache 中文宽路径（接近 700 字符，测试 MySQL String(750) 索引边界）
        long_seg = "繁星剧集超长名称测试" * 20  # 200 chars
        wide_path = f"/{long_seg}/{long_seg}/{long_seg}/ep01.mkv"  # ~612 chars < 750
        assert len(wide_path) > 600 and len(wide_path) < 740
        cache_row = DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            parent_fid="wide_parent",
            fid="wide_fid_1",
            full_path=wide_path,
            name="ep01.mkv",
            is_dir=False,
            size=5 * 1024 * 1024 * 1024,  # > 4GiB BigInteger
        )
        db.add(cache_row)

        # 3) AuditLog MEDIUMTEXT (> 80 KiB，超过普通 MySQL TEXT 64 KiB 上限)
        big_detail = "中" * 30_000  # 90,000 bytes UTF-8
        assert len(big_detail.encode("utf-8")) > 80_000
        audit_row = AuditLog(
            actor_type="system",
            category="ci",
            action="ci.mysql8.wide_payload",
            summary="wide detail check",
            detail=big_detail,
            success=True,
        )
        db.add(audit_row)
        db.flush()
        audit_id = audit_row.id

        # 4) SystemConfig EncryptedText + AgentSession / AgentMessage UTF-8 mb4（含 4 字节 Emoji）
        cfg_row = SystemConfig(config_key=cfg_key, config_json='{"emoji":"🎬","note":"mysql8_utf8mb4_ok"}')
        db.add(cfg_row)

        ag_sess = AgentSession(user_id=999001, title="CI 宽字符会话 🎬")
        db.add(ag_sess)
        db.flush()
        sess_id = ag_sess.id
        ag_msg = AgentMessage(
            session_id=ag_sess.id,
            role="assistant",
            content=("测试消息🎬" * 2000),
        )
        db.add(ag_msg)
        db.commit()

        db.expire_all()
        reloaded_audit = db.get(AuditLog, audit_id)
        assert reloaded_audit is not None and len(reloaded_audit.detail or "") == 30_000
        reloaded_cfg = db.execute(select(SystemConfig).where(SystemConfig.config_key == cfg_key)).scalar_one()
        assert "🎬" in (reloaded_cfg.config_json or "")
        reloaded_msg = db.execute(select(AgentMessage).where(AgentMessage.session_id == sess_id)).scalar_one()
        assert reloaded_msg.content and "🎬" in reloaded_msg.content
    finally:
        if sess_id is not None:
            db.execute(delete(AgentMessage).where(AgentMessage.session_id == sess_id))
            db.execute(delete(AgentSession).where(AgentSession.id == sess_id))
        if audit_id is not None:
            db.execute(delete(AuditLog).where(AuditLog.id == audit_id))
        db.execute(delete(SystemConfig).where(SystemConfig.config_key == cfg_key))
        if task_id is not None:
            db.execute(delete(SyncTask).where(SyncTask.id == task_id))
        _cleanup_drive_account(db, acc.id)
        db.close()


def test_mysql8_concurrent_writes_read_committed_and_retry(mysql_session_factory):
    """场景 4：4 线程独立 MySQL 会话并发写入 + READ COMMITTED 可见性 + with_db_retry 零未捕获死锁。"""
    from app.db.session import with_db_retry
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.models.system_config import SystemConfig
    from app.services.drive_account_lsdir_cache import upsert_drive_account_lsdir_items

    setup_db = mysql_session_factory()
    acc = _create_temp_drive_account(setup_db, drive_type="115")
    account_id = int(acc.id)
    shared_key = f"ci_rc_{uuid.uuid4().hex[:10]}"
    try:
        # 1) 验证 READ COMMITTED 隔离级别：会话 A 持开放事务期间能看到会话 B 新提交结果
        setup_db.add(SystemConfig(config_key=shared_key, config_json='{"ver": 1}'))
        setup_db.commit()

        sess_a = mysql_session_factory()
        sess_b = mysql_session_factory()
        try:
            row_a1 = sess_a.execute(select(SystemConfig).where(SystemConfig.config_key == shared_key)).scalar_one()
            assert '"ver": 1' in (row_a1.config_json or "")

            row_b = sess_b.execute(select(SystemConfig).where(SystemConfig.config_key == shared_key)).scalar_one()
            row_b.config_json = '{"ver": 2}'
            sess_b.commit()

            sess_a.expire_all()
            row_a2 = sess_a.execute(select(SystemConfig).where(SystemConfig.config_key == shared_key)).scalar_one()
            assert '"ver": 2' in (row_a2.config_json or ""), "Expected READ COMMITTED visibility across MySQL sessions"
        finally:
            sess_a.close()
            sess_b.close()

        # 2) 4 线程并发各自打开独立 Session 写入不同路径与共享 SystemConfig
        def _worker(worker_idx: int) -> int:
            wdb = mysql_session_factory()
            try:
                for step in range(4):
                    def _do_write() -> None:
                        upsert_drive_account_lsdir_items(
                            wdb,
                            account_id=account_id,
                            drive_type="115",
                            parent_fid=f"pf_{worker_idx}",
                            parent_path=f"/并发/w{worker_idx}",
                            items=[
                                {
                                    "fid": f"f_{worker_idx}_{step}",
                                    "name": f"ep_{step:02d}.mkv",
                                    "is_dir": False,
                                    "size": 1000 + step,
                                }
                            ],
                            prune_missing=False,
                        )
                        cfg = wdb.execute(
                            select(SystemConfig).where(SystemConfig.config_key == shared_key)
                        ).scalar_one()
                        cfg.config_json = f'{{"worker": {worker_idx}, "step": {step}}}'
                        wdb.commit()

                    with_db_retry(
                        wdb,
                        _do_write,
                        attempts=5,
                        base_delay=0.1,
                        module="mysql8_ci",
                        action=f"concurrent_w{worker_idx}",
                    )
                return worker_idx
            finally:
                wdb.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_worker, range(4)))
        assert sorted(results) == [0, 1, 2, 3]

        setup_db.expire_all()
        written_count = (
            setup_db.execute(
                select(sa.func.count())
                .select_from(DriveAccountLsdirCache)
                .where(DriveAccountLsdirCache.account_id == account_id)
            ).scalar()
            or 0
        )
        assert int(written_count) == 16
    finally:
        setup_db.rollback()
        setup_db.execute(delete(SystemConfig).where(SystemConfig.config_key == shared_key))
        _cleanup_drive_account(setup_db, account_id)
        setup_db.close()


def test_mysql8_datetime_roundtrip_and_mtime_prune_compat(mysql_session_factory):
    """场景 5：MySQL 8.0 DATETIME naive 回读与 aware datetime 传入 mtime_prune 零 TypeError 且叶子剪枝准确。"""
    from app.services.drive_account_lsdir_cache import upsert_drive_account_lsdir_items
    from app.services.lsdir_engine.mtime_prune import (
        select_prunable_child_paths,
        snapshot_existing_child_dir_mtimes,
    )

    db = mysql_session_factory()
    acc = _create_temp_drive_account(db, drive_type="cloud189")
    remote_ts = datetime(2026, 12, 1, 10, 20, 30, tzinfo=timezone.utc)
    remote_ts_changed = datetime(2026, 12, 1, 10, 20, 31, tzinfo=timezone.utc)
    try:
        upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="cloud189",
            parent_fid="root_mt",
            parent_path="/电影",
            items=[
                {"fid": "leaf_fid", "name": "DemoLeaf", "is_dir": True, "updated_at": remote_ts},
                {"fid": "mid_fid", "name": "DemoMiddle", "is_dir": True, "updated_at": remote_ts},
            ],
            prune_missing=False,
        )
        # 叶子目录下仅有视频文件
        upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="cloud189",
            parent_fid="leaf_fid",
            parent_path="/电影/DemoLeaf",
            items=[{"fid": "leaf_file", "name": "movie.mkv", "is_dir": False, "size": 4096}],
            prune_missing=False,
        )
        # 中间目录下包含子目录（B-09 严禁剪枝）
        upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="cloud189",
            parent_fid="mid_fid",
            parent_path="/电影/DemoMiddle",
            items=[{"fid": "mid_sub", "name": "Season 01", "is_dir": True}],
            prune_missing=False,
        )
        db.commit()
        db.expire_all()

        snap = snapshot_existing_child_dir_mtimes(db, account_id=acc.id, parent_fids=["root_mt"])
        assert "/电影/DemoLeaf" in snap
        assert snap["/电影/DemoLeaf"][1] is True
        assert snap["/电影/DemoMiddle"][1] is False

        prunable_same = select_prunable_child_paths(
            [
                {"is_dir": True, "full_path": "/电影/DemoLeaf", "updated_at_remote": remote_ts},
                {"is_dir": True, "full_path": "/电影/DemoMiddle", "updated_at_remote": remote_ts},
            ],
            pre_snapshot=snap,
        )
        assert prunable_same == {"/电影/DemoLeaf"}

        prunable_changed = select_prunable_child_paths(
            [{"is_dir": True, "full_path": "/电影/DemoLeaf", "updated_at_remote": remote_ts_changed}],
            pre_snapshot=snap,
        )
        assert prunable_changed == set()
    finally:
        _cleanup_drive_account(db, acc.id)
        db.close()


def test_mysql8_migrate_sqlite_to_mysql_script_end_to_end(mysql_url: str, tmp_path: Path):
    """场景 6：端到端验证 backend/scripts/migrate_sqlite_to_mysql.py 从真实 SQLite 迁入临时 MySQL 8.0 库。"""
    import pymysql

    src_data_dir = tmp_path / "src_data"
    src_data_dir.mkdir(parents=True, exist_ok=True)
    src_sqlite = src_data_dir / "src.db"

    # 1) 在独立子进程中用 Alembic 建源 SQLite 库
    sqlite_env = {
        **os.environ,
        "APP_DATA_DIR": str(src_data_dir),
        "DB_DRIVER": "sqlite3",
        "DATABASE_URL": f"sqlite:///{src_sqlite.as_posix()}",
        "SQLITE_PATH": str(src_sqlite),
        "XXM_TESTING": "1",
    }
    res_src_mig = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(BACKEND_DIR),
        env=sqlite_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_src_mig.returncode == 0, f"SQLite alembic failed:\n{res_src_mig.stdout}\n{res_src_mig.stderr}"

    # 2) 写入代表性业务行到源 SQLite
    src_eng = sa.create_engine(f"sqlite:///{src_sqlite.as_posix()}", future=True)
    try:
        from app.models.drive_account import DriveAccount
        from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
        from app.models.system_config import SystemConfig
        from app.models.user import User

        SrcSession = sessionmaker(bind=src_eng, autocommit=False, autoflush=False, future=True)
        with SrcSession() as sdb:
            u = User(
                username="mig_tester",
                email="mig_tester@example.com",
                hashed_password="hashed_placeholder_value",
                is_active=True,
            )
            acc = DriveAccount(
                name="mig_115_main",
                drive_type="115",
                cookie="UID=1_A1_1; CID=ci_test; SEID=ci_test",
                enabled=True,
            )
            cfg = SystemConfig(config_key="mig_probe_cfg", config_json='{"enabled": true}')
            sdb.add_all([u, acc, cfg])
            sdb.flush()
            sdb.add_all(
                [
                    DriveAccountLsdirCache(
                        account_id=acc.id,
                        drive_type="115",
                        parent_fid="0",
                        fid="f_m1",
                        full_path="/影视/测试片/ep01.mkv",
                        name="ep01.mkv",
                        is_dir=False,
                        size=123456,
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc.id,
                        drive_type="115",
                        parent_fid="0",
                        fid="f_m2",
                        full_path="/影视/测试片/ep02.mkv",
                        name="ep02.mkv",
                        is_dir=False,
                        size=654321,
                    ),
                ]
            )
            sdb.commit()
    finally:
        src_eng.dispose()

    # 3) 创建临时 MySQL 8.0 目标库并用 Alembic 建表
    parsed = urlparse(mysql_url)
    tmp_db_name = f"cloudautostrm_mig_{uuid.uuid4().hex[:8]}"
    dst_mysql_url = _replace_mysql_db_name(mysql_url, tmp_db_name)

    admin_conn = pymysql.connect(
        host=parsed.hostname or "127.0.0.1",
        port=int(parsed.port or 3306),
        user=unquote(parsed.username or ""),
        password=unquote(parsed.password or ""),
        charset="utf8mb4",
        autocommit=True,
    )
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE `{tmp_db_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci"
            )

        dst_data_dir = tmp_path / "dst_data"
        dst_data_dir.mkdir(parents=True, exist_ok=True)
        mysql_env = {
            **os.environ,
            "APP_DATA_DIR": str(dst_data_dir),
            "DB_DRIVER": "mysql",
            "DATABASE_URL": dst_mysql_url,
            "XXM_TESTING": "1",
        }
        res_dst_mig = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=str(BACKEND_DIR),
            env=mysql_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_dst_mig.returncode == 0, f"MySQL alembic failed:\n{res_dst_mig.stdout}\n{res_dst_mig.stderr}"

        # 4) 执行真实 migrate_sqlite_to_mysql.py
        res_copy = subprocess.run(
            [
                sys.executable,
                "scripts/migrate_sqlite_to_mysql.py",
                "--source",
                str(src_sqlite),
                "--dest-url",
                dst_mysql_url,
                "--wipe",
            ],
            cwd=str(BACKEND_DIR),
            env=mysql_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_copy.returncode == 0, f"migrate_sqlite_to_mysql.py failed:\n{res_copy.stdout}\n{res_copy.stderr}"

        # 5) 核验关键表行数与字段值 100% 一致
        dst_eng = sa.create_engine(dst_mysql_url, future=True)
        try:
            with dst_eng.connect() as conn:
                u_row = conn.execute(text("SELECT username, email FROM users WHERE username = 'mig_tester'")).fetchone()
                assert u_row == ("mig_tester", "mig_tester@example.com")
                a_row = conn.execute(
                    text("SELECT name, drive_type FROM drive_accounts WHERE name = 'mig_115_main'")
                ).fetchone()
                assert a_row == ("mig_115_main", "115")
                c_cnt = conn.execute(
                    text("SELECT COUNT(*) FROM system_configs WHERE config_key = 'mig_probe_cfg'")
                ).scalar()
                assert int(c_cnt or 0) == 1
                ls_paths = {
                    r[0]
                    for r in conn.execute(text("SELECT full_path FROM drive_account_lsdir_cache")).fetchall()
                }
                assert ls_paths == {"/影视/测试片/ep01.mkv", "/影视/测试片/ep02.mkv"}
        finally:
            dst_eng.dispose()
    finally:
        with admin_conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{tmp_db_name}`")
        admin_conn.close()


def test_mysql8_fastapi_app_health_probes_and_backup_dry_run_no_mock(mysql_url: str):
    """场景 7（零 Mock 真实闭环）：不 override get_db，直连真实 MySQL 8.0 验证 /api/health、/api/health/probes、selfcheck 与备份干跑预览。"""
    from fastapi.testclient import TestClient

    from app.core.permissions import AUDIT_READ, TASK_READ, USER_WRITE
    from app.core.security import create_access_token, hash_password
    from app.db.runtime import SessionLocal, driver
    from app.db.session import get_db
    from app.main import app
    from app.models.permission import Permission
    from app.models.role import Role
    from app.models.user import User
    from app.services import backup_restore
    from app.services.selfcheck.checks import check_resources_db_integrity

    assert driver.name == "mysql", (
        f"Expected process runtime driver=='mysql' (got {driver.name!r}); "
        "ensure DB_DRIVER=mysql and DATABASE_URL=mysql+pymysql://... are exported before pytest starts."
    )

    # 零 override get_db：直接向真实 MySQL 8.0 写入测试管理员与权限
    tag = uuid.uuid4().hex[:8]
    username = f"ci_mysql8_admin_{tag}"
    role_name = f"ci_mysql8_role_{tag}"
    created_backup_filename: str | None = None
    created_user_id: int | None = None
    created_role_id: int | None = None

    db = SessionLocal()
    try:
        needed_codes = [TASK_READ, USER_WRITE, AUDIT_READ]
        perms: list[Permission] = []
        for code in needed_codes:
            perm = db.execute(select(Permission).where(Permission.code == code)).scalar_one_or_none()
            if perm is None:
                perm = Permission(code=code, name=code)
                db.add(perm)
                db.flush()
            perms.append(perm)

        role = Role(name=role_name, description="MySQL8 CI temp role")
        role.permissions = perms
        db.add(role)
        db.flush()
        created_role_id = role.id

        user = User(
            username=username,
            email=f"{username}@example.com",
            hashed_password=hash_password("CiMySQL8#Pass123"),
            is_active=True,
        )
        user.roles = [role]
        db.add(user)
        db.commit()
        db.refresh(user)
        created_user_id = user.id

        token = create_access_token(str(user.id), needed_codes)
        headers = {"Authorization": f"Bearer {token}"}

        # 确认未设置 get_db override（严格零 Mock 真实闭环）
        assert get_db not in app.dependency_overrides

        client = TestClient(app)

        # 1) /api/health
        r_health = client.get("/api/health")
        assert r_health.status_code == 200, r_health.text
        body_health = r_health.json()
        assert body_health.get("status") == "ok"
        assert body_health.get("db_connected") is True

        # 2) /api/health/probes（真实认证 + 真实 MySQL 查询）
        r_probes = client.get("/api/health/probes", headers=headers)
        assert r_probes.status_code == 200, r_probes.text
        probes_data = r_probes.json()
        probes_by_key = {p["key"]: p for p in (probes_data.get("probes") or [])}
        assert "database" in probes_by_key
        assert probes_by_key["database"]["ok"] is True

        # 3) selfcheck/checks.py:780 真实 MySQL 分支
        sc_res = check_resources_db_integrity(db)
        assert sc_res["status"] == "pass"
        assert sc_res["evidence"]["dialect"] == "mysql"
        assert "MySQL 连通正常" in sc_res["message"]

        # 4) 备份快照创建 + config_only dry_run=True 预览
        r_create = client.post(
            "/api/backup/create",
            headers=headers,
            json={"confirm": True, "tag": "mysql8ci", "include_secrets": False},
        )
        assert r_create.status_code == 200, r_create.text
        created_backup_filename = r_create.json()["filename"]

        r_dry = client.post(
            f"/api/backup/{created_backup_filename}/restore",
            headers=headers,
            json={"mode": "config_only", "dry_run": True, "confirm": False},
        )
        assert r_dry.status_code == 200, r_dry.text
        dry_body = r_dry.json()
        assert dry_body.get("dry_run") is True
    finally:
        if created_backup_filename:
            try:
                p = backup_restore.validate_backup_filename(created_backup_filename)
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        if created_user_id is not None:
            u_obj = db.get(User, created_user_id)
            if u_obj is not None:
                db.delete(u_obj)
        if created_role_id is not None:
            r_obj = db.get(Role, created_role_id)
            if r_obj is not None:
                db.delete(r_obj)
        db.commit()
        db.close()
