"""回归测试：聚影 X-App-Id 清空持久化 / 站点定时签到 401 自动暂停与指数退避 / 企微与飞书 Webhook 裸 Key 兼容。"""

from __future__ import annotations

import json
from types import SimpleNamespace

from app.services import resource_search as rs
from app.services.notifications import legacy_notify


def test_juying_clear_app_id_with_empty_string_and_null(db_session):
    rs.update_source(
        db_session,
        "juying",
        {
            "enabled": True,
            "token": "personal-api-key-001",
            "username": "EYnE5myfhT2Btzor38Es7ryKnz6B54-QXa5abCO",
        },
    )
    db_session.commit()

    sources = {s["key"]: s for s in rs.list_sources(db_session)}
    assert sources["juying"]["username"] == "EYnE5myfhT2Btzor38Es7ryKnz6B54-QXa5abCO"
    assert sources["juying"]["token_configured"] is True
    _row, _cfg, _server, headers, is_dev = rs._juying_auth_context(db_session)
    assert is_dev is True
    assert headers["X-App-Id"] == "EYnE5myfhT2Btzor38Es7ryKnz6B54-QXa5abCO"
    assert headers["X-App-Key"] == "personal-api-key-001"

    # 1) 传空字符串清空 X-App-Id（新版前端行为）
    rs.update_source(db_session, "juying", {"username": ""})
    db_session.commit()

    sources = {s["key"]: s for s in rs.list_sources(db_session)}
    assert sources["juying"]["username"] is None
    assert sources["juying"]["token_configured"] is True
    _row, _cfg, _server, headers, is_dev = rs._juying_auth_context(db_session)
    assert is_dev is False
    assert "X-App-Id" not in headers
    assert headers["X-API-Key"] == "personal-api-key-001"

    # 2) 再写入后传 None 清空 X-App-Id（兼容旧前端/API 显式 null）
    rs.update_source(db_session, "juying", {"username": "legacy-app-id"})
    db_session.commit()
    rs.update_source(db_session, "juying", {"username": None})
    db_session.commit()

    sources = {s["key"]: s for s in rs.list_sources(db_session)}
    assert sources["juying"]["username"] is None


def test_juying_checkin_401_pauses_scheduler_and_resumes_after_fix(db_session, monkeypatch):
    rs.update_source(
        db_session,
        "juying",
        {
            "enabled": True,
            "checkin_enabled": True,
            "token": "personal-api-key-002",
            "username": "accidental-app-id",
        },
    )
    db_session.commit()

    calls: list[dict] = []

    def _fake_post_401(url, headers=None, **kwargs):
        calls.append({"url": url, "headers": dict(headers or {})})
        return SimpleNamespace(
            status_code=401,
            text='{"message":"invalid credentials"}',
            json=lambda: {"message": "invalid credentials"},
        )

    monkeypatch.setattr(rs.requests, "post", _fake_post_401)
    monkeypatch.setattr("app.services.hdhive.run_due_hdhive_checkins", lambda _db: {"skipped": True})

    # 第 1 次定时签到：命中 401，开发者模式应提示清空 X-App-Id，并标记自动暂停
    first = rs.run_due_site_checkins(db_session)
    assert first["juying"]["ok"] is False
    assert "X-App-Id" in first["juying"]["message"]
    assert len(calls) == 1

    # 第 2 次定时签到：应直接跳过，不再发上游请求（杜绝重试风暴）
    second = rs.run_due_site_checkins(db_session)
    assert second["juying"]["skipped"] is True
    assert second["juying"]["reason"] == "auth_paused_wait_credential_update"
    assert len(calls) == 1

    # 清空 X-App-Id 保存后，自动解除暂停并切回个人 API Key 路径成功签到
    rs.update_source(db_session, "juying", {"username": ""})
    db_session.commit()

    def _fake_post_ok(url, headers=None, **kwargs):
        calls.append({"url": url, "headers": dict(headers or {})})
        return SimpleNamespace(
            status_code=200,
            text='{"status":"success","checked_today":true,"points_awarded":5}',
            json=lambda: {"status": "success", "checked_today": True, "points_awarded": 5},
        )

    monkeypatch.setattr(rs.requests, "post", _fake_post_ok)
    third = rs.run_due_site_checkins(db_session)
    assert third["juying"]["ok"] is True
    assert len(calls) == 2
    assert calls[1]["url"].endswith("/api/key/v1/checkin/do/")
    assert calls[1]["headers"].get("X-API-Key") == "personal-api-key-002"


