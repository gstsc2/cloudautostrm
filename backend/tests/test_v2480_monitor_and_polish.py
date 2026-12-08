"""v2.48.0 综合隔离测试：覆盖 Module A（D-1~D-6 收尾打磨）、Module B（分网盘自适应监控引擎）与 Module C（Telegram tg_user 搜索源）。"""

from __future__ import annotations

from datetime import datetime, timezone
import inspect
from pathlib import Path
import sys
import threading
import time
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.db import session as db_session_mod
from app.db.base import Base
from app.db.session import SessionLocal
from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_source import MonitorSource
from app.services.background_jobs import background_job_manager
from app.services.drive_account_lsdir_cache import upsert_drive_account_lsdir_items


@pytest.fixture(autouse=True)
def _isolate_v2480_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.services.monitor_organize import internal_hook, local_watcher, runner

    eng = create_engine(
        f"sqlite:///{(tmp_path / 'v2480.db').as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
        future=True,
    )
    Base.metadata.create_all(eng)
    LocalSess = sessionmaker(bind=eng, autoflush=False, future=True)
    monkeypatch.setattr(sys.modules[__name__], "SessionLocal", LocalSess)
    monkeypatch.setattr(db_session_mod, "SessionLocal", LocalSess)
    monkeypatch.setattr(internal_hook, "SessionLocal", LocalSess)
    monkeypatch.setattr(local_watcher, "SessionLocal", LocalSess)
    monkeypatch.setattr(runner, "SessionLocal", LocalSess)
    internal_hook.invalidate_monitor_source_index()
    try:
        yield
    finally:
        internal_hook.invalidate_monitor_source_index()
        background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True)
        eng.dispose()


def _mk_account(db, *, name: str, drive_type: str, config_json: str = "{}", enabled: bool = True) -> DriveAccount:
    acc = DriveAccount(
        name=name,
        drive_type=drive_type,
        config_json=config_json,
        cookie="UID=1; CID=2; SEID=3",
        enabled=enabled,
        runtime_status="active",
    )
    db.add(acc)
    db.commit()
    db.refresh(acc)
    return acc


# ---------------------------------------------------------------- Module A Tests


def test_a1_115_life_delta_full_mutation_codes_and_short_session_route(monkeypatch):
    """A-1: 115 生活事件涵盖 14 分享转存 / 18,23 复制 / 20 改名，且 API 路由不持 Depends(get_db)。"""
    from app.api.routes.drive_accounts import post_drive_account_115_life_delta
    from app.services.lsdir_engine.delta_115 import (
        LIFE_MUTATION_BEHAVIOR_TYPES,
        load_115_life_cursor,
        sync_115_life_behavior_delta,
    )

    sig = inspect.signature(post_drive_account_115_life_delta)
    assert "db" not in sig.parameters, "路由层禁止持 Depends(get_db) 跨越网盘 I/O"
    assert {14, 18, 20, 23}.issubset(LIFE_MUTATION_BEHAVIOR_TYPES)

    with SessionLocal() as db:
        acc = _mk_account(db, name="acc_115_a1", drive_type="115")
        upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="115",
            parent_fid="0",
            parent_path="/",
            items=[{"fid": "dir_tv", "file_name": "剧集", "dir": True}],
        )
        db.commit()

        class _Fake115:
            def list_life_behavior_events(self, *, begin_time: int, end_time: int = 0, limit: int = 100):
                return {
                    "ok": True,
                    "events": [
                        {"behavior_type": 14, "parent_id": "dir_tv", "file_id": "f_new", "file_name": "S01E01.mkv", "is_dir": False, "update_time": begin_time + 5},
                    ],
                    "max_time": begin_time + 5,
                }

            def ls_dir(self, fid: str, max_items: int = 0):
                assert fid == "dir_tv"
                return {"code": 0, "data": {"list": [{"fid": "f_new", "file_name": "S01E01.mkv", "dir": False, "size": 1024}]}}

        res = sync_115_life_behavior_delta(db, acc.id, since_ts=1700000000, trigger_strm=False, adapter=_Fake115())
        assert res["ok"] is True
        assert res["mutation_events"] == 1
        assert res["refreshed_dirs"] == 1
        assert load_115_life_cursor(acc.id).get("last_event_ts", 0) >= 1700000005


