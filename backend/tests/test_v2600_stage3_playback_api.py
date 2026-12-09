"""v2.60.0 Stage 3 后端接口回归测试：first-play-config 校验/审计与双进程 stream-cache-stats 聚合。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core import deps as core_deps
from app.core.permissions import TASK_READ, TASK_WRITE
from app.core.security import create_access_token
from app.db import runtime as db_runtime, session as db_session
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.audit_log import AuditLog
from app.models.permission import Permission
from app.models.role import Role
from app.models.user import User
from app.services import dl2_reverse_proxy, playback_accel, playback_sync


def _make_isolated_db(tmp_path: Path, name: str = "stage3_playback_api.db"):
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    return engine, SessionCls


def _seed_users(SessionCls):
    with SessionCls() as db:
        def _perm(code: str) -> Permission:
            p = db.query(Permission).filter(Permission.code == code).first()
            if p is None:
                p = Permission(code=code, name=code)
                db.add(p)
                db.flush()
            return p

        p_read = _perm(TASK_READ)
        p_write = _perm(TASK_WRITE)

        r_ro = Role(name="s3_ro", description="ro")
        r_ro.permissions.append(p_read)
        r_rw = Role(name="s3_rw", description="rw")
        r_rw.permissions.extend([p_read, p_write])
        db.add_all([r_ro, r_rw])
        db.flush()

        u_ro = User(username="s3_reader", email="s3_reader@local.test", hashed_password="x", is_active=True)
        u_ro.roles.append(r_ro)
        u_rw = User(username="s3_admin", email="s3_admin@local.test", hashed_password="x", is_active=True)
        u_rw.roles.append(r_rw)
        db.add_all([u_ro, u_rw])
        db.commit()
        db.refresh(u_ro)
        db.refresh(u_rw)

        ro_token = create_access_token(subject=str(u_ro.id), permissions=[TASK_READ])
        rw_token = create_access_token(subject=str(u_rw.id), permissions=[TASK_READ, TASK_WRITE])
        return ro_token, rw_token


def test_first_play_config_get_put_validation_permissions_and_audit(tmp_path: Path) -> None:
    """GET/PUT /api/playback/first-play-config 权限、严格校验转 400、保留未触碰字段与审计落库。"""
    engine, SessionCls = _make_isolated_db(tmp_path, "s3_fp.db")
    try:
        ro_token, rw_token = _seed_users(SessionCls)

        def _override_db():
            with SessionCls() as s:
                yield s

        app.dependency_overrides[get_db] = _override_db
        try:
            tc = TestClient(app)

            # 1) 默认读取
            r0 = tc.get("/api/playback/first-play-config", headers={"Authorization": f"Bearer {ro_token}"})
            assert r0.status_code == 200
            d0 = r0.json()
            assert d0["mediainfo_preprobe_enabled"] is True
            assert d0["write_sidecar_json"] is True
            assert d0["max_changed_strm_trigger"] == 50
            assert d0["max_batch_items"] == 15

            # 2) 只读用户写接口 403
            r_forb = tc.put(
                "/api/playback/first-play-config",
                json={"mediainfo_preprobe_enabled": False},
                headers={"Authorization": f"Bearer {ro_token}"},
            )
            assert r_forb.status_code == 403

            # 3) 合法部分更新：保留未触碰字段 + 记审计日志
            r_ok = tc.put(
                "/api/playback/first-play-config",
                json={"max_batch_items": 10, "write_sidecar_json": False, "delay_seconds": 15.0},
                headers={"Authorization": f"Bearer {rw_token}"},
            )
            assert r_ok.status_code == 200
            d_ok = r_ok.json()
            assert d_ok["max_batch_items"] == 10
            assert d_ok["write_sidecar_json"] is False
            assert d_ok["delay_seconds"] == 15.0
            # 未触碰字段原样保留
            assert d_ok["mediainfo_preprobe_enabled"] is True
            assert d_ok["max_changed_strm_trigger"] == 50
            assert d_ok["interval_115_seconds"] == 3.0

            with SessionCls() as db:
                logs = db.scalars(
                    select(AuditLog).where(AuditLog.action == "playback.first_play_config.update")
                ).all()
                assert len(logs) == 1
                assert logs[0].actor_username == "s3_admin"

            # 4) 严格校验失败转 400（非布尔字符串 / 越界值 / 115 间隔过短）
            bad_payloads = [
                {"mediainfo_preprobe_enabled": "false"},
                {"write_sidecar_json": 1},
                {"max_batch_items": 99},
                {"interval_115_seconds": 1.5},
                {"delay_seconds": -1},
            ]
            for bad in bad_payloads:
                rb = tc.put(
                    "/api/playback/first-play-config",
                    json=bad,
                    headers={"Authorization": f"Bearer {rw_token}"},
                )
                assert rb.status_code == 400, f"expected 400 for {bad}, got {rb.status_code} {rb.text}"
                body = rb.json()
                assert body.get("code") == "PLAYBACK_FIRST_PLAY_CONFIG_INVALID" or (
                    isinstance(body.get("detail"), dict) and body["detail"].get("code") == "PLAYBACK_FIRST_PLAY_CONFIG_INVALID"
                )
        finally:
            app.dependency_overrides.pop(get_db, None)
    finally:
        engine.dispose()


def test_stream_cache_stats_dual_process_aggregates_playback_8001_and_rp_metrics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """双进程下 GET /api/playback/stream-cache-stats 经 /api/dl2/internal/stats 聚合 :8001 真实片头缓存与反代指标。"""
    engine, SessionCls = _make_isolated_db(tmp_path, "s3_stats.db")
    try:
        ro_token, _ = _seed_users(SessionCls)

        def _override_db():
            with SessionCls() as s:
                yield s

        monkeypatch.setattr(core_deps, "SessionLocal", SessionCls)
        monkeypatch.setattr(db_session, "SessionLocal", SessionCls)
        monkeypatch.setattr(db_runtime, "SessionLocal", SessionCls)
        app.dependency_overrides[get_db] = _override_db
        try:
            tc = TestClient(app)

            # 1) /api/dl2/internal/stats 返回 head_cache 与 reverse_proxy_metrics
            monkeypatch.setattr(
                playback_accel,
                "get_cache_stats",
                lambda: {"files": 3, "total_bytes": 123456, "hits": 7, "misses": 3, "hit_rate": 0.7, "cache_dir": "/tmp/hc"},
            )
            monkeypatch.setattr(
                dl2_reverse_proxy,
                "snapshot_reverse_proxy_metrics",
                lambda: {
                    "hijack_302_hits": 42,
                    "hijack_fallbacks": 1,
                    "playbackinfo_rewrites": 19,
                    "intranet_bypasses": 4,
                    "upstream_errors": 0,
                },
            )
            r_int = tc.get("/api/dl2/internal/stats")
            assert r_int.status_code == 200
            d_int = r_int.json()
            assert d_int["head_cache"]["hits"] == 7
            assert d_int["head_cache"]["hit_rate"] == 0.7
            assert d_int["reverse_proxy_metrics"]["hijack_302_hits"] == 42
            assert d_int["reverse_proxy_metrics"]["playbackinfo_rewrites"] == 19

            # 2) 单进程模式返回本地真实数据
            monkeypatch.setattr(playback_sync, "is_control_with_split_playback", lambda: False)
            r_local = tc.get("/api/playback/stream-cache-stats", headers={"Authorization": f"Bearer {ro_token}"})
            assert r_local.status_code == 200
            d_local = r_local.json()
            assert d_local["stats_source"] == "local"
            assert d_local["hits"] == 7
            assert d_local["reverse_proxy_metrics"]["hijack_302_hits"] == 42

            # 3) 双进程模式（:8000 本地为 0，聚合 :8001 真实非 0 统计）
            monkeypatch.setattr(playback_sync, "is_control_with_split_playback", lambda: True)
            monkeypatch.setattr(
                playback_accel,
                "get_cache_stats",
                lambda: {"files": 0, "total_bytes": 0, "hits": 0, "misses": 0, "hit_rate": 0.0, "cache_dir": "/tmp/hc"},
            )
            monkeypatch.setattr(
                playback_sync,
                "fetch_playback_stats_snapshot",
                lambda timeout=1.5: {
                    "source": "playback_process",
                    "head_cache": {
                        "files": 12,
                        "total_bytes": 888888,
                        "hits": 95,
                        "misses": 5,
                        "hit_rate": 0.95,
                        "cache_dir": "/data/stream_head_cache",
                    },
                    "reverse_proxy_metrics": {
                        "hijack_302_hits": 128,
                        "hijack_fallbacks": 2,
                        "playbackinfo_rewrites": 64,
                        "intranet_bypasses": 9,
                        "upstream_errors": 0,
                    },
                },
            )
            r_dual = tc.get("/api/playback/stream-cache-stats", headers={"Authorization": f"Bearer {ro_token}"})
            assert r_dual.status_code == 200
            d_dual = r_dual.json()
            assert d_dual["stats_source"] == "playback_process"
            assert d_dual["files"] == 12
            assert d_dual["hits"] == 95
            assert d_dual["hit_rate"] == 0.95
            assert d_dual["reverse_proxy_metrics"]["hijack_302_hits"] == 128
            assert d_dual["reverse_proxy_metrics"]["playbackinfo_rewrites"] == 64
            assert d_dual["reverse_proxy_metrics"]["intranet_bypasses"] == 9
        finally:
            app.dependency_overrides.pop(get_db, None)
    finally:
        engine.dispose()


def test_stream_cache_stats_db_config_overrides_stale_remote_and_local_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v2.60.1: 无论双进程还是单进程，DB 最新 config 必须覆盖 head_stats / get_cache_stats 中的过期 config 字段。"""
    engine, SessionCls = _make_isolated_db(tmp_path, "s3_cfg_order.db")
    try:
        ro_token, _ = _seed_users(SessionCls)
        with SessionCls() as db:
            playback_accel.save_accel_config(
                db,
                {
                    "head_cache_enabled": True,
                    "head_cache_mb_per_file": 32,
                    "head_cache_max_total_mb": 1024,
                },
            )
            db.commit()

        def _override_db():
            with SessionCls() as s:
                yield s

        monkeypatch.setattr(core_deps, "SessionLocal", SessionCls)
        monkeypatch.setattr(db_session, "SessionLocal", SessionCls)
        monkeypatch.setattr(db_runtime, "SessionLocal", SessionCls)
        app.dependency_overrides[get_db] = _override_db
        try:
            tc = TestClient(app)
            stale_cfg = {
                "head_cache_enabled": False,
                "head_cache_mb_per_file": 2,
                "head_cache_max_total_mb": 64,
            }

            # 1) 双进程模式：:8001 快照携带过期 config，接口仍必须返回 DB 最新 config
            monkeypatch.setattr(playback_sync, "is_control_with_split_playback", lambda: True)
            monkeypatch.setattr(
                playback_sync,
                "fetch_playback_stats_snapshot",
                lambda timeout=1.5: {
                    "source": "playback_process",
                    "head_cache": {
                        "config": stale_cfg,
                        "files": 4,
                        "total_bytes": 4096,
                        "hits": 9,
                        "misses": 1,
                        "hit_rate": 0.9,
                        "cache_dir": "/tmp/hc",
                    },
                    "reverse_proxy_metrics": {"hijack_302_hits": 10},
                },
            )
            r_dual = tc.get("/api/playback/stream-cache-stats", headers={"Authorization": f"Bearer {ro_token}"})
            assert r_dual.status_code == 200
            d_dual = r_dual.json()
            assert d_dual["config"]["head_cache_enabled"] is True
            assert d_dual["config"]["head_cache_mb_per_file"] == 32
            assert d_dual["config"]["head_cache_max_total_mb"] == 1024
            assert d_dual["files"] == 4

            # 2) 单进程模式：本地 get_cache_stats() 携带过期 config，同样不得覆盖 DB 最新 config
            monkeypatch.setattr(playback_sync, "is_control_with_split_playback", lambda: False)
            monkeypatch.setattr(
                playback_accel,
                "get_cache_stats",
                lambda: {
                    "config": stale_cfg,
                    "files": 2,
                    "total_bytes": 2048,
                    "hits": 3,
                    "misses": 1,
                    "hit_rate": 0.75,
                    "cache_dir": "/tmp/hc",
                },
            )
            r_local = tc.get("/api/playback/stream-cache-stats", headers={"Authorization": f"Bearer {ro_token}"})
            assert r_local.status_code == 200
            d_local = r_local.json()
            assert d_local["config"]["head_cache_enabled"] is True
            assert d_local["config"]["head_cache_mb_per_file"] == 32
            assert d_local["config"]["head_cache_max_total_mb"] == 1024
            assert d_local["files"] == 2
        finally:
            app.dependency_overrides.pop(get_db, None)
    finally:
        engine.dispose()
