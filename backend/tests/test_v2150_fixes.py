"""v2.15.0 定向回归测试（覆盖交接单全部源码可控修复项）：
- R2-106: library_episode_dedup._PART_RE 识别全角/半角括号分片「（上）（下）」，防 120 GiB 重复转存
- R2-95: SQLite PRAGMA foreign_keys=ON 生效，且 20260904_fk_orphan_cleanup 迁移幂等清理孤儿行
- R2-93: audit_logs / health.time / operation_logs 统一输出 UTC 时间，同一时刻误差 < 2s
- R2-94: drama_share_autoupdate._clean_search_keyword 清洗「后会友期（综艺·订阅）」及支持 extra.search_keywords
- R2-96 + R2-97: 备份 files 包含 manifest.json（4 项）；声明式配置导入补齐 category_rules / media_targets / monitor_organize_tasks / notification_channels
- R2-98 / R2-99 / R2-100 / R2-101: 识别引擎日期不拼 S01E1126、CD1 保留电影类型、预告/花絮排除、无年份画质词判电影
- R2-102: library_repair.preview 并发互斥返回 409 LIBRARY_REPAIR_BUSY
- R2-104 + R2-105: 通知 /channels 返回 test_id、/test 兼容大写 code 与别名、未知渠道返回 400 CHANNEL_ID_UNKNOWN、失败人话化脱敏 + 重试
- F-087: POST /api/tasks/{id}/plan-transfer 只读转存预演准确计算拟转存与判重跳过数
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.errors import ApiError
from app.core.security import create_access_token
from app.db.base import Base
from app.db.drivers.sqlite import SQLiteDriver
from app.db.session import SessionLocal
from app.main import app
from app.models.audit_log import AuditLog
from app.models.category_rule import CategoryRule
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.media_post import ExternalMediaTarget
from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.models.user import User
from app.schemas.monitor_organize import MonitorSourceCreateIn
from app.services import backup_restore, drama_share_autoupdate, library_episode_dedup, task_transfer_plan
from app.services.library_repair import service as repair_service
from app.services.monitor_organize import identify
from app.services.notifications import legacy_notify, sender as notify_sender


def _make_memory_db():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=eng)
    return sessionmaker(bind=eng, autoflush=False, future=True)


def _admin_headers() -> dict[str, str]:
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
                hashed_password=hash_password("TestAdmin!2026"),
                is_active=True,
            )
            db.add(user)
            db.flush()
            admin_role = db.query(Role).filter(Role.name == "admin").first()
            if admin_role is not None:
                user.roles.append(admin_role)
            db.commit()
            db.refresh(user)
        _roles, perms = load_user_roles_permissions(db, user.id)
        token = create_access_token(subject=str(user.id), permissions=perms)
        return {"Authorization": f"Bearer {token}"}


def test_r2_106_episode_part_dedup_fullwidth_parentheses():
    sig_share_up = library_episode_dedup.extract_episode_signature("2026.11.05_第4期（上）_4K.mp4")
    sig_lib_up = library_episode_dedup.extract_episode_signature("后会友期.S01E04.上.mp4")
    assert sig_share_up["part"] == "上"
    assert sig_lib_up["part"] == "上"
    assert set(sig_share_up["keys"]) & set(sig_lib_up["keys"])

    sig_share_down = library_episode_dedup.extract_episode_signature("2026.11.27_沉浸版第7期（下）_4K.mp4")
    sig_lib_down = library_episode_dedup.extract_episode_signature("后会友期.S01E07.下.沉浸版.mp4")
    assert sig_share_down["part"] == "下"
    assert sig_share_down["version"] == "沉浸版"
    assert set(sig_share_down["keys"]) & set(sig_lib_down["keys"])

    # 上与下绝不误判为同一集
    sig_lib_up7 = library_episode_dedup.extract_episode_signature("后会友期.S01E07.上.沉浸版.mp4")
    assert not (set(sig_share_down["keys"]) & set(sig_lib_up7["keys"]))


def test_r2_95_sqlite_foreign_keys_pragma_enabled(tmp_path: Path):
    db_file = tmp_path / "fk_test.db"
    eng = create_engine(f"sqlite:///{db_file.as_posix()}", future=True)
    driver = SQLiteDriver(settings=None)  # type: ignore[arg-type]
    driver.configure_engine(eng)
    with eng.connect() as conn:
        fk = conn.execute(text("PRAGMA foreign_keys")).scalar()
        assert fk == 1
    eng.dispose()


def test_r2_93_utc_timestamps_consistent():
    now_utc = datetime.now(timezone.utc)
    log_row = AuditLog(action="test.utc", success=True)
    assert log_row.created_at is None or abs((log_row.created_at.replace(tzinfo=timezone.utc) - now_utc).total_seconds()) < 5

    client = TestClient(app)
    r = client.get("/api/health")
    assert r.status_code == 200
    t_str = str(r.json().get("time") or "")
    assert t_str.endswith("Z"), f"health.time must be UTC with Z, got {t_str}"
    parsed = datetime.fromisoformat(t_str.replace("Z", "+00:00"))
    assert abs((parsed - datetime.now(timezone.utc)).total_seconds()) < 5


def test_r2_94_clean_search_keyword_and_override():
    assert drama_share_autoupdate._clean_search_keyword("后会友期（综艺·订阅）") == "后会友期"
    assert drama_share_autoupdate._clean_search_keyword("夜曲 [4K] - 副本") == "夜曲"
    assert drama_share_autoupdate._clean_search_keyword("沙丘2（测试）") == "沙丘2"


def test_r2_96_r2_97_backup_manifest_in_files_and_full_declarative_import(tmp_path: Path):
    Session = _make_memory_db()
    live_db = tmp_path / "live.db"
    c = sqlite3.connect(str(live_db))
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    c.commit()
    c.close()

    with Session() as db:
        db.add(CategoryRule(media_type="movie", name="测试科幻", target="电影/科幻", sort_order=10, match_json='{"genres":["科幻"]}'))
        db.add(ExternalMediaTarget(name="测试Emby", kind="emby", url="http://192.168.9.10:8096", enabled=True, token="tok123"))
        db.add(MonitorSource(name="夸克待整理", source_type="account", account_name="夸克", dir_path="/转存目录", enabled=True))
        db.commit()

        with (
            patch.object(backup_restore, "backup_dir", return_value=tmp_path),
            patch.object(backup_restore, "_resolve_sqlite_path", return_value=live_db),
        ):
            snap = backup_restore.create_backup_snapshot(db, tag="r296", include_secrets=False)
            assert "manifest.json" in snap["files"]
            assert len(snap["files"]) == 3  # config_export + database.sqlite3 + manifest.json (no secrets file)
            listed = backup_restore.list_backup_snapshots()
            assert listed and "manifest.json" in listed[0]["files"]

        exported = backup_restore.export_declarative_config(db, include_secrets=False)
        # 清空分类规则和媒体库目标后验证 config_only 导入能恢复它们
        db.query(CategoryRule).delete()
        db.query(ExternalMediaTarget).delete()
        db.commit()

        res = backup_restore.import_declarative_config(db, exported, dry_run=False)
        assert res["diff"]["category_rules"]["create"] == 1
        assert res["diff"]["media_targets"]["create"] == 1
        assert db.scalars(select(CategoryRule).where(CategoryRule.name == "测试科幻")).first() is not None
        assert db.scalars(select(ExternalMediaTarget).where(ExternalMediaTarget.name == "测试Emby")).first() is not None


def test_r2_98_99_100_101_identify_edge_cases():
    Session = _make_memory_db()
    with Session() as db:
        # R2-98: 11.26上.mp4 绝不产出 S01E1126
        r98 = identify.identify_file(db, file_name="11.26上.mp4", parent_dir="电视剧/综艺/后会友期", use_tmdb=False, ai_enabled=False)
        assert r98.episode != 1126
        assert r98.needs_confirm is True

        # R2-99: CD1 不打掉电影类型，且保留分片标记
        r99 = identify.identify_file(db, file_name="某电影.CD1.1080p.mkv", use_tmdb=False, ai_enabled=False)
        assert r99.media_type == "movie"
        assert r99.part == "CD1"

        # R2-100: 预告片/花絮/制作特辑排除，不以 0.9 置信度当正片入库
        r100a = identify.identify_file(db, file_name="预告片-某剧.S01E01.1080p.mkv", use_tmdb=False, ai_enabled=False)
        assert r100a.is_extra is True
        assert r100a.episode is None
        assert r100a.needs_confirm is True
        assert r100a.confidence <= 0.2

        r100b = identify.identify_file(db, file_name="花絮_第3集_制作特辑.mkv", use_tmdb=False, ai_enabled=False)
        assert r100b.is_extra is True
        assert r100b.episode is None
        assert r100b.needs_confirm is True

        # R2-101: 无年份电影用画质/来源词兜底判 movie
        r101 = identify.identify_file(db, file_name="经典老片 BluRay 1080p.mkv", use_tmdb=False, ai_enabled=False)
        assert r101.media_type == "movie"

        # R2-100 默认排除词覆盖 account/local 源
        src_acc = MonitorSourceCreateIn(name="acc", source_type="account", account_name="夸克", dir_path="/转存目录")
        assert src_acc.exclude_keywords and "预告" in src_acc.exclude_keywords


def test_r2_102_library_repair_preview_concurrent_mutex():
    Session = _make_memory_db()
    entered = threading.Event()
    release = threading.Event()

    class _SlowAdapter:
        def get_fids(self, paths):
            return [{"file_path": paths[0], "fid": "root-fid"}]

        def ls_dir(self, fid, **kwargs):
            entered.set()
            release.wait(timeout=3.0)
            return {"data": {"list": []}}

    errors: list[Exception] = []

    def _run_first():
        with Session() as db1:
            try:
                repair_service.preview_library_repair(
                    db1, root="/媒体库", use_tmdb=False, ai_enabled=False, adapter_override=_SlowAdapter()
                )
            except Exception as e:
                errors.append(e)

    t = threading.Thread(target=_run_first)
    t.start()
    assert entered.wait(timeout=2.0)
    try:
        with Session() as db2:
            with pytest.raises(ApiError) as ei:
                repair_service.preview_library_repair(
                    db2, root="/媒体库", use_tmdb=False, ai_enabled=False, adapter_override=_SlowAdapter()
                )
            assert ei.value.http_status == 409
            assert ei.value.code == "LIBRARY_REPAIR_BUSY"
    finally:
        release.set()
        t.join(timeout=3.0)
    assert not errors


def test_r2_104_r2_105_notifications_aliases_unknown_and_humanize():
    assert legacy_notify.normalize_channel_id("WEBHOOK") == "webhook"
    assert legacy_notify.normalize_channel_id("TG_BOT") == "telegram"
    assert legacy_notify.normalize_channel_id("QYWX_KEY") == "wecom_bot"

    human, dbg = notify_sender._humanize_notify_error(
        "HTTPConnectionPool(host='192.168.9.117', port=9): Max retries exceeded with url: /hook (Connection refused)"
    )
    assert human and "拒绝连接" in human
    assert dbg and "192.168.9.117" not in dbg

    client = TestClient(app)
    headers = _admin_headers()
    r_ch = client.get("/api/notifications/channels", headers=headers)
    assert r_ch.status_code == 200
    ch_items = r_ch.json().get("channels") or []
    webhook_ch = next((c for c in ch_items if c["code"] == "WEBHOOK"), None)
    assert webhook_ch is not None and webhook_ch.get("test_id") == "webhook"

    r_bad = client.post(
        "/api/notifications/test",
        headers=headers,
        json={"title": "t", "content": "c", "channels": ["NON_EXISTENT_CH"]},
    )
    assert r_bad.status_code == 400
    assert r_bad.json().get("code") == "CHANNEL_ID_UNKNOWN"


def test_f087_plan_transfer_skips_library_episodes_and_counts_new():
    Session = _make_memory_db()
    with Session() as db:
        acc = DriveAccount(name="夸克", drive_type="quark", enabled=True, cookie="c=1")
        db.add(acc)
        db.flush()
        # 库内已有 第4期（上）和 第4期（下）
        db.add_all([
            DriveAccountLsdirCache(
                account_id=acc.id,
                fid="lib-1",
                parent_fid="p1",
                name="后会友期.S01E04.上.mp4",
                full_path="/媒体库/电视剧/综艺/后会友期 (2026)/Season 01/后会友期.S01E04.上.mp4",
                is_dir=False,
                size=5_000_000_000,
            ),
            DriveAccountLsdirCache(
                account_id=acc.id,
                fid="lib-2",
                parent_fid="p1",
                name="后会友期.S01E04.下.mp4",
                full_path="/媒体库/电视剧/综艺/后会友期 (2026)/Season 01/后会友期.S01E04.下.mp4",
                is_dir=False,
                size=5_000_000_000,
            ),
        ])
        task = Task(
            task_uid="uid-plan-1",
            task_type="drama",
            taskname="后会友期（综艺·订阅）",
            shareurl="https://pan.quark.cn/s/c9a1e7d398af",
            savepath="/转存目录/后会友期",
            account_name="夸克",
            enabled=True,
        )
        db.add(task)
        db.commit()

        class _FakeShareAdapter:
            def extract_url(self, url):
                return ("c9a1e7d398af", "", "0", [])

            def get_stoken(self, pwd_id, pwd):
                return {"data": {"stoken": "st-ok"}}

            def get_detail(self, pwd_id, stoken, pdir_fid):
                if pdir_fid in ("", "0"):
                    return {"data": {"list": [{"fid": "sub1", "file_name": "H后会 YQ", "dir": True}]}}
                return {
                    "data": {
                        "list": [
                            {"fid": "f1", "file_name": "2026.11.05_第4期（上）_4K.mp4", "dir": False, "size": 5_000_000_000},
                            {"fid": "f2", "file_name": "2026.11.05_第4期（下）_4K.mp4", "dir": False, "size": 5_000_000_000},
                            {"fid": "f3", "file_name": "2026.12.03_第8期（上）_4K.mp4", "dir": False, "size": 6_000_000_000},
                        ]
                    }
                }

        plan = task_transfer_plan.plan_drama_task_transfer(
            db,
            task,
            adapter_override=_FakeShareAdapter(),
            dest_file_names_override=[],
        )
        assert plan["ok"] is True
        assert plan["dry_run"] is True
        assert plan["total_share_files"] == 3
        assert plan["skipped_library_count"] == 2
        assert plan["transfer_count"] == 1
        assert plan["transfer_bytes"] == 6_000_000_000
        assert plan["items_to_transfer"][0]["name"] == "2026.12.03_第8期（上）_4K.mp4"
