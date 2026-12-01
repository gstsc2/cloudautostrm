"""v2.5.0 平台与可观测性全功能回归测试：
F-037 运行日志中心、F-038 全局调度与配额、F-005 工作流跨进程 DB 锁、
F-047 Prometheus 指标与探针、F-043 备份恢复、F-050 配置即代码、
F-048 会话管理、F-053 播放会话日志、F-054 片头缓存加速、F-039 STRM 死链巡检，
以及 Alembic 单 head 升降级与 MySQL 8.0 DDL 合规检查。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import time
import zipfile

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import BigInteger, String, Text, create_engine, inspect

from app.core.security import create_access_token, hash_refresh_token
from app.db.base import Base
from app.db.session import SessionLocal
from app.main import app
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.models.workflow import Workflow
from app.models.workflow_lock import WorkflowTaskLock
from app.services import backup_restore, operation_logs, playback_accel, quota_scheduler, strm_health
from app.services.workflows import engine as wf_engine


def _admin_headers() -> tuple[dict[str, str], int]:
    from app.core.deps import load_user_roles_permissions
    from app.core.security import hash_password
    from app.models.role import Role
    from app.services.setup import ensure_permissions_and_roles

    with SessionLocal() as db:
        ensure_permissions_and_roles(db)
        user = db.query(User).filter(User.username == "admin").first()
        if user is None:
            user = User(
                username="admin",
                email="admin@pytest.local",
                hashed_password=hash_password("AdminPass123!"),
                is_active=True,
            )
            db.add(user)
            db.flush()
            admin_role = db.query(Role).filter(Role.name == "admin").first()
            if admin_role is not None:
                user.roles.append(admin_role)
            db.commit()
        _roles, perms = load_user_roles_permissions(db, user.id)
        token = create_access_token(subject=str(user.id), permissions=perms)
        return {"Authorization": f"Bearer {token}"}, int(user.id)


# ==================== 1. Alembic 单 head、升降级幂等与 MySQL 8.0 DDL 校验 ====================
def test_alembic_single_head_upgrade_downgrade_and_mysql_ddl_rules(tmp_path):
    import os
    import subprocess
    import sys

    backend_dir = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("prepend_sys_path", str(backend_dir))

    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"必须维持单一 head，实际：{heads}"
    assert script.get_revision("20260830_ops_logs_sessions_backup") is not None

    db_file = tmp_path / "fresh_v250.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    env = {**os.environ, "DATABASE_URL": db_url, "XXM_TESTING": "1"}

    # 在子进程中对全新空库执行 upgrade head → downgrade 20260829 → upgrade head
    res_up1 = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(backend_dir), env=env, capture_output=True, text=True)
    assert res_up1.returncode == 0, res_up1.stderr
    eng = create_engine(db_url)
    insp = inspect(eng)
    tables = set(insp.get_table_names())
    assert {"operation_logs", "operation_log_entries", "workflow_task_locks"}.issubset(tables)
    pb_cols = {c["name"] for c in insp.get_columns("playback_records")}
    assert {"session_id", "method", "bytes_sent", "resolve_ok", "resolve_reason"}.issubset(pb_cols)

    res_dn = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "20260829_monitor_locks_and_crypto"],
        cwd=str(backend_dir),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res_dn.returncode == 0, res_dn.stderr
    insp2 = inspect(eng)
    assert "operation_logs" not in set(insp2.get_table_names())

    res_up2 = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(backend_dir), env=env, capture_output=True, text=True)
    assert res_up2.returncode == 0, res_up2.stderr
    eng.dispose()

    # MySQL 8.0 DDL 静态红线：新增模型无 Text server_default、索引 String <= 512、bytes_sent 为 BigInteger
    for tbl_name in ("operation_logs", "operation_log_entries", "workflow_task_locks", "playback_records"):
        tbl = Base.metadata.tables[tbl_name]
        indexed_cols = {col.name for idx in tbl.indexes for col in idx.columns}
        for col in tbl.columns:
            if isinstance(col.type, Text):
                assert col.server_default is None, f"{tbl_name}.{col.name} Text 列禁止 server_default"
            if col.name in indexed_cols and isinstance(col.type, String):
                assert col.type.length is not None and col.type.length <= 512, (
                    f"{tbl_name}.{col.name} 索引列长度超出 MySQL 8.0 安全上限 512"
                )
    assert isinstance(Base.metadata.tables["playback_records"].columns["bytes_sent"].type, BigInteger)


# ==================== 2. F-037 运行日志中心 ====================
def test_f037_operation_logs_lifecycle():
    headers, _ = _admin_headers()
    with SessionLocal() as db:
        log_id = int(
            operation_logs.write_operation_log(
                db,
                module="dl302_strm",
                action="rebuild:auto",
                status="success",
                trigger="pytest",
                target_type="strm",
                target_name="/strm",
                summary="pytest 生成 42 个 STRM",
                duration_ms=123,
                detail={"generated_files": 42},
                entries=[{"level": "info", "message": "step 1 done"}],
            )
            or 0
        )
        db.commit()
    assert log_id > 0

    client = TestClient(app)
    r_list = client.get("/api/operation-logs?module=dl302_strm&q=42", headers=headers)
    assert r_list.status_code == 200
    body = r_list.json()
    assert body["total"] >= 1
    assert any(it["id"] == log_id for it in body["items"])

    r_sum = client.get("/api/operation-logs/summary?hours=24", headers=headers)
    assert r_sum.status_code == 200
    assert r_sum.json()["total"] >= 1

    r_det = client.get(f"/api/operation-logs/{log_id}", headers=headers)
    assert r_det.status_code == 200
    assert len(r_det.json()["entries"]) == 1

    r_404 = client.get("/api/operation-logs/99999999", headers=headers)
    assert r_404.status_code == 404

    r_purge = client.delete("/api/operation-logs/purge?retention_days=365", headers=headers)
    assert r_purge.status_code == 200 and r_purge.json()["ok"] is True


# ==================== 3. F-038 全局调度与配额中心 ====================
def test_f038_quota_scheduler_api_and_gates():
    headers, _ = _admin_headers()
    client = TestClient(app)

    r_put = client.put(
        "/api/scheduler-quota/config",
        headers=headers,
        json={"global_max_concurrency": 6, "per_account_max_concurrency": 2, "per_account_qps": 10.0},
    )
    assert r_put.status_code == 200
    assert r_put.json()["config"]["global_max_concurrency"] == 6

    r_pause = client.post("/api/scheduler-quota/pause", headers=headers, json={"reason": "维护中"})
    assert r_pause.status_code == 200 and r_pause.json()["config"]["scheduler_paused"] is True

    with SessionLocal() as db:
        assert quota_scheduler.is_scheduler_paused(db) is True

    r_resume = client.post("/api/scheduler-quota/resume", headers=headers)
    assert r_resume.status_code == 200 and r_resume.json()["config"]["scheduler_paused"] is False

    # 验证单账号并发槽位闸门
    with SessionLocal() as db:
        with quota_scheduler.acquire_account_slot("777", timeout_seconds=1.0):
            status_now = quota_scheduler.get_runtime_status(db)
            assert status_now["active_global"] >= 1
            assert status_now["active_by_account"].get("777", 0) >= 1


# ==================== 4. F-005 工作流跨进程数据库锁与启动回收 ====================
def test_f005_workflow_db_lock_and_startup_release():
    with SessionLocal() as db:
        wf = Workflow(
            uid="test-f005-lock-wf",
            name="F005 Lock Test",
            trigger_type="manual",
            on_failure="stop",
            steps_json="[]",
            enabled=True,
        )
        db.add(wf)
        db.flush()
        wid = int(wf.id)

        ev1 = wf_engine._acquire_workflow(wid, db=db, run_id=11)
        assert ev1 is not None
        assert wf_engine.is_workflow_running(wid, db=db) is True
        lock_row = db.get(WorkflowTaskLock, wid)
        assert lock_row is not None and lock_row.run_id == 11

        # 第二次获取互斥冲突
        assert wf_engine._acquire_workflow(wid, db=db, run_id=12) is None

        # 停止信号写回数据库锁行
        assert wf_engine.request_stop_workflow(wid, db=db) is True
        assert wf_engine._is_db_stop_requested(db, wid) is True

        # 模拟重启清理
        released = wf_engine.release_all_workflow_locks_on_startup(db)
        assert released >= 1
        assert wf_engine.is_workflow_running(wid, db=db) is False
        db.rollback()


# ==================== 5. F-047 Prometheus 指标与健康探针 ====================
def test_f047_prometheus_metrics_and_health_probes():
    headers, _ = _admin_headers()
    client = TestClient(app)

    # 默认保持 JSON 向后兼容
    r_json = client.get("/api/metrics", headers=headers)
    assert r_json.status_code == 200
    assert "metrics" in r_json.json()

    # Prometheus exposition text
    r_prom1 = client.get("/api/metrics?format=prometheus", headers=headers)
    assert r_prom1.status_code == 200
    assert "text/plain" in r_prom1.headers.get("content-type", "")
    assert "cloudautostrm_up 1" in r_prom1.text

    r_prom2 = client.get("/api/metrics/prometheus", headers=headers)
    assert r_prom2.status_code == 200
    assert "cloudautostrm_drive_accounts_total" in r_prom2.text

    # 依赖探针汇总
    r_probes = client.get("/api/health/probes", headers=headers)
    assert r_probes.status_code == 200
    pdata = r_probes.json()
    keys = {p["key"] for p in pdata["probes"]}
    assert {"database", "dl302", "drive_accounts", "tmdb", "ai_provider", "media_targets"}.issubset(keys)
    assert "sk-" not in r_probes.text


# ==================== 6. F-043 备份恢复 & F-050 配置即代码 ====================
def test_f043_backup_restore_and_f050_config_as_code(tmp_path, monkeypatch):
    headers, _ = _admin_headers()
    monkeypatch.setattr(backup_restore, "backup_dir", lambda: tmp_path)
    client = TestClient(app)

    # 创建快照
    r_create = client.post("/api/backup/create", headers=headers, json={"tag": "pytest", "include_secrets": False, "confirm": True})
    assert r_create.status_code == 200
    fname = r_create.json()["filename"]
    zip_path = tmp_path / fname
    assert zip_path.exists()
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert {"manifest.json", "config_export.json"}.issubset(names)

    # 列表 + 下载 + 预检恢复
    assert any(it["filename"] == fname for it in client.get("/api/backup/list", headers=headers).json()["items"])
    r_dl = client.get(f"/api/backup/{fname}/download", headers=headers)
    assert r_dl.status_code == 200 and r_dl.content[:2] == b"PK"

    r_dry = client.post(f"/api/backup/{fname}/restore", headers=headers, json={"dry_run": True})
    assert r_dry.status_code == 200 and r_dry.json()["dry_run"] is True

    # 路径穿越防护
    assert client.get("/api/backup/..%2Fevil.zip/download", headers=headers).status_code in (400, 404)
    assert client.post("/api/backup/not-a-zip.txt/restore", headers=headers, json={"dry_run": True}).status_code == 400

    # 删除快照
    r_del = client.delete(f"/api/backup/{fname}", headers=headers)
    assert r_del.status_code == 200 and not zip_path.exists()

    # F-050 配置即代码导出 + dry_run 差异 + 应用
    r_exp = client.get("/api/backup/config-export", headers=headers)
    assert r_exp.status_code == 200
    exported = r_exp.json()
    assert "system_configs" in exported and "schema_version" in exported

    r_imp_dry = client.post(
        "/api/backup/config-import",
        headers=headers,
        json={"config": {"system_configs": {"pytest_v250_flag": "enabled"}}, "dry_run": True},
    )
    assert r_imp_dry.status_code == 200 and r_imp_dry.json()["dry_run"] is True

    r_imp_apply = client.post(
        "/api/backup/config-import",
        headers=headers,
        json={"config": {"system_configs": {"pytest_v250_flag": "enabled"}}, "dry_run": False},
    )
    assert r_imp_apply.status_code == 200 and r_imp_apply.json()["ok"] is True


# ==================== 7. F-048 安全状态与会话管理 ====================
def test_f048_security_status_and_sessions():
    headers, uid = _admin_headers()
    client = TestClient(app)

    r_sec = client.get("/api/backup/security-status", headers=headers)
    assert r_sec.status_code == 200
    assert "fernet_enabled" in r_sec.json()

    # 写入一个临时活跃 refresh token 验证列表与踢下线
    with SessionLocal() as db:
        rt = RefreshToken(
            user_id=uid,
            token_hash=hash_refresh_token(f"pytest-sess-{time.time_ns()}"),
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            ip="192.168.1.88",
            user_agent="pytest-agent",
        )
        db.add(rt)
        db.commit()
        tid = int(rt.id)

    r_list = client.get("/api/auth/sessions", headers=headers)
    assert r_list.status_code == 200
    items = r_list.json()["items"]
    assert any(s["id"] == tid for s in items)
    assert "token_hash" not in r_list.text

    r_rev = client.delete(f"/api/auth/sessions/{tid}", headers=headers)
    assert r_rev.status_code == 200 and r_rev.json()["revoked_id"] == tid
    assert client.delete("/api/auth/sessions/99999999", headers=headers).status_code == 404


# ==================== 8. F-053 播放日志会话化 ====================
def test_f053_playback_sessions_aggregation():
    headers, _ = _admin_headers()
    client = TestClient(app)
    uniq = f"Dune_{time.time_ns()}"

    batch_lines = [
        {
            "method": "GET",
            "uri": f"/dl/quark/Movies/{uniq}.mkv",
            "status": 206,
            "bytes_sent": 4194304,
            "request_time": "0.420",
            "upstream_connect_time": "0.010",
            "upstream_header_time": "0.080",
            "upstream_response_time": "0.410",
            "client_ip": "10.0.0.99",
            "user_agent": "Infuse-Direct/7.8",
        },
        {
            "method": "GET",
            "uri": f"/dl/quark/Movies/{uniq}.mkv",
            "status": 206,
            "bytes_sent": 8388608,
            "request_time": "0.600",
            "upstream_connect_time": "0.005",
            "upstream_header_time": "0.060",
            "upstream_response_time": "0.590",
            "client_ip": "10.0.0.99",
            "user_agent": "-",
        },
    ]
    r_ing = client.post("/api/playback/ingest", headers=headers, json={"lines": batch_lines})
    assert r_ing.status_code == 200 and r_ing.json()["ingested"] == 2

    r_sess = client.get("/api/playback/sessions?hours=24", headers=headers)
    assert r_sess.status_code == 200
    dune_sessions = [s for s in r_sess.json()["items"] if uniq in s["media_title"] and s["client_ip"] == "10.0.0.99"]
    assert len(dune_sessions) == 1
    sess = dune_sessions[0]
    assert sess["request_count"] == 2
    assert sess["bytes_sent"] == 4194304 + 8388608
    assert sess["client"] == "Infuse"
    assert sess["resolve_ok"] is True


# ==================== 9. F-054 片头首段 LRU 缓存与加速配置 ====================
def test_f054_playback_accel_head_cache_and_api(tmp_path, monkeypatch):
    headers, _ = _admin_headers()
    monkeypatch.setattr(playback_accel, "head_cache_dir", lambda: tmp_path)
    client = TestClient(app)

    r_put = client.put(
        "/api/playback/accel-config",
        headers=headers,
        json={"head_cache_enabled": True, "head_cache_mb_per_file": 24, "head_cache_max_total_mb": 1024, "prefetch_chunks": 2},
    )
    assert r_put.status_code == 200
    assert r_put.json()["head_cache_mb_per_file"] == 24

    # LRU 写入与范围命中
    playback_accel.put_head_chunk("/dl/quark/test_movie.mkv", b"0123456789ABCDEF", max_total_mb=10)
    sliced = playback_accel.get_head_chunk_slice("/dl/quark/test_movie.mkv", 2, 7)
    assert sliced == b"234567"
    assert playback_accel.get_head_chunk_slice("/dl/quark/not_exists.mkv", 0, 10) is None

    r_stats = client.get("/api/playback/stream-cache-stats", headers=headers)
    assert r_stats.status_code == 200
    assert r_stats.json()["files"] == 1
    assert r_stats.json()["hits"] >= 1

    r_clr = client.post("/api/playback/stream-cache/clear", headers=headers)
    assert r_clr.status_code == 200 and r_clr.json()["removed_files"] == 1


# ==================== 10. F-039 STRM 死链巡检 ====================
def test_f039_strm_health_check_detects_broken_and_api(tmp_path):
    headers, _ = _admin_headers()
    (tmp_path / "good.strm").write_text("http://127.0.0.1:9000/dl/quark/good.mkv\n", encoding="utf-8")
    (tmp_path / "empty.strm").write_text("", encoding="utf-8")
    (tmp_path / "badurl.strm").write_text("ftp://invalid-scheme/file.mkv\n", encoding="utf-8")

    with SessionLocal() as db:
        res = strm_health.run_strm_health_check(db, strm_root=tmp_path, probe_http=False, auto_heal=False)
        db.commit()
    assert res["checked"] == 3
    assert res["broken"] >= 2
    broken_paths = {b["rel_path"] for b in res["broken_items"]}
    assert "empty.strm" in broken_paths
    assert "badurl.strm" in broken_paths

    client = TestClient(app)
    r_api = client.post("/api/dl302/strm/health-check", headers=headers, json={"probe_http": False, "auto_heal": False, "limit": 50})
    assert r_api.status_code == 200
    assert "checked" in r_api.json()