def test_a1_115_life_delta_scheduler_poll_filters_accounts(monkeypatch):
    """A-1: 定时巡检跳过未开启 life_delta_enabled 的 115 账号，仅拉取已开启且到期的账号。"""
    import json
    from app.services.lsdir_engine import delta_115

    with SessionLocal() as db:
        _mk_account(db, name="acc_115_off", drive_type="115", config_json=json.dumps({"life_delta_enabled": False}))
        acc_on = _mk_account(
            db,
            name="acc_115_on",
            drive_type="115",
            config_json=json.dumps({"life_delta_enabled": True, "life_delta_interval_minutes": "5"}),
        )
        acc_on_id = int(acc_on.id)

    called_ids: list[int] = []

    def _fake_short(account_id: int, *, since_ts=None, trigger_strm: bool = True):
        called_ids.append(account_id)
        return {"ok": True, "refreshed_dirs": 1, "mutation_events": 1}

    monkeypatch.setattr(delta_115, "run_115_life_delta_short_session", _fake_short)
    out = delta_115.poll_enabled_115_life_delta_accounts(now_ts=int(time.time()) + 600)
    assert out["ok"] is True
    assert called_ids == [acc_on_id]


def test_a2_lsdir_scan_mtime_prune_and_force_full_bypass():
    """A-2: 主扫盘目录级 mtime 剪枝减少未变子树请求；变动目录、强制全扫与夸克均穿透重扫。"""
    from app.services.drive_account_lsdir_scan import TargetPathSpec, _refresh_account_paths

    t0 = "2026-06-01T10:00:00Z"
    t1 = "2026-06-02T10:00:00Z"

    class _Fake189:
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.dir_b_time = t0

        def get_fids(self, paths):
            return [{"file_path": p, "fid": "root_fid"} for p in paths]

        def ls_dir(self, fid: str, max_items: int = 0):
            self.calls.append(fid)
            if fid == "root_fid":
                return {
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "d_a", "file_name": "MovieA", "dir": True, "updated_at": t0},
                            {"fid": "d_b", "file_name": "MovieB", "dir": True, "updated_at": self.dir_b_time},
                            {"fid": "d_c", "file_name": "MovieC", "dir": True, "updated_at": t0},
                        ]
                    },
                }
            return {
                "code": 0,
                "data": {
                    "list": [{"fid": f"f_{fid}", "file_name": f"{fid}.mkv", "dir": False, "size": 2048, "updated_at": t0}]
                },
            }

    with SessionLocal() as db:
        acc_189 = _mk_account(db, name="acc_189_prune", drive_type="cloud189")
        acc_quark = _mk_account(db, name="acc_quark_noprune", drive_type="quark")
        acc_189_id, acc_189_name = int(acc_189.id), str(acc_189.name)
        acc_quark_id, acc_quark_name = int(acc_quark.id), str(acc_quark.name)

    adapter = _Fake189()
    specs = [TargetPathSpec(full_path="/media", recursive=True)]
    scope = {"cache_base_path": "/media", "static_cache_base_path": None}

    # 首扫建基线：4 次 ls_dir（root + A + B + C）
    st1 = _refresh_account_paths(
        account_id=acc_189_id,
        drive_type="cloud189",
        adapter=adapter,
        target_paths=specs,
        lsdir_scope=scope,
        account_name=acc_189_name,
        prune_unchanged_dirs=True,
    )
    assert len(adapter.calls) == 4
    assert st1.mtime_pruned_dirs == 0

    # 二次增量扫：仅 MovieB 时间戳变更 -> A 和 C 被剪枝，仅扫 root + MovieB（2 次，请求降 50%；若全未变降 75%）
    adapter.calls.clear()
    adapter.dir_b_time = t1
    st2 = _refresh_account_paths(
        account_id=acc_189_id,
        drive_type="cloud189",
        adapter=adapter,
        target_paths=specs,
        lsdir_scope=scope,
        account_name=acc_189_name,
        prune_unchanged_dirs=True,
    )
    assert st2.mtime_pruned_dirs == 2
    assert adapter.calls == ["root_fid", "d_b"]

    # 三次全未变增量扫 -> 仅扫 root（1 次 vs 4 次，请求降 75%）
    adapter.calls.clear()
    st3 = _refresh_account_paths(
        account_id=acc_189_id,
        drive_type="cloud189",
        adapter=adapter,
        target_paths=specs,
        lsdir_scope=scope,
        account_name=acc_189_name,
        prune_unchanged_dirs=True,
    )
    assert st3.mtime_pruned_dirs == 3
    assert adapter.calls == ["root_fid"]

    # 强制全扫（prune_unchanged_dirs=False）-> 100% 穿透
    adapter.calls.clear()
    st4 = _refresh_account_paths(
        account_id=acc_189_id,
        drive_type="cloud189",
        adapter=adapter,
        target_paths=specs,
        lsdir_scope=scope,
        account_name=acc_189_name,
        prune_unchanged_dirs=False,
    )
    assert st4.mtime_pruned_dirs == 0
    assert len(adapter.calls) == 4

    # 夸克非白名单网盘：即便 prune_unchanged_dirs=True 也绝不剪枝
    q_adapter = _Fake189()
    _refresh_account_paths(
        account_id=acc_quark_id,
        drive_type="quark",
        adapter=q_adapter,
        target_paths=specs,
        lsdir_scope=scope,
        account_name=acc_quark_name,
        prune_unchanged_dirs=True,
    )
    q_adapter.calls.clear()
    st_q2 = _refresh_account_paths(
        account_id=acc_quark_id,
        drive_type="quark",
        adapter=q_adapter,
        target_paths=specs,
        lsdir_scope=scope,
        account_name=acc_quark_name,
        prune_unchanged_dirs=True,
    )
    assert st_q2.mtime_pruned_dirs == 0
    assert len(q_adapter.calls) == 4


