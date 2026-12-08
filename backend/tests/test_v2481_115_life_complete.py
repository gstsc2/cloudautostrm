"""v2.48.1 自动化测试：115 生活事件真实协议（ProAPI/WebAPI 405 容灾 + 双游标 + 分类语义落库 + 一键诊断）与 tg_user 探活修复。"""

from __future__ import annotations

import inspect
from pathlib import Path
import sys
import time
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.api.routes import drive_accounts as drive_accounts_routes
from app.db import session as db_session_mod
from app.db.base import Base
from app.db.session import SessionLocal
from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_source import MonitorSource
from app.services import resource_search
from app.services.background_jobs import background_job_manager
from app.services.lsdir_engine.delta_115 import (
    PROAPI_405_THRESHOLD,
    check_115_life_health_for_api,
    compute_405_failover_state,
    get_115_life_status_for_api,
    load_115_life_cursor,
    resolve_preferred_life_channel,
    sync_115_life_behavior_delta,
)
from app.services.monitor_organize.strategy_scanners import try_scan_115_life_event


@pytest.fixture(autouse=True)
def _isolate_v2481_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eng = create_engine(
        f"sqlite:///{(tmp_path / 'v2481.db').as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
        future=True,
    )
    Base.metadata.create_all(eng)
    LocalSess = sessionmaker(bind=eng, autoflush=False, future=True)
    monkeypatch.setattr(sys.modules[__name__], "SessionLocal", LocalSess)
    monkeypatch.setattr(db_session_mod, "SessionLocal", LocalSess)
    try:
        yield
    finally:
        background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True)
        eng.dispose()


class _FakeResp:
    def __init__(self, status_code: int, payload: dict[str, Any]):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self) -> dict[str, Any]:
        return self._payload


def test_115_adapter_real_life_endpoints_and_405_failover(monkeypatch):
    """验证 115 适配器走真实 behavior/detail + calendar/setoption 端点，且 ProAPI 405 时自动切 WebAPI。"""
    adapter = Cloud115Adapter(cookie="UID=1; CID=2; SEID=3")
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def _fake_request(_session, method, url, **kwargs):
        calls.append((method, url, dict(kwargs.get("params") or kwargs.get("data") or {})))
        if "calendar/setoption" in url:
            return _FakeResp(200, {"state": True})
        if "proapi.115.com/ios/behavior/detail" in url:
            return _FakeResp(405, {"state": False, "error": "Method Not Allowed"})
        if "webapi.115.com/behavior/detail" in url:
            return _FakeResp(
                200,
                {
                    "state": True,
                    "data": {
                        "count": 3,
                        "list": [
                            {
                                "id": "9005",
                                "type": 14,
                                "file_id": "5001",
                                "parent_id": "100",
                                "file_name": "Demo.S01E01.mkv",
                                "file_category": "1",
                                "file_size": 123456,
                                "pick_code": "pc5001",
                                "sha1": "aaa5001",
                                "update_time": 2000,
                            },
                            {
                                "id": "9004",
                                "type": 8,  # browse_video -> ignored
                                "file_id": "5000",
                                "parent_id": "100",
                                "file_name": "Old.mkv",
                                "file_category": "1",
                                "update_time": 1990,
                            },
                            {
                                "id": "9001",  # <= from_id=9002 -> cutoff!
                                "type": 2,
                                "file_id": "4999",
                                "parent_id": "100",
                                "file_name": "BeforeCursor.mkv",
                                "file_category": "1",
                                "update_time": 1500,
                            },
                        ],
                    },
                },
            )
        if "webapi.115.com/files" in url:
            return _FakeResp(
                200,
                {
                    "state": True,
                    "path": [
                        {"cid": 0, "name": "根目录"},
                        {"cid": "100", "name": "影视"},
                        {"cid": "200", "name": "新番"},
                    ],
                    "data": [],
                },
            )
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(adapter, "_request", _fake_request)

    opt = adapter.ensure_life_calendar_enabled()
    assert opt["ok"] is True
    assert any("life.115.com/api/1.0/web/1.0/calendar/setoption" in u for _, u, _ in calls)

    path_info = adapter.get_dir_path_by_cid("200")
    assert path_info is not None
    assert path_info["path"] == "/影视/新番"
    assert path_info["ancestors"] == [("0", "/"), ("100", "/影视"), ("200", "/影视/新番")]

    ev_res = adapter.list_life_behavior_events(begin_time=1000, end_time=2500, from_id=9002, prefer_channel="proapi", cooldown=0)
    assert ev_res["ok"] is True
    assert ev_res["channel"] == "webapi"
    assert ev_res["proapi_405"] is True
    assert ev_res["fallback_triggered"] is True
    assert ev_res["max_id"] == 9005
    # 9004(browse_video) 被忽略，9001(<=from_id) 截止，仅剩 9005
    assert len(ev_res["events"]) == 1
    assert ev_res["events"][0]["file_name"] == "Demo.S01E01.mkv"
    assert ev_res["events"][0]["pick_code"] == "pc5001"
    assert ev_res["events"][0]["sha1"] == "aaa5001"


