"""v2.42.1 线上审计紧急热更回归测试：覆盖 Blocker-1、Major-1~4 与 Minor-2/3。"""

from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
import app.models  # noqa: F401


@pytest.fixture()
def temp_db(tmp_path: Path):
    db_file = tmp_path / "hotfix_v2421.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    yield engine, Session
    engine.dispose()


# ---------------------------------------------------------------- Blocker-1: OAuth 刷新锁自死锁与超时保护


def test_blocker1_token_refresh_lock_reentrant_persist_and_release(temp_db, monkeypatch):
    from app.extensions.runtime import adapter_credential_store as cred_store
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_token_lock import DriveAccountTokenLock

    _engine, Session = temp_db
    monkeypatch.setattr(cred_store, "SessionLocal", Session)

    with Session() as db:
        acc = DriveAccount(
            name="ali_main",
            drive_type="aliyun",
            cookie="",
            config_json=json.dumps({"refresh_token": "OLD_RT", "access_token": "OLD_AT"}),
            enabled=True,
        )
        db.add(acc)
        db.commit()
        acc_id = int(acc.id)

    t0 = time.monotonic()
    with cred_store.token_refresh_lock_context("aliyun", "ali_main", wait_seconds=1.0) as latest_cfg:
        assert isinstance(latest_cfg, dict)
        assert latest_cfg.get("refresh_token") == "OLD_RT"
        assert not latest_cfg.get("__lock_timeout__")
        # 持锁期间内部落库不得自死锁，且不得提前释放外层锁
        saved = cred_store.persist_adapter_runtime_config(
            "aliyun",
            "ali_main",
            {"refresh_token": "NEW_RT", "access_token": "NEW_AT"},
        )
        assert saved is True
        with Session() as check_db:
            lock_row = check_db.get(DriveAccountTokenLock, acc_id)
            assert lock_row is not None, "外层 token_refresh_lock_context 结束前锁不应被内层提前释放"

    elapsed = time.monotonic() - t0
    assert elapsed < 1.5, f"不应触发 2s 自死锁等待，实际耗时 {elapsed:.2f}s"

    with Session() as db:
        acc_after = db.get(DriveAccount, acc_id)
        cfg_after = json.loads(acc_after.config_json or "{}")
        assert cfg_after.get("refresh_token") == "NEW_RT"
        assert cfg_after.get("access_token") == "NEW_AT"
        # 退出上下文后锁已释放
        assert db.get(DriveAccountTokenLock, acc_id) is None


def test_blocker1_token_refresh_lock_timeout_flags_no_concurrent_refresh(temp_db, monkeypatch):
    from app.extensions.runtime import adapter_credential_store as cred_store
    from app.models.drive_account import DriveAccount
    from app.services.drive_token_lock import acquire_token_lock_with_wait

    _engine, Session = temp_db
    monkeypatch.setattr(cred_store, "SessionLocal", Session)

    with Session() as db:
        acc = DriveAccount(
            name="xl_main",
            drive_type="xunlei",
            cookie="",
            config_json=json.dumps({"refresh_token": "RT1"}),
            enabled=True,
        )
        db.add(acc)
        db.commit()
        acc_id = int(acc.id)
        assert acquire_token_lock_with_wait(db, account_id=acc_id, owner="other-worker:999", ttl_seconds=30.0, wait_seconds=0.1)
        db.commit()

    with cred_store.token_refresh_lock_context("xunlei", "xl_main", wait_seconds=0.15) as latest_cfg:
        assert isinstance(latest_cfg, dict)
        assert latest_cfg.get("__lock_timeout__") is True


# ---------------------------------------------------------------- Major-1: scanner 保留 applied 台账 + 回流重置 pending


def test_major1_scanner_preserves_applied_and_resets_reentered(tmp_path: Path, temp_db):
    from app.models.monitor_file_record import MonitorFileRecord
    from app.models.monitor_source import MonitorSource
    from app.services.monitor_organize.scanner import scan_source

    _engine, Session = temp_db
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    applied_file = watch_dir / "Show.S01E01.mkv"
    pending_file = watch_dir / "Temp.S01E02.mkv"
    applied_file.write_bytes(b"video-1")
    pending_file.write_bytes(b"video-2")

    with Session() as db:
        src = MonitorSource(
            name="本地监控",
            source_type="local",
            account_name="local",
            dir_path=str(watch_dir),
            recursive=True,
            enabled=True,
        )
        db.add(src)
        db.commit()

        out1 = scan_source(db, src, adapter=None)
        assert len(out1.new_files) == 2

        # 模拟 Show.S01E01 已移走至目标媒体库并落账 status="applied"
        rec_applied = db.execute(
            select(MonitorFileRecord).where(MonitorFileRecord.name == "Show.S01E01.mkv")
        ).scalars().one()
        rec_applied.status = "applied"
        rec_applied.dest_path = str((tmp_path / "library" / "Show (2025)" / "Season 01" / "Show.S01E01.mkv"))
        db.commit()

        # 两个文件均移出源目录后再次完整扫描：pending 被驱逐，但 applied 台账必须保留
        applied_file.unlink()
        pending_file.unlink()
        out2 = scan_source(db, src, adapter=None)
        assert out2.evicted == 1
        remaining = db.execute(select(MonitorFileRecord).where(MonitorFileRecord.source_id == src.id)).scalars().all()
        assert len(remaining) == 1
        assert remaining[0].status == "applied"
        assert remaining[0].name == "Show.S01E01.mkv"

        # 模拟同一文件再次回流源目录（同 fid/size/mtime）：应自动重置为 pending 重新整理
        applied_file.write_bytes(b"video-1")
        # 故意把 mtime/size 保持与记录一致，确保靠 reentered 分支触发重置
        rec_applied.size = applied_file.stat().st_size
        rec_applied.updated_at_raw = out1.new_files[0].updated_at_raw
        db.commit()
        out3 = scan_source(db, src, adapter=None)
        db.refresh(rec_applied)
        assert rec_applied.status == "pending"
        assert len(out3.changed_files) == 1


