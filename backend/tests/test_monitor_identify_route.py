"""`POST /api/monitor-organize/identify/test` 路由层的回归测试。

来历：这个路由曾经调 `identify_file(..., period_tag=...)` 但 `identify_file` 的签名没有
该参数（`TypeError`）+ `IdentifyTestIn` 也没有该字段（`AttributeError`），线上必 500。
路由层之前没测试覆盖，所以单测全绿也没发现 —— 这个文件就是补这个洞。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.deps import CurrentUser, get_current_user
from app.db.base import Base
from app.db.session import get_db
from app.main import app as fastapi_app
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
        yield TestClient(fastapi_app)
    finally:
        fastapi_app.dependency_overrides.clear()
        engine.dispose()


@pytest.mark.parametrize(
    "filename,parent_dir,expect_type",
    [
        ("2026.10.29_第3期（上）_4K.mp4", "/媒体库/电视剧/综艺/后会友期", "tv"),
        ("后会有期.S01E03.1080p.mkv", "", "tv"),
        ("驯龙高手.2010.1080p.mkv", "/媒体库/电影/动画电影", "movie"),
        ("无法识别的孩子.mkv", "", None),
    ],
)
def test_identify_test_route_returns_200(client, filename, parent_dir, expect_type):
    resp = client.post(
        "/api/monitor-organize/identify/test",
        json={"filename": filename, "parent_dir": parent_dir, "use_tmdb": False, "ai_enabled": False},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["filename"] == filename
    assert "stage" in data and "needs_confirm" in data
    if expect_type:
        assert data["media_type"] == expect_type


def test_identify_test_route_accepts_period_tag_false(client):
    """period_tag=false 时必须 200 且不再带期号（前端「季期标签」开关的预览口径）。"""
    payload = {"filename": "2026.10.29_第3期（上）_4K.mp4", "use_tmdb": False, "ai_enabled": False}
    with_period = client.post("/api/monitor-organize/identify/test", json=payload)
    assert with_period.status_code == 200, with_period.text
    assert with_period.json().get("period_no") == 3

    without = client.post("/api/monitor-organize/identify/test", json={**payload, "period_tag": False})
    assert without.status_code == 200, without.text
    assert without.json().get("period_no") is None
