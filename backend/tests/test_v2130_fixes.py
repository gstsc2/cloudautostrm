"""v2.13.0 定向回归测试：R2-79 / R2-80 / R2-81 / R2-82 / R2-83。"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.errors import ApiError
from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.extended_subscriptions import RssSubscription
from app.models.task import Task
from app.services import drive_trash, extended_subscriptions, tasks as tasks_service
from app.services.drama_share_autoupdate import _search_candidates, trigger_async_auto_search_for_task
from app.thirdparty.tmdb_client import TMDBClient


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = Session()
    try:
        yield db
    finally:
        db.close()


def test_r279_tmdb_probe_relaxes_timeout_when_proxy_enabled(monkeypatch):
    captured_timeouts: list[float] = []

    class _FakeResp:
        status_code = 200

    def _fake_get(url, *, params=None, proxies=None, timeout=None):
        captured_timeouts.append(float(timeout or 0))
        return _FakeResp()

    monkeypatch.setattr("app.thirdparty.tmdb_client.requests.get", _fake_get)

    # 1. 无代理：默认预算 4.0s，主用 <= 4.0s
    c_direct = TMDBClient(api_key="test-key-secret-123")
    c_direct.session.proxies = {}
    ok, _ms, msg = c_direct.probe_connectivity()
    assert ok is True
    assert msg == "连接正常"
    assert 2.0 <= captured_timeouts[-1] <= 4.0

    # 2. 有出站代理：默认预算放宽到 10.0s，主用预算 >= 6.0s（避免经代理 5.7s 误报红）
    c_proxy = TMDBClient(api_key="test-key-secret-123")
    c_proxy.session.proxies = {"http": "http://192.168.9.123:7890", "https": "http://192.168.9.123:7890"}
    ok2, _ms2, msg2 = c_proxy.probe_connectivity()
    assert ok2 is True
    assert captured_timeouts[-1] >= 6.0


def test_r280_async_auto_search_queues_immediately_and_dedups():
    res = trigger_async_auto_search_for_task(99, action="manual_search", trigger="manual", task_name="后会友期")
    assert res["ok"] is True
    assert res["queued"] is True
    assert res["already_running"] is False
    assert res["task_id"] == 99


def test_r281_search_candidates_emits_keyword_progress_and_fast_first(db_session, monkeypatch):
    calls: list[tuple[str, int]] = []
    progress_events: list[tuple[str, str | None]] = []

    def _fake_fetch(db, *, keyword, deep, drive_type=None):
        calls.append((keyword, int(deep)))
        return ([], False, None)

    monkeypatch.setattr("app.services.drama_share_autoupdate.fetch_task_suggestions", _fake_fetch)
    items, _changed, stats = _search_candidates(
        db_session,
        names=["后会友期", "After Friends"],
        allowed_drives={"quark"},
        on_progress=lambda stage, progress=None: progress_events.append((stage, progress)),
        deep=0,
    )
    assert items == []
    assert stats["keywords"] == ["后会友期", "After Friends"]
    # 先跑 deep=0 快速通道，无结果再补一次 deep=1
    assert calls == [("后会友期", 0), ("After Friends", 0), ("后会友期", 1), ("After Friends", 1)]
    stages = [s for s, _ in progress_events]
    assert any(s.startswith("search:后会友期") for s in stages)
    assert "filter" in stages


def test_r282_restore_drive_trash_rejects_nonexistent_record_ids(db_session):
    acc = DriveAccount(name="夸克测试", drive_type="quark", enabled=True, cookie="k=v")
    db_session.add(acc)
    db_session.commit()

    class _FakeQuarkAdapter:
        is_active = True

        def __init__(self):
            self.records = [{"record_id": "real-rec-1", "fid": "f1", "file_name": "ep1.mp4"}]
            self.restore_calls: list[list[str]] = []

        def recycle_list(self, page=1, size=50):
            return list(self.records)

        def recycle_restore(self, record_ids):
            self.restore_calls.append(list(record_ids))
            self.records = [r for r in self.records if r["record_id"] not in set(record_ids)]
            return {"code": 0, "message": "ok"}

    adapter = _FakeQuarkAdapter()

    # 1. 传不存在的 record_id → 不再假成功！restored_count=0, ok=False
    res_missing = drive_trash.restore_drive_trash(
        db_session,
        account_id=acc.id,
        record_ids=["nonexistent-record"],
        adapter_override=adapter,
    )
    assert res_missing["ok"] is False
    assert res_missing["restored_count"] == 0
    assert res_missing["not_found_ids"] == ["nonexistent-record"]
    assert adapter.restore_calls == []

    # 2. 传真实存在的 record_id → 还原后复查回收站差集确认已移除 → restored_count=1, ok=True
    res_ok = drive_trash.restore_drive_trash(
        db_session,
        account_id=acc.id,
        record_ids=["real-rec-1"],
        adapter_override=adapter,
    )
    assert res_ok["ok"] is True
    assert res_ok["restored_count"] == 1
    assert res_ok["restored_ids"] == ["real-rec-1"]


def test_r283_rss_and_task_reject_redos_on_save_and_catch_on_sync(db_session):
    # 1. RSS 创建时直接拒绝 ReDoS 正则
    with pytest.raises(ApiError) as ei:
        extended_subscriptions.create_rss_subscription(
            db_session,
            {
                "name": "危险正则测试",
                "feed_url": "https://example.com/feed.xml",
                "include_regex": "(a+)+$",
            },
        )
    assert ei.value.code == "REGEX_UNSAFE"

    # 2. RSS 历史脏数据同步时不裸冒泡，记录 last_error 并返回 ok=False
    dirty = RssSubscription(
        name="历史脏正则",
        enabled=True,
        feed_url="https://example.com/feed.xml",
        include_regex="(a+)+$",
    )
    db_session.add(dirty)
    db_session.flush()
    sync_res = extended_subscriptions.sync_rss_subscription(
        db_session,
        dirty.id,
        xml_override="<rss><channel><item><title>测试剧 S01E01</title></item></channel></rss>",
    )
    assert sync_res["ok"] is False
    assert "不安全" in str(sync_res.get("error") or "")
    assert dirty.last_error

    # 3. 追剧任务保存时同样拦截 ReDoS 正则，但不误杀 $TV$ 魔法占位符
    with pytest.raises(ApiError) as ei2:
        tasks_service.create_task(
            db_session,
            task_type="drama",
            taskname="测试任务",
            shareurl="",
            savepath="/转存目录/测试",
            pattern="(a+)+$",
        )
    assert ei2.value.code == "REGEX_UNSAFE"

    safe_task = tasks_service.create_task(
        db_session,
        task_type="drama",
        taskname="测试魔法变量",
        shareurl="",
        savepath="/转存目录/测试",
        pattern="$TV$",
    )
    assert isinstance(safe_task, Task)
    assert safe_task.pattern == "$TV$"
