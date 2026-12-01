"""STRM 后处理测试：成功、跳过原因、异常兜底。"""

from __future__ import annotations

import pytest

from app.services.media_post import strm as strm_module


def test_generate_strm_success(db_session, monkeypatch):
    monkeypatch.setattr(
        strm_module,
        "maybe_auto_generate_dl302_strm",
        lambda db, *, source: {"ok": True, "mode": "auto", "generated_files": 7, "message": "ok"},
    )
    log: list[str] = []
    result = strm_module.generate_strm(db_session, log)
    assert result["ok"] is True
    assert result["skipped"] is None
    assert result["mode"] == "auto"
    assert result["files"] == 7
    assert any("STRM 生成完成" in line for line in log)


@pytest.mark.parametrize(
    "config,expected",
    [
        ({"strm_enabled": False, "strm_prefix_url": "http://x"}, "strm_disabled"),
        ({"strm_enabled": True, "strm_prefix_url": ""}, "no_prefix_url"),
    ],
)
def test_generate_strm_skip_reasons(db_session, monkeypatch, config, expected):
    monkeypatch.setattr(strm_module, "maybe_auto_generate_dl302_strm", lambda db, *, source: None)
    monkeypatch.setattr(strm_module, "load_strm_config_snapshot", lambda db: dict(config, strm_mode="auto"))
    log: list[str] = []
    result = strm_module.generate_strm(db_session, log)
    assert result["ok"] is False
    assert result["skipped"] == expected
    assert result["files"] == 0
    assert any(expected in line for line in log)


def test_generate_strm_swallows_exception(db_session, monkeypatch):
    def boom(db, *, source):
        raise RuntimeError("网盘 500")

    monkeypatch.setattr(strm_module, "maybe_auto_generate_dl302_strm", boom)
    log: list[str] = []
    result = strm_module.generate_strm(db_session, log)
    assert result["ok"] is False
    assert result["skipped"] == "error"
    assert "网盘 500" in result["message"]
    assert any("STRM 生成异常" in line for line in log)


def test_generate_strm_without_dl302_setting_reports_disabled(db_session):
    """不 mock：库里没有 dl302 设置时应当安静跳过（不发任何网络请求）。"""
    log: list[str] = []
    result = strm_module.generate_strm(db_session, log)
    assert result["ok"] is False
    assert result["skipped"] in ("strm_disabled", "no_prefix_url")
    assert result["files"] == 0