def test_juying_checkin_5xx_sets_exponential_backoff(db_session, monkeypatch):
    rs.update_source(
        db_session,
        "juying",
        {"enabled": True, "checkin_enabled": True, "token": "valid-key-5xx", "username": ""},
    )
    db_session.commit()

    calls = 0

    def _fake_post_502(url, headers=None, **kwargs):
        nonlocal calls
        calls += 1
        return SimpleNamespace(status_code=502, text="", json=lambda: {})

    monkeypatch.setattr(rs.requests, "post", _fake_post_502)
    monkeypatch.setattr("app.services.hdhive.run_due_hdhive_checkins", lambda _db: {"skipped": True})

    res1 = rs.run_due_site_checkins(db_session)
    assert res1["juying"]["ok"] is False
    assert calls == 1

    res2 = rs.run_due_site_checkins(db_session)
    assert res2["juying"]["skipped"] is True
    assert res2["juying"]["reason"] == "backoff_active"
    assert calls == 1


def test_wecom_bot_and_feishu_bot_accept_bare_key_or_full_url(monkeypatch):
    sent_urls: list[str] = []

    def _fake_post(url, **kwargs):
        sent_urls.append(url)
        return SimpleNamespace(json=lambda: {"errcode": 0, "StatusCode": 0})

    monkeypatch.setattr(legacy_notify, "_check_outbound_url", lambda _u: None)
    monkeypatch.setattr(legacy_notify.requests, "post", _fake_post)

    # 1) 企微裸 UUID key 自动补全官方 webhook 前缀
    monkeypatch.setitem(legacy_notify.push_config, "QYWX_ORIGIN", "")
    monkeypatch.setitem(legacy_notify.push_config, "QYWX_KEY", "04f4938d-1111-2222-3333-444455556666")
    r1 = legacy_notify.wecom_bot("标题", "内容")
    assert r1["ok"] is True
    assert sent_urls[-1] == "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=04f4938d-1111-2222-3333-444455556666"

    # 2) 企微完整 URL 原样透传
    full_wecom = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=full-uuid"
    monkeypatch.setitem(legacy_notify.push_config, "QYWX_KEY", full_wecom)
    r2 = legacy_notify.wecom_bot("标题", "内容")
    assert r2["ok"] is True
    assert sent_urls[-1] == full_wecom

    # 3) 企微自定义 QYWX_ORIGIN + 裸 key
    monkeypatch.setitem(legacy_notify.push_config, "QYWX_ORIGIN", "https://proxy.example.com/")
    monkeypatch.setitem(legacy_notify.push_config, "QYWX_KEY", "bare-key-99")
    r3 = legacy_notify.wecom_bot("标题", "内容")
    assert r3["ok"] is True
    assert sent_urls[-1] == "https://proxy.example.com/cgi-bin/webhook/send?key=bare-key-99"

    # 4) 飞书同时支持裸 key 与完整 URL
    monkeypatch.setitem(legacy_notify.push_config, "FSKEY", "feishu-key-1")
    r4 = legacy_notify.feishu_bot("标题", "内容")
    assert r4["ok"] is True
    assert sent_urls[-1] == "https://open.feishu.cn/open-apis/bot/v2/hook/feishu-key-1"

    full_feishu = "https://open.feishu.cn/open-apis/bot/v2/hook/feishu-full-2"
    monkeypatch.setitem(legacy_notify.push_config, "FSKEY", full_feishu)
    r5 = legacy_notify.feishu_bot("标题", "内容")
    assert r5["ok"] is True
    assert sent_urls[-1] == full_feishu