def test_a3_playback_state_watcher_edge_cases(monkeypatch):
    """A-3: PlaybackStateWatcher 修复空表 0->1 首写漏判，账号变更同步传 clear_dl2_cache=True。"""
    from app.services import playback_sync

    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        playback_sync,
        "apply_local_playback_invalidation",
        lambda **kw: calls.append(kw) or {"ok": True},
    )

    stamps = iter(
        [
            ("", {}),  # init (空表)
            ("", {}),  # 无变更
            ("2026-12-06 10:00:00", {}),  # 空表 0->1 首次插入 DL302Setting
            (
                "2026-12-06 10:00:00",
                {1: ("主115", "115", 1, 100, "cred_v1", "stable_v1")},
            ),  # DriveAccount 新增/变更（v2.54.0 精准按账号差分失效）
        ]
    )
    watcher = playback_sync.PlaybackStateWatcher(interval_sec=5.0)
    monkeypatch.setattr(watcher, "_read_db_stamps", lambda: next(stamps))

    assert watcher.poll_once() == {"dl_changed": False, "acc_changed": False}
    assert watcher.poll_once() == {"dl_changed": False, "acc_changed": False}
    assert calls == []

    assert watcher.poll_once() == {"dl_changed": True, "acc_changed": False}
    # v2.50.0 (M-03): DL302Setting 变更（如 dl2_url_token / 锚点开关）亦同步清 dl2 直链缓存
    assert calls[-1] == {"reload_reverse_proxy": True, "clear_dl2_cache": True}

    assert watcher.poll_once() == {"dl_changed": False, "acc_changed": True}
    assert calls[-1] == {
        "reload_reverse_proxy": False,
        "clear_dl2_cache": False,
        "account_id": 1,
        "drive_type": "115",
        "account_name": "主115",
        "old_account_name": None,
        "evict_account_links": False,
        "account_deleted": False,
    }
    assert watcher.status()["sync_count"] == 2


