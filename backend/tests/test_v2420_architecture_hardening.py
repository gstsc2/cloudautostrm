"""v2.42.0 后端结构优化（四大支柱）+ 多套自定义命名模板回归测试。"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
import app.models  # noqa: F401 - 确保所有 ORM 表注册到 Base.metadata


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    with Session() as db:
        yield db


# ---------------------------------------------------------------- Pillar 1: 写协调器 & 排队定向扫描


def test_account_write_coordinator_blocks_overlapping_and_allows_disjoint_and_reentrant():
    from app.services.account_write_coordinator import (
        AccountWriteBusyError,
        acquire_account_write,
        paths_overlap,
        snapshot_active_writes,
    )

    assert paths_overlap("/媒体库/剧集", "/媒体库/剧集/庆余年") is True
    assert paths_overlap("/媒体库/剧集", "/媒体库/电影") is False
    assert paths_overlap("/", "/任意路径") is True

    entered = threading.Event()
    release = threading.Event()
    errors: list[Exception] = []
    disjoint_ok = threading.Event()

    def holder():
        with acquire_account_write(
            account_key="主夸克",
            paths=["/媒体库/剧集"],
            owner="monitor_organize:1",
            wait_seconds=1.0,
        ):
            # 同线程可重入
            with acquire_account_write(
                account_key="主夸克",
                paths=["/媒体库/剧集/庆余年"],
                owner="monitor_organize:1:nested",
                wait_seconds=0.1,
            ):
                assert len(snapshot_active_writes()) >= 1
                entered.set()
                release.wait(timeout=3.0)

    def overlapping_waiter():
        entered.wait(timeout=2.0)
        try:
            with acquire_account_write(
                account_key="主夸克",
                paths=["/媒体库/剧集/庆余年"],
                owner="manual_organize",
                wait_seconds=0.15,
            ):
                pass
        except Exception as exc:
            errors.append(exc)

    def disjoint_worker():
        entered.wait(timeout=2.0)
        with acquire_account_write(
            account_key="主夸克",
            paths=["/媒体库/电影"],
            owner="library_repair",
            wait_seconds=0.5,
        ):
            disjoint_ok.set()

    t1 = threading.Thread(target=holder)
    t2 = threading.Thread(target=overlapping_waiter)
    t3 = threading.Thread(target=disjoint_worker)
    t1.start()
    t2.start()
    t3.start()
    t2.join(timeout=3.0)
    t3.join(timeout=3.0)
    release.set()
    t1.join(timeout=3.0)

    assert disjoint_ok.is_set(), "同账号不重叠路径应允许并发执行"
    assert len(errors) == 1 and isinstance(errors[0], AccountWriteBusyError)
    assert snapshot_active_writes() == []


def test_lsdir_targeted_scan_queues_when_busy(monkeypatch):
    from app.services import drive_account_lsdir_scan as scan_mod

    started: list[tuple[int, str, str, list[str] | None]] = []

    def fake_worker(account_id, source, savepath, rel_dirs, rec, allow_st, inc_st):
        started.append((account_id, source, savepath, rel_dirs))
        with scan_mod._running_accounts_lock:
            scan_mod._running_accounts.discard(int(account_id))

    monkeypatch.setattr(scan_mod, "_scan_drive_account_targeted_worker", fake_worker)

    # 模拟账号 99 正在执行全量扫描
    with scan_mod._running_accounts_lock:
        scan_mod._running_accounts.add(99)
        scan_mod._pending_targeted_scans.pop(99, None)

    try:
        res1 = scan_mod.trigger_drive_account_lsdir_targeted_scan(
            99, source="drama.transfer", savepath="/追剧/剧A", relative_dir_paths=["S01"]
        )
        res2 = scan_mod.trigger_drive_account_lsdir_targeted_scan(
            99, source="drama.transfer", savepath="/追剧/剧A", relative_dir_paths=["S02"]
        )
        assert res1 is True and res2 is True
        with scan_mod._running_accounts_lock:
            queued = scan_mod._pending_targeted_scans.get(99)
            assert queued is not None and len(queued) == 2
            scan_mod._running_accounts.discard(99)

        # 触发两次出队，验证不丢弃任何一条排队请求
        assert scan_mod._drain_pending_targeted_scan(99) is True
        time.sleep(0.1)
        assert scan_mod._drain_pending_targeted_scan(99) is True
        time.sleep(0.1)
        assert len(started) == 2
        assert {started[0][3][0], started[1][3][0]} == {"S01", "S02"}
    finally:
        with scan_mod._running_accounts_lock:
            scan_mod._running_accounts.discard(99)
            scan_mod._pending_targeted_scans.pop(99, None)


# ---------------------------------------------------------------- Pillar 2: NFO 对齐 + 双路径刷新 + 伴随字幕


def test_nfo_resolve_account_layout_and_local_write(tmp_path, db_session, monkeypatch):
    from app.services.media_post import nfo as nfo_mod

    strm_root = tmp_path / "strm"
    # 场景 A: account 布局 + 非根 target_root
    acc_dir = strm_root / "夸克主号" / "媒体库" / "电影" / "沙丘2 (2024)"
    acc_dir.mkdir(parents=True)
    rel = nfo_mod.resolve_strm_rel_dir(
        strm_root,
        "/媒体库/电影/沙丘2 (2024)",
        "/媒体库",
        account_name="夸克主号",
        strm_layout="account",
    )
    assert rel == "夸克主号/媒体库/电影/沙丘2 (2024)"

    # 场景 B: 本地监控源 is_local=True 直接写到本地视频同级目录，绝不误写进 strm_root
    local_dir = tmp_path / "local_media" / "沙丘2 (2024)"
    local_dir.mkdir(parents=True)
    monkeypatch.setattr(
        nfo_mod,
        "get_tmdb_detail_cached",
        lambda db, media_type, tmdb_id: (True, {"title": "沙丘2", "release_date": "2024-03-01", "overview": "ok"}, False, False, None),
    )
    item = SimpleNamespace(
        id=1,
        status="applied",
        action="move",
        media_type="movie",
        tmdb_id=693134,
        target_dir=str(local_dir),
        target_name="沙丘2.2024.mkv",
        origin_name="dune2.mkv",
    )
    log: list[str] = []
    res = nfo_mod.write_nfo_for_items(
        db_session,
        [item],
        log=log,
        download_images=False,
        is_local=True,
    )
    assert res["ok"] is True and res["written"] == 1
    assert (local_dir / "movie.nfo").is_file()


def test_pipeline_refresh_sends_both_old_and_new_dirs(db_session, monkeypatch):
    from app.services.media_post import pipeline as pipe_mod

    captured_paths: list[str] = []

    def fake_refresh(db, *, paths=None, trigger="", log=None):
        captured_paths.extend(paths or [])
        return {"ok": True, "success": 1, "failed": 0}

    monkeypatch.setattr(pipe_mod.refresh_module, "refresh_all_enabled", fake_refresh)
    task = SimpleNamespace(post_actions_json='["refresh"]', target_root="/媒体库", source_id=None)
    item = SimpleNamespace(
        status="applied",
        origin_path="/转存/旧目录/ep01.mkv",
        target_dir="/媒体库/剧集/测试剧 (2025)/Season 01",
    )
    out = pipe_mod.run_post_actions(db_session, task=task, items=[item], log=[])
    assert out["ok"] is True
    assert "/转存/旧目录" in captured_paths
    assert "/媒体库/剧集/测试剧 (2025)/Season 01" in captured_paths


def test_move_companion_sidecars_local(tmp_path):
    from app.services.monitor_organize import applier

    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "Movie.2024.zh-hans.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")
    (src / "Movie.2024.ass").write_text("[Script Info]\n", encoding="utf-8")
    (src / "Other.srt").write_text("keep", encoding="utf-8")

    outcomes = applier.move_companion_sidecars_local(
        source_dir=str(src),
        target_dir=str(dst),
        video_origin_name="Movie.2024.mkv",
        video_target_name="沙丘2.2024.mkv",
        eff_action="move",
    )
    assert sum(1 for o in outcomes if o.status == "applied") == 2
    assert (dst / "沙丘2.2024.zh-hans.srt").is_file()
    assert (dst / "沙丘2.2024.ass").is_file()
    assert (src / "Other.srt").is_file()


# ---------------------------------------------------------------- Pillar 4: 跨表一致性 & source_fid


def test_delete_drive_account_force_disables_monitor_and_sync_tasks(db_session):
    from app.models.drive_account import DriveAccount
    from app.models.monitor_organize_task import MonitorOrganizeTask
    from app.models.monitor_source import MonitorSource
    from app.models.strm_sync_state import StrmSyncState
    from app.models.sync_task import SyncTask
    from app.services.drive_accounts import delete_drive_account

    acc = DriveAccount(name="测试夸克", drive_type="quark", cookie="k=v", enabled=True)
    db_session.add(acc)
    db_session.flush()

    src = MonitorSource(name="源1", source_type="account", account_name="测试夸克", dir_path="/转存", enabled=True)
    db_session.add(src)
    db_session.flush()

    mt = MonitorOrganizeTask(name="整理1", source_id=src.id, target_root="/媒体库", enabled=True)
    st = SyncTask(
        name="同步1",
        enabled=True,
        source_type="cloud",
        source_path="/a",
        source_account_id=acc.id,
        target_type="cloud",
        target_path="/b",
        target_account_id=acc.id,
    )
    ss = StrmSyncState(account_id=acc.id, root_dir="/媒体库")
    db_session.add_all([mt, st, ss])
    db_session.commit()

    res = delete_drive_account(db_session, acc.id, force=True)
    db_session.commit()

    assert res["ok"] is True
    assert res["disabled"].get("监控整理任务") == 1
    assert res["disabled"].get("云盘同步任务") == 1
    db_session.refresh(mt)
    db_session.refresh(st)
    assert mt.enabled is False
    assert st.enabled is False
    assert db_session.execute(select(StrmSyncState).where(StrmSyncState.account_id == acc.id)).scalars().all() == []


def test_delete_task_clears_dangling_linked_task_id(db_session):
    from app.models.subreq import SubreqRequest
    from app.models.subscriptions import DoubanSubscription, DoubanSubscriptionItem, MoviePilotSubscription
    from app.models.task import Task
    from app.services.tasks import delete_task

    t = Task(task_uid="uid_test_1", taskname="追剧1", shareurl="https://pan.quark.cn/s/abc", savepath="/追剧")
    db_session.add(t)
    db_session.flush()

    sr = SubreqRequest(title="测试片", linked_task_id=t.id)
    dsub = DoubanSubscription(name="榜单", main_category="tv", sub_category="hot")
    db_session.add(dsub)
    db_session.flush()
    ditem = DoubanSubscriptionItem(subscription_id=dsub.id, douban_id="d1", title="测试片", linked_task_id=t.id)
    mpsub = MoviePilotSubscription(title="测试片", linked_task_id=t.id)
    db_session.add_all([sr, ditem, mpsub])
    db_session.commit()

    delete_task(db_session, t.id)
    db_session.commit()

    db_session.refresh(sr)
    db_session.refresh(ditem)
    db_session.refresh(mpsub)
    assert sr.linked_task_id is None
    assert ditem.linked_task_id is None
    assert mpsub.linked_task_id is None


def test_monitor_scanner_evicts_missing_records_on_clean_scan(tmp_path, db_session):
    from app.models.monitor_file_record import MonitorFileRecord
    from app.models.monitor_source import MonitorSource
    from app.services.monitor_organize.scanner import scan_source

    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    f1 = watch_dir / "Show.S01E01.mkv"
    f1.write_bytes(b"video-bytes")

    src = MonitorSource(name="本地源", source_type="local", account_name="local", dir_path=str(watch_dir), recursive=True, enabled=True)
    db_session.add(src)
    db_session.commit()

    out1 = scan_source(db_session, src, adapter=None)
    assert len(out1.new_files) == 1
    assert out1.evicted == 0

    # 移走文件再扫一次：旧记录应被淘汰
    f1.unlink()
    out2 = scan_source(db_session, src, adapter=None)
    assert out2.evicted == 1
    assert db_session.execute(select(MonitorFileRecord).where(MonitorFileRecord.source_id == src.id)).scalars().all() == []


def test_strm_scrape_refresh_preserves_lock_across_rename_via_source_fid(tmp_path, db_session):
    from app.models.strm_scrape import StrmScrapeItem
    from app.services.strm_scrape import scraper

    strm_root = tmp_path / "strm"
    old_file = strm_root / "电影" / "old_name.strm"
    old_file.parent.mkdir(parents=True)
    old_file.write_text("http://127.0.0.1:5116/dl2/quark/play?fid=fid_stable_888", encoding="utf-8")

    r1 = scraper.refresh_index(db_session, strm_root=str(strm_root))
    assert r1["added"] == 1
    row = db_session.execute(select(StrmScrapeItem)).scalars().one()
    assert row.source_fid == "fid_stable_888"
    row.locked = True
    row.tmdb_id = 123456
    row.title = "手工锁定标题"
    db_session.commit()

    # 重命名 .strm 但保持同 source_fid
    old_file.unlink()
    new_file = strm_root / "电影" / "沙丘2 (2024)" / "沙丘2.2024.strm"
    new_file.parent.mkdir(parents=True)
    new_file.write_text("http://127.0.0.1:5116/dl2/quark/play?fid=fid_stable_888", encoding="utf-8")

    r2 = scraper.refresh_index(db_session, strm_root=str(strm_root))
    assert r2["removed"] == 0
    assert r2["updated"] == 1
    rows = db_session.execute(select(StrmScrapeItem)).scalars().all()
    assert len(rows) == 1
    assert rows[0].rel_path == "电影/沙丘2 (2024)/沙丘2.2024.strm"
    assert rows[0].locked is True
    assert rows[0].tmdb_id == 123456
    assert rows[0].title == "手工锁定标题"


# ---------------------------------------------------------------- 多套自定义命名模板持久化


def test_custom_naming_templates_crud_and_rename(db_session):
    from app.services.system_settings import (
        get_naming_center_advanced_config,
        update_naming_center_advanced_config,
    )

    saved = update_naming_center_advanced_config(
        db_session,
        naming_style_preset="custom",
        custom_naming_templates=[
            {
                "id": "tpl_anime",
                "name": "动漫双语帧率版",
                "tv_template": "{title}.S{season}E{episode}.{fps}{ext}",
                "movie_template": "{title_dot}.{year}.{hdr}{ext}",
            },
            {
                "id": "tpl_minimal",
                "name": "极简版",
                "tv_template": "{title}.S{season}E{episode}{ext}",
                "movie_template": "{title}.{year}{ext}",
            },
        ],
        active_custom_template_id="tpl_anime",
    )
    assert len(saved["custom_naming_templates"]) == 2
    assert saved["active_custom_template_id"] == "tpl_anime"

    # 重命名第 1 套并验证持久化
    renamed_list = [
        {**t, "name": "番剧高帧率版"} if t["id"] == "tpl_anime" else t
        for t in saved["custom_naming_templates"]
    ]
    update_naming_center_advanced_config(db_session, custom_naming_templates=renamed_list)
    loaded = get_naming_center_advanced_config(db_session)
    assert loaded["custom_naming_templates"][0]["name"] == "番剧高帧率版"
    assert loaded["active_custom_template_id"] == "tpl_anime"
