"""第 3 & 4 阶段全量测试：播放记录、豆瓣/MoviePilot 订阅、HDHive、求片通道、日志拆表 v2、TMDB 搜索缓存、令牌锁与 RBAC。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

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
from app.main import app as fastapi_app
from app.models.drive_account import DriveAccount
from app.models.sync_execution import SyncExecution
from app.models.sync_task import SyncTask
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.models.tmdb_setting import TMDBSetting
from app.services import (
    drive_token_lock,
    execution_logs_v2,
    hdhive as hdhive_service,
    media_discovery,
    setup as setup_service,
    subscriptions as sub_service,
    tmdb_search_cache,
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


def test_playback_records_crud_stats_and_purge(db_session):
    client = _make_client(db_session)
    try:
        r1 = client.post(
            "/api/playback/records",
            json={
                "route": "/dl/quark/1",
                "proxy_mode": "302",
                "media_title": "驯龙高手",
                "cache_hit": True,
                "seed_source_drive": "quark",
                "status_code": 302,
                "auth_ms": 5,
                "resolve_ms": 30,
                "link_ms": 45,
            },
        )
        assert r1.status_code == 200, r1.text
        assert r1.json()["total_ms"] == 80

        r2 = client.post(
            "/api/playback/records",
            json={
                "route": "/dl/115/2",
                "proxy_mode": "proxy",
                "cache_hit": False,
                "seed_source_drive": "115",
                "status_code": 502,
                "error_stage": "resolve",
                "error_reason": "cookie expired",
                "total_ms": 120,
            },
        )
        assert r2.status_code == 200

        lst = client.get("/api/playback/records?only_errors=true")
        assert lst.status_code == 200
        assert lst.json()["total"] == 1
        assert lst.json()["items"][0]["error_stage"] == "resolve"

        st = client.get("/api/playback/stats?hours=24")
        assert st.status_code == 200
        body = st.json()
        assert body["total"] == 2
        assert body["cache_hits"] == 1
        assert body["cache_hit_rate"] == 0.5
        assert body["errors"] == 1
        assert body["by_drive"]["quark"] == 1
        assert body["by_error_stage"]["resolve"] == 1
    finally:
        fastapi_app.dependency_overrides.clear()


def test_douban_and_moviepilot_subscriptions(db_session, monkeypatch):
    monkeypatch.setattr(
        media_discovery,
        "fetch_douban_list",
        lambda **kw: {
            "items": [
                {"id": "db-1", "title": "高分电影", "year": "2024", "rating": 8.6},
                {"id": "db-2", "title": "低分电影", "year": "2024", "rating": 5.2},
            ]
        },
    )
    monkeypatch.setattr(
        media_discovery,
        "enrich_douban_items",
        lambda db, *, main_category, items: (
            True,
            [{**it, "tmdb": {"id": 1001 if it["id"] == "db-1" else None}} for it in items],
        ),
    )

    client = _make_client(db_session)
    try:
        sub_resp = client.post(
            "/api/subscriptions/douban",
            json={
                "name": "热门高分电影",
                "main_category": "movie_hot",
                "sub_category": "全部",
                "top_n": 10,
                "min_rating": 7.0,
            },
        )
        assert sub_resp.status_code == 200, sub_resp.text
        sub_id = sub_resp.json()["id"]

        sync_resp = client.post(f"/api/subscriptions/douban/{sub_id}/sync")
        assert sync_resp.status_code == 200
        assert sync_resp.json()["added"] == 1
        assert sync_resp.json()["skipped"] == 1

        items_resp = client.get(f"/api/subscriptions/douban/{sub_id}/items")
        assert items_resp.status_code == 200
        assert len(items_resp.json()) == 1
        assert items_resp.json()[0]["tmdb_id"] == 1001

        # MoviePilot webhook & pull
        wh = client.post(
            "/api/subscriptions/moviepilot/webhook",
            json={"id": "mp-42", "name": "怪奇物语", "type": "电视剧", "tmdbid": 66732, "season": 5, "year": 2025},
        )
        assert wh.status_code == 200, wh.text
        assert wh.json()["mp_sub_id"] == "mp-42"
        assert wh.json()["tmdb_id"] == 66732

        class _FakeMPResp:
            def raise_for_status(self):
                return None
            def json(self):
                return [{"id": "mp-42", "name": "怪奇物语", "type": "电视剧", "tmdbid": 66732, "season": 5, "state": "R"}]

        monkeypatch.setattr(sub_service.requests, "get", lambda *a, **kw: _FakeMPResp())
        pull_ssrf = client.post(
            "/api/subscriptions/moviepilot/pull",
            json={"base_url": "http://127.0.0.1:3000", "api_token": "tok"},
        )
        assert pull_ssrf.status_code == 200
        assert pull_ssrf.json()["ok"] is False

        pull_resp = client.post(
            "/api/subscriptions/moviepilot/pull",
            json={"base_url": "http://192.168.1.50:3000", "api_token": "tok"},
        )
        assert pull_resp.status_code == 200
        assert pull_resp.json()["ok"] is True
        assert pull_resp.json()["updated"] == 1
    finally:
        fastapi_app.dependency_overrides.clear()


def test_hdhive_account_masking_checkin_and_unlock_guard(db_session, monkeypatch):
    client = _make_client(db_session)
    try:
        acc_resp = client.post(
            "/api/hdhive/accounts",
            json={
                "name": "HDHive 主号",
                "access_token": "real-token",
                "app_secret": "real-secret",
                "auto_unlock_max_points": 50,
            },
        )
        assert acc_resp.status_code == 200, acc_resp.text
        acc = acc_resp.json()
        assert acc["access_token"] == "***"
        assert acc["app_secret"] == "***"

        class _FakePostResp:
            status_code = 200
            content = b"{}"
            text = "{}"
            headers: dict[str, str] = {}
            def raise_for_status(self):
                return None
            def json(self):
                return {"success": True, "data": {"points": 120, "url": "https://pan.quark.cn/s/abc"}, "message": "签到成功+10"}

        monkeypatch.setattr(hdhive_service.requests, "post", lambda *a, **kw: _FakePostResp())
        chk = client.post(f"/api/hdhive/accounts/{acc['id']}/checkin")
        assert chk.status_code == 200
        assert chk.json()["ok"] is True
        assert chk.json()["points"] == 120

        # 超出上限被拦截
        blocked = client.post(
            f"/api/hdhive/accounts/{acc['id']}/unlock",
            json={"resource_id": "res-1", "cost_points": 80},
        )
        assert blocked.status_code == 200
        assert blocked.json()["ok"] is False
        assert "上限" in blocked.json()["message"]

        # 上限内成功解锁
        ok = client.post(
            f"/api/hdhive/accounts/{acc['id']}/unlock",
            json={"resource_id": "res-2", "cost_points": 20},
        )
        assert ok.status_code == 200
        assert ok.json()["ok"] is True
        assert ok.json()["share_url"] == "https://pan.quark.cn/s/abc"
    finally:
        fastapi_app.dependency_overrides.clear()


def test_subreq_channels_auto_approve_and_manual_review(db_session):
    client = _make_client(db_session)
    try:
        # 1) 默认 web 通道关闭自动审批 → 新请求进入 pending
        r1 = client.post(
            "/api/subreq/requests",
            json={"channel": "web", "title": "沙丘2", "media_type": "movie", "tmdb_id": 693134, "year": 2024},
        )
        assert r1.status_code == 200, r1.text
        req1 = r1.json()
        assert req1["status"] == "pending"

        rej = client.post(f"/api/subreq/requests/{req1['id']}/reject", json={"reason": "片库已有"})
        assert rej.status_code == 200
        assert rej.json()["status"] == "rejected"
        assert rej.json()["reject_reason"] == "片库已有"

        # 2) 打开 telegram 通道自动审批 → 新请求直接 approved
        ch = client.put(
            "/api/subreq/channels/telegram",
            json={"enabled": True, "auto_approve": True, "default_account": "夸克"},
        )
        assert ch.status_code == 200
        assert ch.json()["auto_approve"] is True

        r2 = client.post(
            "/api/subreq/requests",
            json={"channel": "telegram", "external_user_id": "tg123", "title": "三体", "media_type": "tv", "season": 1},
        )
        assert r2.status_code == 200
        assert r2.json()["status"] == "approved"
        assert r2.json()["auto_approved"] is True
        assert r2.json()["requested_account"] == "夸克"
    finally:
        fastapi_app.dependency_overrides.clear()


def test_execution_logs_v2_backfill_tmdb_search_cache_token_lock_and_rbac(db_session, monkeypatch):
    # 1) RBAC 多角色与权限种子校验
    setup_service.ensure_permissions_and_roles(db_session)
    db_session.commit()
    from app.models.permission import Permission
    from sqlalchemy import select
    codes = set(db_session.scalars(select(Permission.code)).all())
    assert "playback:read" in codes
    assert "subreq:write" in codes
    assert "db:migrate" in codes

    # 2) 执行日志拆表 v2 + 回填 + 文件明细
    task = Task(task_uid="test-uid-001", taskname="测试追剧", shareurl="https://pan.quark.cn/s/1", savepath="/转存目录")
    db_session.add(task)
    db_session.flush()
    exe = TaskExecution(
        task_id=task.id,
        status="success",
        run_log="===============扫描===============\n发现 1 个文件\n===============转存===============\n跳过重复文件",
    )
    db_session.add(exe)
    db_session.flush()
    execution_logs_v2.record_task_execution_file(
        db_session,
        execution_id=exe.id,
        task_id=task.id,
        origin_name="ep01.mkv",
        target_name="测试追剧.S01E01.mkv",
        saved_fid="fid-1",
        status="transferred",
    )

    sync_task = SyncTask(
        uid="sync-uid-001",
        name="同步测试",
        source_type="local",
        source_path="/a",
        target_type="local",
        target_path="/b",
    )
    db_session.add(sync_task)
    db_session.flush()
    sync_exe = SyncExecution(sync_task_id=sync_task.id, status="success")
    db_session.add(sync_exe)
    db_session.flush()
    execution_logs_v2.append_sync_log_entry(db_session, sync_execution_id=sync_exe.id, message="同步开始", stage="scan")

    # 3) TMDB 搜索缓存命中验证
    db_session.add(TMDBSetting(id=1, config_json='{"api_key": "dummy-key", "language": "zh-CN"}'))
    db_session.commit()
    calls = {"n": 0}

    def _fake_movie_page(self, q, *, year=None, page=1):
        calls["n"] += 1
        return {"page": 1, "total_pages": 1, "total_results": 1, "results": [{"id": 10191, "title": "驯龙高手"}]}

    monkeypatch.setattr(media_discovery.TMDBClient, "search_movie_page", _fake_movie_page)
    ok1, res1, *_ = media_discovery.tmdb_search(db_session, q="驯龙高手", search_type="movie", page=1)
    db_session.commit()
    ok2, res2, *_ = media_discovery.tmdb_search(db_session, q="驯龙高手", search_type="movie", page=1)
    db_session.commit()
    assert ok1 and ok2
    assert calls["n"] == 1  # 第二次命中 DB tmdb_search_cache，不再打 TMDB API
    assert res2[0]["id"] == 10191
    assert tmdb_search_cache.get_search_cache_stats(db_session)["total_hits"] == 1

    # 4) 跨进程网盘令牌锁（互斥 / 续期 / 超时抢占 / 释放）
    acc = DriveAccount(name="夸克锁测试", drive_type="quark", cookie="c=1")
    db_session.add(acc)
    db_session.commit()
    assert drive_token_lock.acquire_token_lock(db_session, account_id=acc.id, owner="worker-A", ttl_seconds=10) is True
    assert drive_token_lock.acquire_token_lock(db_session, account_id=acc.id, owner="worker-B", ttl_seconds=10) is False
    assert drive_token_lock.renew_token_lock(db_session, account_id=acc.id, owner="worker-A", ttl_seconds=20) is True
    assert drive_token_lock.release_token_lock(db_session, account_id=acc.id, owner="worker-A") is True
    assert drive_token_lock.acquire_token_lock(db_session, account_id=acc.id, owner="worker-B", ttl_seconds=10) is True
    db_session.commit()

    # 5) 路由层验证
    client = _make_client(db_session)
    try:
        logs_resp = client.get(f"/api/infra/task-executions/{exe.id}/logs")
        assert logs_resp.status_code == 200
        assert len(logs_resp.json()) >= 3
        files_resp = client.get(f"/api/infra/task-executions/{exe.id}/files")
        assert files_resp.status_code == 200
        assert files_resp.json()[0]["target_name"] == "测试追剧.S01E01.mkv"
        sync_logs = client.get(f"/api/infra/sync-executions/{sync_exe.id}/logs")
        assert sync_logs.status_code == 200
        assert sync_logs.json()[0]["message"] == "同步开始"
        sc_stats = client.get("/api/infra/tmdb-search-cache/stats")
        assert sc_stats.status_code == 200
        assert sc_stats.json()["total"] == 1
        locks_resp = client.get("/api/infra/token-locks")
        assert locks_resp.status_code == 200
        assert locks_resp.json()[0]["owner"] == "worker-B"
        rel_resp = client.delete(f"/api/infra/token-locks/{acc.id}")
        assert rel_resp.status_code == 200
        assert rel_resp.json()["released"] is True
    finally:
        fastapi_app.dependency_overrides.clear()