def test_a5_sidecar_mirror_same_stem_artwork_and_dry_run(tmp_path: Path):
    """A-5: 同主干名封面（流浪地球2.strm <-> 流浪地球2.jpg）精准镜像，无关 IMG_9999.jpg 拦截。"""
    import json
    from app.services import dl302_settings
    from app.services.dl302_strm_parts.sidecar_mirror import is_allowed_sidecar_filename, mirror_strm_sidecars

    assert is_allowed_sidecar_filename("poster.jpg") is True
    assert is_allowed_sidecar_filename("IMG_9999.jpg", dir_strm_stems={"流浪地球2"}) is False
    assert is_allowed_sidecar_filename("流浪地球2.jpg", dir_strm_stems={"流浪地球2"}) is True

    strm_root = tmp_path / "strm"
    movie_dir = strm_root / "acc_sidecar" / "Movies"
    movie_dir.mkdir(parents=True, exist_ok=True)
    (movie_dir / "流浪地球2.strm").write_text("http://example/dl2/115/x", encoding="utf-8")

    with SessionLocal() as db:
        dl302_settings.update_dl302_setting(
            db,
            payload={
                "strm_enabled": True,
                "strm_mode": "independent",
                "strm_layout": "account",
            },
        )
        st = dl302_settings.get_or_create_dl302_setting(db)
        kv = dl302_settings.parse_dl302_config_kv(st.config_kv)
        kv["StrmRootDir"] = str(strm_root)
        st.config_kv = dl302_settings.serialize_dl302_config_kv(kv)
        db.commit()
        acc = _mk_account(
            db,
            name="acc_sidecar",
            drive_type="115",
            config_json=json.dumps({"lsdir_cache_path": "/媒体库", "strm_scan_path": "/媒体库"}),
        )
        upsert_drive_account_lsdir_items(
            db,
            account_id=acc.id,
            drive_type="115",
            parent_fid="f_movies",
            parent_path="/媒体库/Movies",
            items=[
                {"fid": "img1", "file_name": "流浪地球2.jpg", "dir": False, "size": 5000},
                {"fid": "img2", "file_name": "IMG_9999.jpg", "dir": False, "size": 5000},
                {"fid": "sub1", "file_name": "流浪地球2.ass", "dir": False, "size": 1200},
            ],
        )
        db.commit()

        # 预演不落盘
        dry = mirror_strm_sidecars(db, account_id=acc.id, dry_run=True)
        assert dry["dry_run"] is True
        assert dry["mirrored_files"] == 2
        rel_samples = {s["rel_path"] for s in dry["samples"]}
        assert any(p.endswith("流浪地球2.jpg") for p in rel_samples)
        assert any(p.endswith("流浪地球2.ass") for p in rel_samples)
        assert not any("IMG_9999.jpg" in p for p in rel_samples)
        assert not (movie_dir / "流浪地球2.jpg").exists()


# ---------------------------------------------------------------- Module B Tests


def test_b1_strategy_matrix_all_drives_and_override():
    """B-1: 分网盘策略矩阵覆盖全部 10 网盘 + 本地目录及 full_poll 手动覆盖。"""
    from app.services.monitor_organize.strategies import resolve_monitor_strategy

    assert resolve_monitor_strategy(source_type="local", drive_type="local").strategy == "local_watch"
    assert resolve_monitor_strategy(source_type="account", drive_type="115").strategy == "life_event"
    assert resolve_monitor_strategy(source_type="account", drive_type="cloud189").strategy == "mtime_prune"
    assert resolve_monitor_strategy(source_type="account", drive_type="cloud139").strategy == "mtime_prune"
    assert resolve_monitor_strategy(source_type="account", drive_type="aliyun").strategy == "mtime_prune"
    assert resolve_monitor_strategy(source_type="account", drive_type="baidu", dir_path="/转存目录").strategy == "fast_listall"
    assert resolve_monitor_strategy(source_type="account", drive_type="baidu", dir_path="/").strategy == "recent_poll"
    for dt in ("quark", "uc", "123pan", "xunlei", "guangya"):
        assert resolve_monitor_strategy(source_type="account", drive_type=dt).strategy == "recent_poll"
    assert resolve_monitor_strategy(source_type="account", drive_type="115", requested_mode="full_poll").strategy == "full_poll"
    # v2.50.1: 115 离线下载不产生生活事件，offline 类型或 /云下载 /离线下载 在 auto 模式下必须避开 life_event
    assert resolve_monitor_strategy(source_type="offline", drive_type="115", dir_path="/自定义离线").strategy == "recent_poll"
    assert resolve_monitor_strategy(source_type="account", drive_type="115", dir_path="/云下载").strategy == "recent_poll"
    assert resolve_monitor_strategy(source_type="account", drive_type="115", dir_path="/云下载/电影").strategy == "recent_poll"
    assert resolve_monitor_strategy(source_type="account", drive_type="115", dir_path="/离线下载").strategy == "recent_poll"
    assert resolve_monitor_strategy(source_type="account", drive_type="115", dir_path="/待整理").strategy == "life_event"


