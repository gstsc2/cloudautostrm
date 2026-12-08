"""v2.49.0 自动化测试：115 扁平极速全量建库（show_dir=0）、增量 O(1) 直写 STRM 与 115 高频实时监听守护器。"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.db import session as db_session_mod
from app.db.base import Base
from app.db.session import SessionLocal
from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.background_jobs import background_job_manager
from app.services.dl302_settings import update_dl302_setting
from app.services.dl302_strm_parts.incremental_ops import IncrementalStrmOp, apply_incremental_strm_ops
from app.services.lsdir_engine import cloud115_fast as cloud115_fast_mod
from app.services.lsdir_engine.cloud115_fast import scan_115_flat_subtree
from app.services.lsdir_engine.delta_115 import sync_115_life_behavior_delta
from app.services.lsdir_engine.life_115_daemon import Cloud115LifeRealtimeDaemon, parse_realtime_interval_seconds


@pytest.fixture(autouse=True)
def _isolate_v2490_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eng = create_engine(
        f"sqlite:///{(tmp_path / 'v2490.db').as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
        future=True,
    )
    Base.metadata.create_all(eng)
    LocalSess = sessionmaker(bind=eng, autoflush=False, future=True)
    monkeypatch.setattr(sys.modules[__name__], "SessionLocal", LocalSess)
    monkeypatch.setattr(db_session_mod, "SessionLocal", LocalSess)
    monkeypatch.setattr(cloud115_fast_mod, "SessionLocal", LocalSess)
    try:
        yield
    finally:
        background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True)
        eng.dispose()


class _FakeResp:
    def __init__(self, payload: dict[str, Any]):
        self.status_code = 200
        self._payload = payload
        self.text = str(payload)

    def json(self) -> dict[str, Any]:
        return self._payload


def test_115_adapter_flat_subtree_params_and_truncation(monkeypatch):
    """验证 115 适配器 list_subtree_files_flat 发送 show_dir=0&cur=0，保留 parent_fid 并在触及 max_pages 时 Fail-Closed 标截断。"""
    adapter = Cloud115Adapter(cookie="UID=1; CID=2; SEID=3")
    seen_params: list[dict[str, Any]] = []

    def _fake_request(_session, method, url, **kwargs):
        assert method == "GET" and url.endswith("/files")
        params = dict(kwargs.get("params") or {})
        seen_params.append(params)
        return _FakeResp(
            {
                "state": True,
                "count": 2,
                "data": [
                    {"fid": "901", "cid": "201", "n": "Movie.A.mkv", "s": 2048, "pc": "pc901", "sha": "sha901", "te": 1700000100},
                    {"fid": "902", "cid": "202", "n": "Ep01.mkv", "s": 1024, "pc": "pc902", "sha": "sha902", "te": 1700000200},
                ],
            }
        )

    monkeypatch.setattr(adapter, "_request", _fake_request)
    res = adapter.list_subtree_files_flat("100", max_pages=5)
    assert res["code"] == 0
    assert res["truncated"] is False
    assert seen_params[0]["show_dir"] == 0
    assert seen_params[0]["cur"] == 0
    assert seen_params[0]["record_open_time"] == 0
    items = res["data"]["list"]
    assert len(items) == 2
    assert items[0]["parent_fid"] == "201"
    assert items[0]["pickcode"] == "pc901"


def test_115_flat_scan_builds_full_tree_and_fails_closed_on_risk_dir():
    """验证 scan_115_flat_subtree 扁平建库折叠祖先反查并落库完整目录+文件；遇 115 '**' 风控目录立即 Fail-Closed 回退 BFS。"""
    with SessionLocal() as db:
        acc = DriveAccount(name="acc_115_flat", drive_type="115", cookie="UID=1", enabled=True)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        acc_id = int(acc.id)

    class _FakeFlatAdapter:
        def __init__(self, risk_mode: bool = False):
            self.risk_mode = risk_mode
            self.lookup_calls: list[str] = []

        def list_subtree_files_flat(self, root_cid: str, *, max_pages: int = 150, max_items: int = 0):
            return {
                "code": 0,
                "truncated": False,
                "pages": 1,
                "data": {
                    "list": [
                        {"fid": "f1", "parent_fid": "d2", "file_name": "E01.mkv", "dir": False, "size": 4096, "pickcode": "pc1", "sha1": "s1"},
                        {"fid": "f2", "parent_fid": "d2", "file_name": "E02.mkv", "dir": False, "size": 8192, "pickcode": "pc2", "sha1": "s2"},
                        {"fid": "f3", "parent_fid": "d1", "file_name": "Poster.jpg", "dir": False, "size": 512, "pickcode": "pc3", "sha1": "s3"},
                    ]
                },
            }

        def get_dir_path_by_cid(self, cid: str):
            self.lookup_calls.append(cid)
            if self.risk_mode:
                return {"cid": cid, "path": "/影视/**风控**", "ancestors": [("0", "/"), ("100", "/影视"), (cid, "/影视/**")]}
            if cid == "d2":
                return {
                    "cid": "d2",
                    "path": "/影视/番剧/Season 1",
                    "ancestors": [("0", "/"), ("100", "/影视"), ("d1", "/影视/番剧"), ("d2", "/影视/番剧/Season 1")],
                }
            if cid == "d1":
                return {"cid": "d1", "path": "/影视/番剧", "ancestors": [("0", "/"), ("100", "/影视"), ("d1", "/影视/番剧")]}
            return None

    # 1) 风控目录 '**' Fail-Closed 回退 BFS，不写半残快照
    risk_res = scan_115_flat_subtree(
        _FakeFlatAdapter(risk_mode=True),
        account_id=acc_id,
        root_fid="100",
        base_path="/影视",
        session_factory=SessionLocal,
    )
    assert risk_res["ok"] is False
    assert risk_res["fallback_subtrees"] == ["/影视"]

    # 2) 正常扁平极速建库：d2 反查出的祖先面包屑顺带覆盖 d1，只需 1 次目录反查！
    ok_adapter = _FakeFlatAdapter(risk_mode=False)
    ok_res = scan_115_flat_subtree(
        ok_adapter,
        account_id=acc_id,
        root_fid="100",
        base_path="/影视",
        session_factory=SessionLocal,
    )
    assert ok_res["ok"] is True
    assert ok_res["dir_lookups"] == 1
    assert ok_res["scanned_dirs"] == 3  # /影视, /影视/番剧, /影视/番剧/Season 1

    with SessionLocal() as db:
        rows = db.scalars(select(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == acc_id)).all()
        by_path = {r.full_path: r for r in rows}
        assert "/影视/番剧" in by_path and by_path["/影视/番剧"].is_dir is True
        assert "/影视/番剧/Season 1" in by_path and by_path["/影视/番剧/Season 1"].is_dir is True
        assert "/影视/番剧/Season 1/E01.mkv" in by_path
        assert by_path["/影视/番剧/Season 1/E01.mkv"].pick_code == "pc1"
        assert by_path["/影视/番剧/Season 1/E02.mkv"].content_hash == "s2"


def test_o1_incremental_strm_upsert_move_delete_and_115_delta_wiring(tmp_path: Path, monkeypatch):
    """验证 O(1) 增量 STRM 引擎：直接写入、移动改名重算新 URL、按 allow_delete 控制删除与 115 delta 串联（免全库重扫）。"""
    strm_root = tmp_path / "strm"
    strm_root.mkdir(parents=True, exist_ok=True)
    from app.services import dl302_settings
    from app.services.dl302_strm_parts import incremental_ops

    monkeypatch.setattr(dl302_settings, "validate_strm_root_dir", lambda v: str(v))
    monkeypatch.setattr(incremental_ops, "validate_strm_root_path", lambda p: Path(p).resolve())

    with SessionLocal() as db:
        update_dl302_setting(
            db,
            payload={
                "strm_enabled": True,
                "strm_mode": "independent",
                "strm_root_dir": str(strm_root),
                "strm_prefix_url": "http://127.0.0.1:5115",
                "strm_layout": "account",
                "dl2_strm_drives": ["115"],
                "strm_embed_fid_anchor": True,
                "dl2_url_token": "tok123",
                "strm_auto_refresh_media": False,
            },
        )
        acc = DriveAccount(
            name="my115",
            drive_type="115",
            cookie="UID=1",
            config_json=json.dumps({"lsdir_cache_path": "/影视", "strm_scan_path": "/影视", "life_delete_sync_strm": True}),
            enabled=True,
        )
        db.add(acc)
        db.commit()
        db.refresh(acc)

        # 1) O(1) Upsert
        r1 = apply_incremental_strm_ops(
            db,
            account=acc,
            ops=[IncrementalStrmOp(op="upsert", full_path="/影视/新番/S01E01.mkv", is_dir=False, fid="701", pick_code="pc701")],
            allow_delete=True,
        )
        assert r1["applied"] is True and r1["added"] == 1
        strm_f1 = strm_root / "my115" / "新番" / "S01E01.strm"
        assert strm_f1.is_file()
        content1 = strm_f1.read_text(encoding="utf-8")
        assert "token=tok123" in content1 and "fid=701" in content1 and "pc=pc701" in content1

        # 2) O(1) Move/Rename -> 旧文件清理 + 新文件写入全新 URL（绝不留旧路径死链）
        r2 = apply_incremental_strm_ops(
            db,
            account=acc,
            ops=[
                IncrementalStrmOp(
                    op="move",
                    old_path="/影视/新番/S01E01.mkv",
                    full_path="/影视/精选/S01E01.4K.mkv",
                    is_dir=False,
                    fid="701",
                    pick_code="pc701",
                )
            ],
            allow_delete=True,
        )
        assert r2["applied"] is True and r2["removed"] == 1 and r2["added"] == 1
        assert not strm_f1.exists()
        strm_f2 = strm_root / "my115" / "精选" / "S01E01.4K.strm"
        assert strm_f2.is_file()
        assert "%E7%B2%BE%E9%80%89" in strm_f2.read_text(encoding="utf-8") or "精选" in strm_f2.read_text(encoding="utf-8")

        # 3) allow_delete=False 时保留磁盘 .strm 防误删
        r3_skip = apply_incremental_strm_ops(
            db,
            account=acc,
            ops=[IncrementalStrmOp(op="delete", full_path="/影视/精选/S01E01.4K.mkv", is_dir=False)],
            allow_delete=False,
        )
        assert r3_skip["removed"] == 0 and strm_f2.is_file()

        # 4) allow_delete=True 时精准删盘并清理空父目录
        r3_del = apply_incremental_strm_ops(
            db,
            account=acc,
            ops=[IncrementalStrmOp(op="delete", full_path="/影视/精选/S01E01.4K.mkv", is_dir=False)],
            allow_delete=True,
        )
        assert r3_del["removed"] == 1 and not strm_f2.exists()

        # 5) 串联 sync_115_life_behavior_delta：收到分享转存事件，O(1) 直写 STRM，绝不触发全库重建！
        db.add(DriveAccountLsdirCache(account_id=acc.id, drive_type="115", parent_fid="0", fid="100", full_path="/影视", name="影视", is_dir=True))
        db.commit()

        full_rebuild_called = []
        from app.services import dl302_strm

        monkeypatch.setattr(dl302_strm, "schedule_async_strm_rebuild", lambda **kw: full_rebuild_called.append(kw) or True)

        class _Live115:
            is_active = True
            cookie = "UID=1"

            def ensure_life_calendar_enabled(self):
                return {"ok": True}

            def list_life_behavior_events(self, **_kw):
                return {
                    "ok": True,
                    "channel": "proapi",
                    "max_time": 9001,
                    "max_id": 1001,
                    "events": [
                        {
                            "id": "1001",
                            "event_id": 1001,
                            "behavior_type": 14,
                            "file_id": "888",
                            "parent_id": "100",
                            "file_name": "InstantMovie.mkv",
                            "file_size": 500000,
                            "pick_code": "pc888",
                            "sha1": "sha888",
                            "is_dir": False,
                            "update_time": 9001,
                        }
                    ],
                }

        delta_res = sync_115_life_behavior_delta(db, acc.id, since_ts=9000, trigger_strm=True, adapter=_Live115())
        assert delta_res["ok"] is True
        assert delta_res["strm_direct"]["applied"] is True
        assert delta_res["strm_direct"]["added"] == 1
        assert full_rebuild_called == []
        assert (strm_root / "my115" / "InstantMovie.strm").is_file()


def test_115_realtime_daemon_poll_interval_and_status(monkeypatch):
    """验证 115 高频实时监听守护器的间隔裁剪、节流防重与状态观测。"""
    assert parse_realtime_interval_seconds("5") == 15
    assert parse_realtime_interval_seconds("300") == 120
    assert parse_realtime_interval_seconds("25") == 25

    with SessionLocal() as db:
        acc = DriveAccount(
            name="rt_115",
            drive_type="115",
            cookie="UID=1; CID=2",
            config_json=json.dumps({"life_realtime_enabled": True, "life_realtime_interval_seconds": "20"}),
            enabled=True,
        )
        db.add(acc)
        db.commit()
        db.refresh(acc)
        acc_id = int(acc.id)

    called: list[int] = []
    from app.services.lsdir_engine import delta_115

    monkeypatch.setattr(
        delta_115,
        "run_115_life_delta_short_session",
        lambda aid, trigger_strm=True: called.append(aid) or {"ok": True, "direct_ops": 1, "refreshed_dirs": 0},
    )

    daemon = Cloud115LifeRealtimeDaemon()
    r1 = daemon.poll_once(now_mono=100.0)
    assert r1["ran"] == 1 and called == [acc_id]

    # 10 秒后再巡检（未到 20s 间隔）应跳过
    r2 = daemon.poll_once(now_mono=110.0)
    assert r2["ran"] == 0 and len(called) == 1

    # 25 秒后再巡检应触发第二次
    r3 = daemon.poll_once(now_mono=125.0)
    assert r3["ran"] == 1 and len(called) == 2

    st = daemon.status()
    assert st["watched_count"] == 1 and st["total_polls"] == 2 and st["total_events_applied"] == 2


def test_v2490_all_10_drives_browse_profiles_and_zone_ttls(db_session):
    """验证 10 大网盘均有独立的目录结构、交互浏览 TTL 与风控阈值，且 classify_cache_zone 按盘型生效。"""
    from app.models.drive_account import DriveAccount
    from app.services.file_manager import classify_cache_zone
    from app.services.lsdir_engine.profiles import get_drive_scan_profile, list_drive_scan_profiles

    all_profiles = list_drive_scan_profiles()
    expected_drives = {"115", "123pan", "cloud189", "baidu", "aliyun", "quark", "uc", "cloud139", "xunlei", "guangya"}
    assert expected_drives.issubset(set(all_profiles.keys()))

    for dt in expected_drives:
        p = get_drive_scan_profile(dt)
        summary = p.to_browse_summary()
        assert summary["dir_id_mode"] in {"id", "path"}
        assert summary["risk_level"] in {"strict", "moderate", "relaxed"}
        assert summary["hot_ttl_sec"] < summary["normal_ttl_sec"] < summary["cold_ttl_sec"]
        assert summary["max_items"] >= 500
        assert summary["min_refresh_interval_sec"] >= 10.0

    assert get_drive_scan_profile("baidu").dir_id_mode == "path"
    assert get_drive_scan_profile("aliyun").root_fid == "root"
    assert get_drive_scan_profile("cloud139").root_fid == "/"
    assert get_drive_scan_profile("quark").browse_risk_level == "strict"
    assert get_drive_scan_profile("cloud189").browse_risk_level == "relaxed"

    acc_quark = DriveAccount(name="quark_prof_t", drive_type="quark", cookie="", enabled=True, config_json="{}")
    acc_189 = DriveAccount(name="c189_prof_t", drive_type="cloud189", cookie="", enabled=True, config_json="{}")
    db_session.add_all([acc_quark, acc_189])
    db_session.commit()

    z_q, ttl_q = classify_cache_zone(db_session, acc_quark, "/媒体库/电影")
    z_189, ttl_189 = classify_cache_zone(db_session, acc_189, "/媒体库/电影")
    assert z_q == "cold" and z_189 == "cold"
    assert ttl_q == 3600 and ttl_189 == 1200


def test_v2490_cache_rows_for_dir_direct_children_and_cached_fid_refresh(db_session, monkeypatch):
    """验证 _cache_rows_for_dir 走 parent_fid 复合索引只返回直属子项，且 _refresh_single_cloud_dir 复用缓存 fid 免逐级寻址与冷却保护。"""
    from datetime import datetime, timezone
    from app.extensions.runtime.drive_op import account_health_gatekeeper
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services import file_manager
    from app.services.cache_freshness_coordinator import reset_coordinator_state

    reset_coordinator_state()
    account_health_gatekeeper.reset()

    acc = DriveAccount(name="quark_fast_browse", drive_type="quark", cookie="", enabled=True, config_json="{}")
    db_session.add(acc)
    db_session.commit()
    db_session.refresh(acc)

    now = datetime.now(timezone.utc)
    db_session.add_all(
        [
            DriveAccountLsdirCache(
                account_id=acc.id, drive_type="quark", parent_fid="0", fid="fid_media",
                full_path="/媒体库", name="媒体库", is_dir=True, size=0, scanned_at=now,
            ),
            DriveAccountLsdirCache(
                account_id=acc.id, drive_type="quark", parent_fid="fid_media", fid="fid_movies",
                full_path="/媒体库/电影", name="电影", is_dir=True, size=0, scanned_at=now,
            ),
            DriveAccountLsdirCache(
                account_id=acc.id, drive_type="quark", parent_fid="fid_movies", fid="fid_deep",
                full_path="/媒体库/电影/沙丘2.mkv", name="沙丘2.mkv", is_dir=False, size=999, scanned_at=now,
            ),
        ]
    )
    db_session.commit()

    # 1. 直属子项索引查询绝不泄露深层文件
    root_items, _ = file_manager._cache_rows_for_dir(db_session, acc.id, "/", drive_type="quark")
    assert [it["path"] for it in root_items] == ["/媒体库"]
    media_items, _ = file_manager._cache_rows_for_dir(db_session, acc.id, "/媒体库", drive_type="quark")
    assert [it["path"] for it in media_items] == ["/媒体库/电影"]

    # 2. _refresh_single_cloud_dir 直接复用缓存 fid_media，不调用 resolve_fid_with_fallback，且按夸克 browse_max_items=1000 限量
    ls_calls: list[tuple[str, int]] = []

    class _FakeQuarkAdapter:
        _rate_limit_key = "quark:quark_fast_browse"

        def ls_dir(self, fid: str, max_items: int = 0, **kwargs):
            ls_calls.append((str(fid), int(max_items)))
            return {
                "code": 0,
                "data": {
                    "list": [
                        {"fid": "fid_movies", "file_name": "电影", "dir": True, "size": 0},
                        {"fid": "fid_tv", "file_name": "剧集", "dir": True, "size": 0},
                    ]
                },
            }

    def _forbid_walk(*args, **kwargs):
        raise AssertionError("缓存命中目录 fid 时不应调用 resolve_fid_with_fallback 逐级寻址")

    monkeypatch.setattr(file_manager, "resolve_write_adapter", lambda db, name, prefer_drive_type=None: (_FakeQuarkAdapter(), acc))
    monkeypatch.setattr(file_manager.applier, "resolve_fid_with_fallback", _forbid_walk)

    res = file_manager._refresh_single_cloud_dir(db_session, acc, "/媒体库")
    db_session.commit()
    assert ls_calls == [("fid_media", 1000)]
    assert {it["path"] for it in res["items"]} == {"/媒体库/电影", "/媒体库/剧集"}
    assert res["browse_profile"]["drive_type"] == "quark"
    assert res["browse_profile"]["risk_level"] == "strict"

    # 3. 账号进入风控冷却期时，browse_storage_dir 非强刷秒返本地缓存不打上游
    account_health_gatekeeper.record_rate_limit("quark:quark_fast_browse", cooldown_sec=35.0, reason="429")
    browsed = file_manager.browse_storage_dir(db_session, source_key=f"account:{acc.id}", path="/媒体库", refresh=False)
    assert browsed["from_cache"] is True
    assert browsed["freshness_action"] == "cooldown_guard"
    assert browsed["cooldown_remaining_sec"] > 0
    assert len(ls_calls) == 1
    account_health_gatekeeper.reset()


def test_v2491_b2_flat_repeat_scan_preserves_intermediate_dirs(db_session):
    """B-2 回归：115 扁平全量第 2 轮扫描命中叶子目录缓存时，必须保留纯中间目录行不被孤儿误删。"""
    from contextlib import contextmanager
    from sqlalchemy import select
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services.lsdir_engine.cloud115_fast import scan_115_flat_subtree

    acc = DriveAccount(name="p115_b2_repeat", drive_type="115", cookie="UID=1;CID=2;SEID=3", enabled=True, config_json="{}")
    db_session.add(acc)
    db_session.commit()
    db_session.refresh(acc)

    @contextmanager
    def _sf():
        yield db_session

    class _FakeFlatAdapter:
        def list_subtree_files_flat(self, root_cid, **kwargs):
            return {
                "code": 0,
                "truncated": False,
                "pages": 1,
                "data": {
                    "list": [
                        {
                            "fid": "f1",
                            "parent_fid": "d_movie",
                            "file_name": "Dune.mkv",
                            "file_type": 1,
                            "dir": False,
                            "size": 2048,
                            "pickcode": "pc1",
                        }
                    ]
                },
            }

        def get_dir_path_by_cid(self, cid):
            if cid == "d_movie":
                return {
                    "cid": "d_movie",
                    "path": "/媒体库/电影/沙丘",
                    "ancestors": [("0", "/"), ("d_root", "/媒体库"), ("d_cat", "/媒体库/电影"), ("d_movie", "/媒体库/电影/沙丘")],
                }
            return None

    r1 = scan_115_flat_subtree(_FakeFlatAdapter(), account_id=acc.id, root_fid="d_root", base_path="/媒体库", session_factory=_sf)
    assert r1["ok"] is True
    paths_r1 = sorted(db_session.scalars(select(DriveAccountLsdirCache.full_path).where(DriveAccountLsdirCache.account_id == acc.id)).all())
    assert paths_r1 == ["/媒体库/电影", "/媒体库/电影/沙丘", "/媒体库/电影/沙丘/Dune.mkv"]

    # 第 2 轮扫描：全部祖先目录与文件均应完整保留，且无需重复反查
    r2 = scan_115_flat_subtree(_FakeFlatAdapter(), account_id=acc.id, root_fid="d_root", base_path="/媒体库", session_factory=_sf)
    assert r2["ok"] is True
    assert r2["dir_lookups"] == 0
    paths_r2 = sorted(db_session.scalars(select(DriveAccountLsdirCache.full_path).where(DriveAccountLsdirCache.account_id == acc.id)).all())
    assert paths_r2 == ["/媒体库/电影", "/媒体库/电影/沙丘", "/媒体库/电影/沙丘/Dune.mkv"]


def test_v2491_b1_m3_flat_delete_protects_other_drives_and_full_sync_lock(db_session, tmp_path, monkeypatch):
    """B-1 + M-3 回归：flat 布局下 115 删除目录绝不误删其他网盘同目录 .strm，且全量重建持锁时 O(1) 增量安全让路。"""
    from app.models.drive_account import DriveAccount
    from app.services import dl302_settings, dl302_strm
    from app.services.dl302_strm_parts import incremental_ops

    strm_root = tmp_path / "strm_flat_b1"
    strm_root.mkdir(parents=True, exist_ok=True)
    quark_strm = strm_root / "电影" / "夸克独有片.strm"
    quark_strm.parent.mkdir(parents=True, exist_ok=True)
    quark_strm.write_text("http://127.0.0.1:5115/dl2/quark/q/电影/夸克独有片.mkv", encoding="utf-8")

    monkeypatch.setattr(dl302_settings, "validate_strm_root_dir", lambda p: p)
    monkeypatch.setattr(incremental_ops, "validate_strm_root_path", lambda p: p)

    dl302_settings.update_dl302_setting(
        db_session,
        payload={
            "strm_enabled": True,
            "strm_mode": "independent",
            "strm_layout": "flat",
            "strm_root_dir": str(strm_root),
            "strm_prefix_url": "http://127.0.0.1:5115",
            "dl2_strm_drives": ["115", "quark"],
        },
    )
    acc = DriveAccount(
        name="p115_b1",
        drive_type="115",
        cookie="UID=1;CID=2;SEID=3",
        enabled=True,
        config_json='{"lsdir_cache_path":"/媒体库","strm_scan_path":"/媒体库"}',
    )
    db_session.add(acc)
    db_session.commit()

    # 1. flat 目录删除：绝不误删夸克 .strm，且返回 needs_full_rebuild=True
    res = incremental_ops.apply_incremental_strm_ops(
        db_session,
        account=acc,
        ops=[incremental_ops.IncrementalStrmOp(op="delete", full_path="/媒体库/电影", is_dir=True, fid="d_cat")],
        allow_delete=True,
    )
    assert quark_strm.exists() is True
    assert res["removed"] == 0
    assert res["needs_full_rebuild"] is True

    # 2. 全量同步进行中时，O(1) 增量让路避免竞写 Manifest
    lk = dl302_strm._strm_root_lock_key(str(strm_root.resolve()))
    with dl302_strm._strm_sync_guard_lock:
        dl302_strm._active_strm_sync_keys.add(lk)
    try:
        res_busy = incremental_ops.apply_incremental_strm_ops(
            db_session,
            account=acc,
            ops=[incremental_ops.IncrementalStrmOp(op="upsert", full_path="/媒体库/电影/新片.mkv", is_dir=False, fid="f9")],
            allow_delete=False,
        )
        assert res_busy["applied"] is False
        assert res_busy["needs_full_rebuild"] is True
        assert res_busy["reason"] == "full_sync_in_progress"
    finally:
        with dl302_strm._strm_sync_guard_lock:
            dl302_strm._active_strm_sync_keys.discard(lk)


def test_v2491_m1_m2_defaults_and_write_lock_avoidance(db_session, monkeypatch):
    """M-1 + M-2 回归：life_delete_sync_strm 默认 False 且写锁避让使用 normalize_account_key。"""
    from app.extensions.adapters.cloud115_adapter import Cloud115Adapter
    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
    from app.services.lsdir_engine.life_115_daemon import Cloud115LifeRealtimeDaemon

    assert Cloud115Adapter.default_config.get("life_delete_sync_strm") is False
    assert Cloud115Adapter.default_config.get("life_realtime_enabled") is False
    assert Cloud115Adapter.default_config.get("fast_flat_scan_enabled") is False

    daemon = Cloud115LifeRealtimeDaemon()
    called: list[int] = []
    monkeypatch.setattr(
        daemon,
        "_load_realtime_accounts",
        lambda: [{"account_id": 99, "account_name": "p115_locked", "interval_seconds": 15, "delete_sync_strm": False}],
    )
    monkeypatch.setattr(
        "app.services.lsdir_engine.delta_115.run_115_life_delta_short_session",
        lambda acc_id, **kw: called.append(acc_id) or {"ok": True, "direct_ops": 0, "refreshed_dirs": 0},
    )

    with acquire_account_write(normalize_account_key("p115_locked"), paths="/媒体库", owner="test_lock"):
        r_locked = daemon.poll_once(now_mono=500.0)
        assert r_locked["ran"] == 0 and called == []

    r_free = daemon.poll_once(now_mono=500.0)
    assert r_free["ran"] == 1 and called == [99]


def test_v2491_m4_empty_dir_cached_fast_return(db_session, monkeypatch):
    """M-4 回归：已刷过的真正空目录（children_count=0）再次浏览秒返缓存不打上游 API。"""
    from datetime import datetime, timezone
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
    from app.services import file_manager
    from app.services.cache_freshness_coordinator import reset_coordinator_state

    reset_coordinator_state()
    acc = DriveAccount(name="p115_empty_t", drive_type="115", cookie="", enabled=True, config_json="{}")
    db_session.add(acc)
    db_session.commit()
    db_session.refresh(acc)

    now = datetime.now(timezone.utc)
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            parent_fid="0",
            fid="fid_empty",
            full_path="/空目录",
            name="空目录",
            is_dir=True,
            size=0,
            children_count=0,
            scanned_at=now,
        )
    )
    db_session.commit()

    def _forbid_upstream(*args, **kwargs):
        raise AssertionError("已缓存的合法空目录不应触发上游网络请求")

    monkeypatch.setattr(file_manager, "resolve_write_adapter", _forbid_upstream)
    res = file_manager.browse_storage_dir(db_session, source_key=f"account:{acc.id}", path="/空目录", refresh=False)
    assert res["from_cache"] is True
    assert res["items"] == []