# ---------------------------------------------------------------- Major-2: 空目录清理云盘生效 + 本地不误删授权根


def test_major2_empty_dir_cleanup_protects_local_root_and_cleans_cloud_subdir(tmp_path: Path, temp_db, monkeypatch):
    from app.models.drive_account import DriveAccount
    from app.models.monitor_source import MonitorSource
    from app.services.organize_records import _cleanup_manual_organize_empty_dirs

    _engine, Session = temp_db
    auth_root = tmp_path / "local_media_root"
    nested_dir = auth_root / "ShowFolder" / "Season 01"
    nested_dir.mkdir(parents=True)
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(auth_root))

    with Session() as db:
        # 本地场景 1：搬空目录就是授权根自身 → 绝不可删除授权根
        cleaned_root = _cleanup_manual_organize_empty_dirs(
            db,
            adapter=None,
            storage_kind="local",
            account_id=None,
            account_name="",
            explicit_source_root="",
            target_root=str(tmp_path / "target"),
            moved_src_dirs=[str(auth_root)],
        )
        assert cleaned_root == []
        assert auth_root.is_dir(), "授权本地根目录绝对不允许被删掉"

        # 本地场景 2：搬空目录位于授权根内部子目录 → 清理子目录并停在授权根
        cleaned_nested = _cleanup_manual_organize_empty_dirs(
            db,
            adapter=None,
            storage_kind="local",
            account_id=None,
            account_name="",
            explicit_source_root="",
            target_root=str(tmp_path / "target"),
            moved_src_dirs=[str(nested_dir)],
        )
        assert len(cleaned_nested) == 2
        assert not nested_dir.exists()
        assert auth_root.is_dir(), "向上清理到授权根边界必须停止"

        # 本地场景 3：嵌套受保护根自身绝不可因被外层受保护根包含而被删掉
        sub_protected = auth_root / "nested_protected"
        sub_protected.mkdir(parents=True)
        cleaned_sub_protected = _cleanup_manual_organize_empty_dirs(
            db,
            adapter=None,
            storage_kind="local",
            account_id=None,
            account_name="",
            explicit_source_root=str(sub_protected),
            target_root=str(tmp_path / "target"),
            moved_src_dirs=[str(sub_protected)],
        )
        assert cleaned_sub_protected == []
        assert sub_protected.is_dir(), "嵌套受保护本地根自身绝对不允许被删掉"

        # 云盘场景：未传 source_root 时使用监控源/默认转存目录作为保护边界，能正常清理内部空子目录且不删根
        acc = DriveAccount(
            name="主夸克",
            drive_type="quark",
            cookie="k=v",
            config_json=json.dumps({"default_transfer_dir": "/转存"}),
            enabled=True,
        )
        db.add(acc)
        db.flush()
        src = MonitorSource(name="云源", source_type="account", account_name="主夸克", dir_path="/转存", enabled=True)
        db.add(src)
        db.commit()

        deleted_fids: list[str] = []

        class FakeAdapter:
            def get_fids(self, paths):
                mapping = {"/转存/剧A/S01": "fid_s01", "/转存/剧A": "fid_a", "/转存": "fid_root"}
                return [{"fid": mapping[p]} for p in paths if p in mapping]

            def ls_dir(self, fid, max_items=0):
                return {"code": 0, "data": {"list": []}}

            def delete(self, fids):
                deleted_fids.extend(fids)
                return {"code": 0}

        cleaned_cloud = _cleanup_manual_organize_empty_dirs(
            db,
            adapter=FakeAdapter(),
            storage_kind="cloud",
            account_id=acc.id,
            account_name="主夸克",
            explicit_source_root="",
            target_root="/媒体库",
            moved_src_dirs=["/转存/剧A/S01"],
        )
        assert cleaned_cloud == ["/转存/剧A/S01", "/转存/剧A"]
        assert "fid_root" not in deleted_fids


