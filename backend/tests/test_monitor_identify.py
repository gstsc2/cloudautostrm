"""识别阶回归测试：以 notes/识别样本集.md 的 9 个现网样本为基准。

其中 1/3/7 是「不许改坏」的正确基线，2/4/5/6/8/9 是现网的真实失败模式。
测试全部走离线的规则阶（use_tmdb=False、ai_enabled=False），保证可重复。
"""

from __future__ import annotations

import pytest

from app.services.monitor_organize import ai_provider, identify

# 现网正确基线（不许改坏）
BASELINE_SAMPLES = [
    ("怪奇物语.S04E05.2160p.UHD.BluRay.x265.mkv", dict(title="怪奇物语", media_type="tv", season=4, episode=5)),
    (
        "Percy.Jackson.and.the.Olympians.S01E01.1080p.DSNP.WEB-DL.DDP5.1.H.264-NTb.mkv",
        dict(title="Percy Jackson and the Olympians", media_type="tv", season=1, episode=1),
    ),
    ("爱死机.S03.E01.三个机器人.中英字幕.mp4", dict(title="爱死机", media_type="tv", season=3, episode=1)),
]


@pytest.mark.parametrize("file_name,expected", BASELINE_SAMPLES)
def test_baseline_samples_keep_working(file_name: str, expected: dict):
    parsed = identify.parse_media_name(file_name)
    for key, value in expected.items():
        assert getattr(parsed, key) == value, f"{file_name} 的 {key} 期望 {value}，实际 {getattr(parsed, key)}"


def test_subtitle_group_prefix_stripped():
    """字幕组前缀不能进 title（现网 bug #2）。"""
    name = "[喵萌奶茶屋&LoliHouse] 间谍过家家 S02E03 [WebRip 1080p HEVC-10bit AAC][简繁日内封字幕].mkv"
    parsed = identify.parse_media_name(name)
    assert parsed.title == "间谍过家家"
    assert parsed.media_type == "tv"
    assert (parsed.season, parsed.episode) == (2, 3)


def test_variety_period_is_not_movie():
    """综艺「第N期/第YYYYMMDD期」不能被当成电影（现网 bug #4）。"""
    parsed = identify.parse_media_name("披荆斩棘 第4季 第20240815期 1080P.mp4")
    assert parsed.media_type == "tv"
    assert parsed.is_variety is True
    assert parsed.title == "披荆斩棘"
    assert parsed.season == 4
    assert parsed.episode == 20240815


def test_season_pack_not_s01e01():
    """整季合集不能当成 S01E01（现网 bug #5）。"""
    parsed = identify.parse_media_name("The.Boys.S03.COMPLETE.2160p.AMZN.WEB-DL.DDP5.1.H.265.mkv")
    assert parsed.is_pack is True
    assert parsed.season == 3
    assert parsed.episode is None
    assert parsed.title == "The Boys"


def test_cjk_latin_mixed_title_prefers_single_language():
    """中英混排（现网 bug #6）：主标题取中文段，英文段留作 alt_title 给 TMDB 兜底。"""
    parsed = identify.parse_media_name("沙丘2.Dune.Part.Two.2024.1080p.BluRay.x264.mkv")
    assert parsed.media_type == "movie"
    assert parsed.year == 2024
    assert parsed.title == "沙丘2"
    assert parsed.alt_title == "Dune Part Two"


def test_update_date_noise_stripped_and_title_inherited():
    """追更日期噪声（现网 bug #8）：title 为空时继承任务名/目录名。"""
    parsed = identify.parse_media_name("8月31日 更新 第12集.mp4", fallback_title="披荆斩棘 第四季")
    assert parsed.title == "披荆斩棘"
    assert parsed.episode == 12
    assert parsed.season is None


def test_title_inherited_from_dir_when_missing():
    """无标题（现网 bug #9）：S01E07.mkv 必须从目录名继承标题。"""
    parsed = identify.parse_media_name("S01E07.mkv", parent_dir="怪奇物语")
    assert parsed.title == "怪奇物语"
    assert parsed.title_from == "dir"
    assert (parsed.season, parsed.episode) == (1, 7)


def test_identify_file_offline_degrades_without_ai(db_session):
    """没有 TMDB / AI 时：识别阶照样返回结果，而且不抛异常（AI 网关 503 场景）。"""
    result = identify.identify_file(
        db_session,
        file_name="怪奇物语.S01E01.mkv",
        parent_dir="TV",
        use_tmdb=False,
        ai_enabled=True,
    )
    assert result.media_type == "tv"
    assert result.title == "怪奇物语"
    assert result.stage in ("rule", "none")
    assert "AI 未启用" in (result.reason or "")


def test_ai_config_disabled_by_default(monkeypatch):
    """默认不开启 AI；即使开启但缺 key 也视为不可用（降级不报错）。"""
    monkeypatch.delenv("MONITOR_AI_ENABLED", raising=False)
    monkeypatch.delenv("ABV_API_KEY", raising=False)
    config = ai_provider.load_ai_config()
    assert config.available is False
    # chat_json 在没有可用配置时直接返回 None，不抛异常
    assert ai_provider.chat_json([{"role": "user", "content": "hi"}], config=config) is None