def test_b2_115_monitor_life_event_fast_skip_and_targeted_refresh():
    """B-2: 115 监控源生活事件无变更时 0 次 ls_dir；收到 14 转存事件仅定向扫描命中目录。"""
    from app.services.monitor_organize import scanner

    class _Fake115Monitor:
        DRIVE_TYPE = "115"

        def __init__(self) -> None:
            self.ls_calls: list[str] = []
            self.events: list[dict[str, Any]] = []
            self.files_in_a = [{"fid": "v1", "file_name": "Ep01.mkv", "dir": False, "size": 1000, "updated_at": "2026-01-01"}]

        def get_fids(self, paths):
            return [{"file_path": p, "fid": "root_115"} for p in paths]

        def ls_dir(self, fid: str, max_items: int = 0):
            self.ls_calls.append(fid)
            if fid == "root_115":
                return {
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "sub_a", "file_name": "ShowA", "dir": True, "updated_at": "2026-01-01"},
                            {"fid": "sub_b", "file_name": "ShowB", "dir": True, "updated_at": "2026-01-01"},
                        ]
                    },
                }
            if fid == "sub_a":
                return {"code": 0, "data": {"list": list(self.files_in_a)}}
            return {"code": 0, "data": {"list": [{"fid": "v2", "file_name": "Other.mkv", "dir": False, "size": 2000, "updated_at": "2026-01-01"}]}}

        def list_life_behavior_events(self, *, begin_time: int, end_time: int = 0, limit: int = 200):
            return {"ok": True, "events": list(self.events), "max_time": begin_time + 10}

    with SessionLocal() as db:
        _mk_account(db, name="mon_115_acc", drive_type="115")
        src = MonitorSource(
            name="115_src",
            source_type="account",
            account_name="mon_115_acc",
            dir_path="/转存目录",
            recursive=True,
            poll_seconds=300,
            monitor_mode="auto",
            enabled=True,
        )
        db.add(src)
        db.commit()
        db.refresh(src)

        adapter = _Fake115Monitor()
        # 1) 首次全量建基线（trigger="schedule" 但尚无 cursor -> 全量）
        o1 = scanner.scan_source(db, src, adapter, root_fid="root_115", trigger="schedule")
        db.commit()
        assert len(adapter.ls_calls) == 3
        assert o1.scanned_files == 2

        # 2) 第二次无事件 -> 0 次 ls_dir，且已有记录全部保活
        adapter.ls_calls.clear()
        o2 = scanner.scan_source(db, src, adapter, root_fid="root_115", trigger="schedule")
        db.commit()
        assert o2.fast_skipped is True
        assert adapter.ls_calls == []
        assert len(o2.seen) == 2

        # 3) 收到 ShowA(sub_a) 的 14 分享转存事件 -> 仅扫 sub_a（1 次 ls_dir），发现新集且不误删 ShowB 记录
        adapter.ls_calls.clear()
        adapter.files_in_a.append({"fid": "v3", "file_name": "Ep02.mkv", "dir": False, "size": 1500, "updated_at": "2026-01-02"})
        adapter.events = [{"behavior_type": 14, "parent_id": "sub_a", "file_id": "v3", "is_dir": False, "update_time": int(time.time())}]
        o3 = scanner.scan_source(db, src, adapter, root_fid="root_115", trigger="schedule")
        db.commit()
        assert adapter.ls_calls == ["sub_a"]
        assert [r.fid for r in o3.new_files] == ["v3"]
        all_fids = {r.fid for r in db.scalars(select(MonitorFileRecord).where(MonitorFileRecord.source_id == src.id)).all()}
        assert all_fids == {"v1", "v2", "v3"}

        # 4) v2.50.1: 离线完成联动（trigger="offline_complete"）即使 115 返回 0 条生活事件，也必须绕过 life_event 短路直接检出新文件
        adapter.ls_calls.clear()
        adapter.events = []
        adapter.files_in_a.append({"fid": "v4", "file_name": "Ep03.mkv", "dir": False, "size": 1600, "updated_at": "2026-01-03"})
        o4 = scanner.scan_source(db, src, adapter, root_fid="root_115", trigger="offline_complete")
        db.commit()
        assert o4.fast_skipped is False
        assert o4.strategy_detail == "离线完成联动即时扫描"
        assert [r.fid for r in o4.new_files] == ["v4"]