def test_405_three_strikes_enters_24h_webapi_fallback():
    """验证 ProAPI 连续 3 次 405 后自动切入 24h WebAPI 兜底窗口，成功走 ProAPI 时立即清零。"""
    now = 1_700_000_000
    state: dict[str, Any] = {}
    for idx in range(PROAPI_405_THRESHOLD):
        ch, cnt, fb = compute_405_failover_state(state, {"ok": True, "channel": "webapi", "proapi_405": True}, now_ts=now)
        state = {"active_channel": ch, "proapi_405_count": cnt, "web_fallback_until": fb}
        if idx < PROAPI_405_THRESHOLD - 1:
            assert resolve_preferred_life_channel(state, now_ts=now) == "proapi"
        else:
            assert resolve_preferred_life_channel(state, now_ts=now) == "webapi"
            assert state["web_fallback_until"] > now

    # 若后续 ProAPI 成功恢复，立即清空兜底
    ch, cnt, fb = compute_405_failover_state(state, {"ok": True, "channel": "proapi", "proapi_405": False}, now_ts=now + 10)
    assert ch == "proapi" and cnt == 0 and fb == 0


def test_delta_115_semantic_create_rename_move_delete_and_remote_lookup(monkeypatch):
    """验证 115 生活事件按时间正序语义化处理：直接新增、未知父目录反查、目录改名迁后代、移动、删除与双游标落盘。"""
    with SessionLocal() as db:
        acc = DriveAccount(name="test_115_sem", drive_type="115", cookie="UID=1; CID=2; SEID=3", enabled=True)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        acc_id = int(acc.id)

        # 预置目录缓存：/影视 (fid=100)、/影视/老剧 (fid=101)、/影视/老剧/E01.mkv (fid=102)、/归档 (fid=300)、/影视/待删.mkv (fid=103)
        db.add_all(
            [
                DriveAccountLsdirCache(account_id=acc_id, drive_type="115", parent_fid="0", fid="100", full_path="/影视", name="影视", is_dir=True),
                DriveAccountLsdirCache(account_id=acc_id, drive_type="115", parent_fid="100", fid="101", full_path="/影视/老剧", name="老剧", is_dir=True),
                DriveAccountLsdirCache(account_id=acc_id, drive_type="115", parent_fid="101", fid="102", full_path="/影视/老剧/E01.mkv", name="E01.mkv", is_dir=False, size=100),
                DriveAccountLsdirCache(account_id=acc_id, drive_type="115", parent_fid="0", fid="300", full_path="/归档", name="归档", is_dir=True),
                DriveAccountLsdirCache(account_id=acc_id, drive_type="115", parent_fid="100", fid="103", full_path="/影视/待删.mkv", name="待删.mkv", is_dir=False, size=50),
            ]
        )
        db.commit()

        class _Fake115Adapter:
            is_active = True
            cookie = "UID=1"

            def __init__(self):
                self.ls_calls: list[str] = []
                self.setoption_called = False

            def ensure_life_calendar_enabled(self):
                self.setoption_called = True
                return {"ok": True, "message": "enabled"}

            def get_dir_path_by_cid(self, cid: str):
                if cid == "205":
                    return {
                        "cid": "205",
                        "path": "/影视/新番/S01",
                        "ancestors": [("0", "/"), ("100", "/影视"), ("204", "/影视/新番"), ("205", "/影视/新番/S01")],
                    }
                return None

            def list_life_behavior_events(self, **_kwargs):
                # 倒序（最新在前），sync 会 reversed 按正序回放
                return {
                    "ok": True,
                    "channel": "proapi",
                    "proapi_405": False,
                    "max_time": 5050,
                    "max_id": 8005,
                    "events": [
                        # 5) 删除 /影视/待删.mkv
                        {"id": "8005", "event_id": 8005, "behavior_type": 22, "file_id": "103", "parent_id": "100", "file_name": "待删.mkv", "is_dir": False, "update_time": 5050},
                        # 4) 未知文件删除（Fail-Closed 不误删）
                        {"id": "8004", "event_id": 8004, "behavior_type": 22, "file_id": "99999", "parent_id": "100", "file_name": "幽灵.mkv", "is_dir": False, "update_time": 5040},
                        # 3) 将 /影视/新剧名 (fid=101) 移动到 /归档 (pid=300)
                        {"id": "8003", "event_id": 8003, "behavior_type": 6, "file_id": "101", "parent_id": "300", "file_name": "新剧名", "is_dir": True, "update_time": 5030},
                        # 2) 将 /影视/老剧 (fid=101) 目录改名为 新剧名
                        {"id": "8002", "event_id": 8002, "behavior_type": 20, "file_id": "101", "parent_id": "100", "file_name": "新剧名", "is_dir": True, "update_time": 5020},
                        # 1) 接收分享到未知深层子目录 pid=205 (/影视/新番/S01)
                        {"id": "8001", "event_id": 8001, "behavior_type": 14, "file_id": "555", "parent_id": "205", "file_name": "EP01.mkv", "file_size": 9999, "pick_code": "pc555", "sha1": "sha555", "is_dir": False, "update_time": 5010},
                    ],
                }

            def ls_dir(self, fid: str, max_items: int = 0):
                self.ls_calls.append(fid)
                return {"code": 0, "data": {"list": []}}

        fake = _Fake115Adapter()
        res = sync_115_life_behavior_delta(db, acc_id, since_ts=5000, trigger_strm=False, adapter=fake)
        assert res["ok"] is True
        assert fake.setoption_called is True
        assert fake.ls_calls == []  # 全部事件直接 O(1) 语义落库，0 次多余 ls_dir！
        assert res["cursor_id"] == 8005
        assert res["breakdown"]["created"] == 1
        assert res["breakdown"]["renamed"] == 1
        assert res["breakdown"]["moved"] == 1
        assert res["breakdown"]["deleted"] == 1

        # 校验数据库真实状态：
        # 1) 未知父目录祖先已补建 + 新文件已落库且带 pick_code/sha1
        new_file = db.execute(select(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == acc_id, DriveAccountLsdirCache.fid == "555")).scalars().first()
        assert new_file is not None
        assert new_file.full_path == "/影视/新番/S01/EP01.mkv"
        assert new_file.pick_code == "pc555"
        assert new_file.content_hash == "sha555"

        # 2) 目录改名 + 移动后，其后代 E01.mkv 路径也自动迁移至 /归档/新剧名/E01.mkv
        child = db.execute(select(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == acc_id, DriveAccountLsdirCache.fid == "102")).scalars().first()
        assert child is not None
        assert child.full_path == "/归档/新剧名/E01.mkv"

        # 3) 删除的文件已移除
        deleted = db.execute(select(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == acc_id, DriveAccountLsdirCache.fid == "103")).scalars().first()
        assert deleted is None

        # 4) 游标与最近事件流水已持久化
        cur = load_115_life_cursor(acc_id)
        assert cur["last_event_id"] == 8005
        assert len(cur["recent_events"]) == 5

        # 5) 状态接口与路由无 Depends(get_db)
        st = get_115_life_status_for_api(acc_id)
        assert st["ok"] is True and st["last_event_id"] == 8005 and len(st["recent_events"]) == 5
        assert "db" not in inspect.signature(drive_accounts_routes.get_drive_account_115_life_status).parameters
        assert "db" not in inspect.signature(drive_accounts_routes.post_drive_account_115_life_check).parameters


