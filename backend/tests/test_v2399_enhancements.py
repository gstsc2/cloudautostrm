"""v2.39.9 定向回归测试：
1. 库健康 available_roots 过滤网盘根目录单文件，只保留含子文件的顶层目录；
2. 追剧自动搜源 min_interval_minutes 冷却间隔（缺源/封禁豁免）与 when_outdated 真实比对 TMDB 最新集。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.task import Task
from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.services import drama_share_autoupdate, library_health


def _make_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def test_library_health_candidate_roots_excludes_top_level_files(tmp_path: Path):
    db = _make_db()
    try:
        acc = DriveAccount(name="quark1", drive_type="quark", cookie="", config_json="{}", enabled=True)
        db.add(acc)
        db.flush()

        # 网盘根下自带单文件（仅 1 段路径）应被过滤；含子文件的目录（>=2 段路径）应保留
        paths = [
            "/夸克网盘使用指南.pdf",
            "/夸克网盘使用指南.png",
            "/夸克网盘能干什么.mp4",
            "/媒体库/电影/沙丘 (2021)/沙丘.mkv",
            "/电视剧/繁花/S01E01.mkv",
        ]
        for idx, fp in enumerate(paths, start=1):
            db.add(
                DriveAccountLsdirCache(
                    account_id=acc.id,
                    fid=f"f{idx}",
                    parent_fid="0",
                    name=fp.rsplit("/", 1)[-1],
                    full_path=fp,
                    is_dir=False,
                    size=1024,
                )
            )
        # 顶层空目录行（无任何子文件）也应过滤
        db.add(
            DriveAccountLsdirCache(
                account_id=acc.id,
                fid="d-empty",
                parent_fid="0",
                name="空目录",
                full_path="/空目录",
                is_dir=True,
                size=0,
            )
        )
        db.commit()

        # 本地 STRM 根目录额外放一个真实目录和一个单文件
        (tmp_path / "动漫").mkdir()
        (tmp_path / "readme.txt").write_text("hi", encoding="utf-8")

        roots = library_health.list_library_health_candidate_roots(db, strm_root_override=str(tmp_path))
        assert roots[0] == "/"
        assert "/媒体库" in roots
        assert "/电视剧" in roots
        assert "/动漫" in roots
        assert "/夸克网盘使用指南.pdf" not in roots
        assert "/夸克网盘使用指南.png" not in roots
        assert "/夸克网盘能干什么.mp4" not in roots
        assert "/空目录" not in roots
        assert "/readme.txt" not in roots
    finally:
        db.close()


def test_auto_search_cooldown_and_broken_bypass(monkeypatch):
    db = _make_db()
    try:
        now = datetime.now(timezone.utc)
        recent_iso = (now - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        old_iso = (now - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # 1) 正常链接 + 30 分钟前刚搜过（默认 180 分钟冷却） -> 跳过
        t_cool = Task(
            task_uid="uid-cool",
            task_type="drama",
            taskname="冷却中剧集",
            shareurl="https://pan.quark.cn/s/cool1",
            savepath="/剧/cool",
            enabled=True,
            extra_json=json.dumps(
                {"auto_search": {"enabled": True, "trigger": "both", "min_interval_minutes": 180, "last_auto_search_at": recent_iso}}
            ),
        )
        # 2) 链接已封禁 + 30 分钟前搜过 -> 封禁豁免冷却，立刻补救
        t_banned = Task(
            task_uid="uid-banned",
            task_type="drama",
            taskname="封禁需救活剧集",
            shareurl="https://pan.quark.cn/s/ban1",
            shareurl_ban=True,
            savepath="/剧/ban",
            enabled=True,
            extra_json=json.dumps(
                {"auto_search": {"enabled": True, "trigger": "both", "min_interval_minutes": 180, "last_auto_search_at": recent_iso}}
            ),
        )
        # 3) 正常链接 + 5 小时前搜过（已超过 180 分钟） -> 正常巡检并写入新时间戳
        t_due = Task(
            task_uid="uid-due",
            task_type="drama",
            taskname="到期巡检剧集",
            shareurl="https://pan.quark.cn/s/due1",
            savepath="/剧/due",
            enabled=True,
            extra_json=json.dumps(
                {"auto_search": {"enabled": True, "trigger": "scheduled", "min_interval_minutes": 180, "last_auto_search_at": old_iso}}
            ),
        )
        # 4) min_interval_minutes=0（跟随全局 15 分钟） -> 即使刚搜过也放行
        t_zero = Task(
            task_uid="uid-zero",
            task_type="drama",
            taskname="零冷却剧集",
            shareurl="https://pan.quark.cn/s/zero1",
            savepath="/剧/zero",
            enabled=True,
            extra_json=json.dumps(
                {"auto_search": {"enabled": True, "trigger": "both", "min_interval_minutes": 0, "last_auto_search_at": recent_iso}}
            ),
        )
        db.add_all([t_cool, t_banned, t_due, t_zero])
        db.commit()

        called_uids: list[str] = []

        def fake_resolve(_db, task, *, respect_toggle=True, trigger="scheduler", **_kw):
            called_uids.append(str(task.task_uid))
            return {"checked": True, "updated": False, "reason": "no_candidates"}

        monkeypatch.setattr(drama_share_autoupdate, "resolve_drama_shareurl_update", fake_resolve)

        res = drama_share_autoupdate.run_auto_search_drama_tasks(db)
        db.commit()

        assert res["skipped_cooldown"] == 1
        assert res["checked"] == 3
        assert set(called_uids) == {"uid-banned", "uid-due", "uid-zero"}
        assert "uid-cool" not in called_uids

        db.refresh(t_due)
        updated_extra = json.loads(t_due.extra_json)
        assert updated_extra["auto_search"]["last_auto_search_at"] != old_iso
        assert updated_extra["auto_search"]["last_auto_search_at"].endswith("Z")
    finally:
        db.close()


def test_auto_search_when_outdated_checks_tmdb_progress(monkeypatch):
    db = _make_db()
    try:
        # 已追平：TMDB 最新 S01E10，快照 S01E10 -> 应跳过搜源
        t_caught = Task(
            task_uid="uid-caught",
            task_type="drama",
            taskname="已追平剧集",
            shareurl="https://pan.quark.cn/s/caught",
            savepath="/剧/caught",
            tmdb_id=1001,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({"auto_search": {"enabled": True, "trigger": "when_outdated", "min_interval_minutes": 0}}),
        )
        # 落后新集：TMDB 最新 S01E10，快照 S01E08 -> 应触发搜源
        t_behind = Task(
            task_uid="uid-behind",
            task_type="drama",
            taskname="落后两集剧集",
            shareurl="https://pan.quark.cn/s/behind",
            savepath="/剧/behind",
            tmdb_id=1002,
            tmdb_media_type="tv",
            enabled=True,
            extra_json=json.dumps({"auto_search": {"enabled": True, "trigger": "when_outdated", "min_interval_minutes": 0}}),
        )
        db.add_all([t_caught, t_behind])
        db.flush()

        db.add(
            TaskSavepathSnapshot(
                task_uid="uid-caught",
                savepath="/剧/caught",
                files_json="[]",
                file_count=10,
                saved_latest_season=1,
                saved_latest_episode=10,
                saved_latest_name="S01E10.mkv",
            )
        )
        db.add(
            TaskSavepathSnapshot(
                task_uid="uid-behind",
                savepath="/剧/behind",
                files_json="[]",
                file_count=8,
                saved_latest_season=1,
                saved_latest_episode=8,
                saved_latest_name="S01E08.mkv",
            )
        )
        db.commit()

        fake_tmdb_detail = {
            "id": 1001,
            "name": "测试剧集",
            "last_episode_to_air": {"season_number": 1, "episode_number": 10},
        }
        monkeypatch.setattr(
            "app.services.tmdb_cache.get_tmdb_detail_cached",
            lambda _db, *, media_type, tmdb_id, **_kw: (True, fake_tmdb_detail, [], [], None),
        )

        called_uids: list[str] = []

        def fake_resolve(_db, task, *, respect_toggle=True, trigger="scheduler", **_kw):
            called_uids.append(str(task.task_uid))
            return {"checked": True, "updated": False, "reason": "no_candidates"}

        monkeypatch.setattr(drama_share_autoupdate, "resolve_drama_shareurl_update", fake_resolve)

        res = drama_share_autoupdate.run_auto_search_drama_tasks(db)
        assert res["skipped_caught_up"] == 1
        assert res["checked"] == 1
        assert called_uids == ["uid-behind"]
    finally:
        db.close()
