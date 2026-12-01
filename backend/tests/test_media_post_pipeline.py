"""整理后处理链的编排测试：动作解析、执行顺序、异常隔离、通知正文。

重点验证「任何一步炸了都不能影响整理 run」这条契约：
- `parse_post_actions` 对「列不存在 / 空 / 非数组 / 未知动作」都要安全退化；
- `run_post_actions` 必须按配置顺序执行，且单步异常时后续步骤照跑。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.services.media_post import notify as notify_module
from app.services.media_post import pipeline
from app.services.media_post import refresh as refresh_module
from app.services.media_post import strm as strm_module
from app.services.media_post import nfo as nfo_module


def test_parse_post_actions_handles_missing_and_bad_values():
    # 列还不存在 / 为空
    assert pipeline.parse_post_actions(SimpleNamespace()) == []
    assert pipeline.parse_post_actions(None) == []
    assert pipeline.parse_post_actions(SimpleNamespace(post_actions_json=None)) == []
    assert pipeline.parse_post_actions(SimpleNamespace(post_actions_json="")) == []
    # 非法 JSON
    assert pipeline.parse_post_actions(SimpleNamespace(post_actions_json="{not json")) == []
    # 不是数组
    assert pipeline.parse_post_actions(SimpleNamespace(post_actions_json='"strm"')) == []


def test_parse_post_actions_dedupes_and_drops_unknown():
    task = SimpleNamespace(post_actions_json='["strm","nfo","strm","bogus","notify"]')
    assert pipeline.parse_post_actions(task) == ["strm", "nfo", "notify"]
    # 也接受 {"actions": [...]} 这种写法
    task2 = SimpleNamespace(post_actions_json=json.dumps({"actions": ["refresh"]}))
    assert pipeline.parse_post_actions(task2) == ["refresh"]
    # 已是 list 的（例如属性被 monkeypatch / 反序列化过）
    task3 = SimpleNamespace(post_actions_json=["nfo", "refresh"])
    assert pipeline.parse_post_actions(task3) == ["nfo", "refresh"]


def test_run_post_actions_no_config_returns_empty_dict(db_session):
    task = SimpleNamespace(name="t")
    log: list[str] = []
    assert pipeline.run_post_actions(db_session, task=task, run=None, items=[], log=log) == {}
    assert log == []


def test_run_post_actions_respects_order_and_isolates_errors(db_session, monkeypatch):
    calls: list[str] = []

    def fake_strm(db, log):
        calls.append("strm")
        log.append("strm done")
        return {"ok": True, "skipped": None, "mode": "auto", "files": 3}

    def fake_nfo(db, items, *, log, run=None, target_root=None, **kwargs):
        calls.append("nfo")
        raise RuntimeError("nfo 炸了")

    def fake_refresh(db, *, paths=None, trigger="post_process", log=None):
        calls.append("refresh")
        assert trigger == "post_process"
        return {"ok": True, "total": 1, "success": 1, "failed": 0, "targets": []}

    def fake_notify(db, *, task=None, run=None, items=None, post_summary=None, log=None):
        calls.append("notify")
        assert post_summary is not None and "strm" in post_summary
        return {"ok": True, "sent": 2, "title": "x", "skipped": None}

    monkeypatch.setattr(strm_module, "generate_strm", fake_strm)
    monkeypatch.setattr(nfo_module, "write_nfo_for_items", fake_nfo)
    monkeypatch.setattr(refresh_module, "refresh_all_enabled", fake_refresh)
    monkeypatch.setattr(notify_module, "notify_run", fake_notify)

    task = SimpleNamespace(name="任务A", post_actions_json='["strm","nfo","refresh","notify"]')
    log: list[str] = []
    result = pipeline.run_post_actions(db_session, task=task, run=None, items=[], log=log)

    # 顺序不变，且 nfo 失败没有拦住后面的 refresh / notify
    assert calls == ["strm", "nfo", "refresh", "notify"]
    assert result["strm"]["files"] == 3
    assert result["nfo"]["ok"] is False
    assert "nfo 炸了" in result["nfo"]["message"]
    assert result["refresh"]["success"] == 1
    assert result["notify"]["sent"] == 2
    assert result["ok"] is False
    assert any(item.startswith("nfo:") for item in result["errors"])
    # 每一步都留了一行摘要
    assert any("STRM" in line for line in log)
    assert any("NFO" in line for line in log)
    assert any("刷库" in line for line in log)
    assert any("通知" in line for line in log)


def test_run_post_actions_strm_step_failure_does_not_raise(db_session, monkeypatch):
    def boom(db, log):
        raise ValueError("strm 挂了")

    monkeypatch.setattr(strm_module, "generate_strm", boom)
    called: list[str] = []

    def fake_notify(db, *, task=None, run=None, items=None, post_summary=None, log=None):
        called.append("notify")
        return {"ok": True, "sent": 1}

    monkeypatch.setattr(notify_module, "notify_run", fake_notify)

    task = SimpleNamespace(name="任务B", post_actions_json='["strm","notify"]')
    result = pipeline.run_post_actions(db_session, task=task, run=None, items=[], log=[])
    assert called == ["notify"]
    assert result["strm"]["skipped"] == "error"
    assert result["ok"] is False


# ---------------------------------------------------------------- 通知


def test_build_message_includes_stats_and_post_summary():
    run = SimpleNamespace(
        mode="apply",
        status="success",
        message="完成",
        stats_json=json.dumps(
            {
                "scanned_files": 10,
                "new_files": 4,
                "planned": 4,
                "applied": 3,
                "skipped": 1,
                "failed": 0,
                "deduped": 2,
            }
        ),
    )
    task = SimpleNamespace(name="日韩整理")
    title, content = notify_module.build_message(
        task=task,
        run=run,
        post_summary={"strm": {"ok": True, "files": 2, "mode": "auto"}},
    )
    assert title == "【监控整理】日韩整理 完成"
    assert "扫描 10" in content
    assert "新增 4" in content
    assert "计划 4" in content
    assert "成功 3" in content
    assert "跳过 1" in content
    assert "淘汰 2" in content
    assert "STRM" in content


def test_build_message_skips_stats_lines_when_missing():
    run = SimpleNamespace(mode="plan", status="success", message=None, stats_json=None)
    title, content = notify_module.build_message(task=SimpleNamespace(name="X"), run=run)
    assert title == "【监控整理】X 完成"
    assert "扫描" not in content
    assert "统计：" not in content


def test_notify_run_calls_send_runtime(db_session, monkeypatch):
    captured: dict[str, object] = {}

    def fake_send_runtime(db, title, content, *, channels=None, **kwargs):
        captured["title"] = title
        captured["content"] = content
        return [{"channel": "bark", "ok": True}]

    monkeypatch.setattr(notify_module, "send_runtime", fake_send_runtime)
    run = SimpleNamespace(mode="apply", status="success", message=None, stats_json='{"applied": 2}')
    log: list[str] = []
    result = notify_module.notify_run(
        db_session, task=SimpleNamespace(name="任务C"), run=run, items=None, post_summary=None, log=log
    )
    assert result["ok"] is True
    assert result["sent"] == 1
    assert captured["title"] == "【监控整理】任务C 完成"
    assert "成功 2" in str(captured["content"])
    assert any("通知完成" in line for line in log)


def test_notify_run_swallows_send_runtime_exception(db_session, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("渠道全挂了")

    monkeypatch.setattr(notify_module, "send_runtime", boom)
    log: list[str] = []
    result = notify_module.notify_run(db_session, task=SimpleNamespace(name="任务D"), run=None, log=log)
    assert result["ok"] is False
    assert result["skipped"] == "error"
    assert any("通知失败" in line for line in log)


def test_real_steps_smoke_without_any_config(db_session, tmp_path, monkeypatch):
    """冒烟（只把 STRM 输出目录指到 tmp）：没有任何 STRM 配置 / 媒体库目标 / 通知渠道时四步都应「正常跳过」。"""
    monkeypatch.setattr(nfo_module, "load_strm_config_snapshot", lambda db: {"strm_root_dir": str(tmp_path / "strm")})
    task = SimpleNamespace(name="空任务", target_root="/媒体库", post_actions_json='["strm","nfo","refresh","notify"]')
    log: list[str] = []
    result = pipeline.run_post_actions(db_session, task=task, run=None, items=[], log=log)

    assert result["strm"]["skipped"] in ("strm_disabled", "no_prefix_url")
    assert result["nfo"]["ok"] is True and result["nfo"]["written"] == 0
    assert result["refresh"]["message"] == "no_enabled_target"
    assert result["notify"]["sent"] == 0 and result["notify"]["skipped"] == "no_channel"
    assert result["ok"] is True
    assert len(log) >= 4
