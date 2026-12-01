"""监控源 / 整理任务路由层的扩展字段回归测试。

覆盖本次新增的接口面：`source_type=local`、`clean_empty_dirs`、`dedupe_policy`、
`post_actions`（列是 `post_actions_json`，对外必须是列表）。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.deps import CurrentUser, get_current_user
from app.db.base import Base
from app.db.session import get_db
from app.main import app as fastapi_app
from app.models.monitor_organize_task import MonitorOrganizeTask
import app.models  # noqa: F401  确保所有模型都注册到 Base.metadata

PERMS = {
    "user:read",
    "user:write",
    "role:read",
    "role:write",
    "permission:read",
    "drive_account:read",
    "drive_account:write",
    "plugin:read",
    "plugin:write",
    "notify:read",
    "notify:write",
    "task:read",
    "task:write",
    "task:run",
    "audit:read",
    "sync:read",
    "sync:write",
    "sync:run",
}


class _FakeUser:
    id = 1
    username = "admin"
    email = "admin@example.com"
    is_active = True


@pytest.fixture()
def client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    def _get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    fastapi_app.dependency_overrides[get_db] = _get_db
    fastapi_app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user=_FakeUser(), roles=["admin"], permissions=PERMS
    )
    try:
        yield TestClient(fastapi_app), TestingSession
    finally:
        fastapi_app.dependency_overrides.clear()
        engine.dispose()


def _create_local_source(client, *, dir_path: str = "/media/待整理") -> dict:
    response = client.post(
        "/api/monitor-organize/sources",
        json={
            "source_type": "local",
            "name": "本地待整理",
            "dir_path": dir_path,
            "recursive": True,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_create_local_source_clears_account_name(client):
    test_client, _session = client
    source = _create_local_source(test_client)
    assert source["source_type"] == "local"
    assert source["account_name"] == ""  # 本地源与网盘账号无关
    assert source["dir_path"] == "/media/待整理"


def test_create_local_source_rejects_relative_path(client):
    test_client, _session = client
    response = test_client.post(
        "/api/monitor-organize/sources",
        json={"source_type": "local", "name": "坏路径", "dir_path": "media/待整理"},
    )
    assert response.status_code == 422, response.text


def test_create_account_source_requires_account_name(client):
    test_client, _session = client
    response = test_client.post(
        "/api/monitor-organize/sources",
        json={"name": "网盘源", "dir_path": "/媒体/待整理"},
    )
    assert response.status_code == 422, response.text


def test_update_source_to_local_validates_path(client):
    test_client, _session = client
    source = _create_local_source(test_client)

    bad = test_client.patch(f"/api/monitor-organize/sources/{source['id']}", json={"dir_path": "相对路径"})
    assert bad.status_code == 400, bad.text

    ok = test_client.patch(f"/api/monitor-organize/sources/{source['id']}", json={"dir_path": "/media/新目录"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["dir_path"] == "/media/新目录"


def test_task_post_actions_round_trip_through_api(client):
    test_client, TestingSession = client
    source = _create_local_source(test_client)

    created = test_client.post(
        "/api/monitor-organize/tasks",
        json={
            "name": "本地整理",
            "source_id": source["id"],
            "target_root": "/media/已整理",
            "post_actions": ["strm", "nfo"],
            "dedupe_policy": "keep_best",
            "clean_empty_dirs": True,
        },
    )
    assert created.status_code == 200, created.text
    task = created.json()
    assert task["post_actions"] == ["strm", "nfo"]
    assert task["dedupe_policy"] == "keep_best"
    assert task["clean_empty_dirs"] is True

    # 落库形态是 JSON 字符串
    db = TestingSession()
    try:
        row = db.get(MonitorOrganizeTask, task["id"])
        assert json.loads(row.post_actions_json) == ["strm", "nfo"]
    finally:
        db.close()

    listed = test_client.get("/api/monitor-organize/tasks")
    assert listed.status_code == 200
    assert listed.json()[0]["post_actions"] == ["strm", "nfo"]

    # 显式传空列表 = 清空后处理
    cleared = test_client.patch(f"/api/monitor-organize/tasks/{task['id']}", json={"post_actions": []})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["post_actions"] is None

    # 列表布局四值都能过 schema
    for layout in ("auto", "flat", "source", "keep_category"):
        resp = test_client.patch(f"/api/monitor-organize/tasks/{task['id']}", json={"dir_layout": layout})
        assert resp.status_code == 200, resp.text
        assert resp.json()["dir_layout"] == layout

    bad_layout = test_client.patch(f"/api/monitor-organize/tasks/{task['id']}", json={"dir_layout": "wildcard"})
    assert bad_layout.status_code == 422, bad_layout.text

    bad_dedupe = test_client.patch(f"/api/monitor-organize/tasks/{task['id']}", json={"dedupe_policy": "keep_all"})
    assert bad_dedupe.status_code == 422, bad_dedupe.text
