"""v2.39.10 定向回归测试：
1. 夸克全场景转码 302：all_streaming 内外网独立画质、tv_streaming MP4 不拉回下载反代、strict 严禁回落原画返回 503、fallback_raw 温和降级；
2. 综艺与不规范文件名 3 层增强：{tmdb-ID} 强锁定、全局自定义识别词 5 类规则、父目录 (Year)/Season 继承、行首短集号（26—老猫.iso）、同目录多数投票继承、AI 兄弟文件名上下文；
3. 追剧预览一次性按勾选文件转存（extra.selected_fids）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.responses import RedirectResponse
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.extensions.adapters.quark_adapter import QuarkAdapter, QuarkStreamingUnavailableError
from app.extensions.runtime.drama_executor import DramaTaskExecutor
from app.extensions.runtime.guessit_fallback import guessit_episode_numbers
from app.services import dl2_redirect, dl302_settings
from app.services.monitor_organize import ai_provider, identify, identify_words, planner


def _make_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


# ----------------------------------------------------------------
# 1. 夸克全场景转码 302
# ----------------------------------------------------------------


def test_quark_play_mode_settings_and_backward_compat():
    db = _make_db()
    try:
        # 兼容存量仅设置了旧 QuarkWanStreamingEnabled=true 的环境
        setting = dl302_settings.update_dl302_setting(
            db,
            payload={"quark_wan_streaming_enabled": True, "quark_wan_default_quality": "high"},
        )
        cfg = dl302_settings.load_dl302_config(setting)
        assert cfg["quark_play_mode"] == "wan_streaming"
        assert cfg["quark_lan_default_quality"] == "4k"
        assert cfg["quark_streaming_fallback"] == "fallback_raw"

        # 显式切换为 all_streaming + strict
        setting2 = dl302_settings.update_dl302_setting(
            db,
            payload={
                "quark_play_mode": "all_streaming",
                "quark_lan_default_quality": "4k",
                "quark_wan_default_quality": "super",
                "quark_streaming_fallback": "strict",
            },
        )
        cfg2 = dl302_settings.load_dl302_config(setting2)
        assert cfg2["quark_play_mode"] == "all_streaming"
        assert cfg2["quark_wan_streaming_enabled"] is True
        assert cfg2["quark_lan_default_quality"] == "4k"
        assert cfg2["quark_wan_default_quality"] == "super"
        assert cfg2["quark_streaming_fallback"] == "strict"

        # 切回 download 时旧开关同步为 False
        setting3 = dl302_settings.update_dl302_setting(db, payload={"quark_play_mode": "download"})
        cfg3 = dl302_settings.load_dl302_config(setting3)
        assert cfg3["quark_play_mode"] == "download"
        assert cfg3["quark_wan_streaming_enabled"] is False
    finally:
        db.close()


def test_quark_adapter_strict_vs_fallback_raw(monkeypatch):
    adapter = QuarkAdapter(cookie="test=1", account_name="qk_test")
    monkeypatch.setattr(adapter, "_can_use_tv_download", lambda: True)

    def _fail_streaming(fid: str, quality: str = "super"):
        raise RuntimeError("not transcoded")

    monkeypatch.setattr(adapter, "tv_get_streaming_info", _fail_streaming)
    download_called = {"count": 0}

    def _fake_tv_download(fid: str):
        download_called["count"] += 1
        return {
            "url": "https://cdn.example/raw.mkv",
            "headers": {},
            "size": 1024,
            "api_source": "tv_download",
        }

    monkeypatch.setattr(adapter, "tv_get_download_info", _fake_tv_download)

    # strict (allow_raw_fallback=False): 严禁回落下载接口，直接抛 QuarkStreamingUnavailableError
    with pytest.raises(QuarkStreamingUnavailableError):
        adapter.get_download_info_by_fid("fid-iso", quality="4k", allow_raw_fallback=False)
    assert download_called["count"] == 0

    # fallback_raw (allow_raw_fallback=True): 温和降级到原画下载
    res = adapter.get_download_info_by_fid("fid-iso", quality="4k", allow_raw_fallback=True)
    assert download_called["count"] == 1
    assert res["quality"] == "fallback-raw"
    assert res["url"] == "https://cdn.example/raw.mkv"


def test_dl2_route_all_streaming_lan_wan_and_tv_mp4_never_proxied(monkeypatch):
    from starlette.requests import Request
    from app.api.routes import dl2 as dl2_route
    from app.db.session import get_db

    captured: list[dict[str, Any]] = []

    def _fake_resolve(db, drive_type, raw_path, **kwargs):
        captured.append(kwargs)
        # 模拟 TV streaming 返回 4K MP4 直链（后缀为 .mp4 而非 .m3u8，且带 Cookie）
        link = dl2_redirect.DirectLink(
            url="https://tv-stream.example.com/v/4k.mp4?auth=ok",
            fid="fid-1",
            account_name="qk1",
            upstream_headers=(("Cookie", "tv=1"), ("User-Agent", "QuarkTV")),
            size=4 * 1024**3,
            api_source="tv_streaming",
            quality=kwargs.get("quality") or "4k",
        )
        return link, "miss", 1.2, 0.0

    monkeypatch.setattr(dl2_route, "resolve_for_redirect", _fake_resolve)
    monkeypatch.setattr(
        dl2_route,
        "get_dl2_playback_options",
        lambda db: {
            "force_proxy_for_drives": {"quark"},
            "force_proxy_headers": False,
            "quark_play_mode": "all_streaming",
            "quark_wan_streaming_enabled": True,
            "quark_lan_default_quality": "4k",
            "quark_wan_default_quality": "super",
            "quark_streaming_fallback": "strict",
            "quark_tv_proxy_mp4": False,
            "proxy_enabled": True,
            "proxy_window_bytes": 4194304,
            "proxy_read_timeout": 60,
            "proxy_max_concurrency": 8,
            "proxy_log_enabled": False,
            "url_token": "",
        },
    )

    def _make_req(client_ip: str) -> Request:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/dl2/quark/media/test.mkv",
            "query_string": b"",
            "headers": [(b"user-agent", b"Infuse/8.0")],
            "client": (client_ip, 50000),
            "scheme": "http",
            "server": ("192.168.9.117", 5116),
            "app": SimpleNamespace(dependency_overrides={get_db: lambda: db}),
        }
        return Request(scope)

    db = _make_db()
    try:
        # 内网请求：应走 4k 转码直链，且即使 force_proxy_for_drives={"quark"} 也不应被拉回下载反代！
        resp_lan = asyncio.run(
            dl2_route.dl2_redirect_endpoint(
                drive="quark",
                path="media/test.mkv",
                request=_make_req("192.168.9.88"),
                nocache=0,
                v=None,
                q=None,
                mode=None,
                token=None,
                db=db,
            )
        )
        assert isinstance(resp_lan, RedirectResponse)
        assert resp_lan.status_code == 302
        assert captured[-1]["quality"] == "4k"

        # 外网请求：应走 super 转码直链
        resp_wan = asyncio.run(
            dl2_route.dl2_redirect_endpoint(
                drive="quark",
                path="media/test.mkv",
                request=_make_req("8.8.8.8"),
                nocache=0,
                v=None,
                q=None,
                mode=None,
                token=None,
                db=db,
            )
        )
        assert isinstance(resp_wan, RedirectResponse)
        assert resp_wan.status_code == 302
        assert captured[-1]["quality"] == "super"
    finally:
        db.close()


# ----------------------------------------------------------------
# 2. 综艺与不规范文件名 3 层增强 + 26—老猫.iso
# ----------------------------------------------------------------


def test_short_leading_episode_and_parent_year_season_inheritance():
    for fn, expected_ep in [
        ("26—老猫.iso", 26),
        ("02—老猫.iso", 2),
        ("23—老猫.iso", 23),
        ("08-无水印.mkv", 8),
    ]:
        parsed = identify.parse_media_name(
            fn,
            parent_dir="/宝珠 (2026)/Season 1",
            directory_title="Season 1",
        )
        assert parsed.title == "宝珠"
        assert parsed.year == 2026
        assert parsed.media_type == "tv"
        assert parsed.season == 1
        assert parsed.episode == expected_ep

        # guessit_fallback 同样提取短集号
        _sn, ep = guessit_episode_numbers(fn)
        assert ep == expected_ep

    # 防误伤：年份开头的电影名不应被误当集号
    movie_parsed = identify.parse_media_name("2012-世界末日.mkv", parent_dir="/电影")
    assert movie_parsed.episode is None


def test_explicit_tmdb_tag_lock_and_global_identify_words(monkeypatch):
    db = _make_db()
    try:
        # 模拟 TMDB 详情查询（验证不会调用 tmdb_search）
        search_called = {"count": 0}
        monkeypatch.setattr(
            identify,
            "tmdb_search",
            lambda *a, **kw: (search_called.__setitem__("count", search_called["count"] + 1), [])[1],
        )

        def _fake_detail(session, *, media_type: str, tmdb_id: int, **kwargs):
            if tmdb_id == 66889:
                return (
                    True,
                    {
                        "id": 66889,
                        "name": "奔跑吧",
                        "first_air_date": "2014-10-10",
                        "genres": [{"id": 10764, "name": "Reality"}],
                        "origin_country": ["CN"],
                    },
                    None,
                    None,
                    None,
                )
            if tmdb_id == 99123:
                return (
                    True,
                    {
                        "id": 99123,
                        "name": "花儿与少年",
                        "first_air_date": "2014-04-25",
                        "genres": [{"id": 10764, "name": "Reality"}],
                        "origin_country": ["CN"],
                    },
                    None,
                    None,
                    None,
                )
            return (False, None, None, None, None)

        monkeypatch.setattr(identify, "get_tmdb_detail_cached", _fake_detail)

        # Layer 1: 目录带 {tmdb-66889} 直接强锁定
        res_tag = identify.identify_file(
            db,
            file_name="20261115_第3期_加长版.mkv",
            parent_dir="/综艺/奔跑吧茶马古道篇 {tmdb-66889}/Season 12",
            ai_enabled=False,
        )
        assert str(res_tag.tmdb_id) == "66889"
        assert res_tag.title == "奔跑吧"
        assert res_tag.season == 12
        assert res_tag.stage == "tmdb"
        assert "显式标记强锁" in (res_tag.reason or "")
        assert search_called["count"] == 0

        # Layer 2: 保存全局自定义识别词（含 ignore / replace / regex_replace / tmdb_bind / ep_offset）
        saved = identify_words.save_global_identify_words(
            db,
            [
                {"rule_type": "ignore", "pattern": "【加群1127038433】"},
                {"rule_type": "regex_replace", "pattern": r"\[无水印[^\]]*\]", "replacement": ""},
                {"rule_type": "replace", "pattern": "花少6", "replacement": "花儿与少年 S06"},
                {"rule_type": "tmdb_bind", "pattern": "花儿与少年", "tmdb_id": 99123, "media_type": "tv", "season": 6},
                {"rule_type": "ep_offset", "pattern": "花儿与少年", "episode_offset": -10},
            ],
        )
        assert len(saved) == 5
        reloaded = identify_words.get_global_identify_words(db)
        assert len(reloaded) == 5

        res_word = identify.identify_file(
            db,
            file_name="【加群1127038433】[无水印4K]花少6.E13.mp4",
            parent_dir="/待整理",
            ai_enabled=False,
        )
        assert str(res_word.tmdb_id) == "99123"
        assert res_word.title == "花儿与少年"
        assert res_word.season == 6
        assert res_word.episode == 3  # 13 + (-10) = 3
        assert res_word.stage == "tmdb"
        assert "全局识别词强锁" in (res_word.reason or "")
        assert search_called["count"] == 0
    finally:
        db.close()


def test_planner_directory_majority_inheritance_and_ai_siblings():
    # Layer 3: 同目录多数文件命中同一综艺时，无片名「加更版」自动继承该目录作品
    prepared = [
        {
            "record": SimpleNamespace(id=1, name="奔跑吧.S01E01.mkv", parent_rel="综艺/奔跑吧第12季"),
            "media_type": "tv",
            "category": "综艺",
            "category_dir": "综艺",
            "state": {"title": "奔跑吧", "media_type": "tv", "tmdb_id": 66889, "year": 2024, "season": 12, "episode": 1},
        },
        {
            "record": SimpleNamespace(id=2, name="奔跑吧.S01E02.mkv", parent_rel="综艺/奔跑吧第12季"),
            "media_type": "tv",
            "category": "综艺",
            "category_dir": "综艺",
            "state": {"title": "奔跑吧", "media_type": "tv", "tmdb_id": 66889, "year": 2024, "season": 12, "episode": 2},
        },
        {
            "record": SimpleNamespace(id=3, name="加更版_03.mkv", parent_rel="综艺/奔跑吧第12季"),
            "media_type": None,
            "category": None,
            "category_dir": None,
            "state": {"title": "", "media_type": None, "tmdb_id": None, "year": None, "season": 12, "episode": 3},
        },
    ]
    planner.normalize_prepared_groups(prepared)
    inherited = prepared[2]["state"]
    assert str(inherited["tmdb_id"]) == "66889"
    assert inherited["title"] == "奔跑吧"
    assert inherited["media_type"] == "tv"
    assert inherited["year"] == 2024
    assert "同目录上下文继承" in str(inherited.get("reason") or "")

    # Layer 5: AI 兜底提示词自动携带同目录兄弟文件名上下文
    msgs = ai_provider.build_identify_messages(
        file_name="加更版_03.mkv",
        parent_dir="/综艺/奔跑吧",
        sibling_names=["奔跑吧.20261101.第1期.mkv", "奔跑吧.20261108.第2期.mkv"],
    )
    assert "同目录其他文件样例" in msgs[1]["content"]
    assert "奔跑吧.20261101.第1期.mkv" in msgs[1]["content"]


# ----------------------------------------------------------------
# 3. 追剧预览一次性按勾选文件转存（extra.selected_fids）
# ----------------------------------------------------------------


def test_drama_executor_selected_fids_one_shot_filter():
    class _DummyAdapter:
        DRIVE_TYPE = "quark"

    task_data = {
        "taskname": "无声的回响",
        "savepath": "/剧集/无声的回响",
        "pattern": r"S(\d{2})E(\d{2}).*",
        "replace": r"无声的回响.S\1E\2.mkv",
        "extra": {
            "only_after_episode": 10,  # 正常应过滤 <=10，但用户显式勾选 E02 应豁免
            "selected_fids": ["fid-02", "fid-12"],
        },
    }
    exe = DramaTaskExecutor(adapter=_DummyAdapter(), task_data=task_data)
    share_files = [
        {"fid": "fid-01", "file_name": "S01E01.2026.2160p.mkv", "share_fid_token": "t1", "dir": False, "size": 1000},
        {"fid": "fid-02", "file_name": "S01E02.2026.2160p.mkv", "share_fid_token": "t2", "dir": False, "size": 1000},
        {"fid": "fid-11", "file_name": "S01E11.2026.2160p.mkv", "share_fid_token": "t11", "dir": False, "size": 1000},
        {"fid": "fid-12", "file_name": "S01E12.2026.2160p.mkv", "share_fid_token": "t12", "dir": False, "size": 1000},
    ]
    plan = exe._plan_transfer(share_files=share_files, dest_file_list=[])
    assert [item.fid for item in plan] == ["fid-02", "fid-12"]
    assert [item.target_name for item in plan] == ["无声的回响.S01E02.mkv", "无声的回响.S01E12.mkv"]
