"""验证 Telegram 全链路（Bot / MTProto 个人号监控 / TG 通知）统一复用全局「设置 → 出站代理」。"""

from __future__ import annotations

import types


def test_outbound_telegram_proxy_helpers_and_no_proxy(db_session, monkeypatch):
    from app.core import outbound

    # 清除宿主机可能自带的代理环境变量，保证断言确定性
    for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(k, raising=False)

    # 1) 默认关闭且无环境变量：返回兼容透明代理的直连摘要，避免出现「未开启/未配置」误导
    outbound.save_outbound_proxy_config(
        db_session,
        {"enabled": False, "url": "http://192.168.9.123:7890", "scope": ["tmdb"]},
    )
    db_session.commit()
    assert outbound.build_telegram_proxy_url(db_session) == ""
    src, summary = outbound.describe_telegram_proxy(db_session)
    assert src == "direct"
    assert "直连" in summary
    assert "透明代理" in summary
    assert "未开启" not in summary

    # 1b) 存在 HTTPS_PROXY 环境变量时返回脱敏的 env_proxy 摘要（含“直连”关键词且不泄露凭据），命中 NO_PROXY 时回退直连
    monkeypatch.setenv("HTTPS_PROXY", "http://bob:env_secret_pwd@127.0.0.1:7890")
    src_env, summary_env = outbound.describe_telegram_proxy(db_session)
    assert src_env == "env_proxy"
    assert "直连" in summary_env
    assert "http://127.0.0.1:7890" in summary_env
    assert "env_secret_pwd" not in summary_env
    assert "bob" not in summary_env

    monkeypatch.setenv("NO_PROXY", "api.telegram.org")
    src_env_np, summary_env_np = outbound.describe_telegram_proxy(db_session)
    assert src_env_np == "direct"
    assert "透明代理" in summary_env_np
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)

    # 2) 开启并带认证：返回带认证 URL，但摘要严格脱敏
    outbound.save_outbound_proxy_config(
        db_session,
        {
            "enabled": True,
            "url": "http://192.168.9.123:7890",
            "username": "alice",
            "password": "my_secret_password",
            "scope": ["tmdb"],
            "no_proxy": ["tg-mirror.local"],
        },
    )
    db_session.commit()

    proxy_url = outbound.build_telegram_proxy_url(db_session)
    assert proxy_url == "http://alice:my_secret_password@192.168.9.123:7890"
    src, summary = outbound.describe_telegram_proxy(db_session)
    assert src == "outbound_proxy"
    assert "192.168.9.123:7890" in summary
    assert "my_secret_password" not in summary
    assert "alice" not in summary

    # 3) 命中 no_proxy 的自建反代域名自动直连
    assert outbound.build_telegram_proxy_url(db_session, target_url="https://tg-mirror.local") == ""
    src_np, _ = outbound.describe_telegram_proxy(db_session, target_url="https://tg-mirror.local")
    assert src_np == "direct"


def test_telegram_bot_ignores_legacy_tg_proxy_and_uses_global_outbound(db_session):
    from app.core import outbound
    from app.services.notifications.settings import update_notification_setting
    from app.services.telegram_bot.client import TelegramBotClient
    from app.services.telegram_bot.config import load_telegram_bot_config

    update_notification_setting(
        db_session,
        config={
            "__channel_enabled": {"telegram": True},
            "TG_BOT_TOKEN": "123456:TestBotToken",
            "TG_USER_ID": "998877",
            "TG_API_HOST": "https://api.telegram.org",
            # 模拟历史遗留的独立 TG 代理字段，应被忽略
            "TG_PROXY_HOST": "10.0.0.99",
            "TG_PROXY_PORT": "9999",
        },
    )
    outbound.save_outbound_proxy_config(
        db_session,
        {"enabled": True, "url": "http://192.168.9.123:7890", "scope": ["drive_api"]},
    )
    db_session.commit()

    cfg = load_telegram_bot_config(db_session)
    assert cfg.proxy_source == "outbound_proxy"
    assert cfg.proxy_host == ""
    assert cfg.proxy_port == ""
    assert "192.168.9.123:7890" in cfg.proxy_summary
    assert TelegramBotClient(cfg)._proxies() == {
        "http": "http://192.168.9.123:7890",
        "https": "http://192.168.9.123:7890",
    }

    # 关闭全局代理后应回到直连，绝不退回到遗留 TG_PROXY_HOST
    outbound.save_outbound_proxy_config(
        db_session,
        {"enabled": False, "url": "http://192.168.9.123:7890"},
    )
    db_session.commit()
    cfg_direct = load_telegram_bot_config(db_session)
    assert cfg_direct.proxy_source == "direct"
    assert TelegramBotClient(cfg_direct)._proxies() is None


