"""v2.39.0 审计修复回归测试：
1. 非 OpenCode 供应商（如 DeepSeek / OpenAI）传 session_id 时不注入 x-opencode-session / x-opencode-client 或伪装 UA；
2. 自建中转域名在 /responses 端点返回 400 MissingSessionID 时被动自愈补头重试；
3. Anthropic /messages 转换合并同一轮并行 tool_calls 的多个 tool_result 进同一条 user 消息，且不输出空 text 块；
4. test_agent_connection() 对 anthropic_messages 正确输出适配提示；
5. 全仓 F821 扫描 0 命中。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from app.services.ai_agent import config as agent_config
from app.services.monitor_organize import ai_provider


class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


def test_non_opencode_provider_does_not_receive_opencode_headers():
    """DeepSeek / OpenAI 等普通供应商即使传入 session_id 也绝不注入 x-opencode-* 请求头或伪装 UA。"""
    captured_headers: list[dict] = []

    def _fake_post(url, *, headers=None, json=None, timeout=None, allow_redirects=False):
        captured_headers.append(dict(headers or {}))
        return _FakeResp(
            200,
            {"model": "deepseek-chat", "choices": [{"message": {"role": "assistant", "content": "OK"}}]},
        )

    body, err, meta = ai_provider.post_openai_compatible(
        base_url="https://api.deepseek.com/v1",
        api_key="sk-test-deepseek",
        model="deepseek-chat",
        messages=[{"role": "user", "content": "hi"}],
        session_id="cloudautostrm-agent-8",
        post_fn=_fake_post,
    )
    assert body is not None and err == ""
    assert len(captured_headers) == 1
    h_lower = {k.lower(): v for k, v in captured_headers[0].items()}
    assert "x-opencode-session" not in h_lower
    assert "x-opencode-client" not in h_lower
    assert "user-agent" not in h_lower


def test_responses_endpoint_auto_heals_missing_session_id(monkeypatch):
    """自建中转域名在 /responses 返回 400 MissingSessionID 时自动补 x-opencode-session 并重试成功。"""
    import socket as _socket
    from app.core import net_safety as _net_safety

    monkeypatch.setattr(
        _net_safety.socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )
    calls: list[tuple[str, dict]] = []

    def _fake_post(url, *, headers=None, json=None, timeout=None, allow_redirects=False):
        h = {k.lower(): v for k, v in (headers or {}).items()}
        calls.append((url, h))
        if url.endswith("/chat/completions"):
            return _FakeResp(400, {"error": {"message": "please use /responses endpoint"}})
        if url.endswith("/responses") and "x-opencode-session" not in h:
            return _FakeResp(400, {"error": {"code": "MissingSessionID", "message": "missing x-opencode-session"}})
        return _FakeResp(200, {"model": "gpt-5", "output_text": "OK"})

    body, err, meta = ai_provider.post_openai_compatible(
        base_url="https://relay.example.com/v1",
        api_key="sk-relay",
        model="gpt-5",
        messages=[{"role": "user", "content": "hi"}],
        session_id="cloudautostrm-agent-9",
        post_fn=_fake_post,
    )
    assert body is not None and err == ""
    assert meta["api_mode"] == "responses"
    assert "opencode_session_header" in meta["adapted"]
    # 首次调用不带 opencode 头，自愈重试后带上了
    assert "x-opencode-session" not in calls[0][1]
    assert calls[-1][0].endswith("/responses")
    assert calls[-1][1].get("x-opencode-session") == "cloudautostrm-agent-9"


def test_anthropic_messages_merges_parallel_tool_results_and_drops_empty_assistant():
    """并行 tool_calls 的多个 role=tool 必须合并为单条 user 消息，且空 assistant 不得塞入空 text 块。"""
    msgs = [
        {"role": "system", "content": "You are helper"},
        {"role": "user", "content": "check both"},
        {"role": "assistant", "content": ""},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "tool_a", "arguments": '{"x":1}'}},
                {"id": "call_2", "type": "function", "function": {"name": "tool_b", "arguments": '{"y":2}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
        {"role": "tool", "tool_call_id": "call_2", "content": '{"ok": true, "n": 2}'},
    ]
    payload = ai_provider._messages_to_anthropic_payload(
        msgs,
        model="claude-sonnet-4",
        max_tokens=512,
        temperature=None,
        tools=None,
    )
    out = payload["messages"]
    # 1) 不应存在连续两条同 role 消息
    for i in range(1, len(out)):
        assert out[i]["role"] != out[i - 1]["role"], f"adjacent same role at {i}: {out}"
    # 2) 不应存在空 text 块
    for m in out:
        if isinstance(m["content"], list):
            for blk in m["content"]:
                if blk.get("type") == "text":
                    assert str(blk.get("text") or "").strip() != ""
    # 3) 最后一条 user 消息合并了 2 个 tool_result
    assert out[-1]["role"] == "user"
    assert isinstance(out[-1]["content"], list) and len(out[-1]["content"]) == 2
    assert [b["tool_use_id"] for b in out[-1]["content"]] == ["call_1", "call_2"]


def test_agent_connection_reports_anthropic_messages_mode(db_session, monkeypatch):
    """test_agent_connection() 对 anthropic_messages 正确提示已自动适配 Anthropic /messages 接口。"""
    monkeypatch.setattr(
        agent_config,
        "post_openai_compatible",
        lambda **kw: (
            {"model": "MiniMax-M2.5", "choices": [{"message": {"role": "assistant", "content": "OK"}}]},
            "",
            {"api_mode": "anthropic_messages", "status_code": 200, "adapted": ["anthropic_messages_api"]},
        ),
    )
    res = agent_config.test_agent_connection(
        db_session,
        override={
            "use_shared_ai_config": False,
            "base_url": "https://opencode.ai/zen/go/v1",
            "model": "minimax-m2.5",
            "api_key": "sk-test",
        },
    )
    assert res["ok"] is True
    assert "Anthropic /messages" in res["message"]


def test_static_f821_zero_findings():
    """F821 全仓静态扫描必须 0 命中。"""
    import importlib.util

    script_path = Path(__file__).resolve().parents[1] / "scripts" / "check_static_f823.py"
    spec = importlib.util.spec_from_file_location("check_static_f823", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    app_dir = Path(__file__).resolve().parents[1] / "app"
    assert mod.find_undefined_names(app_dir) == []
