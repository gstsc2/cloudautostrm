"""v2.46.3 回归测试：SOCKS5 代理自动升级 socks5h:// 远端 DNS 解析（防 Telegram/TMDB DNS 污染）。"""

from __future__ import annotations

from app.core import outbound
from app.services.telegram_bot.client import TelegramBotClient
from app.services.telegram_bot.config import TelegramBotConfig


def test_v2463_socks5_auto_upgraded_to_socks5h_in_outbound_and_telegram(db_session):
    outbound.save_outbound_proxy_config(
        db_session,
        {
            "enabled": True,
            "url": "socks5://188.68.36.169:40238",
            "username": "u1",
            "password": "p1",
            "scope": ["drive_api", "tmdb", "telegram"],
        },
    )
    db_session.commit()

    # build_proxies 自动透明升级为 socks5h:// 走远端 DNS
    proxies = outbound.build_proxies("tmdb", target_url="https://api.themoviedb.org/3/search/tv", db=db_session)
    assert proxies is not None
    assert proxies["https"].startswith("socks5h://u1:p1@188.68.36.169:40238")
    assert proxies["http"].startswith("socks5h://u1:p1@188.68.36.169:40238")

    # build_telegram_proxy_url 同步返回 socks5h://
    tg_url = outbound.build_telegram_proxy_url(db_session, target_url="https://api.telegram.org")
    assert tg_url == "socks5h://u1:p1@188.68.36.169:40238"

    # TelegramBotClient 兜底再做一次 socks5 -> socks5h 防御
    cfg = TelegramBotConfig(
        token="123:abc",
        user_id=1,
        api_host="https://api.telegram.org",
        channel_enabled=True,
        proxy_scheme="socks5",
        proxy_host="188.68.36.169",
        proxy_port="40238",
        proxy_auth="u1:p1",
    )
    p1 = TelegramBotClient(cfg)._proxies()
    assert p1 == {
        "http": "socks5h://u1:p1@188.68.36.169:40238",
        "https": "socks5h://u1:p1@188.68.36.169:40238",
    }

    cfg_fb = TelegramBotConfig(
        token="123:abc",
        user_id=1,
        api_host="https://api.telegram.org",
        channel_enabled=True,
        proxy_scheme="",
        proxy_host="",
        proxy_port="",
        proxy_auth="",
        fallback_proxy_url="socks5://188.68.36.169:40238",
    )
    p2 = TelegramBotClient(cfg_fb)._proxies()
    assert p2 == {
        "http": "socks5h://188.68.36.169:40238",
        "https": "socks5h://188.68.36.169:40238",
    }

    # http:// 代理保持原样不变
    outbound.save_outbound_proxy_config(
        db_session,
        {"enabled": True, "url": "http://192.168.9.123:7890", "username": "", "password": "", "scope": ["tmdb"]},
    )
    db_session.commit()
    assert outbound.build_telegram_proxy_url(db_session) == "http://192.168.9.123:7890"