def test_115_life_check_api_end_to_end(monkeypatch):
    """验证 115 生活事件一键体检接口：校验登录、calendar/setoption、behavior/detail 样本预览且不破坏游标。"""
    with SessionLocal() as db:
        acc = DriveAccount(name="test_115_check", drive_type="115", cookie="UID=1; CID=2; SEID=3", enabled=True)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        acc_id = int(acc.id)

    class _FakeCheckAdapter:
        is_active = True
        cookie = "UID=1"

        def ensure_life_calendar_enabled(self):
            return {"ok": True, "message": "已开启"}

        def list_life_behavior_events(self, **_kwargs):
            return {
                "ok": True,
                "channel": "proapi",
                "events": [{"id": "777", "behavior_type": 14, "file_id": "1", "parent_id": "0", "file_name": "Test.mkv", "pick_code": "pc1", "is_dir": False, "update_time": int(time.time())}],
            }

    from app.extensions.adapters.adapter_factory import AdapterFactory

    monkeypatch.setattr(AdapterFactory, "create_adapter", classmethod(lambda cls, *a, **kw: _FakeCheckAdapter()))
    res = check_115_life_health_for_api(account_id=acc_id, lookback_hours=6, ensure_enable=True)
    assert res["ok"] is True
    assert len(res["steps"]) == 3
    assert all(s["ok"] for s in res["steps"])
    assert len(res["sample_events"]) == 1
    assert res["sample_events"][0]["label"] == "接收分享"


