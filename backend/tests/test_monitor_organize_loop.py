"""整理闭环补强测试：人工覆盖锁定 + 看板分组与预检查 + 伴随字幕联动 + 任务互斥锁与停止。"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.deps import CurrentUser, get_current_user
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.db.session import get_db
from app.main import app as fastapi_app
from app.models.monitor_organize_override import MonitorOrganizeOverride
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services.monitor_organize import applier, runner


def _make_client(db_session):
    def _override_db():
        yield db_session

    def _override_user():
        return CurrentUser(
            user=SimpleNamespace(id=1, username="tester", is_active=True),
            roles={"admin"},
            permissions={TASK_READ, TASK_WRITE, TASK_RUN},
        )

    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.dependency_overrides[get_current_user] = _override_user
    return TestClient(fastapi_app)


def _clear_overrides():
    fastapi_app.dependency_overrides.clear()


def _create_local_task(db, source_dir: str, target_root: str, **extra) -> MonitorOrganizeTask:
    source = MonitorSource(
        source_type="local",
        name="本地测试源",
        account_name="",
        dir_path=source_dir,
        recursive=True,
        poll_seconds=600,
        enabled=True,
    )
    db.add(source)
    db.flush()
    kwargs = dict(
        name="闭环测试任务",
        source_id=source.id,
        target_root=target_root,
        mode="dry_run",
        conflict_policy="skip",
        use_tmdb=False,
        ai_enabled=False,
    )
    kwargs.update(extra)
    task = MonitorOrganizeTask(**kwargs)
    db.add(task)
    db.flush()
    return task


def test_override_lock_survives_replan_and_unlock_restores(db_session, tmp_path):
    src = tmp_path / "inbox"
    (src / "神秘片").mkdir(parents=True)
    (src / "神秘片" / "ep01.mkv").write_bytes(b"1234")
    (src / "神秘片" / "ep02.mkv").write_bytes(b"5678")
    task = _create_local_task(db_session, str(src), str(tmp_path / "lib"))
    db_session.commit()

    run1 = runner.run_task(db_session, task, mode="dry_run", adapter=None)
    db_session.commit()
    items1 = sorted(run1.items, key=lambda x: x.origin_name)
    assert len(items1) == 2

    client = _make_client(db_session)
    try:
        # 1) 单条人工修正并锁定（换绑标题 + 年份 + TMDB + 季 0 特别篇 + 集 9）
        resp = client.patch(
            f"/api/monitor-organize/tasks/{task.id}/runs/{run1.id}/items/{items1[0].id}",
            json={
                "media_type": "tv",
                "title": "自定义神剧",
                "year": 2025,
                "season": 0,
                "episode": 9,
                "tmdb_id": 999001,
                "category": "国产剧",
                "locked": True,
                "note": "手动指定特别篇",
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["is_override"] is True
        assert body["identify_stage"] == "manual"
        assert body["title"] == "自定义神剧"
        assert body["season"] == 0
        assert body["episode"] == 9
        assert body["tmdb_id"] == 999001
        assert "Season 00" in (body["target_dir"] or "")

        # 2) 批量覆盖：把第二条人工跳过
        resp2 = client.post(
            f"/api/monitor-organize/tasks/{task.id}/runs/{run1.id}/items/batch-override",
            json={"item_ids": [items1[1].id], "skip": True, "note": "预告片跳过"},
        )
        assert resp2.status_code == 200, resp2.text
        assert resp2.json()["updated"] == 1
        assert resp2.json()["items"][0]["status"] == "skipped"

        # 3) 看板分组 + 预检查接口
        board_resp = client.get(f"/api/monitor-organize/tasks/{task.id}/runs/{run1.id}/board")
        assert board_resp.status_code == 200, board_resp.text
        board = board_resp.json()
        assert board["precheck"]["override_count"] == 2
        assert board["precheck"]["skipped"] == 1
        assert any(w["tmdb_id"] == 999001 for w in board["works"])

        # 4) 重新 plan：锁定的覆盖仍然生效，不会被自动识别抹掉
        run2 = runner.run_task(db_session, task, mode="dry_run", adapter=None)
        db_session.commit()
        by_name = {item.origin_name: item for item in run2.items}
        assert by_name["ep01.mkv"].is_override is True
        assert by_name["ep01.mkv"].title == "自定义神剧"
        assert by_name["ep01.mkv"].season == 0
        assert by_name["ep01.mkv"].episode == 9
        assert by_name["ep01.mkv"].tmdb_id == 999001
        assert by_name["ep02.mkv"].status == "skipped"
        assert by_name["ep02.mkv"].is_override is True

        # 5) 列出并解锁第一条覆盖
        ov_list = client.get(f"/api/monitor-organize/tasks/{task.id}/overrides")
        assert ov_list.status_code == 200
        assert len(ov_list.json()) == 2
        ov_ep1 = next(row for row in ov_list.json() if row["origin_name"] == "ep01.mkv")
        del_resp = client.delete(f"/api/monitor-organize/tasks/{task.id}/overrides/{ov_ep1['id']}")
        assert del_resp.status_code == 200

        run3 = runner.run_task(db_session, task, mode="dry_run", adapter=None)
        db_session.commit()
        by_name3 = {item.origin_name: item for item in run3.items}
        assert by_name3["ep01.mkv"].is_override is False
        assert by_name3["ep02.mkv"].status == "skipped"
    finally:
        _clear_overrides()


def test_sidecars_moved_and_renamed_with_video_local(db_session, tmp_path):
    src = tmp_path / "inbox"
    movie_dir = src / "驯龙高手 (2010)"
    movie_dir.mkdir(parents=True)
    (movie_dir / "驯龙高手.2010.1080p.mkv").write_bytes(b"video")
    (movie_dir / "驯龙高手.2010.1080p.srt").write_bytes(b"sub1")
    (movie_dir / "驯龙高手.2010.1080p.zh-hans.ass").write_bytes(b"sub2")
    (movie_dir / "其他无关字幕.srt").write_bytes(b"other")

    target_root = tmp_path / "lib"
    task = _create_local_task(
        db_session,
        str(src),
        str(target_root),
        move_sidecars=True,
        sidecar_exts=".srt,.ass",
    )
    run = runner.run_task(db_session, task, mode="apply", adapter=None)
    db_session.commit()

    assert run.status == "success"
    stats = json.loads(run.stats_json)
    assert stats["applied"] == 1
    assert stats["sidecars_moved"] == 2

    dest_dir = target_root / "电影" / "外语电影" / "驯龙高手 (2010)"
    assert (dest_dir / "驯龙高手.2010.mkv").exists()
    assert (dest_dir / "驯龙高手.2010.srt").exists()
    assert (dest_dir / "驯龙高手.2010.zh-hans.ass").exists()
    # 无关字幕留在原目录不动
    assert (movie_dir / "其他无关字幕.srt").exists()


def test_task_mutex_and_cooperative_stop(db_session, tmp_path):
    src = tmp_path / "inbox"
    show_dir = src / "测试剧"
    show_dir.mkdir(parents=True)
    for i in range(1, 5):
        (show_dir / f"测试剧.S01E0{i}.mkv").write_bytes(b"v" * 16)
    task = _create_local_task(db_session, str(src), str(tmp_path / "lib"))
    db_session.commit()

    # 模拟任务占锁 → 接口应拒绝并发 plan 并支持 status / stop
    lock_run = runner.create_run(db_session, task, mode="dry_run", trigger="manual")
    db_session.commit()
    lock_run_id = int(lock_run.id)
    ev = runner.acquire_task_lock(task.id, lock_run_id, db=db_session)
    db_session.commit()
    client = _make_client(db_session)
    try:
        st = client.get(f"/api/monitor-organize/tasks/{task.id}/status")
        assert st.status_code == 200
        assert st.json()["running"] is True
        assert st.json()["active_run_id"] == lock_run_id

        conflict = client.post(f"/api/monitor-organize/tasks/{task.id}/plan")
        assert conflict.status_code == 400
        assert conflict.json()["code"] == "MONITOR_TASK_ALREADY_RUNNING"

        stop_resp = client.post(f"/api/monitor-organize/tasks/{task.id}/stop")
        assert stop_resp.status_code == 200
        assert stop_resp.json()["stopped"] is True
        assert ev.is_set() is True
    finally:
        runner.release_task_lock(task.id, lock_run_id, db=db_session)
        db_session.commit()
        _clear_overrides()

    # 真正跑 run_task 并在第一个文件识别前触发停止 → 状态为 stopped
    pre_run = runner.create_run(db_session, task, mode="dry_run", trigger="manual")
    db_session.commit()
    stop_event = runner.acquire_task_lock(task.id, pre_run.id, db=db_session)
    db_session.commit()
    stop_event.set()
    try:
        finished = runner.run_task(db_session, task, mode="dry_run", run=pre_run, lock_held=True)
        db_session.commit()
        assert finished.status == "stopped"
        assert "停止" in (finished.log_text or "")
    finally:
        runner.release_task_lock(task.id, pre_run.id, db=db_session)
        db_session.commit()


def test_match_sidecar_target_name_variants():
    assert applier.match_sidecar_target_name("Movie.2024.1080p.mkv", "Movie (2024).mkv", "Movie.2024.1080p.srt") == "Movie (2024).srt"
    assert (
        applier.match_sidecar_target_name("Movie.2024.1080p.mkv", "Movie (2024).mkv", "Movie.2024.1080p.zh.forced.ass")
        == "Movie (2024).zh.forced.ass"
    )
    assert applier.match_sidecar_target_name("Movie.2024.1080p.mkv", "Movie (2024).mkv", "other.srt") is None
    assert applier.match_sidecar_target_name("Movie.2024.1080p.mkv", "Movie (2024).mkv", "Movie.2024.1080p.txt") is None