def test_telegram_user_monitor_telethon_proxy_and_status(db_session, monkeypatch):
    import sys

    from app.core import outbound
    from app.services import telegram_user_monitor as tum

    fake_socks = types.SimpleNamespace(HTTP="HTTP", SOCKS5="SOCKS5", SOCKS4="SOCKS4")
    monkeypatch.setitem(sys.modules, "socks", fake_socks)

    # 1) HTTP + 认证（含特殊字符密码）
    outbound.save_outbound_proxy_config(
        db_session,
        {
            "enabled": True,
            "url": "http://192.168.9.123:7890",
            "username": "alice",
            "password": "p@ss/word",
        },
    )
    db_session.commit()

    tup = tum._build_telethon_proxy(db_session)
    assert tup == ("HTTP", "192.168.9.123", 7890, True, "alice", "p@ss/word")

    status = tum.telegram_user_monitor_manager.get_status(db_session)
    assert status["proxy_source"] == "outbound_proxy"
    assert "192.168.9.123:7890" in status["proxy_summary"]
    assert "p@ss" not in status["proxy_summary"]

    # 2) SOCKS5H 无认证
    outbound.save_outbound_proxy_config(
        db_session,
        {"enabled": True, "url": "socks5h://192.168.9.123:7891", "username": "", "password": ""},
    )
    db_session.commit()
    tup2 = tum._build_telethon_proxy(db_session)
    assert tup2 == ("SOCKS5", "192.168.9.123", 7891, True, None, None)

    # 3) 关闭全局代理 → None
    outbound.save_outbound_proxy_config(
        db_session,
        {"enabled": False, "url": "socks5h://192.168.9.123:7891"},
    )
    db_session.commit()
    assert tum._build_telethon_proxy(db_session) is None


def test_legacy_notify_telegram_bot_uses_global_outbound_proxy(db_session, monkeypatch):
    from app.core import outbound
    from app.services.notifications import legacy_notify

    outbound.save_outbound_proxy_config(
        db_session,
        {"enabled": True, "url": "http://192.168.9.123:7890", "scope": ["tmdb"]},
    )
    db_session.commit()
    outbound.load_outbound_proxy_config(db_session)

    captured: dict = {}

    class _FakeResp:
        def json(self):
            return {"ok": True}

    def _fake_post(url, headers=None, params=None, proxies=None, timeout=None, **kwargs):
        captured["url"] = url
        captured["proxies"] = proxies
        return _FakeResp()

    monkeypatch.setattr(legacy_notify.requests, "post", _fake_post)

    # 即便配置中带了历史 TG_PROXY_HOST，仍应统一走全局出站代理
    legacy_notify.push_config.clear()
    legacy_notify.push_config.update(legacy_notify.DEFAULT_PUSH_CONFIG)
    legacy_notify.push_config.update(
        {
            "TG_BOT_TOKEN": "123456:NotifyToken",
            "TG_USER_ID": "998877",
            "TG_API_HOST": "https://api.telegram.org",
            "TG_PROXY_HOST": "10.0.0.99",
            "TG_PROXY_PORT": "9999",
        }
    )

    legacy_notify.telegram_bot("测试标题", "测试内容")
    assert captured["proxies"] == {
        "http": "http://192.168.9.123:7890",
        "https": "http://192.168.9.123:7890",
    }


def test_telegram_error_log_separates_api_business_errors_from_network_errors(db_session, monkeypatch):
    from app.api.routes import telegram as tg_route
    from app.core import outbound
    from app.services.notifications.settings import update_notification_setting
    from app.services.telegram_bot.client import TelegramBotClient
    from app.services.telegram_bot.config import (
        humanize_telegram_error,
        is_telegram_api_business_error,
    )

    for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(k, raising=False)

    outbound.save_outbound_proxy_config(db_session, {"enabled": False, "url": ""})
    update_notification_setting(
        db_session,
        config={
            "__channel_enabled": {"telegram": True},
            "TG_BOT_TOKEN": "123456:TestConflictToken",
            "TG_USER_ID": "998877",
            "TG_API_HOST": "https://api.telegram.org",
        },
    )
    db_session.commit()

    # 1) 409 Conflict 属于已连通 Telegram API 的业务冲突，提示排查旧实例或 /deleteWebhook
    err_409 = "Conflict: terminated by other getUpdates request; make sure that only one bot instance is running (409)"
    assert is_telegram_api_business_error(err_409) is True
    hint_409 = humanize_telegram_error(err_409)
    assert "/deleteWebhook" in hint_409
    assert "旧实例" in hint_409

    # 2) getMe 遇到 401 Unauthorized：summary 与 message 标明“已连通 Telegram API”，不把“出口：直连”混入前缀，detail 仍保留 proxy_summary
    monkeypatch.setattr(
        TelegramBotClient,
        "get_me",
        lambda self: (_ for _ in ()).throw(RuntimeError("401 Unauthorized")),
    )
    res_401 = tg_route.post_telegram_bot_test_api(db=db_session)
    assert res_401["ok"] is False
    assert "已连通 Telegram API" in res_401["message"]
    assert "出口：直连" not in res_401["message"]
    assert "透明代理" in res_401["proxy_summary"]

    logs_401 = tg_route.get_telegram_logs_api(limit=5, db=db_session)["items"]
    assert "已连通 Telegram API" in logs_401[0]["summary"]
    assert "出口：直连" not in logs_401[0]["summary"]

    # 3) 真实网络不可达错误：突出出口方式以便排查网络/代理
    err_net = "HTTPSConnectionPool(host='api.telegram.org', port=443): Max retries exceeded (Errno 101 Network is unreachable)"
    assert is_telegram_api_business_error(err_net) is False
    monkeypatch.setattr(
        TelegramBotClient,
        "get_me",
        lambda self: (_ for _ in ()).throw(RuntimeError(err_net)),
    )
    res_net = tg_route.post_telegram_bot_test_api(db=db_session)
    assert res_net["ok"] is False
    assert "出口：直连" in res_net["message"]
    logs_net = tg_route.get_telegram_logs_api(limit=5, db=db_session)["items"]
    assert "出口：直连" in logs_net[0]["summary"]