# ---------------------------------------------------------------- Major-3: 多账号 NFO 绝不跨账号串写


def test_major3_nfo_no_cross_account_bleed_and_safe_local_dir(tmp_path: Path):
    from app.services.media_post import nfo as nfo_mod

    strm_root = tmp_path / "strm"
    (strm_root / "账号A" / "剧集" / "庆余年").mkdir(parents=True)

    # 账号B 首次整理同名作品（账号B 目录尚未创建）绝不可误落到 账号A
    rel_b = nfo_mod.resolve_strm_rel_dir(
        strm_root,
        "/剧集/庆余年",
        "/",
        account_name="账号B",
        strm_layout="account",
    )
    assert rel_b == "账号B/剧集/庆余年"
    assert not rel_b.startswith("账号A/")

    # _safe_local_dir 必须拒绝系统敏感目录
    assert nfo_mod._safe_local_dir("/etc/nginx") is None


# ---------------------------------------------------------------- Major-4: AI 图片落盘 + meta_json < 48KB


def test_major4_ai_agent_images_stored_on_disk_and_meta_json_small(tmp_path: Path, temp_db, monkeypatch):
    from app.core.deps import CurrentUser
    from app.models.ai_agent import AgentMessage, AgentSession
    from app.models.user import User
    from app.services.ai_agent import runtime as agent_rt

    _engine, Session = temp_db
    monkeypatch.setattr(agent_rt, "resolve_agent_uploads_dir", lambda: tmp_path / "agent_uploads")

    # 构造一张 > 100 KB 的合法 PNG base64（远超 MySQL 64KB TEXT 上限）
    big_bytes = b"\x89PNG\r\n\x1a\n" + (b"A" * 120_000)
    big_uri = "data:image/png;base64," + base64.b64encode(big_bytes).decode("ascii")

    with Session() as db:
        u1 = User(username="u1", email="u1@example.com", hashed_password="x", is_active=True)
        u2 = User(username="u2", email="u2@example.com", hashed_password="x", is_active=True)
        db.add_all([u1, u2])
        db.flush()
        sess = AgentSession(user_id=u1.id, title="图测试")
        db.add(sess)
        db.commit()

        refs = agent_rt.save_chat_images_to_disk(int(sess.id), [big_uri])
        assert len(refs) == 1
        meta_json = json.dumps({"image_refs": refs, "image_count": len(refs)}, ensure_ascii=False)
        assert len(meta_json.encode("utf-8")) < 1024, "meta_json 必须保持轻量，绝不能存原图 base64"

        msg = AgentMessage(session_id=sess.id, role="user", content="看图", meta_json=meta_json)
        db.add(msg)
        db.commit()

        cur1 = CurrentUser(user=u1, roles=[], permissions=set())
        cur2 = CurrentUser(user=u2, roles=[], permissions=set())
        raw_read, mime = agent_rt.read_agent_upload_file(db, cur1, session_id=int(sess.id), filename=refs[0]["file"])
        assert raw_read == big_bytes and mime == "image/png"

        # 路由响应头必须包含 X-Content-Type-Options: nosniff
        from app.api.routes.ai_agent import get_agent_upload_image

        resp = get_agent_upload_image(int(sess.id), refs[0]["file"], current=cur1, db=db)
        assert resp.headers.get("X-Content-Type-Options") == "nosniff"
        assert resp.body == big_bytes

        # 越权访问其他用户会话图片必须被拒
        with pytest.raises(Exception):
            agent_rt.read_agent_upload_file(db, cur2, session_id=int(sess.id), filename=refs[0]["file"])

        # 保留期清理验证
        upload_file = tmp_path / "agent_uploads" / str(sess.id) / refs[0]["file"]
        old_ts = time.time() - 40 * 86400
        os.utime(upload_file, (old_ts, old_ts))
        assert agent_rt.purge_expired_agent_uploads(retention_days=30, dry_run=True) == 1
        assert agent_rt.purge_expired_agent_uploads(retention_days=30, dry_run=False) == 1
        assert not upload_file.exists()


# ---------------------------------------------------------------- Minor-2: AccountWriteBusyError 转 HTTP 409


def test_minor2_account_write_busy_maps_to_http_409():
    from app.core.exception_handlers import http_error_handler
    from app.services.account_write_coordinator import AccountWriteBusyError

    fake_req = SimpleNamespace(state=SimpleNamespace(rid="rid-test"), headers={}, url=SimpleNamespace(path="/api/test"))
    resp = http_error_handler(fake_req, AccountWriteBusyError("账号占用中"))
    assert resp.status_code == 409
    body = json.loads(resp.body.decode("utf-8"))
    assert body["code"] == "ACCOUNT_WRITE_BUSY"
    assert body["retryable"] is True
