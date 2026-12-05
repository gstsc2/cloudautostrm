"""v2.25.1 验收测试（本版由运维侧直接改码，仅含小改）：

- F-149: 综艺/多版本资源「集号分配策略」可切换 —— per_period（默认，历史行为）/ per_file（每文件一集）
- F-150: 命名冲突巡检 —— 同目录内 SxxEyy 重复（Emby 会合并成「一集多版本」）
- R2-154: 软删除剩余天数向上取整（刚删不应显示 29 天）
- R2-153: 任务卡底部操作栏自适应（前端 CSS，无后端断言，仅记录在案）
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.services.drive_trash import compute_left_days
from app.services.monitor_organize import episode_seq
from app.services.selfcheck.checks import find_naming_conflicts


def test_episode_key_per_period_merges_variants() -> None:
    """默认策略：同期上下/版本共用一个集号（历史行为，不能变）。"""
    base = {"period_no": 3, "part": "上", "version_tag": ""}
    variants = [
        {"period_no": 3, "part": "上", "version_tag": ""},
        {"period_no": 3, "part": "上", "version_tag": "沉浸版"},
        {"period_no": 3, "part": "下", "version_tag": ""},
        {"period_no": 3, "part": "下", "version_tag": "沉浸版"},
        {"period_no": 3, "part": "", "version_tag": "抢鲜版"},
    ]
    keys = {episode_seq.build_episode_key(state) for state in variants}
    assert keys == {episode_seq.build_episode_key(base)} == {"p3"}


def test_episode_key_per_file_splits_variants() -> None:
    """F-149：per_file 策略下每个版本各自成键 → 各占一个集号。"""
    variants = [
        {"period_no": 3, "part": "上", "version_tag": ""},
        {"period_no": 3, "part": "上", "version_tag": "沉浸版"},
        {"period_no": 3, "part": "下", "version_tag": ""},
        {"period_no": 3, "part": "下", "version_tag": "沉浸版"},
        {"period_no": 3, "part": "", "version_tag": "抢鲜版"},
        {"period_no": 3, "part": "", "version_tag": "加更版"},
    ]
    keys = [episode_seq.build_episode_key(state, mode="per_file") for state in variants]
    assert keys == [
        "p3:上:-",
        "p3:上:沉浸版",
        "p3:下:-",
        "p3:下:沉浸版",
        "p3:-:抢鲜版",
        "p3:-:加更版",
    ]
    assert len(set(keys)) == len(keys) == 6


def test_episode_key_per_file_keeps_non_variety_behavior() -> None:
    """没有期号的普通剧集不受 per_file 影响，日期期号按 per_file 细化分段/版本槽位。"""
    assert episode_seq.build_episode_key({"episode": 5}, mode="per_file") == "e5"
    assert episode_seq.build_episode_key({"date_period": 20261126}, mode="per_file") == "d20261126:-:-"


def test_episode_mode_normalize() -> None:
    assert episode_seq.normalize_variety_mode("PER_FILE") == "per_file"
    assert episode_seq.normalize_variety_mode(" per_period ") == "per_period"
    assert episode_seq.normalize_variety_mode("bogus") == "per_period"
    assert episode_seq.normalize_variety_mode(None) == "per_period"


def test_assign_sequences_distinct_in_per_file_mode() -> None:
    """per_file 下同期 6 个文件应拿到 6 个连续且互不相同的集号。"""
    entries = []
    variants = [
        {"part": "上", "version_tag": "", "name": "a.mp4"},
        {"part": "上", "version_tag": "沉浸版", "name": "b.mp4"},
        {"part": "下", "version_tag": "", "name": "c.mp4"},
        {"part": "下", "version_tag": "沉浸版", "name": "d.mp4"},
        {"part": "", "version_tag": "抢鲜版", "name": "e.mp4"},
        {"part": "", "version_tag": "加更版", "name": "f.mp4"},
    ]
    for idx, variant in enumerate(variants, start=1):
        state = {"period_no": 7, "part": variant["part"], "version_tag": variant["version_tag"]}
        entries.append(
            {
                "file_record_id": idx,
                "work_key": "tv|后会友期",
                "episode_key": episode_seq.build_episode_key(state, mode="per_file"),
                "sort": episode_seq.build_sort_key(state, file_name=variant["name"]),
                "seq": None,
                "key": "",
            }
        )
    seq_map = episode_seq.assign_sequences(entries)
    seqs = sorted(value[0] for value in seq_map.values())
    assert seqs == [1, 2, 3, 4, 5, 6]


def test_find_naming_conflicts() -> None:
    entries = [
        ("电视剧/综艺/后会友期 (2026)/Season 01", "后会友期.S01E03"),
        ("电视剧/综艺/后会友期 (2026)/Season 01", "后会友期.S01E03.上"),
        ("电视剧/综艺/后会友期 (2026)/Season 01", "后会友期.S01E04"),
        ("电视剧/欧美剧/甜豌豆 (2024)/Season 01", "甜豌豆.S01E01"),
    ]
    conflicts = find_naming_conflicts(entries)
    assert len(conflicts) == 1
    assert conflicts[0]["season"] == 1
    assert conflicts[0]["episode"] == 3
    assert conflicts[0]["count"] == 2


def test_find_naming_conflicts_clean_library() -> None:
    entries = [
        ("a/Season 01", "剧.S01E01"),
        ("a/Season 01", "剧.S01E02"),
        ("a/Season 02", "剧.S02E01"),
    ]
    assert find_naming_conflicts(entries) == []


def test_compute_left_days_rounds_up() -> None:
    now = datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc)
    # 刚删除：purge_after = now + 30 天，差 29 天 23:59:5x → 应显示 30
    assert compute_left_days(now + timedelta(days=30) - timedelta(seconds=10), now) == 30
    assert compute_left_days(now + timedelta(days=30), now) == 30
    assert compute_left_days(now + timedelta(hours=1), now) == 1
    assert compute_left_days(now - timedelta(days=1), now) == 0


# ---------------------------------------------------------------- F-149 接口


def _make_session(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db.base import Base

    engine = create_engine(
        f"sqlite:///{tmp_path / 'v2251.db'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(bind=engine, autocommit=False, autoflush=False)


def _fake_admin():
    from types import SimpleNamespace

    from app.core.deps import CurrentUser
    from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE

    user = SimpleNamespace(id=1, username="admin", is_active=True, role="admin")
    return CurrentUser(user=user, roles=["admin"], permissions={TASK_READ, TASK_RUN, TASK_WRITE})


def test_episode_mode_endpoint_get_put(tmp_path) -> None:
    """F-149：GET 默认 per_period（source=default），PUT per_file 后回读为 db。"""
    from fastapi.testclient import TestClient

    from app.core.deps import get_current_user
    from app.db.session import get_db
    from app.main import app

    _engine, SessionLocal = _make_session(tmp_path)

    def _override_get_db():
        session = SessionLocal()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _fake_admin
    try:
        client = TestClient(app)
        first = client.get("/api/monitor-organize/episode-mode")
        assert first.status_code == 200
        body = first.json()
        assert body["mode"] == "per_period"
        assert body["source"] in ("default", "env")
        assert set(body["supported"]) >= {"per_period", "per_file"}

        put = client.put("/api/monitor-organize/episode-mode", json={"mode": "per_file"})
        assert put.status_code == 200
        assert put.json()["mode"] == "per_file"
        assert put.json()["source"] == "db"

        second = client.get("/api/monitor-organize/episode-mode")
        assert second.json()["mode"] == "per_file"
        assert second.json()["source"] == "db"

        bad = client.put("/api/monitor-organize/episode-mode", json={"mode": "whatever"})
        assert bad.status_code == 400
        assert bad.json().get("code")
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
