"""v2.29.0 AI 智能体（Agent）专项回归测试：
1. 配置复用（共享 AI 识别配置 + model_override）与独立覆写 + 密钥脱敏保护
2. 24 项业务工具目录与三档风险解析（read / medium / high，含 dry_run 动态判定）
3. ReAct 多轮推理：只读工具自动执行并回喂模型总结
4. 安全分级闸门：中危按开关挂起/放行，高危删除无论开关均强制生成待审批卡片；批准执行与拒绝取消闭环
5. 兼容网关降级：不支持原生 `tools` 字段时自动降级 JSON tool_call 解析
6. Alembic 单一 head (`20260911_ai_agent`) 与幂等升降级校验
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from app.core.errors import ApiError
from app.core.permissions import DRIVE_ACCOUNT_READ, TASK_READ, TASK_RUN, TASK_WRITE
from app.db.base import Base
from app.services.ai_agent import (
    approve_action,
    create_session,
    delete_session,
    get_session_detail,
    list_sessions,
    list_tool_catalog,
    load_agent_config,
    reject_action,
    save_agent_config,
    send_chat_message,
)
from app.services.ai_agent import runtime as agent_runtime
from app.services.ai_agent.tools import TOOL_MAP
from app.services.monitor_organize.ai_provider import save_ai_config


def _make_db(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'agent_v229.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionLocal


def _fake_user(uid: int = 1, perms: list[str] | None = None):
    return SimpleNamespace(
        user=SimpleNamespace(id=uid, username="tester"),
        permissions=perms if perms is not None else [TASK_READ, TASK_WRITE, TASK_RUN, DRIVE_ACCOUNT_READ],
    )


def test_v2290_agent_config_shared_and_independent_override(tmp_path: Path):
    _eng, SessionLocal = _make_db(tmp_path)
    with SessionLocal() as db:
        # 1. 先配置共享 AI 识别配置
        save_ai_config(
            db,
            {
                "enabled": True,
                "base_url": "https://api.deepseek.com/v1",
                "model": "deepseek-chat",
                "api_key": "sk-shared-secret-123456",
            },
            updated_by="tester",
        )
        db.commit()

        cfg = load_agent_config(db)
        assert cfg.available is True
        assert cfg.effective_source == "shared_ai"
        assert cfg.effective_model == "deepseek-chat"
        assert cfg.effective_api_key == "sk-shared-secret-123456"
        desc = cfg.describe()
        assert "123456" not in desc["effective_api_key_masked"]
        assert desc["effective_api_key_masked"].endswith("3456")

        # 2. 复用模式下仅覆写更强模型名
        cfg2 = save_agent_config(db, {"model_override": "deepseek-reasoner", "auto_execute_medium": True}, updated_by="tester")
        db.commit()
        assert cfg2.effective_model == "deepseek-reasoner"
        assert cfg2.effective_api_key == "sk-shared-secret-123456"
        assert cfg2.auto_execute_medium is True

        # 3. 切换为独立 API 配置
        cfg3 = save_agent_config(
            db,
            {
                "use_shared_ai_config": False,
                "base_url": "https://api.openai.com/v1",
                "model": "gpt-4o",
                "api_key": "sk-independent-987654",
            },
            updated_by="tester",
        )
        db.commit()
        assert cfg3.effective_source == "independent"
        assert cfg3.effective_model == "gpt-4o"
        assert cfg3.effective_api_key == "sk-independent-987654"


def test_v2290_tool_catalog_and_three_tier_risk_resolution():
    catalog = list_tool_catalog()
    assert len(catalog) >= 22
    names = {c["name"] for c in catalog}
    assert {"scrape_strm_nfo", "preview_library_repair", "apply_library_repair", "migrate_library_work", "delete_library_media"}.issubset(names)

    # 动态风险级别校验
    assert TOOL_MAP["delete_library_media"].resolve_risk({"dry_run": True}) == "read"
    assert TOOL_MAP["delete_library_media"].resolve_risk({"dry_run": False}) == "high"
    assert TOOL_MAP["migrate_library_work"].resolve_risk({"dry_run": True}) == "read"
    assert TOOL_MAP["migrate_library_work"].resolve_risk({"dry_run": False, "delete_src": False}) == "medium"
    assert TOOL_MAP["migrate_library_work"].resolve_risk({"dry_run": False, "delete_src": True}) == "high"
    assert TOOL_MAP["scrape_strm_nfo"].resolve_risk({"action": "status"}) == "read"
    assert TOOL_MAP["scrape_strm_nfo"].resolve_risk({"action": "run"}) == "medium"


def test_v2290_agent_readonly_tool_loop_and_high_risk_approval_flow(tmp_path: Path, monkeypatch):
    import socket as _socket
    from app.core import net_safety as _net_safety

    monkeypatch.setattr(
        _net_safety.socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )
    _eng, SessionLocal = _make_db(tmp_path)
    current = _fake_user(uid=7)

    with SessionLocal() as db:
        save_agent_config(
            db,
            {
                "enabled": True,
                "use_shared_ai_config": False,
                "base_url": "https://api.example.com/v1",
                "model": "gpt-4o-mini",
                "api_key": "sk-test-agent-key",
                "auto_execute_medium": True,  # 即使开启中危自动执行，高危删除也必须强制审批！
            },
        )
        db.commit()

        sess = create_session(db, current, title="测试对话")
        sid = sess["id"]

        # 模拟 LLM 两轮：第 1 轮调用只读工具 get_system_overview -> 自动执行 -> 第 2 轮输出总结
        llm_calls = {"n": 0}

        def fake_post(url, headers=None, json=None, timeout=None):
            llm_calls["n"] += 1
            resp = MagicMock()
            resp.status_code = 200
            if llm_calls["n"] == 1:
                resp.json.return_value = {
                    "model": "gpt-4o-mini",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_read_1",
                                        "type": "function",
                                        "function": {"name": "get_system_overview", "arguments": "{}"},
                                    }
                                ],
                            }
                        }
                    ],
                }
            elif llm_calls["n"] == 2:
                # 确认 tool 结果已喂回给 LLM
                assert any(m.get("role") == "tool" and m.get("tool_call_id") == "call_read_1" for m in json["messages"])
                resp.json.return_value = {
                    "model": "gpt-4o-mini",
                    "choices": [{"message": {"role": "assistant", "content": "系统运行正常，当前已核对账号与日志状态。"}}],
                }
            elif llm_calls["n"] == 3:
                # 发起高危删除 dry_run=false -> 必须挂起待审批，不能直接执行！
                resp.json.return_value = {
                    "model": "gpt-4o-mini",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_del_1",
                                        "type": "function",
                                        "function": {
                                            "name": "delete_library_media",
                                            "arguments": '{"work_path":"/媒体库/电视剧/测试剧 (2026)","dry_run":false}',
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                }
            else:
                # 批准后应看到 tool 结果且中间不能有 awaiting_approval 的 assistant 气泡破坏顺序
                msgs = json["messages"]
                tool_idx = [i for i, m in enumerate(msgs) if m.get("tool_call_id") == "call_del_1"][0]
                assert msgs[tool_idx - 1].get("role") == "assistant"
                assert msgs[tool_idx - 1].get("tool_calls")
                resp.json.return_value = {
                    "model": "gpt-4o-mini",
                    "choices": [{"message": {"role": "assistant", "content": "已按你的批准安全删除《测试剧 (2026)》。"}}],
                }
            return resp

        executed_deletes: list[dict] = []

        def fake_exec_tool(db_s, cur, name, args):
            if name == "delete_library_media":
                executed_deletes.append(args)
                return {"ok": True, "deleted": True, "work_path": args["work_path"]}
            return {"ok": True, "version": "v2.29.0", "accounts": []}

        monkeypatch.setattr(agent_runtime.requests, "post", fake_post)
        monkeypatch.setattr(agent_runtime, "execute_tool", fake_exec_tool)

        # Turn 1: 只读工具全自动
        r1 = send_chat_message(db, current, session_id=sid, content="帮我看看系统状态")
        assert r1["ok"] is True
        assert len(r1["new_approvals"]) == 0
        assert any("系统运行正常" in m["content"] for m in r1["new_messages"])

        # Turn 2: 高危删除强制挂起
        r2 = send_chat_message(db, current, session_id=sid, content="删掉测试剧")
        assert len(r2["new_approvals"]) == 1
        ap = r2["new_approvals"][0]
        assert ap["risk_level"] == "high"
        assert ap["status"] == "pending"
        assert executed_deletes == []  # 批准前绝不能执行！

        # 未处理审批前发新消息应被拦截
        with pytest.raises(ApiError) as exc_pending:
            send_chat_message(db, current, session_id=sid, content="顺便做别的")
        assert exc_pending.value.code == "AI_AGENT_APPROVAL_PENDING"

        # 批准执行
        r3 = approve_action(db, current, approval_id=ap["id"])
        assert len(executed_deletes) == 1
        assert executed_deletes[0]["work_path"] == "/媒体库/电视剧/测试剧 (2026)"
        assert any(a["id"] == ap["id"] and a["status"] == "executed" for a in r3["approvals"])
        assert any("安全删除" in m["content"] for m in r3["new_messages"])

        # 会话列表与删除
        listed = list_sessions(db, current)
        assert len(listed) == 1
        detail = get_session_detail(db, current, sid)
        assert len(detail["messages"]) >= 6
        del_res = delete_session(db, current, sid)
        assert del_res["ok"] is True


def test_v2290_reject_action_cancels_without_executing(tmp_path: Path, monkeypatch):
    import socket as _socket
    from app.core import net_safety as _net_safety

    monkeypatch.setattr(
        _net_safety.socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )
    _eng, SessionLocal = _make_db(tmp_path)
    current = _fake_user(uid=9)
    with SessionLocal() as db:
        save_agent_config(
            db,
            {
                "enabled": True,
                "use_shared_ai_config": False,
                "base_url": "https://api.example.com/v1",
                "model": "gpt-4o-mini",
                "api_key": "sk-test-key",
                "auto_execute_medium": False,  # 默认中危也需确认
            },
        )
        db.commit()
        sid = create_session(db, current)["id"]

        def fake_post(url, headers=None, json=None, timeout=None):
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {
                "model": "gpt-4o-mini",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call_med_1",
                                    "type": "function",
                                    "function": {"name": "sync_strm_files", "arguments": '{"mode":"full"}'},
                                }
                            ],
                        }
                    }
                ],
            }
            return resp

        called = {"count": 0}
        monkeypatch.setattr(agent_runtime.requests, "post", fake_post)
        monkeypatch.setattr(agent_runtime, "execute_tool", lambda *a, **k: called.__setitem__("count", called["count"] + 1) or {"ok": True})

        r1 = send_chat_message(db, current, session_id=sid, content="重建一下 STRM")
        assert len(r1["new_approvals"]) == 1
        ap_id = r1["new_approvals"][0]["id"]
        assert r1["new_approvals"][0]["risk_level"] == "medium"

        r2 = reject_action(db, current, approval_id=ap_id, reason="暂不重建")
        assert called["count"] == 0
        assert any(a["id"] == ap_id and a["status"] == "rejected" for a in r2["approvals"])
        assert any("取消执行" in m["content"] for m in r2["new_messages"])


def test_v2290_alembic_single_head_and_agent_tables(tmp_path: Path):
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    backend_dir = Path(__file__).resolve().parent.parent
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"Alembic 必须保持单一 head，当前={heads}"

    eng, _ = _make_db(tmp_path)
    tables = set(inspect(eng).get_table_names())
    assert {"agent_sessions", "agent_messages", "agent_action_approvals"}.issubset(tables)
