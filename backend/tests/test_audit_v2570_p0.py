"""v2.57.0 全局上线前深度审计 Batch P0 必补回归测试套件。

严格遵循交接单要求（零 monkeypatch 绕过被测逻辑，覆盖生产真实分支与对抗负面场景）：
- B-01: 不 override get_db 的 GET /dl2/... 通过 async_probe_gate 不抛 AttributeError
- B-02: resolve_for_redirect_in_fresh_session 冷/未缓存路径（db=None）不抛 None.execute()
- B-03: PlaybackStateWatcher().poll_once() 在真实 SQLite 表初始化并感知 Cookie/代理/权重/禁用变更
- B-04: submit_bulk_drive_probe_job 端到端跑通 BackgroundJobManager.submit 与 JobContext.update(done=...)，异常复位 running=False
- B-05: verify_move_landed(..., expect_dir=True) 真实目录条目通过核验，且 bluray_migrate 不 mock verify_move_landed
- B-06 & B-08: library_dedup 拒绝跨组互删、任意非重复文件、/_回收 作 keep_id、xunlei/guangya 物理删除
- B-07: bluray_migrate 拒绝不可信 source_fid 伪造、非蓝光缓存项与 source_path/dest_parent_dir 路径穿越
- B-09: 115 扁平暂停落盘 paused（scan_is_complete=False）、rebuild_dl302_strm 保护未完成账号、platform_migrate 逐账号空缓存与子集拦截
- B-11: LocalAdapter upgrade 失败完整回滚原文件、BaiduAdapter 不留 .dup-* 残骸、in_place 透出 old_redundant_*
- M-20: file_manager 与 library_dedup 仅按 trash_res['targets'] 成功子集清缓存/删 .strm；drive_trash LIKE 转义
- B-12: 插件保存期全后缀 URL SSRF/跨源清密、device_key 脱敏、safe_http_request 逐跳校验与剥头、AST 拦截栈帧与 logging.FileHandler
- B-13 & M-24(redundant): 含 emby_webhook/webpush_vapid/运行态键的备份包可正常 config_only dry_run 恢复；导入校验 redundant_config
- M-01 & M-02: edge_gateway 不下发全局 dl2_url_token，签发短时效绑定票据；allowed_drives 阻断 CAS 跨盘切源
- M-08: 单号/批量代理 SSRF 拦截、socks5h://user:pass@ 全链路脱敏、mask_proxy_url 四星对齐
- M-24(孤儿): strm_scrape.scan_orphans 与 clean_orphans 忽略 _artifacts-backup* 与 .trash
- M-27 & B-14: MediaDiscover.vue 链接协议白名单防 XSS 与 dl302.ts 透传 accounts_only
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import os
from pathlib import Path
import socket
import threading
import time
import types
from urllib.parse import unquote
import zipfile

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.errors import ApiError
from app.core.net_safety import (
    humanize_adapter_error,
    is_masked_secret_placeholder,
    is_secret_key,
    mask_secrets,
    safe_http_request,
    sanitize_query_string,
    scrub_sensitive_text,
    validate_account_proxy_url,
)
from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.edge_gateway_node import EdgeGatewayNode
from app.models.plugin_config import PluginConfig
from app.models.plugin_definition import PluginDefinition
from app.models.system_config import SystemConfig
from app.services import (
    backup_restore,
    bluray_migrate,
    custom_plugins,
    dl2_playback_probe,
    dl2_redirect,
    dl302_settings,
    dl302_strm,
    drive_account_lsdir_scan,
    drive_account_lsdir_static_state,
    drive_accounts,
    drive_trash,
    edge_gateway,
    file_manager,
    library_dedup,
    playback_sync,
    plugins as plugins_svc,
)
from app.services.dl2_redirect_parts.pool_cache import (
    dl2_account_snapshot,
    dl2_path_meta_cache,
    mask_proxy_url,
)
from app.services.dl2_redirect_parts.primitives import (
    DirectLink,
    Dl2UpstreamError,
    dl2_link_cache,
    dl2_negative_cache,
)
from app.services.dl302_strm_parts import platform_migrate
from app.services.monitor_organize import applier
from app.services.monitor_organize.local_adapter import LocalAdapter
from app.services.strm_scrape import scraper as strm_scraper


def _make_isolated_session(tmp_path: Path, name: str = "p0.db"):
    db_file = tmp_path / name
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    return engine, SessionCls


# ---------------------------------------------------------------------------
# B-01: GET /dl2/ 不 override get_db 时通过 async_probe_gate 不抛 AttributeError
# ---------------------------------------------------------------------------

def test_b01_dl2_unoverridden_get_db_probe_gate_and_shield(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.extensions.runtime.drive_op import playback_probe_shield
    from app.main import app
    from app.api.routes import dl2 as dl2_route
    from app.services.dl2_redirect_parts import router as dl2_router_mod

    assert playback_probe_shield.is_probe_ua("Lavf/60.16.100") is True
    assert playback_probe_shield.is_probe_ua("Infuse-Direct/8.0") is False

    engine, SessionCls = _make_isolated_session(tmp_path, "b01.db")
    with SessionCls() as db:
        dl302_settings.update_dl302_setting(db, payload={"dl2_url_token": ""})
        db.commit()

    # 切路由使用的默认引擎至隔离库，并显式确保 app.dependency_overrides 不含 get_db
    monkeypatch.setattr(dl2_route, "db_engine", engine)
    monkeypatch.setattr("app.db.session.engine", engine)
    monkeypatch.setattr("app.db.session.SessionLocal", SessionCls)
    dl2_router_mod.invalidate_dl2_routing_policy_cache()
    dl2_link_cache.clear()
    dl2_negative_cache.clear()
    dl2_account_snapshot.invalidate()
    dl2_path_meta_cache.clear()

    called_uas: list[str] = []

    def _fake_resolve(bind, drive_key, clean_path, **kwargs):
        called_uas.append(str(kwargs.get("user_agent") or ""))
        return (
            DirectLink(
                url="https://cdn.example.com/movie.mkv",
                fid="fid-b01",
                account_name="acc1",
                mode="redirect",
                account_id=1,
                size=1024,
            ),
            "miss",
            5.0,
            1.0,
        )

    monkeypatch.setattr(dl2_route, "resolve_for_redirect_in_fresh_session", _fake_resolve)
    monkeypatch.setattr(dl2_route, "schedule_next_episode_prewarm", lambda **_kw: None)

    saved_overrides = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    try:
        # 不使用 with 上下文，避免触发全局 lifespan shutdown 提前关闭进程内 background_job_manager
        client = TestClient(app, raise_server_exceptions=True)
        r1 = client.get(
            "/dl2/115/Emby/Test.mkv",
            headers={"User-Agent": "Infuse/8.0"},
            follow_redirects=False,
        )
        assert r1.status_code in (302, 307)
        assert r1.headers["location"] == "https://cdn.example.com/movie.mkv"

        r2 = client.get(
            "/dl2/115/Emby/Test.mkv",
            headers={"User-Agent": "Lavf/60.16.100"},
            follow_redirects=False,
        )
        assert r2.status_code in (302, 307)
        assert called_uas == ["Infuse/8.0", "Lavf/60.16.100"]
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved_overrides)
        engine.dispose()


# ---------------------------------------------------------------------------
# B-02: resolve_for_redirect_in_fresh_session 冷/未缓存路径不抛 None.execute()
# ---------------------------------------------------------------------------

def test_b02_resolve_in_fresh_session_cold_uncached_no_none_execute(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, SessionCls = _make_isolated_session(tmp_path, "b02.db")
    with SessionCls() as db:
        acc = DriveAccount(
            name="115-cold-b02",
            drive_type="115",
            cookie="UID=1_A_1;CID=c1;SEID=s1",
            config_json=json.dumps({"cookie": "UID=1_A_1;CID=c1;SEID=s1"}, ensure_ascii=False),
            enabled=True,
        )
        db.add(acc)
        db.commit()
        acc_id = int(acc.id)

    dl2_link_cache.clear()
    dl2_negative_cache.clear()
    dl2_account_snapshot.invalidate()
    dl2_path_meta_cache.clear()

    class _ColdAdapter:
        def resolve_download_by_path(self, cand, user_agent=""):
            return {"url": "https://cdn115.example.com/live.mkv", "fid": "fid-live-115", "size": 2048}

        def get_download_url_by_fid(self, fid, user_agent="", pickcode=""):
            if fid == "stale-hint-fid":
                raise RuntimeError("stale fid hint")
            return "https://cdn115.example.com/from-db-fallback.mkv"

    monkeypatch.setattr(dl2_redirect, "_get_or_init_adapter", lambda *_a, **_kw: _ColdAdapter())

    try:
        # 冷路径：lsdir_cache 完全为空 + db=None + session_bind=engine
        link, state, _rms, _hms = dl2_redirect.resolve_for_redirect_in_fresh_session(
            engine,
            "115",
            "Movies/ColdTest.mkv",
            user_agent="Infuse/8",
            nocache=True,
        )
        assert link.url == "https://cdn115.example.com/live.mkv"
        assert link.fid == "fid-live-115"
        assert link.account_id == acc_id
        assert state == "miss"

        # 失效 fid_hint 回查 DB 缓存分支（dl2_redirect.py L655，同样在 db=None 时不得抛 None.execute()）
        with SessionCls() as db:
            db.add(
                DriveAccountLsdirCache(
                    account_id=acc_id,
                    drive_type="115",
                    parent_fid="p0",
                    fid="fid-db-fresh",
                    name="HintFallback.mkv",
                    full_path="/Movies/HintFallback.mkv",
                    is_dir=False,
                    size=4096,
                )
            )
            db.commit()
        dl2_path_meta_cache.clear()
        link2, state2, _rms2, _hms2 = dl2_redirect.resolve_for_redirect_in_fresh_session(
            engine,
            "115",
            "Movies/HintFallback.mkv",
            user_agent="Infuse/8",
            nocache=True,
            hint_fid="stale-hint-fid",
            hint_trusted=True,
        )
        assert link2.url == "https://cdn115.example.com/from-db-fallback.mkv"
        assert link2.fid == "fid-db-fresh"
        assert state2 == "miss"
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# B-03: PlaybackStateWatcher().poll_once() 真实 SQLite 初始化与凭据/禁用变更感知
# ---------------------------------------------------------------------------

def test_b03_playback_state_watcher_real_sqlite_detects_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, SessionCls = _make_isolated_session(tmp_path, "b03.db")
    monkeypatch.setattr("app.db.session.engine", engine)
    monkeypatch.setattr("app.db.session.SessionLocal", SessionCls)

    with SessionCls() as db:
        acc = DriveAccount(
            name="115-watch-b03",
            drive_type="115",
            cookie="UID=1_A_1;CID=c1;SEID=s1",
            config_json=json.dumps({"cookie": "UID=1_A_1;CID=c1;SEID=s1", "dl2_weight": 5}, ensure_ascii=False),
            enabled=True,
        )
        db.add(acc)
        db.commit()
        acc_id = int(acc.id)

    events: list[dict] = []
    monkeypatch.setattr(
        playback_sync,
        "apply_local_playback_invalidation",
        lambda **kw: events.append(dict(kw)) or {"ok": True},
    )

    watcher = playback_sync.PlaybackStateWatcher()
    try:
        # 首次轮询建立基线，不得抛出 InvalidRequestError
        r0 = watcher.poll_once()
        assert r0["dl_changed"] is False and r0["acc_changed"] is False
        assert events == []

        # 变更 1：更新代理与权重
        with SessionCls() as db:
            row = db.get(DriveAccount, acc_id)
            assert row is not None
            row.config_json = json.dumps(
                {"cookie": "UID=1_A_1;CID=c1;SEID=s1", "dl2_weight": 20, "proxy_url": "http://10.0.0.2:7890"},
                ensure_ascii=False,
            )
            db.commit()
        r1 = watcher.poll_once()
        assert r1["acc_changed"] is True
        assert len(events) == 1
        assert events[-1]["account_id"] == acc_id

        # 变更 2：更新 Cookie
        with SessionCls() as db:
            row = db.get(DriveAccount, acc_id)
            assert row is not None
            row.cookie = "UID=2_A_2;CID=c2;SEID=s2"
            db.commit()
        r2 = watcher.poll_once()
        assert r2["acc_changed"] is True
        assert len(events) == 2

        # 变更 3：禁用账号
        with SessionCls() as db:
            row = db.get(DriveAccount, acc_id)
            assert row is not None
            row.enabled = False
            db.commit()
        r3 = watcher.poll_once()
        assert r3["acc_changed"] is True
        assert len(events) == 3
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# B-04: submit_bulk_drive_probe_job 端到端跑通与异常复位 running=False
# ---------------------------------------------------------------------------

def test_b04_bulk_drive_probe_job_e2e_and_error_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, SessionCls = _make_isolated_session(tmp_path, "b04.db")
    monkeypatch.setattr("app.db.session.SessionLocal", SessionCls)
    monkeypatch.setattr(drive_accounts, "SessionLocal", SessionCls)

    with SessionCls() as db:
        a1 = DriveAccount(name="acc-p1", drive_type="115", cookie="UID=1", config_json='{"cookie":"UID=1"}', enabled=True)
        a2 = DriveAccount(name="acc-p2", drive_type="115", cookie="UID=2", config_json='{"cookie":"UID=2"}', enabled=True)
        db.add_all([a1, a2])
        db.commit()
        ids = [int(a1.id), int(a2.id)]

    # 复位全局态
    with drive_accounts._BULK_PROBE_LOCK:
        drive_accounts._BULK_PROBE_STATE["running"] = False

    probed: list[int] = []

    def _fake_probe(_db, aid, **_kw):
        probed.append(int(aid))
        return types.SimpleNamespace(id=int(aid), runtime_status="active")

    monkeypatch.setattr(drive_accounts, "probe_drive_account", _fake_probe)

    try:
        res = drive_accounts.submit_bulk_drive_probe_job(account_ids=ids)
        assert res["already_running"] is False
        assert res["total"] == 2
        assert res.get("job_id")

        # 等待后台任务结束
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            st = drive_accounts.get_bulk_drive_probe_status()
            if not st.get("running"):
                break
            time.sleep(0.05)

        final_st = drive_accounts.get_bulk_drive_probe_status()
        assert final_st["running"] is False
        assert final_st["done"] == 2
        assert final_st["ok"] == 2
        assert final_st["failed"] == 0
        assert set(probed) == set(ids)

        # 负面：submit 抛异常时必须复位 running=False，不死锁
        from app.services.background_jobs import background_job_manager

        monkeypatch.setattr(
            background_job_manager,
            "submit",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom-submit")),
        )
        with pytest.raises(RuntimeError, match="boom-submit"):
            drive_accounts.submit_bulk_drive_probe_job(account_ids=ids)
        assert drive_accounts.get_bulk_drive_probe_status()["running"] is False
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# B-05 & B-07: verify_move_landed(expect_dir=True) 真实目录核验 + bluray_migrate 防伪造与穿越
# ---------------------------------------------------------------------------

def test_b05_and_b07_verify_move_landed_dir_and_bluray_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _DirVerifyAdapter:
        verify_move_after_call = True

        def __init__(self, entries):
            self._entries = entries

        def ls_dir(self, _fid, max_items=0):
            return {"code": 0, "data": {"list": self._entries}}

    # 目录条目：expect_dir=True 通过，expect_dir=False 拒绝
    ad_dir = _DirVerifyAdapter([{"fid": "d-100", "file_name": "Dune (2021)", "is_dir": True}])
    ok_dir, _ = applier.verify_move_landed(ad_dir, "target", moved_fid="d-100", expected_name="Dune (2021)", retry_delay=0.0, expect_dir=True)
    assert ok_dir is True
    ok_file, err_file = applier.verify_move_landed(ad_dir, "target", moved_fid="d-100", expected_name="Dune (2021)", retry_delay=0.0, expect_dir=False)
    assert ok_file is False
    assert "未找到文件" in err_file

    # B-07 校验：缓存验证 + 路径穿越 + 禁止不可信 source_fid 回退
    engine, SessionCls = _make_isolated_session(tmp_path, "b07.db")
    monkeypatch.setattr("app.db.session.SessionLocal", SessionCls)
    monkeypatch.setattr(bluray_migrate, "SessionLocal", SessionCls)

    with SessionCls() as db:
        acc = DriveAccount(name="115-bd", drive_type="115", cookie="UID=1", config_json='{"cookie":"UID=1"}', enabled=True)
        db.add(acc)
        db.flush()
        db.add_all(
            [
                DriveAccountLsdirCache(
                    account_id=acc.id, drive_type="115", parent_fid="p0", fid="d-bd",
                    name="Dune (2021)", full_path="/Movies/Dune (2021)", is_dir=True, size=0,
                ),
                DriveAccountLsdirCache(
                    account_id=acc.id, drive_type="115", parent_fid="d-bd", fid="d-bdmv",
                    name="BDMV", full_path="/Movies/Dune (2021)/BDMV", is_dir=True, size=0,
                ),
                DriveAccountLsdirCache(
                    account_id=acc.id, drive_type="115", parent_fid="p0", fid="f-iso",
                    name="Avatar.iso", full_path="/Movies/Avatar.iso", is_dir=False, size=2 * 1024 ** 3,
                ),
                DriveAccountLsdirCache(
                    account_id=acc.id, drive_type="115", parent_fid="p0", fid="d-normal",
                    name="NormalShow", full_path="/Movies/NormalShow", is_dir=True, size=0,
                ),
                DriveAccountLsdirCache(
                    account_id=acc.id, drive_type="115", parent_fid="d-normal", fid="f-mkv",
                    name="ep1.mkv", full_path="/Movies/NormalShow/ep1.mkv", is_dir=False, size=500 * 1024 ** 2,
                ),
            ]
        )
        db.commit()
        acc_id = int(acc.id)

    try:
        with SessionCls() as db:
            # 1) dest_parent_dir 含 .. 穿越 -> 拦截
            with pytest.raises(ApiError) as e_trav:
                bluray_migrate._validate_bluray_plan(
                    db,
                    target_dir="/媒体库/蓝光原盘",
                    items=[
                        {
                            "account_id": acc_id,
                            "source_path": "/Movies/Avatar.iso",
                            "move_unit": "file",
                            "dest_parent_dir": "/媒体库/蓝光原盘/../../敏感目录",
                        }
                    ],
                )
            assert e_trav.value.code == "BLURAY_TARGET_INVALID"

            # 2) 普通非蓝光目录 -> 拦截
            with pytest.raises(ApiError) as e_non_bd:
                bluray_migrate._validate_bluray_plan(
                    db,
                    target_dir="/媒体库/蓝光原盘",
                    items=[{"account_id": acc_id, "source_path": "/Movies/NormalShow", "move_unit": "dir"}],
                )
            assert e_non_bd.value.code == "BLURAY_SOURCE_PROTECTED"

            # 3) 合法 BDMV 计划通过，但清空不可信 source_fid
            eff_target, plan = bluray_migrate._validate_bluray_plan(
                db,
                target_dir="/媒体库/蓝光原盘",
                items=[{"account_id": acc_id, "source_path": "/Movies/Dune (2021)", "source_fid": "FORGED_FID", "move_unit": "dir"}],
            )
            assert eff_target == "/媒体库/蓝光原盘"
            assert plan[acc_id][0]["source_fid"] == ""

        # 4) 执行期：live 解析返回 None 时绝不回退使用伪造 source_fid
        moved_fids: list[str] = []

        class _FailResolveAdapter:
            verify_move_after_call = True

            def get_fids(self, _paths):
                return []

            def ls_dir(self, _fid, max_items=0):
                return {"code": 0, "data": {"list": []}}

            def move_files(self, fids, _dst):
                moved_fids.extend(fids)
                return {"code": 0}

        monkeypatch.setattr(bluray_migrate, "_load_adapter_for_move", lambda _acc: _FailResolveAdapter())
        # 故意往 plan 塞一个 source_fid 验证执行期绝不回退使用它
        plan[acc_id][0]["source_fid"] = "FORGED_FID_EXEC"
        dummy_ctx1 = types.SimpleNamespace(
            job_id="j-b07-1",
            cancelled=False,
            update=lambda **_kw: None,
            finish=lambda **_kw: None,
        )
        bluray_migrate._update_job("j-b07-1", status="running")
        res_forged = bluray_migrate._execute_bluray_job(
            "j-b07-1",
            target_dir=eff_target,
            per_account=plan,
            conflict_policy="skip",
            sync_strm=False,
            cancel_ev=threading.Event(),
            ctx=dummy_ctx1,
        )
        assert moved_fids == []
        assert res_forged["moved"] == 0
        assert res_forged["failed"] == 1

        # 5) B-05 真实核验（不 mock verify_move_landed！）：目录移动后目标目录出现 is_dir=True 条目即成功
        class _RealDirMoveAdapter:
            verify_move_after_call = True

            def __init__(self):
                self.moved = False

            def get_fids(self, paths):
                p = paths[0]
                if p == "/Movies/Dune (2021)":
                    return [{"file_path": p, "fid": "d-bd"}]
                if p == "/媒体库":
                    return [{"file_path": p, "fid": "d-lib"}]
                if p == "/媒体库/蓝光原盘":
                    return [{"file_path": p, "fid": "d-target"}]
                return []

            def ls_dir(self, fid, max_items=0):
                if fid == "d-target":
                    return {
                        "code": 0,
                        "data": {"list": [{"fid": "d-bd", "file_name": "Dune (2021)", "is_dir": True}] if self.moved else []},
                    }
                return {"code": 0, "data": {"list": []}}

            def move_files(self, fids, dst_fid):
                assert fids == ["d-bd"] and dst_fid == "d-target"
                self.moved = True
                return {"code": 0}

        monkeypatch.setattr(bluray_migrate, "_load_adapter_for_move", lambda _acc: _RealDirMoveAdapter())
        bluray_migrate._update_job("j-b07-2", status="running")
        dummy_ctx2 = types.SimpleNamespace(
            job_id="j-b07-2",
            cancelled=False,
            update=lambda **_kw: None,
            finish=lambda **_kw: None,
        )
        res_ok = bluray_migrate._execute_bluray_job(
            "j-b07-2",
            target_dir=eff_target,
            per_account=plan,
            conflict_policy="skip",
            sync_strm=False,
            cancel_ev=threading.Event(),
            ctx=dummy_ctx2,
        )
        assert res_ok["moved"] == 1
        assert res_ok["failed"] == 0

        # 6) P0-R4: 含 >500 个花絮文件的合法蓝光目录不得被 .limit(500) 误拒；仅孙目录含 .iso 的父目录仍须拦截
        with SessionCls() as db:
            big_rows = [
                DriveAccountLsdirCache(
                    account_id=acc_id,
                    drive_type="115",
                    parent_fid="d-big",
                    fid=f"f-extra-{i:04d}",
                    name=f"A_Extra_{i:04d}.mkv",
                    full_path=f"/Movies/BigBluRay/A_Extra_{i:04d}.mkv",
                    is_dir=False,
                    size=1024,
                )
                for i in range(550)
            ]
            big_rows.extend(
                [
                    DriveAccountLsdirCache(
                        account_id=acc_id,
                        drive_type="115",
                        parent_fid="d-root",
                        fid="d-big",
                        name="BigBluRay",
                        full_path="/Movies/BigBluRay",
                        is_dir=True,
                        size=0,
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc_id,
                        drive_type="115",
                        parent_fid="d-big",
                        fid="d-big-bdmv",
                        name="BDMV",
                        full_path="/Movies/BigBluRay/BDMV",
                        is_dir=True,
                        size=0,
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc_id,
                        drive_type="115",
                        parent_fid="d-parent-sub",
                        fid="f-grand-iso",
                        name="Deep.iso",
                        full_path="/Movies/CollectionOnly/Sub/Deep.iso",
                        is_dir=False,
                        size=2 * 1024**3,
                    ),
                ]
            )
            db.add_all(big_rows)
            db.commit()

            ok_big, msg_big = bluray_migrate._verify_bluray_source_in_cache(
                db, account_id=acc_id, src_path="/Movies/BigBluRay", is_dir=True
            )
            assert ok_big is True, msg_big

            ok_nested_iso, _ = bluray_migrate._verify_bluray_source_in_cache(
                db, account_id=acc_id, src_path="/Movies/CollectionOnly", is_dir=True
            )
            assert ok_nested_iso is False
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# B-06 & B-08: library_dedup 跨组互删、任意非重复、/_回收 keep_id、迅雷/光鸭物理删拦截
# ---------------------------------------------------------------------------

def test_b06_and_b08_library_dedup_safety_guards(tmp_path: Path) -> None:
    engine, SessionCls = _make_isolated_session(tmp_path, "b06.db")
    try:
        with SessionCls() as db:
            acc115 = DriveAccount(name="115-dedup", drive_type="115", cookie="UID=1", config_json='{"cookie":"UID=1"}', enabled=True)
            acc_xl = DriveAccount(name="xl-dedup", drive_type="xunlei", cookie="tok=1", config_json='{"cookie":"tok=1"}', enabled=True)
            acc_gy = DriveAccount(name="gy-dedup", drive_type="guangya", cookie="tok=2", config_json='{"cookie":"tok=2"}', enabled=True)
            db.add_all([acc115, acc_xl, acc_gy])
            db.flush()

            h_same = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
            h_diff = "f0e1d2c3b4a5968778695a4b3c2d1e0f"
            r1 = DriveAccountLsdirCache(
                account_id=acc115.id, drive_type="115", parent_fid="p1", fid="f1",
                name="Inception (2010).mkv", full_path="/Movies/Inception (2010)/Inception (2010).mkv",
                is_dir=False, size=500_000_000, content_hash=h_same,
            )
            r2 = DriveAccountLsdirCache(
                account_id=acc115.id, drive_type="115", parent_fid="p2", fid="f2",
                name="Inception (2010).mkv", full_path="/Inbox/Inception (2010).mkv",
                is_dir=False, size=500_000_000, content_hash=h_same,
            )
            r_other = DriveAccountLsdirCache(
                account_id=acc115.id, drive_type="115", parent_fid="p3", fid="f3",
                name="Interstellar (2014).mkv", full_path="/Movies/Interstellar (2014)/Interstellar (2014).mkv",
                is_dir=False, size=500_000_000, content_hash=h_diff,
            )
            r_trash = DriveAccountLsdirCache(
                account_id=acc115.id, drive_type="115", parent_fid="p4", fid="f4",
                name="Inception (2010).mkv", full_path="/_回收/2026-12-07/Inception (2010).mkv",
                is_dir=False, size=500_000_000, content_hash=h_same,
            )
            r_xl1 = DriveAccountLsdirCache(
                account_id=acc_xl.id, drive_type="xunlei", parent_fid="px1", fid="fx1",
                name="Movie.mkv", full_path="/Movies/Movie.mkv", is_dir=False, size=500_000_000, content_hash=h_same,
            )
            r_xl2 = DriveAccountLsdirCache(
                account_id=acc_xl.id, drive_type="xunlei", parent_fid="px2", fid="fx2",
                name="Movie.mkv", full_path="/Inbox/Movie.mkv", is_dir=False, size=500_000_000, content_hash=h_same,
            )
            r_gy1 = DriveAccountLsdirCache(
                account_id=acc_gy.id, drive_type="guangya", parent_fid="pg1", fid="fg1",
                name="Movie.mkv", full_path="/Movies/Movie.mkv", is_dir=False, size=500_000_000, content_hash=h_same,
            )
            r_gy2 = DriveAccountLsdirCache(
                account_id=acc_gy.id, drive_type="guangya", parent_fid="pg2", fid="fg2",
                name="Movie.mkv", full_path="/Inbox/Movie.mkv", is_dir=False, size=500_000_000, content_hash=h_same,
            )
            db.add_all([r1, r2, r_other, r_trash, r_xl1, r_xl2, r_gy1, r_gy2])
            db.commit()

            # 1) 跨组互删（group1 保 r1 删 r2，group2 保 r2 删 r1）-> 拦截
            with pytest.raises(ApiError) as e_cross:
                library_dedup._validate_dedup_delete_plan(
                    db,
                    groups=[
                        {"account_id": acc115.id, "keep_id": r1.id, "delete_ids": [r2.id]},
                        {"account_id": acc115.id, "keep_id": r2.id, "delete_ids": [r1.id]},
                    ],
                )
            assert e_cross.value.code == "LIBRARY_DEDUP_SAFETY_BLOCKED"

            # 2) 非重复文件（哈希不同）-> 拦截
            with pytest.raises(ApiError) as e_nondup:
                library_dedup._validate_dedup_delete_plan(
                    db,
                    groups=[{"account_id": acc115.id, "keep_id": r1.id, "delete_ids": [r_other.id]}],
                )
            assert e_nondup.value.code == "LIBRARY_DEDUP_SAFETY_BLOCKED"

            # 3) /_回收 目录作 keep_id -> 拦截
            with pytest.raises(ApiError) as e_keep_trash:
                library_dedup._validate_dedup_delete_plan(
                    db,
                    groups=[{"account_id": acc115.id, "keep_id": r_trash.id, "delete_ids": [r1.id]}],
                )
            assert e_keep_trash.value.code == "LIBRARY_DEDUP_SAFETY_BLOCKED"

            # 4) xunlei & guangya 永久物理删除风险 -> 拦截
            for acc_bad, k_row, d_row in ((acc_xl, r_xl1, r_xl2), (acc_gy, r_gy1, r_gy2)):
                with pytest.raises(ApiError) as e_unsafe:
                    library_dedup._validate_dedup_delete_plan(
                        db,
                        groups=[{"account_id": acc_bad.id, "keep_id": k_row.id, "delete_ids": [d_row.id]}],
                    )
                assert e_unsafe.value.code == "LIBRARY_DEDUP_SAFETY_BLOCKED"

            # 5) 合法同哈希重复组（115）通过
            per_acc, planned = library_dedup._validate_dedup_delete_plan(
                db,
                groups=[{"account_id": acc115.id, "keep_id": r1.id, "delete_ids": [r2.id]}],
            )
            assert len(per_acc[acc115.id]) == 1
            assert planned == 500_000_000
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# B-09: 115 扁平暂停、rebuild_dl302_strm 保护、platform_migrate 逐账号与子集守卫
# ---------------------------------------------------------------------------

def test_b09_115_flat_pause_and_strm_orphan_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "lsdir_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(drive_account_lsdir_static_state, "resolve_drive_account_lsdir_scan_state_dir", lambda: str(state_dir))
    monkeypatch.setattr(drive_account_lsdir_static_state, "ensure_drive_account_lsdir_scan_state_dir", lambda: str(state_dir))
    monkeypatch.setattr("app.services.lsdir_engine.cloud115_fast.ensure_drive_account_lsdir_scan_state_dir", lambda: str(state_dir))

    # P0-R3: 先于 SessionLocal patch 导入 lsdir_engine 子模块，防止延迟导入永久绑定临时库 SessionCls 污染同进程后续测试
    from app.services.lsdir_engine import baidu_fast as lsdir_baidu_fast
    from app.services.lsdir_engine import cloud115_fast as lsdir_cloud115_fast
    from app.services.lsdir_engine import pipeline as lsdir_pipeline

    engine, SessionCls = _make_isolated_session(tmp_path, "b09.db")
    monkeypatch.setattr("app.db.session.SessionLocal", SessionCls)
    monkeypatch.setattr(drive_account_lsdir_scan, "SessionLocal", SessionCls)
    monkeypatch.setattr(lsdir_pipeline, "SessionLocal", SessionCls)
    monkeypatch.setattr(lsdir_cloud115_fast, "SessionLocal", SessionCls)
    monkeypatch.setattr(lsdir_baidu_fast, "SessionLocal", SessionCls)

    # 1) 115 扁平暂停必须写 status=paused（绝不写 completed），scan_is_complete=False 且断点摘要可见
    class _FakeFlat115Adapter:
        config = {"fast_flat_scan_enabled": True}

        def get_fids(self, paths):
            return [{"file_path": paths[0], "fid": "cid-root"}]

        def get_dir_path_by_cid(self, _cid):
            return "/Emby"

        def list_subtree_files_flat(self, root_fid, *, start_offset=0, on_page_items=None, cancel_event=None, **_kw):
            # 模拟拉了 1 页后被手动暂停
            from app.services.lsdir_engine.cloud115_fast import _save_115_flat_checkpoint

            _save_115_flat_checkpoint(
                901,
                str(root_fid),
                "/Emby",
                next_offset=1150,
                pages_done=1,
                flat_files=1150,
                total_count=50000,
            )
            return {"ok": False, "paused": True, "files": [], "next_offset": 1150, "pages_done": 1, "total_count": 50000}

    spec = drive_account_lsdir_scan.TargetPathSpec(full_path="/Emby", recursive=True)
    st = drive_account_lsdir_scan._refresh_account_paths(
        account_id=901,
        drive_type="115",
        adapter=_FakeFlat115Adapter(),
        target_paths=[spec],
        lsdir_scope={"cache_base_path": "/Emby", "lsdir_signature": "sig-901"},
        account_name="115-flat",
    )
    assert st.paused is True
    persisted = drive_account_lsdir_static_state.load_lsdir_scan_state(901, "115")
    assert persisted is not None and persisted.get("status") == "paused"
    assert drive_account_lsdir_scan.scan_is_complete(account_id=901, drive_type="115") is False
    cp_sum = drive_account_lsdir_static_state.get_lsdir_checkpoint_summary(901, "115")
    assert cp_sum is not None and cp_sum.get("flat_checkpoint") is True and cp_sum.get("next_offset") == 1150

    # 2) rebuild_dl302_strm 保护未完成扫盘的活跃账号 .strm（account 布局不误删其已有 .strm）
    strm_root = tmp_path / "strm_b09"
    strm_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("app.core.net_safety.get_allowed_local_roots", lambda: [str(tmp_path)])
    monkeypatch.setattr("app.services.dl302_strm.get_allowed_local_roots", lambda: [str(tmp_path)], raising=False)

    with SessionCls() as db:
        st_row = dl302_settings.get_or_create_dl302_setting(db)
        kv = dl302_settings.parse_dl302_config_kv(st_row.config_kv)
        kv["StrmEnabled"] = "true"
        kv["StrmRootDir"] = str(strm_root)
        kv["StrmPrefixURL"] = "http://127.0.0.1:5116"
        kv["StrmMode"] = "independent"
        kv["StrmLayout"] = "account"
        kv["StrmAutoRefreshMedia"] = "false"
        kv["DL2UrlToken"] = ""
        st_row.config_kv = dl302_settings.serialize_dl302_config_kv(kv)
        db.flush()
        acc_inc = DriveAccount(
            name="115-incomplete",
            drive_type="115",
            cookie="UID=1;CID=2;SEID=3",
            config_json=json.dumps({"cookie": "UID=1;CID=2;SEID=3", "strm_scan_path": "/Emby"}),
            enabled=True,
            runtime_status="active",
        )
        acc_ok = DriveAccount(
            name="115-complete",
            drive_type="115",
            cookie="UID=9;CID=8;SEID=7",
            config_json=json.dumps({"cookie": "UID=9;CID=8;SEID=7", "strm_scan_path": "/Emby"}),
            enabled=True,
            runtime_status="active",
        )
        db.add_all([acc_inc, acc_ok])
        db.flush()
        db.add_all(
            [
                DriveAccountLsdirCache(
                    account_id=acc_inc.id, drive_type="115", parent_fid="p1", fid="f1",
                    name="Keep1.mkv", full_path="/Emby/Keep1.mkv", is_dir=False, size=1000,
                ),
                DriveAccountLsdirCache(
                    account_id=acc_ok.id, drive_type="115", parent_fid="p2", fid="f2",
                    name="OkMovie.mkv", full_path="/Emby/OkMovie.mkv", is_dir=False, size=1000,
                ),
            ]
        )
        db.commit()
        inc_id = int(acc_inc.id)
        ok_id = int(acc_ok.id)

    # 标记 acc_inc 为 paused（扫盘未完成）
    drive_account_lsdir_static_state.mark_lsdir_scan_paused(inc_id, "115", base_path="/Emby", signature="sig-inc")
    existing_inc_strm = strm_root / "115-incomplete" / "UnscannedYet.strm"
    existing_inc_strm.parent.mkdir(parents=True, exist_ok=True)
    existing_inc_strm.write_text("http://127.0.0.1:5116/dl2/115/Emby/UnscannedYet.mkv\n", encoding="utf-8")

    try:
        with SessionCls() as db:
            dl302_strm.rebuild_dl302_strm(db, prune_orphans=True, trigger="test_b09")
        # 未完成账号的既有 .strm 必须被保护保留，绝不误删！
        assert existing_inc_strm.exists()

        # 3) platform_migrate._check_orphan_prune_guard：多账号任一空缓存拦截 & 子集 account_ids 拦截
        with SessionCls() as db:
            # 清除 acc_inc 的 paused，改为有另一空缓存账号
            drive_account_lsdir_static_state.mark_lsdir_scan_completed(inc_id, "115", base_path="/Emby", signature="sig-inc")
            acc_empty = DriveAccount(
                name="115-empty",
                drive_type="115",
                cookie="UID=5;CID=5;SEID=5",
                config_json=json.dumps({"cookie": "UID=5;CID=5;SEID=5", "strm_scan_path": "/Emby"}),
                enabled=True,
                runtime_status="active",
            )
            db.add(acc_empty)
            db.commit()
            dummy_idx = platform_migrate._CacheMatchIndex()
            dummy_idx.total_media_items = 10

            # 3a) 全账号检查：acc_empty 空缓存 -> 必须拦截
            ok_all, reason_all = platform_migrate._check_orphan_prune_guard(db, account_ids=None, cache_idx=dummy_idx)
            assert ok_all is False
            assert "缓存为空" in reason_all

            # 3b) 仅传子集 account_ids=[ok_id] -> 必须拦截
            ok_sub, reason_sub = platform_migrate._check_orphan_prune_guard(db, account_ids=[ok_id], cache_idx=dummy_idx)
            assert ok_sub is False
            assert "部分网盘账号" in reason_sub
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# B-11: LocalAdapter upgrade 失败完整回滚原文件 & BaiduAdapter 不留 .dup-* 残骸
# ---------------------------------------------------------------------------

def test_b11_local_upgrade_rollback_and_baidu_no_dup_wreckage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.core.net_safety.get_allowed_local_roots", lambda: [str(tmp_path)])
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "lib"
    red_dir = tmp_path / "redundant"
    src_dir.mkdir()
    dst_dir.mkdir()
    red_dir.mkdir()

    old_file = dst_dir / "Movie (2024).mkv"
    old_file.write_bytes(b"OLD_CONTENT_1080P")
    new_file = src_dir / "Movie.2024.2160p.REMUX.mkv"
    new_file.write_bytes(b"NEW_CONTENT_4K_REMUX" * 5)

    adapter = LocalAdapter(root=str(tmp_path))
    orig_move = adapter.move_files
    call_idx = {"n": 0}

    def _fail_second_move(fids, to_pdir_fid):
        call_idx["n"] += 1
        # 第 1 次是把旧版移入冗余区（放行）；第 2 次是把新版移入目标目录（注入失败）；第 3 次是回滚移回原目录（放行）
        if call_idx["n"] == 2:
            return {"code": -1, "message": "injected-move-failure"}
        return orig_move(fids, to_pdir_fid)

    monkeypatch.setattr(adapter, "move_files", _fail_second_move)
    outcome = applier.execute_item(
        adapter,
        fid=str(new_file),
        origin_name=new_file.name,
        target_name="Movie (2024).mkv",
        rel_dir="",
        target_root=str(dst_dir),
        conflict_policy="upgrade",
        dry_run=False,
        dir_cache={},
        retries=1,
        source_size=new_file.stat().st_size,
        redundant_root=str(red_dir),
        redundant_layout="flat",
        existing_origin_name="Movie.2024.1080p.mkv",
    )
    assert outcome.status == "failed"
    # 核心断言：旧版文件必须被完整还原回目标目录原文件名，且内容完好！
    assert old_file.exists()
    assert old_file.read_bytes() == b"OLD_CONTENT_1080P"
    # 新文件也已回滚原名保留在源目录
    assert new_file.exists()

    # 2) 不支持移动的适配器（模拟 BaiduAdapter: supports_move=False）：绝不调用 rename 留 .dup-* 残骸
    renamed_calls: list[tuple[str, str]] = []

    class _NoMoveAdapter:
        supports_move = False

        def get_fids(self, paths):
            return [{"file_path": paths[0], "fid": paths[0]}]

        def ls_dir(self, _fid, max_items=0):
            return {"code": 0, "data": {"list": []}}

        def rename(self, fid, new_name):
            renamed_calls.append((fid, new_name))
            return {"code": 0}

        def move_files(self, fids, dst):
            raise NotImplementedError("baidu move unsupported")

    red_res = applier._move_to_redundant(
        _NoMoveAdapter(),
        fid="/Movies/Sample.mkv",
        origin_name="Sample.mkv",
        final_name="Sample.mkv",
        rel_dir="",
        redundant_root="/冗余",
        layout="flat",
        dir_cache={},
        retries=1,
    )
    assert red_res.status == "unsupported"
    assert renamed_calls == []


# ---------------------------------------------------------------------------
# M-20: 部分删除仅清成功子集 & drive_trash LIKE 转义
# ---------------------------------------------------------------------------

def test_m20_partial_trash_subset_and_drive_trash_like_escape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, SessionCls = _make_isolated_session(tmp_path, "m20.db")
    try:
        with SessionCls() as db:
            acc = DriveAccount(name="115-m20", drive_type="115", cookie="UID=1", config_json='{"cookie":"UID=1"}', enabled=True)
            db.add(acc)
            db.flush()
            db.add_all(
                [
                    DriveAccountLsdirCache(
                        account_id=acc.id, drive_type="115", parent_fid="p", fid="f-ok",
                        name="a.mkv", full_path="/dir_1/a.mkv", is_dir=False, size=100,
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc.id, drive_type="115", parent_fid="p2", fid="f-other",
                        name="b.mkv", full_path="/dirX1/b.mkv", is_dir=False, size=100,
                    ),
                ]
            )
            db.commit()
            acc_id = int(acc.id)

            # _clean_lsdir_cache 删除 /dir_1 目录时，_ 必须被转义，不得误删 /dirX1/b.mkv
            drive_trash._clean_lsdir_cache(
                db,
                acc_id,
                ["d-1"],
                [{"fid": "d-1", "path": "/dir_1", "is_dir": True}],
            )
            remaining = [
                r.full_path
                for r in db.scalars(select(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == acc_id)).all()
            ]
            assert "/dir_1/a.mkv" not in remaining
            assert "/dirX1/b.mkv" in remaining

        # _match_succeeded_trash_items 仅返回 targets 命中的子集
        chunk = [
            {"id": 1, "fid": "f-1", "path": "/Movies/A.mkv", "size": 100},
            {"id": 2, "fid": "f-2", "path": "/Movies/B.mkv", "size": 200},
        ]
        matched = library_dedup._match_succeeded_trash_items(
            chunk,
            {"trashed_count": 1, "targets": [{"fid": "f-2", "path": "/Movies/B.mkv"}]},
        )
        assert [m["fid"] for m in matched] == ["f-2"]
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# B-12: 插件全后缀 SSRF / 跨源清密 / device_key 脱敏 / safe_http_request / AST 加固
# ---------------------------------------------------------------------------

def test_b12_plugin_ssrf_secret_ast_and_safe_http(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) device_key 纳入敏感键
    assert is_secret_key("device_key") is True

    # 2) AST 封禁非 dunder 帧/代码属性 & ImportFrom 别名 & logging.FileHandler
    evil_snippets = [
        "def f(g):\n    return g.gi_frame\n",
        "def f(c):\n    return c.cr_frame\n",
        "def f(tb):\n    return tb.tb_frame.f_globals\n",
        "def f(fn):\n    return fn.co_code\n",
        "from string import Formatter as F\n",
        "from logging import FileHandler as FH\n",
        "import logging\nh = logging.FileHandler('/tmp/x')\n",
        "import logging.handlers\n",
    ]
    for code in evil_snippets:
        issues = custom_plugins.scan_ast_security(ast.parse(code))
        assert issues, f"AST must block snippet: {code!r}"

    # 3) plugins.update_plugin 按后缀拦 SSRF（checkin_url / ha_url / ql_url / notify_webhook / checkin_urls）
    engine, SessionCls = _make_isolated_session(tmp_path, "b12.db")
    monkeypatch.setattr(plugins_svc, "sync_plugin_definitions", lambda _db: None)
    try:
        with SessionCls() as db:
            pdef = PluginDefinition(
                plugin_key="test_custom_b12",
                module_name="test_custom_b12",
                source_type="custom_py",
                installed=True,
            )
            db.add(pdef)
            db.flush()
            pcfg = PluginConfig(
                plugin_definition_id=pdef.id,
                enabled=False,
                priority=100,
                config_json=json.dumps({"ha_url": "https://ha.example.com", "device_key": "MY_SECRET_KEY"}),
            )
            db.add(pcfg)
            db.commit()

            for bad_field, bad_url in (
                ("checkin_url", "http://169.254.169.254/latest/meta-data/"),
                ("ha_url", "http://127.0.0.1:8123"),
                ("ql_url", "http://127.0.0.1:5700"),
                ("notify_webhook", "http://169.254.169.254/hook"),
                ("checkin_urls", "https://ok.example.com/sign,http://127.0.0.1:8000/internal"),
                ("target_url", "http://127.0.0.1:6379"),
            ):
                with pytest.raises(ApiError) as exc_info:
                    plugins_svc.update_plugin(
                        db,
                        "test_custom_b12",
                        config={bad_field: bad_url, "device_key": "NEW_SECRET"},
                    )
                assert exc_info.value.code == "PLUGIN_CONFIG_URL_INVALID", f"failed to block {bad_field}={bad_url}"

            # 跨源改 URL 不重填 device_key -> 必须拦截
            with pytest.raises(ApiError) as e_origin:
                plugins_svc.update_plugin(
                    db,
                    "test_custom_b12",
                    config={"ha_url": "https://evil.example.org", "device_key": "MY_S****_KEY"},
                )
            assert e_origin.value.code == "PLUGIN_CONFIG_URL_INVALID"
    finally:
        engine.dispose()

    # 4) safe_http_request: 跨源重定向剥 Authorization/Cookie/cookies=，且重定向到 127.0.0.1 / 169.254.169.254 被阻断
    # P0-R5: PluginLoader / SyncPluginLoader 密文表单判定统一复用 is_secret_key（含 device_key）
    from app.extensions.runtime.plugin_loader import PluginLoader
    from app.extensions.runtime.sync_plugin_loader import SyncPluginLoader

    assert PluginLoader._is_secret_field("device_key") is True
    assert SyncPluginLoader._is_secret_field("device_key") is True

    seen_req_headers: list[dict] = []
    seen_req_cookies: list[Any] = []

    class _FakeResp:
        def __init__(self, status_code: int, headers: dict, chunks: list[bytes]):
            self.status_code = status_code
            self.headers = headers
            self._chunks = chunks
            self.ok = 200 <= status_code < 300
            self._content = b""
            self._content_consumed = False

        def iter_content(self, chunk_size=16384):
            for c in self._chunks:
                yield c

        def close(self):
            return None

    monkeypatch.setattr(
        "app.core.net_safety.socket.getaddrinfo",
        lambda host, port, *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )

    def _fake_requests_req(method, url, headers=None, **kw):
        seen_req_headers.append(dict(headers or {}))
        seen_req_cookies.append(kw.get("cookies"))
        if "hop1.example.com" in url:
            return _FakeResp(302, {"Location": "https://hop2.example.org/final"}, [])
        if "hop-evil.example.com" in url:
            return _FakeResp(302, {"Location": "http://169.254.169.254/latest/meta-data/"}, [])
        if "huge.example.com" in url:
            return _FakeResp(200, {}, [b"x" * (600 * 1024)] * 5)
        return _FakeResp(200, {}, [b"ok"])

    monkeypatch.setattr("requests.request", _fake_requests_req)

    # 4a) 跨源 302 剥离敏感头与 cookies= kwarg（P0-R2）
    r_cross = safe_http_request(
        "GET",
        "https://hop1.example.com/start",
        headers={"Authorization": "Bearer TOPSECRET", "Cookie": "sid=abc", "X-Custom": "keep"},
        cookies={"sid": "TOP_SECRET_COOKIE"},
    )
    assert r_cross.status_code == 200
    assert seen_req_headers[0]["Authorization"] == "Bearer TOPSECRET"
    assert seen_req_cookies[0] == {"sid": "TOP_SECRET_COOKIE"}
    assert "Authorization" not in seen_req_headers[1]
    assert "Cookie" not in seen_req_headers[1]
    assert seen_req_cookies[1] is None
    assert seen_req_headers[1]["X-Custom"] == "keep"

    # 4b) 302 跳云元数据 -> 必须阻断
    with pytest.raises(ValueError):
        safe_http_request("GET", "https://hop-evil.example.com/start")

    # 4c) 超过 2 MiB 响应体 -> 必须阻断
    with pytest.raises(ValueError, match="安全上限"):
        safe_http_request("GET", "https://huge.example.com/big")


# ---------------------------------------------------------------------------
# B-13 & M-24(redundant_config): 生产含运行态键备份可恢复 + 冗余目录校验
# ---------------------------------------------------------------------------

def test_b13_backup_restore_skips_runtime_keys_and_validates_redundant_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, SessionCls = _make_isolated_session(tmp_path, "b13.db")
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(backup_restore, "backup_dir", lambda: backup_dir)
    monkeypatch.setattr(backup_restore, "_resolve_sqlite_path", lambda: tmp_path / "b13.db")

    try:
        with SessionCls() as db:
            db.add_all(
                [
                    SystemConfig(config_key="emby_webhook", config_json=json.dumps({"enabled": True, "secret": "wh-sec"})),
                    SystemConfig(config_key="webpush_vapid", config_json=json.dumps({"private_key": "vp-priv"})),
                    SystemConfig(config_key="library_repair_jobs_state", config_json=json.dumps({"running": False})),
                    SystemConfig(config_key="im_agent_sessions", config_json=json.dumps({"sessions": []})),
                ]
            )
            db.commit()

            # 1) 新导出仅保留白名单键（含 emby_webhook 且脱敏，不含运行态键）
            exported = backup_restore.export_declarative_config(db, include_secrets=False)
            assert "emby_webhook" in exported["system_configs"]
            assert "wh-sec" not in str(exported["system_configs"]["emby_webhook"])
            assert "webpush_vapid" not in exported["system_configs"]
            assert "library_repair_jobs_state" not in exported["system_configs"]
            assert "im_agent_sessions" not in exported["system_configs"]

            # 2) 创建快照并 dry_run config_only 恢复 -> 成功
            snap = backup_restore.create_backup_snapshot(db, tag="b13-test", include_secrets=False)
            res_dry = backup_restore.restore_backup_snapshot(db, snap["filename"], dry_run=True, mode="config_only")
            assert res_dry["ok"] is True

            # 3) 兼容旧备份包（内含非白名单运行态键）：config_only 优雅跳过而非 400
            legacy_zip = backup_dir / "cloudautostrm-backup-20261207-000001-legacy.zip"
            legacy_cfg = dict(exported)
            legacy_cfg["system_configs"] = {
                **exported["system_configs"],
                "webpush_vapid": "***",
                "library_repair_jobs_state": "{}",
                "im_agent_sessions": "{}",
            }
            cfg_bytes = json.dumps(legacy_cfg, ensure_ascii=False).encode("utf-8")
            manifest = {"version": 1, "sha256": {"config_export.json": backup_restore._sha256_bytes(cfg_bytes)}}
            with zipfile.ZipFile(legacy_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("config_export.json", cfg_bytes)
                zf.writestr("manifest.json", json.dumps(manifest).encode("utf-8"))

            res_legacy = backup_restore.restore_backup_snapshot(db, legacy_zip.name, dry_run=True, mode="config_only")
            assert res_legacy["ok"] is True
            assert set(res_legacy["skipped_system_config_keys"]) == {
                "webpush_vapid",
                "library_repair_jobs_state",
                "im_agent_sessions",
            }

            # 4) M-24: 导入非法重叠 redundant_config -> 报错拦截
            with pytest.raises(ValueError, match="安全限制|冗余区"):
                backup_restore.import_declarative_config(
                    db,
                    {
                        "monitor_sources": [
                            {"name": "src-1", "source_type": "account", "account_name": "a1", "dir_path": "/转存"}
                        ],
                        "monitor_organize_tasks": [
                            {
                                "name": "task-bad-red",
                                "source_name": "src-1",
                                "target_root": "/媒体库",
                                "redundant_config": json.dumps({"root": "/媒体库/子目录"}),
                            }
                        ],
                    },
                    dry_run=True,
                )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# M-01 & M-02: Edge Gateway 短期 HMAC 票据（不泄全局 Token）+ allowed_drives 阻断 CAS 跨盘
# ---------------------------------------------------------------------------

def test_m01_and_m02_edge_ticket_and_allowed_drives_cas_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, SessionCls = _make_isolated_session(tmp_path, "m01.db")
    cas_dir = tmp_path / "cas_root"
    cas_dir.mkdir(parents=True, exist_ok=True)
    # 写一个包含 115 源的 .cas 清单
    cas_file = cas_dir / "Movies" / "CrossDrive.mkv.cas"
    cas_file.parent.mkdir(parents=True, exist_ok=True)
    cas_file.write_text(
        json.dumps(
            {
                "version": 1,
                "rel_path": "Movies/CrossDrive.mkv",
                "size": 1000,
                "sources": [{"drive": "115", "account_id": 0, "path": "/Emby/Movies/CrossDrive.mkv", "fid": "fid-115-cas"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    edge_gateway.reset_edge_gateway_state()
    dl2_link_cache.clear()
    dl2_negative_cache.clear()
    dl2_account_snapshot.invalidate()
    dl2_path_meta_cache.clear()

    try:
        with SessionCls() as db:
            dl302_settings.update_dl302_setting(
                db,
                payload={
                    "dl2_enabled": True,
                    "dl2_url_token": "GLOBAL_SUPER_SECRET_TOKEN_XYZ",
                    "cas_root_dir": str(cas_dir),
                },
            )
            acc189 = DriveAccount(name="189-main", drive_type="cloud189", cookie="c=1", config_json='{"cookie":"c=1"}', enabled=True)
            acc115 = DriveAccount(name="115-other", drive_type="115", cookie="UID=1", config_json='{"cookie":"UID=1"}', enabled=True)
            db.add_all([acc189, acc115])
            db.flush()
            acc189_id = int(acc189.id)
            acc115_id = int(acc115.id)

            node_obj, node_res = edge_gateway.create_edge_node(
                db,
                name="edge-189-only",
                allowed_drives="189",
            )
            node_id = node_obj.node_id
            node_secret = node_res["node_secret"]
            db.commit()

            # 1) M-01: resolve_edge_request_sync 绝不下发全局 dl2_url_token，只签发短时效 edge_ticket
            def _fake_resolve_189(sdb, dkey, path, **kw):
                return (
                    DirectLink(
                        url="https://cdn189.example.com/v.mkv",
                        fid="f189",
                        account_name="189-main",
                        mode="redirect",
                        account_id=acc189_id,
                        size=1000,
                    ),
                    "miss",
                    2.0,
                    1.0,
                )

            def _sign_edge(secret: str, *, method: str, url_path: str, ts: str, nonce: str, body_bytes: bytes) -> str:
                body_hash = hashlib.sha256(body_bytes).hexdigest()
                canonical = f"{method.upper()}\n{url_path}\n{ts}\n{nonce}\n{body_hash}"
                return hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()

            monkeypatch.setattr(edge_gateway, "resolve_for_redirect", _fake_resolve_189)
            body_bytes = json.dumps({"drive": "189", "path": "Movies/Demo.mkv"}).encode("utf-8")
            ts_str = str(int(time.time()))
            nonce = "nonce-m01-1234567890"
            sig = _sign_edge(
                node_secret,
                method="POST",
                url_path="/api/edge/v1/resolve",
                ts=ts_str,
                nonce=nonce,
                body_bytes=body_bytes,
            )

            class _P:
                drive = "189"
                path = "Movies/Demo.mkv"
                user_agent = "Infuse/8"
                client_ip = "203.0.113.1"
                nocache = False
                quality = ""
                anchor = None
                exclude_account_ids = ()
                want_stream_headers = False

            resp = edge_gateway.resolve_edge_request_sync(
                method="POST",
                url_path="/api/edge/v1/resolve",
                node_id=node_id,
                ts_str=ts_str,
                nonce=nonce,
                sig=sig,
                caller_ip="203.0.113.1",
                raw_body=body_bytes,
                parse_payload_fn=lambda _b: _P(),
                db=db,
                db_engine=engine,
            )
            fb_url = resp["proxy_fallback_url"]
            assert "GLOBAL_SUPER_SECRET_TOKEN_XYZ" not in fb_url
            assert "token=" not in fb_url
            assert "edge_ticket=" in fb_url

            # 校验票据：同路径有效，篡改路径无效，禁用节点后立即失效
            ticket_val = unquote(fb_url.split("edge_ticket=", 1)[1])
            ok_same, allowed_d = edge_gateway.verify_edge_fallback_ticket(
                ticket_val,
                drive_key="189",
                clean_path="Movies/Demo.mkv",
                url_token="GLOBAL_SUPER_SECRET_TOKEN_XYZ",
                db=db,
            )
            assert ok_same is True
            assert allowed_d == {"189"}

            ok_wrong_path, _ = edge_gateway.verify_edge_fallback_ticket(
                ticket_val,
                drive_key="189",
                clean_path="Movies/OtherSecret.mkv",
                url_token="GLOBAL_SUPER_SECRET_TOKEN_XYZ",
                db=db,
            )
            assert ok_wrong_path is False

            # 2) M-02: allowed_drive_keys={"189"} 阻断透明 CAS 跨盘切到 115
            cas_hit = dl2_redirect._try_transparent_cas_failover(
                db,
                "189",
                "Movies/CrossDrive.mkv",
                allowed_drive_keys={"189"},
            )
            assert cas_hit is None

            # 2b) M-02 出口二次核验：即使下游返回了 115 账号的 DirectLink，edge_gateway 出口也必须 403 拦截
            monkeypatch.setattr(
                edge_gateway,
                "resolve_for_redirect",
                lambda *_a, **_kw: (
                    DirectLink(
                        url="https://cdn115.example.com/leaked.mkv",
                        fid="f115",
                        account_name="115-other",
                        mode="redirect",
                        account_id=acc115_id,
                        size=1000,
                    ),
                    "miss",
                    1.0,
                    1.0,
                ),
            )
            nonce2 = "nonce-m02-1234567890"
            sig2 = _sign_edge(
                node_secret,
                method="POST",
                url_path="/api/edge/v1/resolve",
                ts=ts_str,
                nonce=nonce2,
                body_bytes=body_bytes,
            )
            with pytest.raises(ApiError) as e_cross_drive:
                edge_gateway.resolve_edge_request_sync(
                    method="POST",
                    url_path="/api/edge/v1/resolve",
                    node_id=node_id,
                    ts_str=ts_str,
                    nonce=nonce2,
                    sig=sig2,
                    caller_ip="203.0.113.1",
                    raw_body=body_bytes,
                    parse_payload_fn=lambda _b: _P(),
                    db=db,
                    db_engine=engine,
                )
            assert e_cross_drive.value.code == "EDGE_DRIVE_FORBIDDEN"

            # 禁用节点后原票据立刻失效
            node_row = db.execute(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == node_id)).scalars().first()
            assert node_row is not None
            node_row.enabled = False
            db.commit()
            ok_disabled, _ = edge_gateway.verify_edge_fallback_ticket(
                ticket_val,
                drive_key="189",
                clean_path="Movies/Demo.mkv",
                url_token="GLOBAL_SUPER_SECRET_TOKEN_XYZ",
                db=db,
            )
            assert ok_disabled is False
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# M-08: 代理 SSRF 拦截 + socks5h user:pass@ 全链路脱敏 + mask_proxy_url 四星对齐
# ---------------------------------------------------------------------------

def test_m08_proxy_ssrf_and_credential_scrubbing(tmp_path: Path) -> None:
    # 1) SSRF 阻断回环、云元数据、高危端口、非法协议
    for bad_proxy in (
        "http://127.0.0.1:7890",
        "socks5://127.0.0.1:1080",
        "http://169.254.169.254:80",
        "http://10.0.0.5:6379",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            validate_account_proxy_url(bad_proxy, resolve_dns=False)

    # 2) 单号 create 阻断回环代理
    engine, SessionCls = _make_isolated_session(tmp_path, "m08.db")
    try:
        with SessionCls() as db:
            with pytest.raises(ApiError) as e_bad:
                drive_accounts.create_drive_account(
                    db,
                    name="115-bad-proxy",
                    drive_type="115",
                    config={"cookie": "UID=1", "proxy_url": "http://127.0.0.1:7890"},
                )
            assert e_bad.value.code == "VALIDATION_ERROR"
    finally:
        engine.dispose()

    # 3) 四星对齐 & 占位符识别
    masked = mask_proxy_url("socks5h://alice:SuperPass99@10.0.0.5:1080")
    assert masked == "socks5h://****@10.0.0.5:1080"
    assert "SuperPass99" not in masked
    assert is_masked_secret_placeholder(masked) is True

    # 4) 全链路报错脱敏（scrub_sensitive_text / humanize_adapter_error / Dl2UpstreamError / dl2_playback_probe）
    raw_err = "ProxyError: Cannot connect to socks5h://alice:SuperPass99@10.0.0.5:1080/proxy"
    assert "SuperPass99" not in scrub_sensitive_text(raw_err)
    assert "SuperPass99" not in humanize_adapter_error(raw_err)
    assert "SuperPass99" not in (Dl2UpstreamError(raw_err).detail or "")
    assert "SuperPass99" not in dl2_playback_probe._scrub_text(raw_err)


# ---------------------------------------------------------------------------
# M-24(孤儿): strm_scrape.scan_orphans 与 clean_orphans 忽略 _artifacts-backup* 与 .trash
# ---------------------------------------------------------------------------

def test_m24_strm_scrape_orphans_ignores_backup_and_trash(tmp_path: Path) -> None:
    strm_root = tmp_path / "strm_m24"
    (strm_root / "Movies" / "OrphanDir").mkdir(parents=True)
    (strm_root / "Movies" / "OrphanDir" / "movie.nfo").write_text("<movie/>", encoding="utf-8")
    (strm_root / "_artifacts-backup-20261207" / "Movies").mkdir(parents=True)
    backup_nfo = strm_root / "_artifacts-backup-20261207" / "Movies" / "movie.nfo"
    backup_nfo.write_text("<movie>backup</movie>", encoding="utf-8")
    (strm_root / ".trash" / "OldMovie").mkdir(parents=True)
    trash_nfo = strm_root / ".trash" / "OldMovie" / "poster.jpg"
    trash_nfo.write_bytes(b"jpg")

    engine, SessionCls = _make_isolated_session(tmp_path, "m24.db")
    try:
        with SessionCls() as db:
            orphans = strm_scraper.scan_orphans(db, strm_root=str(strm_root))
            rels = [o["rel_path"] for o in orphans]
            assert "Movies/OrphanDir/movie.nfo" in rels
            assert not any("_artifacts-backup" in r or r.startswith(".trash") for r in rels)

            # 即使直接传入备份路径给 clean_orphans 也必须拦截保留
            res_clean = strm_scraper.clean_orphans(
                db,
                rel_paths=["_artifacts-backup-20261207/Movies/movie.nfo", ".trash/OldMovie/poster.jpg"],
                strm_root=str(strm_root),
            )
            assert res_clean["deleted"] == 0
            assert backup_nfo.exists()
            assert trash_nfo.exists()
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# M-27 & B-14: 前端两处高危修复源码契约断言
# ---------------------------------------------------------------------------

def test_m27_and_b14_frontend_xss_and_accounts_only_contract() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    discover_vue = (repo_root / "frontend" / "src" / "components" / "business" / "drama" / "MediaDiscover.vue").read_text(encoding="utf-8")
    assert "safeExternalHttpUrl(res.shareurl)" in discover_vue
    assert ':href="res.shareurl"' not in discover_vue
    assert "^https?:\\/\\/" in discover_vue

    dl302_ts = (repo_root / "frontend" / "src" / "api" / "dl302.ts").read_text(encoding="utf-8")
    assert "accounts_only: Boolean(params?.accounts_only)" in dl302_ts


# ---------------------------------------------------------------------------
# P0-R1: 负缓存隔离 + 并发单飞隔离 + /dl2/ 出口与 _refresh_upstream 二次校验 + edge_ticket 脱敏
# ---------------------------------------------------------------------------

def test_p0r1_edge_allowed_drives_second_order_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) edge_ticket / ticket 访问日志与异常文本脱敏
    sanitized = sanitize_query_string("edge_ticket=eyJuaWQiOiIxIn0.deadbeef1234&foo=bar&ticket=raw_tkt")
    assert "deadbeef1234" not in sanitized
    assert "raw_tkt" not in sanitized
    assert "foo=bar" in sanitized
    assert "deadbeef1234" not in mask_secrets("GET /dl2/189/a.mkv?edge_ticket=eyJuaWQiOiIxIn0.deadbeef1234")

    engine, SessionCls = _make_isolated_session(tmp_path, "p0r1.db")
    cas_dir = tmp_path / "cas_p0r1"
    (cas_dir / "Movies").mkdir(parents=True, exist_ok=True)
    (cas_dir / "Movies" / "Race.mkv.cas").write_text(
        json.dumps(
            {
                "version": 1,
                "rel_path": "Movies/Race.mkv",
                "size": 2048,
                "sources": [{"drive": "115", "account_id": 0, "path": "/Emby/Movies/Race.mkv", "fid": "fid-115-race"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    edge_gateway.reset_edge_gateway_state()
    dl2_link_cache.clear()
    dl2_negative_cache.clear()
    dl2_account_snapshot.invalidate()
    dl2_path_meta_cache.clear()
    dl2_redirect.invalidate_dl2_routing_policy_cache()

    try:
        with SessionCls() as db:
            dl302_settings.update_dl302_setting(
                db,
                payload={
                    "dl2_enabled": True,
                    "dl2_url_token": "P0R1_GLOBAL_TOKEN",
                    "cas_root_dir": str(cas_dir),
                },
            )
            acc189 = DriveAccount(name="189-r1", drive_type="cloud189", cookie="c=1", config_json='{"cookie":"c=1"}', enabled=True)
            acc115 = DriveAccount(name="115-r1", drive_type="115", cookie="UID=1", config_json='{"cookie":"UID=1"}', enabled=True)
            db.add_all([acc189, acc115])
            db.flush()
            acc189_id = int(acc189.id)
            acc115_id = int(acc115.id)
            node_obj, _ = edge_gateway.create_edge_node(db, name="edge-r1-189", allowed_drives="189")
            node_id = node_obj.node_id
            db.commit()

        from app.services.dl2_redirect_parts.primitives import Dl2PathNotFoundError

        # 2) SO-03 负缓存隔离 & SO-02 并发单飞隔离
        in_cas_ev = threading.Event()
        release_cas_ev = threading.Event()

        def _fail_189(*_a, **_kw):
            raise Dl2PathNotFoundError("189 missing file")

        orig_try_cas = dl2_redirect._try_transparent_cas_failover

        def _cas_with_stub(sdb, drive_key, clean_path, **kw):
            allowed = kw.get("allowed_drive_keys")
            if allowed is not None and "115" not in allowed:
                return None
            if in_cas_ev.is_set():
                # 仅在并发单飞测试阶段阻塞无限制请求，制造并发窗口
                release_cas_ev.wait(timeout=3.0)
            return DirectLink(
                url="https://cdn115.example.com/race.mkv",
                fid="fid-115-race",
                account_name="115-r1",
                mode="redirect",
                account_id=acc115_id,
                size=2048,
            )

        monkeypatch.setattr(dl2_redirect, "_resolve_189_link", _fail_189)
        monkeypatch.setattr(dl2_redirect, "_try_transparent_cas_failover", _cas_with_stub)

        # 2a) 受限请求失败写入负缓存，后续无限制请求不得被其污染
        with pytest.raises(Dl2PathNotFoundError):
            dl2_redirect.resolve_for_redirect_in_fresh_session(
                engine,
                "189",
                "Movies/Race.mkv",
                allowed_drive_keys={"189"},
            )
        unrestricted_link, _, _, _ = dl2_redirect.resolve_for_redirect_in_fresh_session(
            engine,
            "189",
            "Movies/Race.mkv",
            allowed_drive_keys=None,
        )
        assert unrestricted_link.account_id == acc115_id

        # 2b) 并发单飞隔离：无限制请求在途时，受限请求绝不单飞复用 115 结果
        dl2_link_cache.clear()
        dl2_negative_cache.clear()
        in_cas_ev.set()
        unrestricted_out: list[Any] = []
        restricted_err: list[Exception] = []

        def _run_unrestricted() -> None:
            lnk, _, _, _ = dl2_redirect.resolve_for_redirect_in_fresh_session(
                engine,
                "189",
                "Movies/Race.mkv",
                allowed_drive_keys=None,
            )
            unrestricted_out.append(lnk)

        def _run_restricted() -> None:
            try:
                dl2_redirect.resolve_for_redirect_in_fresh_session(
                    engine,
                    "189",
                    "Movies/Race.mkv",
                    allowed_drive_keys={"189"},
                )
            except Exception as exc:
                restricted_err.append(exc)

        t1 = threading.Thread(target=_run_unrestricted)
        t1.start()
        time.sleep(0.08)
        t2 = threading.Thread(target=_run_restricted)
        t2.start()
        t2.join(timeout=3.0)
        release_cas_ev.set()
        t1.join(timeout=3.0)

        assert len(unrestricted_out) == 1 and unrestricted_out[0].account_id == acc115_id
        assert len(restricted_err) == 1 and isinstance(restricted_err[0], Dl2PathNotFoundError)
        monkeypatch.setattr(dl2_redirect, "_try_transparent_cas_failover", orig_try_cas)

        # 3) SO-01: /dl2/ 主解析出口与 _refresh_upstream 均透传 allowed_drive_keys 并做落点二次校验
        from app.api.routes import dl2 as dl2_route
        from app.main import app
        from app.services import dl2_stream_proxy

        dl2_link_cache.clear()
        dl2_negative_cache.clear()
        dl2_redirect.invalidate_dl2_routing_policy_cache()
        monkeypatch.setattr(dl2_route, "db_engine", engine)
        monkeypatch.setattr("app.db.session.SessionLocal", SessionCls)

        ticket = edge_gateway.sign_edge_fallback_ticket(
            node_id=node_id,
            drive_key="189",
            clean_path="Movies/Race.mkv",
            expires_at=int(time.time()) + 300,
            url_token="P0R1_GLOBAL_TOKEN",
        )
        client = TestClient(app, raise_server_exceptions=False)

        # 3a) 主解析出口二次核验：即使底层误返 115 账号直链，路由层也必须 403 EDGE_DRIVE_FORBIDDEN 拦截
        monkeypatch.setattr(
            dl2_route,
            "resolve_for_redirect_in_fresh_session",
            lambda *_a, **_kw: (
                DirectLink(
                    url="https://cdn115.forbidden.example/race.mkv",
                    fid="fid-115-race",
                    account_name="115-r1",
                    mode="redirect",
                    account_id=acc115_id,
                    size=2048,
                ),
                "miss",
                1.0,
                1.0,
            ),
        )
        r_main_forbid = client.get(f"/dl2/189/Movies/Race.mkv?edge_ticket={ticket}", follow_redirects=False)
        assert r_main_forbid.status_code == 403, r_main_forbid.text
        assert r_main_forbid.json()["code"] == "EDGE_DRIVE_FORBIDDEN"

        # 3b) _refresh_upstream 补传 allowed_drive_keys 且出口二次校验阻断跨盘切源
        seen_refresh_allowed: list[Any] = []
        seen_upstream_urls: list[str] = []
        resolve_calls = {"n": 0}

        def _resolve_proxy_then_forbidden_refresh(*_a, **kw):
            resolve_calls["n"] += 1
            if resolve_calls["n"] == 1:
                return (
                    DirectLink(
                        url="https://cdn189.expired.example/race.mkv",
                        fid="fid-189",
                        account_name="189-r1",
                        mode="proxy",
                        account_id=acc189_id,
                        size=2048,
                    ),
                    "miss",
                    1.0,
                    1.0,
                )
            seen_refresh_allowed.append(kw.get("allowed_drive_keys"))
            # 故意在刷新阶段返回一个越权的 115 账号，验证二道出口守卫仍拦截且绝不向 cdn115 建连
            return (
                DirectLink(
                    url="https://cdn115.forbidden.example/race.mkv",
                    fid="fid-115-race",
                    account_name="115-r1",
                    mode="proxy",
                    account_id=acc115_id,
                    size=2048,
                ),
                "miss",
                1.0,
                1.0,
            )

        class _FakeUpstreamResp:
            def __init__(self, status_code: int, url: str):
                self.status_code = status_code
                self.url = url
                self.headers = {"content-type": "application/octet-stream", "content-length": "4"}

            async def aiter_bytes(self, chunk_size=65536):
                yield b"deny"

            async def aread(self):
                return b"deny"

            async def aclose(self):
                return None

        class _FakeAsyncClient:
            def build_request(self, method, url, headers=None):
                return types.SimpleNamespace(method=method, url=url, headers=dict(headers or {}))

            async def send(self, req_obj, stream=True):
                seen_upstream_urls.append(str(req_obj.url))
                if "cdn189.expired.example" in str(req_obj.url):
                    return _FakeUpstreamResp(403, str(req_obj.url))
                return _FakeUpstreamResp(200, str(req_obj.url))

        monkeypatch.setattr(dl2_route, "resolve_for_redirect_in_fresh_session", _resolve_proxy_then_forbidden_refresh)
        monkeypatch.setattr(dl2_stream_proxy, "_get_async_client", lambda: _FakeAsyncClient())

        r_refresh = client.get(
            f"/dl2/189/Movies/Race.mkv?edge_ticket={ticket}",
            headers={"Range": "bytes=0-1023"},
        )
        assert seen_refresh_allowed == [{"189"}]
        assert r_refresh.status_code == 403
        assert not any("cdn115.forbidden.example" in u for u in seen_upstream_urls)
    finally:
        dl2_link_cache.clear()
        dl2_negative_cache.clear()
        dl2_account_snapshot.invalidate()
        dl2_path_meta_cache.clear()
        dl2_redirect.invalidate_dl2_routing_policy_cache()
        engine.dispose()
