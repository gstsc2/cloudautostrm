"""端到端运行主链联动测试：
1. 302 nginx JSON 访问日志增量采集 + 游标续读 + `/api/playback/ingest`
2. TaskExecutor / SyncExecutor 实时双写日志拆表 v2（`task_execution_log_entries` / `task_execution_files` / `sync_execution_log_entries`）
3. `adapter_credential_store` 落库凭证接入跨进程 `drive_account_token_locks`
4. 求片审批 & Telegram Bot Webhook 入站自动派生追剧任务（`tasks`）
5. 豆瓣自动建任务 / MoviePilot 一键转任务 / 定时调度批处理函数（豆瓣到期同步 + HDHive 每日签到）
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.deps import CurrentUser, get_current_user
from app.core.permissions import (
    DRIVE_ACCOUNT_READ,
    DRIVE_ACCOUNT_WRITE,
    SUBREQ_READ,
    SUBREQ_WRITE,
    SYNC_READ,
    TASK_READ,
    TASK_RUN,
    TASK_WRITE,
)
from app.db.session import get_db
from app.extensions.runtime import adapter_credential_store
from app.extensions.runtime.sync_executor import SyncExecutor
from app.extensions.runtime.task_executor import TaskExecutor
from app.main import app as fastapi_app
from app.models.drive_account import DriveAccount
from app.models.drive_account_token_lock import DriveAccountTokenLock
from app.models.execution_logs_v2 import SyncExecutionLogEntry, TaskExecutionFile, TaskExecutionLogEntry
from app.models.hdhive_account import HDHiveAccount
from app.models.playback_record import PlaybackRecord
from app.models.subscriptions import DoubanSubscription, DoubanSubscriptionItem, MoviePilotSubscription
from app.models.sync_execution import SyncExecution
from app.models.sync_task import SyncTask
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.services import (
    hdhive as hdhive_service,
    media_discovery,
    playback_collector,
    resource_search,
    subreq as subreq_service,
    subscriptions as sub_service,
)


def _make_client(db_session):
    def _override_db():
        yield db_session

    def _override_user():
        return CurrentUser(
            user=SimpleNamespace(id=1, username="tester", is_active=True),
            roles={"admin"},
            permissions={TASK_READ, TASK_WRITE, TASK_RUN, SYNC_READ, DRIVE_ACCOUNT_READ, DRIVE_ACCOUNT_WRITE, SUBREQ_READ, SUBREQ_WRITE},
        )

    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.dependency_overrides[get_current_user] = _override_user
    return TestClient(fastapi_app)


def test_playback_collector_incremental_tail_and_route(db_session, tmp_path, monkeypatch):
    log_file = tmp_path / "dl302_access.log"
    monkeypatch.setenv("DL302_PLAYBACK_LOG_PATH", str(log_file))
    line1 = json.dumps(
        {
            "ts": "2026-11-27T11:00:00+08:00",
            "uri": "/dl/quark/Movies/%E9%A9%AF%E9%BE%99%E9%AB%98%E6%89%8B.mkv?sign=secret",
            "status": 302,
            "request_time": 0.018,
            "upstream_response_time": "0.012",
            "upstream_connect_time": "0.002",
            "remote_addr": "192.168.1.9",
            "user_agent": "Infuse/7.7",
            "location": "https://dl-pc.quark.cn/file/abc",
            "cache_status": "HIT",
        }
    )
    line2 = json.dumps(
        {
            "ts": "2026-11-27T11:01:00+08:00",
            "uri": "/dl/115/TV/ep02.mp4",
            "status": 502,
            "request_time": 0.25,
            "upstream_response_time": "0.20",
            "remote_addr": "192.168.1.10",
            "location": "",
        }
    )
    log_file.write_text(line1 + "\n", encoding="utf-8")

    # 第一次采集读入 1 条
    r1 = playback_collector.ingest_playback_log_file(db_session, log_path=log_file)
    db_session.commit()
    assert r1["ingested"] == 1

    # 再次采集（无新增）应为 0
    r_empty = playback_collector.ingest_playback_log_file(db_session, log_path=log_file)
    assert r_empty["ingested"] == 0

    # 追加第 2 行，增量再采 1 条；并验证任意 log_path 注入被拒绝（403）
    with log_file.open("a", encoding="utf-8") as fp:
        fp.write(line2 + "\n")
    client = _make_client(db_session)
    try:
        blocked = client.post("/api/playback/ingest", json={"log_path": "/etc/passwd"})
        assert blocked.status_code == 403
        resp = client.post("/api/playback/ingest", json={})
        assert resp.status_code == 200, resp.text
        assert resp.json()["ingested"] == 1
    finally:
        fastapi_app.dependency_overrides.clear()

    rows = list(db_session.scalars(select(PlaybackRecord).order_by(PlaybackRecord.id.asc())).all())
    assert len(rows) == 2
    assert rows[0].seed_source_drive == "quark"
    assert rows[0].media_title == "驯龙高手"
    assert rows[0].cache_hit is True
    assert "sign=secret" not in rows[0].route
    assert rows[1].seed_source_drive == "115"
    assert rows[1].error_stage == "upstream"
    assert rows[1].status_code == 502


def test_executors_realtime_dual_write_logs_v2_and_credential_token_lock(db_session, monkeypatch):
    # 把 SessionLocal 指向当前测试 db_session 的无关闭包装器，验证真实执行器钩子落库
    class _SessionProxy:
        def __enter__(self):
            return db_session

        def __exit__(self, exc_type, exc, tb):
            return False

    import app.extensions.runtime.task_executor as te_mod
    import app.extensions.runtime.sync_executor as se_mod

    monkeypatch.setattr(te_mod, "SessionLocal", lambda: _SessionProxy())
    monkeypatch.setattr(se_mod, "SessionLocal", lambda: _SessionProxy())
    monkeypatch.setattr(adapter_credential_store, "SessionLocal", lambda: _SessionProxy())

    # 1) TaskExecutor._persist_execution_detached 实时双写日志与文件明细
    task = Task(task_uid="v2-wire-001", taskname="实时双写剧", shareurl="https://pan.quark.cn/s/xyz", savepath="/剧集")
    db_session.add(task)
    db_session.commit()

    exe = TaskExecution(
        task_id=task.id,
        status="success",
        run_log="===============扫描===============\n扫描完成\n===============转存===============\n已转存 1 个文件",
    )
    TaskExecutor._persist_execution_detached(
        exe,
        transferred_entries=[
            {"origin_name": "S01E01.mkv", "target_name": "实时双写剧.S01E01.mkv", "saved_fid": "fid-99"}
        ],
    )
    log_rows = list(db_session.scalars(select(TaskExecutionLogEntry).where(TaskExecutionLogEntry.execution_id == exe.id)).all())
    file_rows = list(db_session.scalars(select(TaskExecutionFile).where(TaskExecutionFile.execution_id == exe.id)).all())
    assert len(log_rows) == 4
    assert len(file_rows) == 1
    assert file_rows[0].saved_fid == "fid-99"

    # 2) SyncExecutor._write_sync_logs_v2_safe 实时双写同步日志条目
    st = SyncTask(uid="sync-v2-001", name="同步双写", source_type="local", source_path="/s", target_type="local", target_path="/t")
    db_session.add(st)
    db_session.flush()
    se = SyncExecution(sync_task_id=st.id, status="success", run_log="===============同步开始===============\n复制完成")
    db_session.add(se)
    db_session.commit()
    SyncExecutor._write_sync_logs_v2_safe(se.id, se.run_log)
    s_logs = list(db_session.scalars(select(SyncExecutionLogEntry).where(SyncExecutionLogEntry.sync_execution_id == se.id)).all())
    assert len(s_logs) == 2

    # 3) adapter_credential_store 接入跨进程令牌锁（落库成功并释放锁）
    acc = DriveAccount(name="阿里锁联动", drive_type="aliyun", cookie="refresh_token=old")
    db_session.add(acc)
    db_session.commit()
    ok = adapter_credential_store.persist_adapter_runtime_config(
        "aliyun",
        "阿里锁联动",
        {"refresh_token": "new-tok-123"},
    )
    assert ok is True
    # 锁应在 finally 中释放完毕
    leftover = db_session.get(DriveAccountTokenLock, acc.id)
    assert leftover is None
    db_session.refresh(acc)
    assert "new-tok-123" in (acc.config_json or "")


def test_subreq_webhook_and_subscriptions_auto_task_linking_and_schedulers(db_session, monkeypatch):
    acc = DriveAccount(name="默认夸克", drive_type="quark", cookie="c=1", enabled=True, is_default=True)
    db_session.add(acc)
    db_session.commit()

    # 打桩资源搜索，自动返回一条分享链接
    monkeypatch.setattr(
        resource_search,
        "fetch_task_suggestions",
        lambda db, kw, deep=0, **kwargs: ([{"shareurl": f"https://pan.quark.cn/s/{abs(hash(kw)) % 10000}"}], False, None),
    )

    # 1) Telegram Bot Webhook 入站 + auto_approve=True 自动建追剧任务
    subreq_service.update_channel(
        db_session,
        "telegram",
        enabled=True,
        auto_approve=True,
        config={"webhook_secret": "tg-secret-999"},
    )
    db_session.commit()

    client = _make_client(db_session)
    try:
        # 渠道接口必须脱敏 webhook_secret，不能明文泄漏
        ch_list = client.get("/api/subreq/channels")
        assert ch_list.status_code == 200
        tg_ch = next(c for c in ch_list.json() if c["channel"] == "telegram")
        assert "tg-secret-999" not in (tg_ch.get("config_json") or "")
        assert "***" in (tg_ch.get("config_json") or "")

        # 密钥不对应被拒绝
        bad = client.post("/api/subreq/webhook/telegram", json={"text": "/req 庆余年"})
        assert bad.status_code == 403

        # 携带正确密钥 + Telegram Update JSON，自动解析标题/季/链接并自动审批建任务
        tg_resp = client.post(
            "/api/subreq/webhook/telegram",
            headers={"X-Subreq-Secret": "tg-secret-999"},
            json={
                "message": {
                    "message_id": 77,
                    "from": {"id": 10086, "username": "alice"},
                    "chat": {"id": -1001},
                    "text": "/req 庆余年 第2季 https://pan.quark.cn/s/qyn2",
                }
            },
        )
        assert tg_resp.status_code == 200, tg_resp.text
        req_obj = tg_resp.json()["request"]
        assert req_obj["status"] == "approved"
        assert req_obj["auto_approved"] is True
        assert req_obj["season"] == 2
        assert req_obj["linked_task_id"] is not None
        linked_task = db_session.get(Task, req_obj["linked_task_id"])
        assert linked_task is not None
        assert linked_task.shareurl == "https://pan.quark.cn/s/qyn2"
        assert linked_task.account_name == "默认夸克"

        # 2) 豆瓣订阅开启 auto_create_task=True + 到期调度 run_due_douban_subscriptions
        monkeypatch.setattr(
            media_discovery,
            "fetch_douban_list",
            lambda **kw: {"items": [{"id": "db-900", "title": "繁花", "year": "2024", "rating": 8.7}]},
        )
        monkeypatch.setattr(
            media_discovery,
            "enrich_douban_items",
            lambda db, main_category, items: (True, [{"id": "db-900", "title": "繁花", "year": "2024", "rating": 8.7, "tmdb": {"id": 234567}}]),
        )
        dsub = DoubanSubscription(
            name="高分剧集",
            main_category="tv_hot",
            sub_category="全部",
            min_rating=8.0,
            auto_create_task=True,
            enabled=True,
        )
        db_session.add(dsub)
        db_session.commit()

        due_res = sub_service.run_due_douban_subscriptions(db_session)
        db_session.commit()
        assert due_res["synced"] == 1
        d_item = db_session.scalars(select(DoubanSubscriptionItem).where(DoubanSubscriptionItem.douban_id == "db-900")).first()
        assert d_item is not None
        assert d_item.status == "subscribed"
        assert d_item.linked_task_id is not None

        # 3) MoviePilot 订阅一键转追剧任务
        mp = MoviePilotSubscription(title="黑神话纪录片", media_type="movie", tmdb_id=998877, state="active")
        db_session.add(mp)
        db_session.commit()
        mp_resp = client.post(
            f"/api/subscriptions/moviepilot/{mp.id}/create-task",
            json={"shareurl": "https://pan.quark.cn/s/wukong"},
        )
        assert mp_resp.status_code == 200, mp_resp.text
        assert mp_resp.json()["ok"] is True
        assert mp_resp.json()["task_id"] is not None

        # 4) HDHive 每日自动签到批处理
        h_acc = HDHiveAccount(name="主站", access_token="tok-abc", checkin_enabled=True, enabled=True)
        db_session.add(h_acc)
        db_session.commit()

        class _FakeResp:
            status_code = 200
            content = b'{"success": true, "data": {"points": 120}, "message": "ok"}'
            text = '{"success": true, "data": {"points": 120}, "message": "ok"}'
            headers: dict[str, str] = {}

            def raise_for_status(self):
                return None

            def json(self):
                return {"success": True, "data": {"points": 120}, "message": "ok"}

        monkeypatch.setattr(hdhive_service.requests, "post", lambda *a, **kw: _FakeResp())
        chk1 = hdhive_service.run_due_hdhive_checkins(db_session)
        db_session.commit()
        assert chk1["checked"] == 1 and chk1["ok"] == 1
        # 同日二次调用应跳过（已签过）
        chk2 = hdhive_service.run_due_hdhive_checkins(db_session)
        assert chk2["checked"] == 0
    finally:
        fastapi_app.dependency_overrides.clear()


def test_strm_clean_orphans_refuses_non_metadata_files(db_session, tmp_path):
    from app.services.strm_scrape import scraper

    video_strm = tmp_path / "Movies" / "Movie.strm"
    video_strm.parent.mkdir(parents=True, exist_ok=True)
    video_strm.write_text("http://127.0.0.1:5225/dl/1", encoding="utf-8")
    orphan_nfo = tmp_path / "Movies" / "Old.nfo"
    orphan_nfo.write_text("<movie/>", encoding="utf-8")

    res = scraper.clean_orphans(
        db_session,
        rel_paths=["Movies/Movie.strm", "Movies/Old.nfo"],
        strm_root=str(tmp_path),
    )
    assert video_strm.exists()  # .strm 绝不被误删
    assert not orphan_nfo.exists()  # 孤立 .nfo 正常清理
    assert res["deleted"] == 1
    assert "Movies/Movie.strm" in res["failed"]