def test_b3_cloud189_mtime_prune_and_baidu_fast_listall():
    """B-3: 天翼监控源 mtime 剪枝不误删未扫目录记录；百度非根目录走 listall 极速策略。"""
    from app.services.monitor_organize import scanner

    class _Fake189Mon:
        DRIVE_TYPE = "cloud189"

        def __init__(self) -> None:
            self.ls_calls: list[str] = []

        def ls_dir(self, fid: str, max_items: int = 0):
            self.ls_calls.append(fid)
            if fid == "r189":
                return {"code": 0, "data": {"list": [{"fid": "s1", "file_name": "Drama1", "dir": True, "updated_at": "2026-05-01 00:00:00"}]}}
            return {"code": 0, "data": {"list": [{"fid": "f1", "file_name": "S01E01.mkv", "dir": False, "size": 500, "updated_at": "2026-05-01 00:00:00"}]}}

    class _FakeBaiduMon:
        DRIVE_TYPE = "baidu"

        def list_subtree_listall(self, remote_path: str, **kwargs):
            assert remote_path == "/转存目录"
            assert kwargs.get("order") == "time"
            return {
                "code": 0,
                "truncated": False,
                "data": {
                    "list": [
                        {"fid": "/转存目录/FilmA/Movie.mkv", "path": "/转存目录/FilmA/Movie.mkv", "file_name": "Movie.mkv", "dir": False, "size": 9999, "updated_at": "2026-05-01"},
                    ]
                },
            }

    with SessionLocal() as db:
        _mk_account(db, name="mon_189_acc", drive_type="cloud189")
        src189 = MonitorSource(name="189_src", source_type="account", account_name="mon_189_acc", dir_path="/待整理", recursive=True, poll_seconds=300, monitor_mode="auto", enabled=True)
        _mk_account(db, name="mon_bd_acc", drive_type="baidu")
        srcbd = MonitorSource(name="bd_src", source_type="account", account_name="mon_bd_acc", dir_path="/转存目录", recursive=True, poll_seconds=300, monitor_mode="auto", enabled=True)
        db.add_all([src189, srcbd])
        db.commit()
        db.refresh(src189)
        db.refresh(srcbd)

        a189 = _Fake189Mon()
        o1 = scanner.scan_source(db, src189, a189, root_fid="r189", trigger="schedule")
        db.commit()
        assert len(a189.ls_calls) == 2 and o1.scanned_files == 1

        a189.ls_calls.clear()
        o2 = scanner.scan_source(db, src189, a189, root_fid="r189", trigger="schedule")
        db.commit()
        assert o2.pruned_dirs == 1
        assert a189.ls_calls == ["r189"]
        assert len(o2.seen) == 1  # 未扫子目录里的记录保活

        obd = scanner.scan_source(db, srcbd, _FakeBaiduMon(), root_fid="/转存目录", trigger="schedule")
        db.commit()
        assert obd.strategy_used == "fast_listall"
        assert [r.name for r in obd.new_files] == ["Movie.mkv"]


