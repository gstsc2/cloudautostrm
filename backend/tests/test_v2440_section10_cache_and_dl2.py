"""第十区专项回归单测：
1. A-1: account_write_coordinator 写代际 + wait_until_writes_clear + lsdir_scan ABA 防脏覆写；
2. A-2: file_manager mkdir/rename 接入写锁 + Write-Through 原地缓存维护；
3. A-3 / B-5 / B-6: browse_storage_dir 返回重叠 active_writes + 分区差异化软 TTL（hot/cold/normal）；
4. A-4: manual_organize_ops 云盘文件夹默认有界实时展开回写缓存 + 超阈值平滑回退缓存；
5. D-9 / D-10: parse_dl2_strm_drives 默认全 8 盘 + 全新安装自动生成 24 位随机 Token（老用户升级不强开、可清空关闭）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import threading
import time

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.dl302_setting import DL302Setting
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_source import MonitorSource
from app.services import account_write_coordinator as awc
from app.services import dl302_settings, drive_account_lsdir_scan, file_manager, manual_organize_ops


@pytest.fixture
def mem_db(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(drive_account_lsdir_scan, "SessionLocal", Session)
    db = Session()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _create_cloud_account(db, *, name: str = "夸克主号", drive_type: str = "quark", config: dict | None = None) -> DriveAccount:
    acc = DriveAccount(
        name=name,
        drive_type=drive_type,
        cookie="__puus=demo",
        config_json=json.dumps(config or {}, ensure_ascii=False),
        enabled=True,
        is_default=True,
        runtime_status="active",
    )
    db.add(acc)
    db.commit()
    db.refresh(acc)
    return acc


def test_a1_write_epoch_wait_and_aba_scan_guard(mem_db, monkeypatch):
    acc = _create_cloud_account(mem_db, name="ABA测号")
    acc_key = awc.normalize_account_key(acc.name)

    # 1) 写代际推进 & 跨线程等待写锁释放
    ep0 = awc.get_write_epoch(acc_key, "/转存/剧A")
    entered = threading.Event()
    release = threading.Event()

    def _holder():
        with awc.acquire_account_write(acc_key, paths=["/转存"], owner="drama:save", wait_seconds=2.0):
            entered.set()
            release.wait(timeout=3.0)

    t = threading.Thread(target=_holder)
    t.start()
    assert entered.wait(timeout=2.0)
    assert awc.wait_until_writes_clear(acc_key, paths=["/转存/剧A"], timeout_seconds=0.15) is False
    assert len(awc.find_overlapping_active_writes(acc_key, "/转存/剧A")) == 1
    assert awc.get_write_epoch(acc_key, "/转存/剧A") > ep0

    release.set()
    assert awc.wait_until_writes_clear(acc_key, paths=["/转存/剧A"], timeout_seconds=2.0) is True
    t.join(timeout=2.0)

    # 2) ABA 场景：慢扫盘在 T0 调 ls_dir 期间，T1 写入新文件到缓存并推进写代际，T2 慢扫盘必须跳过脏覆写并入队补刷
    mem_db.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="quark",
            parent_fid="f_dir",
            fid="f_new",
            full_path="/转存/新剧S01E02.mp4",
            name="新剧S01E02.mp4",
            is_dir=False,
            size=1024,
            scanned_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
    )
    mem_db.commit()

    class _SlowAdapter:
        account_name = acc.name

        def get_fids(self, paths):
            return [{"file_path": p, "fid": "f_dir"} for p in paths]

        def ls_dir(self, fid, max_items=0):
            # 模拟 T1：在 ls_dir 耗时期间，另一写任务修改了 /转存 目录
            awc.mark_account_write_epoch(acc_key, paths=["/转存"])
            return {"code": 0, "data": {"list": [{"fid": "f_old", "file_name": "旧文件.mp4", "dir": False, "size": 100}]}}

    drive_account_lsdir_scan._pending_targeted_scans.pop(int(acc.id), None)
    monkeypatch.setattr(drive_account_lsdir_scan, "_wait_for_account_rate_limit", lambda *a, **k: True)
    stats = drive_account_lsdir_scan._refresh_account_paths(
        account_id=acc.id,
        drive_type="quark",
        adapter=_SlowAdapter(),
        target_paths=[drive_account_lsdir_scan.TargetPathSpec(full_path="/转存", recursive=False)],
        lsdir_scope={},
        account_name=acc.name,
    )
    assert stats.aba_skipped_dirs == 1
    # 原有 T1 新文件未被 T0 旧列表抹除
    paths = [
        r.full_path
        for r in mem_db.execute(
            select(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == acc.id)
        ).scalars().all()
    ]
    assert "/转存/新剧S01E02.mp4" in paths
    assert "/转存/旧文件.mp4" not in paths
    # 脏目录已自动入队待补刷（P1-3 M-11：savepath="/" + 去前导 "/" 相对路径，防双前缀死路径）
    queued = drive_account_lsdir_scan._pending_targeted_scans.pop(int(acc.id), [])
    assert queued and queued[0].get("savepath") == "/"
    assert "转存" in (queued[0].get("relative_dir_paths") or [])


def test_a2_a3_b5_b6_file_manager_write_through_lock_and_zones(mem_db, monkeypatch):
    acc = _create_cloud_account(
        mem_db,
        name="夸克A2",
        config={"default_transfer_dir": "/自定义转存", "default_library_root": "/自定义媒体库"},
    )
    mem_db.add(
        MonitorSource(
            name="云监控源",
            source_type="account",
            account_name=acc.name,
            dir_path="/监控待整理",
            enabled=True,
        )
    )
    mem_db.commit()

    # B-6 分区软 TTL 判定（夸克独立 Profile: hot=180s / normal=900s / cold=3600s）
    assert file_manager.classify_cache_zone(mem_db, acc, "/自定义转存/新剧") == ("hot", 180)
    assert file_manager.classify_cache_zone(mem_db, acc, "/监控待整理/子目录") == ("hot", 180)
    assert file_manager.classify_cache_zone(mem_db, acc, "/离线下载/任务1") == ("hot", 180)
    assert file_manager.classify_cache_zone(mem_db, acc, "/自定义媒体库/电影") == ("cold", 3600)
    assert file_manager.classify_cache_zone(mem_db, acc, "/媒体库/电视剧") == ("cold", 3600)
    assert file_manager.classify_cache_zone(mem_db, acc, "/其他杂项") == ("normal", 900)

    # 预埋 10 分钟前的缓存行（在 hot 区应判 stale=True，在 cold 区为 False）
    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(tzinfo=None)
    mem_db.add_all(
        [
            DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="quark",
                parent_fid="f_hot",
                fid="f_ep1",
                full_path="/自定义转存/ep1.mp4",
                name="ep1.mp4",
                is_dir=False,
                size=500,
                scanned_at=old_ts,
            ),
            DriveAccountLsdirCache(
                account_id=acc.id,
                drive_type="quark",
                parent_fid="f_cold",
                fid="f_mv1",
                full_path="/自定义媒体库/mv1.mp4",
                name="mv1.mp4",
                is_dir=False,
                size=500,
                scanned_at=old_ts,
            ),
        ]
    )
    mem_db.commit()

    res_hot = file_manager.browse_storage_dir(mem_db, source_key=f"account:{acc.id}", path="/自定义转存", refresh=False)
    assert res_hot["data_source"] == "cache"
    assert res_hot["cache_zone"] == "hot"
    assert res_hot["cache_stale"] is True
    assert res_hot["active_writes"] == []

    res_cold = file_manager.browse_storage_dir(mem_db, source_key=f"account:{acc.id}", path="/自定义媒体库", refresh=False)
    assert res_cold["cache_zone"] == "cold"
    assert res_cold["cache_stale"] is False

    # A-3 前台防撞：后台持锁时 browse 返回 active_writes；mkdir 遇写锁抛出 AccountWriteBusyError
    acc_key = awc.normalize_account_key(acc.name)
    entered = threading.Event()
    release = threading.Event()

    def _bg_writer():
        with awc.acquire_account_write(acc_key, paths=["/自定义转存"], owner="monitor:apply", wait_seconds=2.0):
            entered.set()
            release.wait(timeout=3.0)

    t = threading.Thread(target=_bg_writer)
    t.start()
    assert entered.wait(timeout=2.0)
    try:
        res_locked = file_manager.browse_storage_dir(mem_db, source_key=f"account:{acc.id}", path="/自定义转存", refresh=False)
        assert len(res_locked["active_writes"]) == 1
        assert res_locked["active_writes"][0]["owner"] == "monitor:apply"
    finally:
        release.set()
        t.join(timeout=2.0)

    # A-2 Write-Through mkdir & rename：原地写穿不留缓存空洞
    class _FakeAdapter:
        def rename(self, fid, new_name):
            return {"code": 0}

    monkeypatch.setattr(file_manager, "resolve_write_adapter", lambda db, name, prefer_drive_type="": (_FakeAdapter(), acc))
    monkeypatch.setattr(file_manager.applier, "ensure_dir_path", lambda ad, p, cache: "f_new_dir")
    monkeypatch.setattr(file_manager, "sync_after_storage_mutation", lambda db, **kw: None)

    mk = file_manager.mkdir_in_storage(mem_db, source_key=f"account:{acc.id}", parent_path="/自定义转存", name="新建合集")
    assert mk["ok"] is True and mk["path"] == "/自定义转存/新建合集"
    # 新建目录后同层原有缓存项仍在 + 新目录立即出现在缓存
    after_mk = file_manager.browse_storage_dir(mem_db, source_key=f"account:{acc.id}", path="/自定义转存", refresh=False)
    names_after_mk = [it["name"] for it in after_mk["items"]]
    assert "ep1.mp4" in names_after_mk and "新建合集" in names_after_mk

    # 放一个子文件进新建合集，然后重命名目录验证子孙路径一并写穿
    mem_db.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="quark",
            parent_fid="f_new_dir",
            fid="f_child",
            full_path="/自定义转存/新建合集/S01E01.mp4",
            name="S01E01.mp4",
            is_dir=False,
            size=999,
            scanned_at=old_ts,
        )
    )
    mem_db.commit()
    rn = file_manager.rename_in_storage(
        mem_db,
        source_key=f"account:{acc.id}",
        path="/自定义转存/新建合集",
        fid="f_new_dir",
        new_name="合集改名",
    )
    assert rn["path"] == "/自定义转存/合集改名"
    after_rn_child = file_manager.browse_storage_dir(mem_db, source_key=f"account:{acc.id}", path="/自定义转存/合集改名", refresh=False)
    assert [it["name"] for it in after_rn_child["items"]] == ["S01E01.mp4"]


def test_a4_manual_organize_live_expand_and_fallback(mem_db, monkeypatch):
    acc = _create_cloud_account(mem_db, name="夸克A4")
    # 缓存里只有旧的 1 集，云端实时其实已经多出第 2 集
    mem_db.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="quark",
            parent_fid="f_show",
            fid="f_e1",
            full_path="/转存/剧A/E01.mp4",
            name="E01.mp4",
            is_dir=False,
            size=1000,
            scanned_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
    )
    mem_db.commit()

    class _LiveAdapter:
        def ls_dir(self, fid, max_items=500):
            return {
                "code": 0,
                "data": {
                    "list": [
                        {"fid": "f_e1", "file_name": "E01.mp4", "dir": False, "size": 1000},
                        {"fid": "f_e2", "file_name": "E02.mp4", "dir": False, "size": 2000},
                    ]
                },
            }

    monkeypatch.setattr(manual_organize_ops, "resolve_write_adapter", lambda db, name, prefer_drive_type="": (_LiveAdapter(), acc))
    items, meta = manual_organize_ops.expand_manual_items(
        mem_db,
        storage_kind="cloud",
        account_id=acc.id,
        account_name=acc.name,
        items=[{"path": "/转存/剧A", "name": "剧A", "fid": "f_show", "is_dir": True}],
    )
    assert meta["live_expanded_dirs"] == 1
    assert sorted(it["name"] for it in items) == ["E01.mp4", "E02.mp4"]
    # 验证 E02.mp4 已顺手回写 lsdir_cache
    cached_names = [
        r.name
        for r in mem_db.execute(
            select(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == acc.id)
        ).scalars().all()
    ]
    assert "E02.mp4" in cached_names

    # 适配器异常时平滑回退本地缓存，不抛 500
    def _boom(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setattr(manual_organize_ops, "resolve_write_adapter", _boom)
    items_fb, meta_fb = manual_organize_ops.expand_manual_items(
        mem_db,
        storage_kind="cloud",
        account_id=acc.id,
        account_name=acc.name,
        items=[{"path": "/转存/剧A", "name": "剧A", "fid": "f_show", "is_dir": True}],
    )
    assert meta_fb["live_expanded_dirs"] == 0
    assert meta_fb["live_fallback_reasons"]
    assert sorted(it["name"] for it in items_fb) == ["E01.mp4", "E02.mp4"]


def test_d9_d10_dl302_default_all_drives_and_fresh_install_token(mem_db):
    # D-9: parse_dl2_strm_drives 未配置默认全 8 盘；自定义/none 均保持兼容
    assert dl302_settings.parse_dl2_strm_drives(None) == list(dl302_settings.DL2_STRM_ALLOWED_DRIVE_TYPES)
    assert dl302_settings.parse_dl2_strm_drives("") == list(dl302_settings.DL2_STRM_ALLOWED_DRIVE_TYPES)
    assert dl302_settings.parse_dl2_strm_drives("none") == []
    assert dl302_settings.parse_dl2_strm_drives(["115", "quark"]) == ["115", "quark"]

    # D-10: 全新初始化自动生成 24 位随机 URL 安全 Token + 默认全 8 盘
    fresh = dl302_settings.get_or_create_dl302_setting(mem_db)
    cfg = dl302_settings.load_dl302_config(fresh)
    assert cfg["dl2_strm_drives"] == list(dl302_settings.DL2_STRM_ALLOWED_DRIVE_TYPES)
    assert isinstance(cfg["dl2_url_token"], str) and len(cfg["dl2_url_token"]) == 24
    assert dl302_settings._DL2_URL_TOKEN_RE.match(cfg["dl2_url_token"])

    # 用户可清空保存以关闭 Token 鉴权
    dl302_settings.update_dl302_setting(mem_db, payload={"dl2_url_token": ""})
    cfg_cleared = dl302_settings.load_dl302_config(dl302_settings.get_or_create_dl302_setting(mem_db))
    assert cfg_cleared["dl2_url_token"] == ""

    # 模拟老用户存量升级（已有 DL302Setting 行但无 Dl2UrlToken 键）：读取绝不强开 Token
    mem_db.delete(fresh)
    mem_db.commit()
    legacy = DL302Setting(config_kv="IntranetCIDRs=192.168.0.0/16;Dl2StrmDrives=cloud189,115")
    mem_db.add(legacy)
    mem_db.commit()
    legacy_loaded = dl302_settings.get_or_create_dl302_setting(mem_db)
    legacy_cfg = dl302_settings.load_dl302_config(legacy_loaded)
    assert legacy_cfg["dl2_url_token"] == ""
    assert legacy_cfg["dl2_strm_drives"] == ["cloud189", "115"]
