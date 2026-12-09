"""v2.59.0 Stage 3: 通知层画质等待/洗版明细与 Telegram Bot「⚡ 立刻转存」回调隔离库测试。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import threading
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfoNotFoundError

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.db.base import Base
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.services.background_jobs import background_job_manager
from app.services.notifications.task_notify import (
    build_scheduled_quality_tg_reply_markup,
    build_task_quality_tg_reply_markup,
    build_task_section,
)
from app.services.telegram_bot.callbacks import task_quality_flush_cb
from app.services.telegram_bot.config import TelegramBotConfig
from app.services.telegram_bot.handlers import TelegramBotHandler


class _FakeTGClient:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []
        self._next_mid = 100

    def send_message(
        self,
        *,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._next_mid += 1
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return {"message_id": self._next_mid}

    def edit_message_text(
        self,
        *,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.edited.append(
            {"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup}
        )
        return {"message_id": message_id}

    def answer_callback_query(self, *, callback_query_id: str, text: str | None = None) -> dict[str, Any]:
        self.answers.append({"callback_query_id": callback_query_id, "text": text})
        return {"ok": True}


@pytest.fixture()
def isolated_sf(tmp_path):
    db_file = tmp_path / "stage3_notify_tg.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(bind=engine)
    sf = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    try:
        yield sf
    finally:
        engine.dispose()


def _make_task(task_id: int = 101, taskname: str = "庆余年", savepath: str = "/剧集/庆余年") -> Any:
    return SimpleNamespace(id=task_id, taskname=taskname, savepath=savepath)


def test_build_task_section_shows_upgrade_details_and_waiting_count() -> None:
    task = _make_task(task_id=42, taskname="繁花", savepath="/剧集/繁花")
    execution = SimpleNamespace(
        status="success",
        message="执行完成（洗版升级 1 项，另有 2 项等待高画质）",
        tree_summary="root -> 繁花.S01E05.2160p.HDR.mkv",
        _invalid_links=[],
        _quality_waiting_count=2,
        _quality_waiting_ep_keys=["S01E06", "S01E07"],
        _quality_upgraded_details=[
            {
                "ep_key": "S01E05",
                "from_quality": "1080p",
                "to_quality": "4K",
                "old_deleted": True,
                "skip_delete_reason": "",
            }
        ],
        _quality_pending_deadlines={
            "S01E06": "2026-12-09T11:30:00Z",  # Asia/Shanghai 19:30
            "S01E07": "2026-12-09T11:30:00Z",
        },
    )

    section, should_notify = build_task_section(task, execution)
    assert should_notify is True
    assert "✅《繁花》添加追更：" in section
    assert "✨ 画质洗版升级（1 项）：" in section
    assert "S01E05 1080p → 4K（旧版已安全移入回收站）" in section
    assert "⏳ 等待高画质（2 项）：S01E06、S01E07（预计 19:30 兜底转存）" in section

    markup = build_task_quality_tg_reply_markup(task, execution)
    assert markup is not None
    buttons = markup["inline_keyboard"][0]
    assert buttons[0]["text"] == "⚡ 立刻转存"
    assert buttons[0]["callback_data"] == task_quality_flush_cb(42)


def test_build_task_section_waiting_only_and_empty_noop() -> None:
    task = _make_task(task_id=55, taskname="三体")

    exec_wait = SimpleNamespace(
        status="success",
        message="已挂起 1 项等待高画质",
        tree_summary="",
        _invalid_links=[],
        _quality_waiting_count=1,
        _quality_waiting_ep_keys=["S01E09"],
        _quality_upgraded_details=[],
        _quality_pending_deadlines={"S01E09": "2026-12-09T11:30:00Z"},
    )
    sec_wait, notify_wait = build_task_section(task, exec_wait)
    assert notify_wait is True
    assert "⏳《三体》暂缓转存：" in sec_wait
    assert "S01E09" in sec_wait
    assert build_task_quality_tg_reply_markup(task, exec_wait) is not None

    exec_noop = SimpleNamespace(
        status="success",
        message="执行完成",
        tree_summary="",
        _invalid_links=[],
        _quality_waiting_count=0,
        _quality_waiting_ep_keys=[],
        _quality_upgraded_details=[],
        _quality_pending_deadlines={},
    )
    sec_noop, notify_noop = build_task_section(task, exec_noop)
    assert notify_noop is False
    assert sec_noop == ""
    assert build_task_quality_tg_reply_markup(task, exec_noop) is None


def test_tg_bot_task_detail_and_qflush_callback_permissions_and_real_result(isolated_sf, monkeypatch) -> None:
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with isolated_sf() as db:
        t_wait = Task(
            task_uid="tg-qflush-wait",
            task_type="drama",
            taskname="待等高画质测试剧",
            shareurl="https://115cdn.com/s/swtest1",
            savepath="/剧集/待等高画质测试剧",
            enabled=True,
            extra_json=json.dumps(
                {
                    "quality_state": {
                        "pending_episodes": {
                            "S01E01": {
                                "first_seen_at": now_iso,
                                "wait_deadline": now_iso,
                                "best_seen_rank": 3,
                            },
                            "S01E02": {
                                "first_seen_at": now_iso,
                                "wait_deadline": now_iso,
                                "best_seen_rank": 3,
                            },
                        },
                        "upgraded_episodes": {
                            "S01E00": {
                                "upgraded_at": now_iso,
                                "from_quality": "1080p",
                                "to_quality": "4K",
                            }
                        },
                        "high_quality_unavailable_hint": True,
                    }
                },
                ensure_ascii=False,
            ),
        )
        t_idle = Task(
            task_uid="tg-qflush-idle",
            task_type="drama",
            taskname="无挂起普通剧",
            shareurl="https://115cdn.com/s/swtest2",
            savepath="/剧集/无挂起普通剧",
            enabled=True,
            extra_json="{}",
        )
        db.add_all([t_wait, t_idle])
        db.commit()
        wait_id = int(t_wait.id)
        idle_id = int(t_idle.id)

    client = _FakeTGClient()
    cfg = TelegramBotConfig(
        token="123:test",
        user_id=999001,
        api_host="https://api.telegram.org",
        channel_enabled=True,
        proxy_scheme="",
        proxy_host="",
        proxy_port="",
        proxy_auth="",
    )
    handler = TelegramBotHandler(client=client, config=cfg)  # type: ignore[arg-type]
    monkeypatch.setattr(handler, "_open_session", isolated_sf)

    # 1. 详情页展示：有挂起集数时显示「等待高画质」与「⚡ 立刻转存」按钮；无挂起时不显示
    handler.handle_update(
        {
            "callback_query": {
                "id": "cb-detail-1",
                "data": f"tsk:detail:{wait_id}",
                "from": {"id": 999001},
                "message": {"chat": {"id": 999001}, "message_id": 10},
            }
        }
    )
    assert client.edited
    detail_edit = client.edited[-1]
    assert "⏳ 等待高画质: 2 集" in detail_edit["text"]
    assert "✨ 已洗版升级: 1 集" in detail_edit["text"]
    all_cbs = [
        btn["callback_data"]
        for row in detail_edit["reply_markup"]["inline_keyboard"]
        for btn in row
    ]
    assert task_quality_flush_cb(wait_id) in all_cbs

    handler.handle_update(
        {
            "callback_query": {
                "id": "cb-detail-2",
                "data": f"tsk:detail:{idle_id}",
                "from": {"id": 999001},
                "message": {"chat": {"id": 999001}, "message_id": 11},
            }
        }
    )
    idle_cbs = [
        btn["callback_data"]
        for row in client.edited[-1]["reply_markup"]["inline_keyboard"]
        for btn in row
    ]
    assert task_quality_flush_cb(idle_id) not in idle_cbs

    # 2. 未授权用户点击回调：严格拦截且绝不调用 flush_pending_quality_wait
    flush_calls: list[dict[str, Any]] = []
    flush_gate = threading.Event()
    flush_entered = threading.Event()

    def _fake_flush(**kwargs: Any) -> dict[str, Any]:
        flush_calls.append(kwargs)
        flush_entered.set()
        flush_gate.wait(timeout=5.0)
        if kwargs["task_id"] == wait_id:
            # 模拟真实成功并清空挂起状态
            with kwargs["session_factory"]() as sdb:
                row = sdb.get(Task, wait_id)
                assert row is not None
                row.extra_json = json.dumps({"quality_state": {"pending_episodes": {}}}, ensure_ascii=False)
                sdb.commit()
            return {
                "ok": True,
                "task_id": wait_id,
                "flushed_pending_before": 2,
                "remaining_pending": 0,
                "message": "已绕过等待窗口执行转存（原挂起 2 项，剩余挂起 0 项）",
            }
        return {
            "ok": False,
            "task_id": kwargs["task_id"],
            "flushed_pending_before": 0,
            "remaining_pending": 0,
            "message": "绕过等待窗口执行失败：网盘账号已失效",
        }

    from app.services import task_drama_ops

    monkeypatch.setattr(task_drama_ops, "flush_pending_quality_wait", _fake_flush)

    handler.handle_update(
        {
            "callback_query": {
                "id": "cb-unauth",
                "data": task_quality_flush_cb(wait_id),
                "from": {"id": 888888},
                "message": {"chat": {"id": 999001}, "message_id": 10},
            }
        }
    )
    assert client.answers[-1]["text"] == "无权限"
    assert flush_calls == []

    # 3. [S3-F4] 授权用户点击「⚡ 立刻转存」异步非阻塞：先秒回 answerCallbackQuery，后台完成后发真实 ✅ 结果并刷新详情
    handler.handle_update(
        {
            "callback_query": {
                "id": "cb-flush-ok",
                "data": task_quality_flush_cb(wait_id),
                "from": {"id": 999001},
                "message": {"chat": {"id": 999001}, "message_id": 10},
            }
        }
    )
    # answerCallbackQuery 已立即返回，此时 _fake_flush 仍被 flush_gate 阻塞（证明未阻塞 TG 轮询线程）
    assert client.answers[-1]["callback_query_id"] == "cb-flush-ok"
    assert flush_entered.wait(timeout=3.0)
    assert not any("✅ 任务 #" in m["text"] for m in client.sent)
    flush_gate.set()
    assert background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True)
    assert len(flush_calls) == 1
    assert flush_calls[0]["task_id"] == wait_id
    assert flush_calls[0]["user_agent"] == "telegram-bot"
    assert any("✅ 任务 #" in m["text"] and "原挂起 2 项，剩余挂起 0 项" in m["text"] for m in client.sent)

    # 4. 授权用户点击「⚡ 立刻转存」失败分支：严格返回 ❌ 绝不伪绿
    handler.handle_update(
        {
            "callback_query": {
                "id": "cb-flush-fail",
                "data": task_quality_flush_cb(idle_id),
                "from": {"id": 999001},
                "message": {"chat": {"id": 999001}, "message_id": 11},
            }
        }
    )
    assert client.answers[-1]["callback_query_id"] == "cb-flush-fail"
    assert background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True)
    assert len(flush_calls) == 2
    assert any("❌ 任务 #" in m["text"] and "网盘账号已失效" in m["text"] for m in client.sent)


def test_task_notify_wait_deadline_tzdata_missing_fallback(monkeypatch) -> None:
    """[S3-F3] 缺失 tzdata 环境抛出 ZoneInfoNotFoundError 时安全回退 UTC+8，绝不吞掉通知。"""
    from app.services import drama_quality_policy

    def _raise_missing(_key: str) -> Any:
        raise ZoneInfoNotFoundError("No time zone found with key Asia/Shanghai")

    monkeypatch.setattr(drama_quality_policy, "ZoneInfo", _raise_missing)
    task = _make_task(task_id=77, taskname="缺时区容错剧")
    execution = SimpleNamespace(
        status="success",
        message="已挂起 1 项等待高画质",
        tree_summary="",
        _invalid_links=[],
        _quality_waiting_count=1,
        _quality_waiting_ep_keys=["S01E03"],
        _quality_upgraded_details=[],
        _quality_pending_deadlines={"S01E03": "2026-12-09T11:30:00Z"},
    )
    section, should_notify = build_task_section(task, execution)
    assert should_notify is True
    assert "预计 19:30 兜底转存" in section


def test_drama_saved_notification_appends_full_quality_sections_to_preview(isolated_sf, monkeypatch) -> None:
    """[S3-F2] drama_saved 富文本模板 file_list_preview 完整透出洗版升级与等待高画质明细（不被 260 截断）。"""
    from app.services import task_stream_runner

    captured: list[dict[str, Any]] = []

    def _fake_send_runtime_async(title: str, content: str, **kwargs: Any) -> bool:
        captured.append({"title": title, "content": content, **kwargs})
        return True

    monkeypatch.setattr(task_stream_runner, "send_runtime_async", _fake_send_runtime_async)

    task = SimpleNamespace(
        id=88,
        taskname="长文件列表洗版测试剧",
        tmdb_media_type="tv",
        account_name="115主号",
        savepath="/剧集/长文件列表洗版测试剧",
    )
    long_lines = "\n".join(
        f"root -> 长文件列表洗版测试剧.Season01.Episode{i:02d}.2160p.WEB-DL.H265.HDR.mkv"
        for i in range(1, 8)
    )
    execution = SimpleNamespace(
        status="success",
        saved_count=7,
        message="执行完成",
        tree_summary=long_lines,
        _invalid_links=[],
        _quality_waiting_count=1,
        _quality_waiting_ep_keys=["S01E08"],
        _quality_upgraded_details=[
            {
                "ep_key": "S01E05",
                "from_quality": "1080p",
                "to_quality": "4K",
                "old_deleted": True,
                "skip_delete_reason": "",
            }
        ],
        _quality_pending_deadlines={"S01E08": "2026-12-09T11:30:00Z"},
    )
    with isolated_sf() as db:
        task_stream_runner._send_drama_run_notification(db, task, execution)

    assert len(captured) == 1
    call = captured[0]
    assert call["event_key"] == "drama_saved"
    assert call["tg_reply_markup"]["inline_keyboard"][0][0]["callback_data"] == task_quality_flush_cb(88)
    preview = call["ctx"]["file_list_preview"]
    assert "✨ 画质洗版升级（1 项）：" in preview
    assert "S01E05 1080p → 4K" in preview
    assert "⏳ 等待高画质（1 项）：S01E08" in preview


def test_scheduled_summary_tg_reply_markup_single_and_multi_tasks() -> None:
    """[S3-F2] 定时追剧汇总通知：无挂起返回 None，单任务「⚡ 立刻转存」，多任务「⚡ 立刻转存《片名》」最多 5 行且按 task_id 去重。"""
    assert build_scheduled_quality_tg_reply_markup([]) is None

    single = build_scheduled_quality_tg_reply_markup([(10, "庆余年"), (10, "庆余年")])
    assert single is not None
    assert single["inline_keyboard"] == [[{"text": "⚡ 立刻转存", "callback_data": "tsk:qflush:10"}]]

    multi = build_scheduled_quality_tg_reply_markup(
        [
            (1, "繁花"),
            (2, "三体"),
            (3, "漫长的季节"),
            (4, "我的阿勒泰"),
            (5, "唐朝诡事录之西行"),
            (6, "第六部应被截断不超5行"),
        ]
    )
    assert multi is not None
    rows = multi["inline_keyboard"]
    assert len(rows) == 5
    assert rows[0][0]["text"] == "⚡ 立刻转存《繁花》"
    assert rows[0][0]["callback_data"] == "tsk:qflush:1"
    assert rows[4][0]["callback_data"] == "tsk:qflush:5"


def test_legacy_notify_telegram_attaches_reply_markup_when_provided(monkeypatch) -> None:
    from app.services.notifications import legacy_notify

    captured: dict[str, Any] = {}

    class _FakeResp:
        def json(self) -> dict[str, Any]:
            return {"ok": True, "result": {"message_id": 1}}

    def _fake_post(url: str, data: dict[str, Any], **_kwargs: Any) -> _FakeResp:
        captured["url"] = url
        captured["data"] = dict(data)
        return _FakeResp()

    monkeypatch.setattr(legacy_notify, "_check_outbound_url", lambda _u: None)
    monkeypatch.setattr(legacy_notify.requests, "post", _fake_post)
    orig = dict(legacy_notify.push_config)
    try:
        legacy_notify.push_config["TG_BOT_TOKEN"] = "123:tok"
        legacy_notify.push_config["TG_USER_ID"] = "999001"
        legacy_notify.push_config["TG_REPLY_MARKUP"] = {
            "inline_keyboard": [[{"text": "⚡ 立刻转存", "callback_data": "tsk:qflush:42"}]]
        }
        res = legacy_notify.telegram_bot("标题", "内容")
        assert res["ok"] is True
        assert "reply_markup" in captured["data"]
        parsed_markup = json.loads(captured["data"]["reply_markup"])
        assert parsed_markup["inline_keyboard"][0][0]["callback_data"] == "tsk:qflush:42"
    finally:
        legacy_notify.push_config.clear()
        legacy_notify.push_config.update(orig)