def test_b4_b5_local_watcher_and_internal_hook(tmp_path: Path):
    """B-4/B-5: 本地 watchdog 事件防抖过滤临时文件；站内 notify_mutation 唤醒匹配监控源且防自触发循环。"""
    from app.services.monitor_organize import internal_hook
    from app.services.monitor_organize.local_watcher import LocalMonitorWatchManager, is_watchdog_available

    # B-5: internal_hook
    with SessionLocal() as db:
        src = MonitorSource(
            name="quark_hook_src",
            source_type="account",
            account_name="quark_main",
            dir_path="/转存目录",
            recursive=True,
            poll_seconds=600,
            monitor_mode="auto",
            enabled=True,
        )
        db.add(src)
        db.commit()
        db.refresh(src)

    dispatched: list[tuple[int, set[str]]] = []
    ev = threading.Event()

    def _on_dispatch(sid: int, rels: set[str]) -> None:
        dispatched.append((sid, rels))
        ev.set()

    internal_hook.invalidate_monitor_source_index()
    internal_hook.set_internal_hook_dispatcher_for_test(_on_dispatch)
    try:
        # 整理自身写入必须被忽略（绝不自触发循环）
        assert internal_hook.on_drive_mutation(
            account_name="quark_main",
            affected_paths=["/转存目录/新剧"],
            source="monitor_organize:1",
            debounce_seconds=0.05,
        ) == []
        # 站内追剧转存命中监控源
        hits = internal_hook.on_drive_mutation(
            account_name="quark_main",
            affected_paths=["/转存目录/新剧"],
            source="drama_transfer",
            debounce_seconds=0.05,
        )
        assert hits == [src.id]
        assert ev.wait(timeout=2.0)
        assert dispatched and dispatched[0][0] == src.id and "新剧" in dispatched[0][1]
    finally:
        internal_hook.set_internal_hook_dispatcher_for_test(None)

    # B-4: local_watcher 路径过滤与防抖派发（无论是否装 watchdog 均验证过滤逻辑；若已装则验真实 OS 事件）
    local_hits: list[tuple[int, set[str]]] = []
    lev = threading.Event()
    mgr = LocalMonitorWatchManager(debounce_seconds=0.08, dispatch_fn=lambda sid, rels: (local_hits.append((sid, rels)), lev.set()))
    watch_dir = tmp_path / "media_watch"
    (watch_dir / "ShowX").mkdir(parents=True, exist_ok=True)
    try:
        if is_watchdog_available():
            assert mgr.register_local_path_for_test(source_id=99, root_path=str(watch_dir)) is True
            # 临时文件应被过滤
            (watch_dir / "ShowX" / "downloading.mkv.part").write_bytes(b"123")
            time.sleep(0.15)
            assert local_hits == []
            # 正式视频文件应触发防抖回调
            (watch_dir / "ShowX" / "ShowX.S01E01.mkv").write_bytes(b"video")
            assert lev.wait(timeout=2.5)
            assert local_hits and local_hits[0][0] == 99 and "ShowX" in local_hits[0][1]
    finally:
        mgr.stop()


# ---------------------------------------------------------------- Module C Tests


def test_c_tg_user_search_provider_and_reuse_session(monkeypatch):
    """C-1/C-2: tg_user 注册进全局资源搜索源，复用在线 MTProto 连接并提取网盘/磁力链接。"""
    from app.services import resource_search as rs
    from app.services import telegram_user_monitor as tum

    assert "tg_user" in rs.provider_keys()

    with SessionLocal() as db:
        sources = rs.list_sources(db)
        tg_row = next(s for s in sources if s["key"] == "tg_user")
        assert tg_row["configured"] is False

        # 保存已登录的 TG 个人号配置
        tum._save_raw_user_monitor_config(
            db,
            {
                **tum.default_user_monitor_config(),
                "api_id": "123456",
                "api_hash": "hash_abc",
                "session_string": "fake_session_token",
                "monitored_chats": [{"id": "-10012345", "title": "高清影视分享", "enabled": True}],
            },
        )
        db.commit()

        # 更新 scope 为 all 与 monitored 均不应触发 SSRF URL 校验报错
        rs.update_source(db, "tg_user", {"enabled": True, "server": "all"})
        rs.update_source(db, "tg_user", {"enabled": True, "server": "monitored"})
        db.commit()

        tg_row2 = next(s for s in rs.list_sources(db) if s["key"] == "tg_user")
        assert tg_row2["configured"] is True

        # 模拟复用长驻 MTProto 连接返回命中消息
        def _fake_run_on_active(coro_factory, *, timeout: float = 20.0):
            return (
                True,
                (
                    [
                        {
                            "chat_id": "-10012345",
                            "chat_title": "高清影视分享",
                            "text": "庆余年2 4K 夸克：https://pan.quark.cn/s/abc12345 提取码: 9a8b\n115：https://115cdn.com/s/xyz99999?password=1234",
                            "datetime": "2026-12-06 10:00:00",
                        }
                    ],
                    1,
                ),
            )

        tum.reset_user_search_rate_state()
        monkeypatch.setattr(tum.telegram_user_monitor_manager, "run_on_active_client", _fake_run_on_active)
        res = tum.search_user_messages(db, keyword="庆余年", limit=20, scope="monitored")
        assert res["ok"] is True
        assert res["reused_session"] is True
        drives = {it["drive_type"] for it in res["items"]}
        assert drives == {"quark", "115"}

        # 通过 SearchProvider 统一接口调用
        provider = rs.get_provider("tg_user")
        assert provider is not None
        pr = provider.search("庆余年", 0, drive_type="quark", config={"server": "monitored"})
        assert pr.error is None
        assert len(pr.items) == 1
        assert pr.items[0]["drive_type"] == "quark"
        assert "pwd=9a8b" in pr.items[0]["shareurl"]
