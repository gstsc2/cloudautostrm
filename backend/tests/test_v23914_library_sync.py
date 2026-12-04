from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services import library_episode_dedup, organize_records


def test_stale_monitor_file_record_does_not_ghost_skip_when_deleted_from_lsdir_cache(db_session):
    """用户已在网盘/Emby 删除作品且 lsdir_cache 已刷新后，历史 MonitorFileRecord 不得再导致追剧预演误跳过。"""
    now = datetime.now(timezone.utc)
    old_ts = now - timedelta(hours=3)

    acc = DriveAccount(name="夸克", drive_type="quark", cookie="", enabled=True, is_default=True)
    db_session.add(acc)
    db_session.flush()

    src = MonitorSource(
        name="夸克待整理",
        source_type="account",
        account_name="夸克",
        dir_path="/转存目录",
        enabled=True,
    )
    db_session.add(src)
    db_session.flush()

    # 模拟账号已有 lsdir_cache（仅存其他剧或暂存目录，媒体库下已无《后会友期》）
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="quark",
            parent_fid="0",
            fid="f-other",
            full_path="/媒体库/电视剧/其他剧/S01E01.mp4",
            name="S01E01.mp4",
            is_dir=False,
            size=1024,
            scanned_at=now,
        )
    )

    # 历史残留的 applied 记录（3 小时前入库，但现在云盘里已经删了）
    db_session.add(
        MonitorFileRecord(
            source_id=src.id,
            fid="f-deleted-ep4",
            name="后会友期.S01E04.mp4",
            rel_path="后会友期/后会友期.S01E04.mp4",
            parent_rel="后会友期",
            size=2048,
            status="applied",
            dest_path="/媒体库/电视剧/综艺/后会友期 (2026)/Season 01/后会友期.S01E0410.第4期.下.沉浸版.mp4",
            identified_json=json.dumps({"tmdb_id": 338938, "title": "后会友期", "media_type": "tv", "season": 1, "episode": 4}),
            processed_at=old_ts,
            updated_at=old_ts,
        )
    )
    db_session.commit()

    keys = library_episode_dedup.collect_library_existing_episodes(
        db_session,
        account_name="夸克",
        taskname="后会友期",
        tmdb_id=338938,
        media_type="tv",
    )
    skip, _reason = library_episode_dedup.should_skip_by_episode_dedup(
        "2026.11.06_沉浸版第4期（下）_4K.mp4",
        existing_keys=keys,
    )
    assert skip is False


def test_library_index_and_thorough_delete_sync_with_live_lsdir_cache(db_session):
    """验证 build_library_status_index 剔除已删云盘作品，且删除整理记录时同步清理 MonitorFileRecord。"""
    now = datetime.now(timezone.utc)
    acc = DriveAccount(name="夸克同步测", drive_type="quark", cookie="", enabled=True, is_default=True)
    db_session.add(acc)
    db_session.flush()

    src = MonitorSource(
        name="夸克待整理2",
        source_type="account",
        account_name="夸克同步测",
        dir_path="/转存目录",
        enabled=True,
    )
    db_session.add(src)
    db_session.flush()

    task = MonitorOrganizeTask(
        name="整理任务测",
        source_id=src.id,
        target_root="/媒体库",
        mode="apply",
        enabled=True,
    )
    db_session.add(task)
    db_session.flush()

    run = MonitorOrganizeRun(task_id=task.id, source_id=src.id, mode="apply", status="done")
    db_session.add(run)
    db_session.flush()

    alive_path = "/媒体库/电视剧/存活剧 (2026)/Season 01/存活剧.S01E01.mp4"
    deleted_path = "/媒体库/电视剧/已删剧 (2026)/Season 01/已删剧.S01E01.mp4"

    # 缓存里只剩 alive_path，deleted_path 已从网盘删除
    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="quark",
            parent_fid="0",
            fid="f-alive",
            full_path=alive_path,
            name="存活剧.S01E01.mp4",
            is_dir=False,
            size=4096,
            scanned_at=now,
        )
    )

    pi_alive = MonitorOrganizePlanItem(
        run_id=run.id,
        fid="f-alive",
        origin_name="存活剧.mp4",
        origin_path="/转存目录/存活剧.mp4",
        target_dir="/媒体库/电视剧/存活剧 (2026)/Season 01",
        target_name="存活剧.S01E01.mp4",
        tmdb_id=10001,
        media_type="tv",
        title="存活剧",
        status="applied",
    )
    pi_deleted = MonitorOrganizePlanItem(
        run_id=run.id,
        fid="f-del",
        origin_name="已删剧.mp4",
        origin_path="/转存目录/已删剧.mp4",
        target_dir="/媒体库/电视剧/已删剧 (2026)/Season 01",
        target_name="已删剧.S01E01.mp4",
        tmdb_id=10002,
        media_type="tv",
        title="已删剧",
        status="applied",
    )
    db_session.add_all([pi_alive, pi_deleted])
    db_session.add(
        MonitorFileRecord(
            source_id=src.id,
            fid="f-del",
            name="已删剧.S01E01.mp4",
            rel_path="已删剧.S01E01.mp4",
            parent_rel="",
            size=1024,
            status="applied",
            dest_path=deleted_path,
        )
    )
    db_session.commit()

    idx = organize_records.build_library_status_index(db_session)
    assert "tv:10001" in idx["in_library"]
    assert "tv:10002" not in idx["in_library"]

    # 删除整理记录时同步清理 MonitorFileRecord
    del_res = organize_records.execute_thorough_delete(
        db_session,
        record_ids=[f"plan:{pi_deleted.id}"],
        mode="record_only",
        deleted_by="test",
    )
    assert del_res["ok"] is True
    assert db_session.query(MonitorFileRecord).filter(MonitorFileRecord.fid == "f-del").count() == 0
