"""v2.41.3 针对性回归测试：
1. P0 SQLite 写锁根治：监控整理慢速网盘循环期间独立线程并发写库不撞锁；
2. 网盘账号独立配置 default_transfer_dir / default_library_root 与手动整理选项解耦；
3. AI 助手多模态图片白名单校验、三协议（Chat/Responses/Anthropic）转换与历史轮次防膨胀。
"""

from __future__ import annotations

import base64
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.errors import ApiError
from app.db.base import Base
from app.models.audit_log import AuditLog
from app.models.drive_account import DriveAccount
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services import audit, drive_accounts, manual_organize_ops
from app.services.ai_agent import runtime as agent_runtime
from app.services.monitor_organize import ai_provider, runner as mo_runner


# 1x1 transparent PNG
_MINI_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
_MINI_PNG_URI = f"data:image/png;base64,{_MINI_PNG_B64}"


def test_monitor_organize_does_not_hold_sqlite_write_lock_during_cloud_io(tmp_path, fake_adapter):
    """P0: 复现线上夸克追更 68 集期间 /auth/login 报 503 DB_BUSY。
    确认 runner.run_task(mode='apply') 在网盘 I/O 期间不持有 SQLite 写锁，另一连接可即时写入。
    """
    db_file = tmp_path / "lock_check.db"
    engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 0.2},
    )
    Base.metadata.create_all(bind=engine)
    SessionMaker = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    fake_adapter.add_file("/转存目录/TV/怪奇物语.S01E01.mkv")
    fake_adapter.add_file("/转存目录/TV/怪奇物语.S01E02.mkv")

    with SessionMaker() as seed_db:
        src = MonitorSource(
            name="quark-src",
            source_type="account",
            account_name="quark-main",
            dir_path="/转存目录",
            recursive=True,
            enabled=True,
        )
        seed_db.add(src)
        seed_db.flush()
        task = MonitorOrganizeTask(
            name="quark-org",
            source_id=src.id,
            target_root="/媒体库",
            mode="apply",
            action_type="move",
            conflict_policy="skip",
            use_tmdb=False,
            ai_enabled=False,
            enabled=True,
        )
        seed_db.add(task)
        seed_db.commit()
        task_id = int(task.id)

    entered_cloud_io = threading.Event()
    concurrent_write_ok = threading.Event()
    concurrent_errors: list[Exception] = []

    orig_move = fake_adapter.move_files

    def _slow_move(fids, to_pdir_fid):
        entered_cloud_io.set()
        # 模拟慢速网盘 HTTP 请求 + 防风控停顿
        time.sleep(0.25)
        return orig_move(fids, to_pdir_fid)

    fake_adapter.move_files = _slow_move

    def _concurrent_writer():
        assert entered_cloud_io.wait(timeout=5.0), "未进入云盘 I/O 阶段"
        try:
            with SessionMaker() as other_db:
                audit.write_audit_log(
                    other_db,
                    actor_user_id=None,
                    action="auth.login",
                    ip="127.0.0.1",
                    success=True,
                )
                other_db.commit()
            concurrent_write_ok.set()
        except Exception as exc:
            concurrent_errors.append(exc)

    writer_thread = threading.Thread(target=_concurrent_writer, daemon=True)
    writer_thread.start()

    with SessionMaker() as run_db:
        task_obj = run_db.get(MonitorOrganizeTask, task_id)
        run = mo_runner.run_task(
            run_db,
            task_obj,
            mode="apply",
            adapter=fake_adapter,
            skip_post_actions=True,
        )
        assert run.status in ("success", "partial")

    writer_thread.join(timeout=5.0)
    engine.dispose()
    assert not concurrent_errors, f"并发写库撞锁：{concurrent_errors}"
    assert concurrent_write_ok.is_set(), "并发写库线程未成功提交"


def test_drive_account_default_dirs_and_manual_organize_options(db_session):
    """账号独立默认转存/媒体库目录：零监控依赖直接进入手动整理预设、不打码、拒绝 Windows 盘符。"""
    acc = drive_accounts.create_drive_account(
        db_session,
        name="夸克测试号",
        drive_type="quark",
        config={
            "cookie": "test_cookie_val=123",
            "default_transfer_dir": "转存目录/",
            "default_library_root": "/媒体库/",
        },
        enabled=True,
    )
    db_session.commit()

    serialized = drive_accounts.serialize_drive_account(acc)
    assert serialized["config"]["default_transfer_dir"] == "/转存目录"
    assert serialized["config"]["default_library_root"] == "/媒体库"

    # 不建任何监控任务，手动整理选项也必须包含该账号自身的默认目录预设
    opts = manual_organize_ops.get_manual_organize_options(db_session)
    cloud_presets = [p for p in opts["target_presets"] if p["account_id"] == acc.id]
    sources = {p["source"]: p["path"] for p in cloud_presets}
    assert sources.get("account_library") == "/媒体库"
    assert sources.get("account_transfer") == "/转存目录"

    # v2.45.5 起当 lsdir_cache_path 未显式填写时自动从 default_transfer_dir 推导缓存根；
    # 当已显式配置 lsdir_cache_path 时，修改默认业务目录不应触发 lsdir_cache 签名变化
    from app.api.routes.drive_accounts import _drive_account_cache_signature, _should_rebuild_lsdir_cache

    drive_accounts.update_drive_account(
        db_session,
        acc.id,
        config={
            "cookie": "test_cookie_val=123",
            "lsdir_cache_path": "/媒体库",
            "default_transfer_dir": "/转存目录",
            "default_library_root": "/媒体库",
        },
    )
    db_session.commit()
    sig_before = _drive_account_cache_signature(acc)
    drive_accounts.update_drive_account(
        db_session,
        acc.id,
        config={
            "cookie": "test_cookie_val=123",
            "lsdir_cache_path": "/媒体库",
            "default_transfer_dir": "/新转存",
            "default_library_root": "/影视",
        },
    )
    db_session.commit()
    sig_after = _drive_account_cache_signature(acc)
    assert not _should_rebuild_lsdir_cache(sig_before, sig_after)

    # 拒绝 Windows 本地盘符
    with pytest.raises(ApiError) as exc_info:
        drive_accounts.update_drive_account(
            db_session,
            acc.id,
            config={"default_library_root": "C:\\Users\\media"},
        )
    assert exc_info.value.http_status == 400