def test_monitor_115_resolves_unknown_outside_dir_without_full_fallback():
    """验证 115 监控源遇到未知 parent_id 时先调 get_dir_path_by_cid，确认在监控目录外则 0 次 ls_dir 跳过而非回退全扫。"""
    with SessionLocal() as db:
        src = MonitorSource(
            name="115-inbox",
            source_type="account",
            account_name="acc115",
            dir_path="/待整理",
            monitor_mode="auto",
            enabled=True,
        )
        db.add(src)
        db.commit()
        db.refresh(src)

        class _FakeMonitorAdapter:
            def list_life_behavior_events(self, **_kwargs):
                return {
                    "ok": True,
                    "channel": "proapi",
                    "max_time": int(time.time()),
                    "max_id": 6001,
                    "events": [{"id": "6001", "event_id": 6001, "behavior_type": 2, "parent_id": "999", "file_id": "998", "is_dir": False}],
                }

            def get_dir_path_by_cid(self, cid: str):
                assert cid == "999"
                return {"cid": "999", "path": "/其他私密目录/相册", "ancestors": [("0", "/"), ("999", "/其他私密目录/相册")]}

        res = try_scan_115_life_event(
            db,
            source=src,
            adapter=_FakeMonitorAdapter(),
            root_fid="10",
            existing={},
            state={"life_cursor_ts": int(time.time()) - 60, "life_cursor_id": 6000, "last_full_reconcile_ts": int(time.time())},
            exts=(".mkv",),
            exclude_keywords=(),
            offline_mode=False,
            max_dirs=50,
            max_files=500,
            list_children_fn=lambda _a, _f: [],
            is_video_name_fn=lambda _n, _e: True,
            is_offline_bt_junk_fn=lambda _n: False,
            get_size_fn=lambda _i: 0,
            join_rel_fn=lambda a, b: f"{a}/{b}" if a else b,
            scanned_file_cls=dict,
            bluray_dirs=frozenset(),
            offline_ignore_dirs=frozenset(),
        )
        assert res is not None
        assert res.fast_skipped is True
        assert res.dirs_scanned == 0
        assert res.next_state_patch["life_cursor_id"] == 6001


def test_tg_user_health_probe_no_longer_crashes_as_http_url(monkeypatch):
    """验证启用 tg_user 后 probe_resource_search_health 走专属分支（不再把 server='monitored' 当 URL 请求报错）。"""
    from app.services import telegram_user_monitor

    monkeypatch.setattr(telegram_user_monitor, "is_user_monitor_logged_in", lambda db=None: True)
    monkeypatch.setattr(
        telegram_user_monitor.telegram_user_monitor_manager,
        "get_status",
        lambda db=None: {"telethon_available": True, "logged_in": True, "running": True, "connected": True, "monitored_count": 5},
    )

    with SessionLocal() as db:
        resource_search.update_source(db, "tg_user", {"enabled": True, "server": "monitored"})
        db.commit()

        sources = resource_search.list_sources(db)
        tg_item = next(s for s in sources if s["key"] == "tg_user")
        assert tg_item["tg_monitored_chats_count"] == 5
        assert tg_item["tg_monitor_connected"] is True

        health = resource_search.probe_resource_search_health(db)
        tg_health = next(item for item in health["items"] if item["key"] == "tg_user")
        assert tg_health["enabled"] is True
        assert tg_health["ok"] is True
        assert "5 个监控频道" in str(tg_health.get("message") or "")