def test_agent_multimodal_validation_and_protocol_conversion():
    """AI 助手图片白名单校验与 OpenAI Responses / Anthropic Messages 多模态协议转换。"""
    # 合法 PNG 与 jpg 归一化
    jpg_uri = f"data:image/jpg;base64,{_MINI_PNG_B64}"
    cleaned = agent_runtime.validate_chat_images([_MINI_PNG_URI, jpg_uri])
    assert len(cleaned) == 2
    assert cleaned[1].startswith("data:image/jpeg;base64,")

    # 非法 MIME（SVG）拒绝
    with pytest.raises(ApiError):
        agent_runtime.validate_chat_images(["data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="])

    # 超出 3 张拒绝
    with pytest.raises(ApiError):
        agent_runtime.validate_chat_images([_MINI_PNG_URI] * 4)

    # 超出 4MB 拒绝
    oversized = "data:image/png;base64," + base64.b64encode(b"a" * (4 * 1024 * 1024 + 10)).decode("ascii")
    with pytest.raises(ApiError):
        agent_runtime.validate_chat_images([oversized])

    # 三协议转换校验
    sample_msgs = [
        {"role": "system", "content": "sys"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看看这张报错截图"},
                {"type": "image_url", "image_url": {"url": _MINI_PNG_URI}},
            ],
        },
    ]

    # 1) OpenAI Responses API
    instructions, resp_items = ai_provider._messages_to_responses_input(sample_msgs)
    assert instructions == "sys"
    assert len(resp_items) == 1
    assert resp_items[0]["content"][0] == {"type": "input_text", "text": "看看这张报错截图"}
    assert resp_items[0]["content"][1] == {"type": "input_image", "image_url": _MINI_PNG_URI}

    # 2) Anthropic Messages API
    anth = ai_provider._messages_to_anthropic_payload(
        sample_msgs,
        model="claude-sonnet-4",
        max_tokens=512,
        temperature=0.2,
        tools=None,
    )
    blocks = anth["messages"][0]["content"]
    assert blocks[0] == {"type": "text", "text": "看看这张报错截图"}
    assert blocks[1]["type"] == "image"
    assert blocks[1]["source"]["type"] == "base64"
    assert blocks[1]["source"]["media_type"] == "image/png"
    assert blocks[1]["source"]["data"] == _MINI_PNG_B64


def test_agent_history_does_not_resend_old_image_base64(db_session, monkeypatch):
    """历史带图轮次不应重复发送旧 base64 给大模型，仅保留占位计数文本。"""
    fake_user = SimpleNamespace(user=SimpleNamespace(id=1, username="admin"), permissions=["task:read"])
    sess = agent_runtime.create_session(db_session, fake_user, title="新对话")

    captured_calls: list[list[dict]] = []

    def _fake_llm(cfg, *, messages, tools_schema, session_id=None, model_override=None, has_images=False):
        captured_calls.append(messages)
        return "已分析完成", [], {"model": model_override or "gpt-4o", "latency_ms": 10}, False

    fake_cfg = SimpleNamespace(
        enabled=True,
        available=True,
        use_shared_ai_config=True,
        effective_source="shared_ai",
        effective_base_url="https://example.com/v1",
        effective_model="gpt-4o-mini",
        effective_api_key="sk-test",
        timeout=30.0,
        temperature=0.2,
        max_tool_steps=4,
        auto_execute_medium=False,
        system_prompt_extra="",
    )
    monkeypatch.setattr(agent_runtime, "load_agent_config", lambda db: fake_cfg)
    monkeypatch.setattr(agent_runtime, "_call_llm_completion", _fake_llm)

    # 第一轮：只传图片不打字
    r1 = agent_runtime.send_chat_message(db_session, fake_user, session_id=sess["id"], content="", images=[_MINI_PNG_URI])
    assert r1["ok"] is True
    # 第一轮发送的 user message 必须包含 image_url
    user_m1 = [m for m in captured_calls[0] if m["role"] == "user"][-1]
    assert isinstance(user_m1["content"], list)
    assert any(p.get("type") == "image_url" for p in user_m1["content"])

    # 第二轮：纯文字追问，不应再次携带第一轮图片 base64
    r2 = agent_runtime.send_chat_message(db_session, fake_user, session_id=sess["id"], content="还有什么建议？")
    assert r2["ok"] is True
    user_msgs_t2 = [m for m in captured_calls[1] if m["role"] == "user"]
    assert isinstance(user_msgs_t2[0]["content"], str)
    assert "附带了 1 张历史图片" in user_msgs_t2[0]["content"]
    assert _MINI_PNG_B64 not in user_msgs_t2[0]["content"]
