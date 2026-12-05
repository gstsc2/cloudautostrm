"""v2.39.11 专项回归测试：大类一（全站统一识别与命名核心引擎 + 视频头嗅探 + AI 看图五重防护 + 命名中心 API）。"""

from __future__ import annotations

import os
import struct
from types import SimpleNamespace

import pytest

from app.core.errors import ApiError
from app.extensions.runtime import guessit_fallback
from app.services import media_tags, system_settings
from app.services.monitor_organize import (
    ai_provider,
    applier,
    episode_seq,
    identify,
    identify_normalizers,
    identify_words,
    media_probe,
    naming,
    planner,
)


def test_item1_pure_digit_cn_season_and_drama_shared_identify_words():
    # 1) 父目录中文季号 + 纯数字集号
    p1 = identify.parse_media_name("05.mkv", parent_dir="电视剧/庆余年 第二季")
    assert p1.media_type == "tv"
    assert p1.title == "庆余年"
    assert p1.season == 2
    assert p1.episode == 5

    # 2) 紧凑 S1-01 / 2-08 / 第一季01
    p2 = identify.parse_media_name("S1-01.mkv", parent_dir="庆余年")
    assert p2.season == 1 and p2.episode == 1

    p3 = identify.parse_media_name("第一季08.mp4", parent_dir="莲花楼")
    assert p3.season == 1 and p3.episode == 8

    # 3) 追剧 guessit_media_target 同步生效全局「片名纠正」规则（替换 + 集号偏移 + 指定季）
    rules = [
        {"enabled": True, "rule_type": "replace", "pattern": "测试广告前缀", "replacement": ""},
        {"enabled": True, "rule_type": "ep_offset", "pattern": "某长番", "episode_offset": -12},
        {"enabled": True, "rule_type": "tmdb_bind", "pattern": "某长番", "tmdb_id": 12345, "media_type": "tv", "season": 2},
    ]
    target = guessit_fallback.guessit_media_target(
        "测试广告前缀 某长番 EP15 1080p.mkv",
        media_type="tv",
        tmdb_title="某长番",
        global_identify_rules=rules,
    )
    assert target == "某长番.S02E03.mkv"

    # 4) 综艺共享版本词（剧透版/陪看版）双端同源
    assert "剧透版" in episode_seq.SHARED_VARIETY_VERSION_TAGS
    assert "剧透版" in guessit_fallback._VARIETY_VERSION_TAGS


def test_item2_tv_anime_specials_and_edit_versions():
    # OVA / 半集 / S01E00 先导片 → Season 00 且绝不误标综艺
    p_ova = identify.parse_media_name("进击的巨人.OVA01.1080p.mkv")
    assert p_ova.is_special is True
    assert p_ova.is_variety is False
    assert p_ova.season == 0
    assert p_ova.episode == 1
    assert p_ova.special_tag == "OVA"

    p_half = identify.parse_media_name("某番剧.S01E12.5.1080p.mkv")
    assert p_half.is_special is True
    assert p_half.season == 0
    assert p_half.episode_fraction == "12.5"

    p_s00 = identify.parse_media_name("庆余年.S01E00.先导片.mkv")
    assert p_s00.is_special is True
    assert p_s00.season == 0
    assert p_s00.episode == 0

    # 同集剪辑版本（导演剪辑版）保持原季集 + 后缀防覆盖
    p_cut = identify.parse_media_name("权力的游戏.S01E01.导演剪辑版.2160p.mkv")
    assert p_cut.is_special is False
    assert p_cut.season == 1
    assert p_cut.episode == 1
    assert p_cut.edit_version == "导演剪辑版"
    assert "导演剪辑版" in identify.suffix_tags(p_cut)

    # Planner：tv_special_policy=exclude 排除特别篇，slot 模式严禁给普通剧集特别篇编 4 位槽位号
    cfg = planner.OrganizePlanConfig(
        source_dir_path="/media",
        root_leaf="media",
        root_title="",
        fallback_title="",
        apply_root="/lib",
        action_type="move",
        layout="auto",
        period_tag=True,
        task_media_type="tv",
        use_tmdb=False,
        ai_enabled=False,
        variety_episode_mode="slot",
        variety_extra_policy="same_season",
        variety_extra_keywords=(),
        rules_by_type={"tv": [], "movie": []},
        templates=naming.NamingTemplates(),
        identify_rules=[],
        tv_special_policy="season00",
    )
    rec = SimpleNamespace(id=1, fid="f1", name="进击的巨人.OVA01.1080p.mkv", rel_path="进击的巨人.OVA01.1080p.mkv", parent_rel="", size=1000, updated_at_raw="", identified_json=None)
    res_s00 = planner.scan_and_plan([rec], config=cfg, overrides_by_fid={}, identify_fn=lambda **kw: SimpleNamespace(
        to_payload=lambda: {"media_type": "tv", "title": "进击的巨人", "year": 2013, "season": 0, "episode": 1, "is_special": True, "special_tag": "OVA", "is_variety": False, "has_explicit_episode": True, "stage": "rule", "confidence": 0.9},
        is_variety=False, is_special=True, special_tag="OVA", edit_version="", version_tag="", part="", details={},
    ))
    assert res_s00.decisions[0].season == 0
    assert res_s00.decisions[0].episode == 1  # 不是 0101 综艺槽位


def test_item3_blind_spots_and_normalizers(tmp_path):
    # 1) 年份即片名保护（《1923》）
    p_1923 = identify.parse_media_name("1923.S01E01.2160p.mkv", parent_dir="1923 (2022)/Season 1")
    assert p_1923.title == "1923"
    assert p_1923.season == 1 and p_1923.episode == 1

    # 2) >999 集绝对集号 + 跨季通用折算
    p_op = identify.parse_media_name("One Piece - 1102 [1080p].mkv")
    assert p_op.episode == 1102
    seasons = [{"season_number": 1, "episode_count": 12}, {"season_number": 2, "episode_count": 12}]
    assert identify_normalizers.convert_absolute_episode_via_seasons(seasons, 15) == (2, 3)

    # 3) 双向综艺日期+上下+抢鲜/剧透版，绝不把孤立「上」当片名
    p_v1 = identify.parse_media_name("2026.11.15 上 抢鲜版.mp4", parent_dir="综艺/后会友期")
    p_v2 = identify.parse_media_name("上 2026.11.15 剧透版.mp4", parent_dir="综艺/后会友期")
    assert p_v1.title == "后会友期" and p_v1.part == "上" and p_v1.version_tag == "抢鲜版"
    assert p_v2.title == "后会友期" and p_v2.part == "上" and p_v2.version_tag == "剧透版"

    # 4) 繁简归一 & 平台前缀剥离 & 220字节安全截断
    assert identify_normalizers.trad_to_simp("進擊的巨人") == "进击的巨人"
    assert "凡人修仙传" in identify_normalizers.strip_leading_platform_prefix("[B站] 凡人修仙传 第12集")
    long_name = "超长测试剧集标题" * 40 + ".S01E05.2160p.mkv"
    trunc = naming.truncate_filename_utf8(long_name)
    assert len(trunc.encode("utf-8")) <= naming.MAX_FILENAME_UTF8_BYTES
    assert trunc.endswith(".mkv") and "S01E05" in trunc

    # 5) 伴随字幕保留 .chs&eng / .zh-Hans.forced
    assert applier.match_sidecar_target_name("ep01.mkv", "庆余年.S01E01.mkv", "ep01.chs&eng.ass") == "庆余年.S01E01.chs&eng.ass"
    assert applier.match_sidecar_target_name("ep01.mkv", "庆余年.S01E01.mkv", "ep01_zh-Hans.forced.srt") == "庆余年.S01E01.zh-Hans.forced.srt"

    # 6) 3D / 双语 / 伪装 ISO 魔数 / HDR 分桶
    tags = media_tags.extract_media_tags("Avatar.2009.3D.HSBS.双语.2160p.DV.mkv")
    assert "3D.HSBS" in tags["effect"]
    assert "双语" in tags["media_tags"]
    assert media_tags.detect_disguised_iso_ext(b"\x1a\x45\xdf\xa3" + b"\x00" * 64) == ".mkv"
    assert media_tags.hdr_bucket_for_coexist("Movie.2160p.DV.mkv") == "dv"

    # 7) 既有本地 tvshow.nfo <tmdbid> 复用
    (tmp_path / "tvshow.nfo").write_text("<tvshow><title>庆余年</title><tmdbid>95220</tmdbid></tvshow>", encoding="utf-8")
    assert identify_normalizers.read_tmdbid_from_local_nfo(str(tmp_path)) == 95220


def test_item6_collection_dir_immune_and_two_thirds_vote():
    assert identify_normalizers.is_no_vote_collection_dir("2025精选电影合集") is True
    assert identify_normalizers.is_no_vote_collection_dir("待整理") is True

    # 杂盘合集目录即使 2/3 命中也不投票污染
    coll_prepared = [
        {"record": SimpleNamespace(id=1, name="a.mkv", parent_rel="2025精选合集"), "media_type": "tv", "category": "综艺", "category_dir": "综艺", "state": {"title": "甲", "media_type": "tv", "tmdb_id": 111, "season": 1, "episode": 1}},
        {"record": SimpleNamespace(id=2, name="b.mkv", parent_rel="2025精选合集"), "media_type": "tv", "category": "综艺", "category_dir": "综艺", "state": {"title": "甲", "media_type": "tv", "tmdb_id": 111, "season": 1, "episode": 2}},
        {"record": SimpleNamespace(id=3, name="other.mkv", parent_rel="2025精选合集"), "media_type": None, "category": None, "category_dir": None, "state": {"title": "", "media_type": None, "tmdb_id": None, "season": None, "episode": 3}},
    ]
    planner.normalize_prepared_groups(coll_prepared)
    assert coll_prepared[2]["state"]["tmdb_id"] is None

    # 仅 50%（2/4）也不触发多数继承
    half_prepared = [
        {"record": SimpleNamespace(id=1, name="a.mkv", parent_rel="普通目录"), "media_type": "tv", "category": "综艺", "category_dir": "综艺", "state": {"title": "甲", "media_type": "tv", "tmdb_id": 111, "season": 1, "episode": 1}},
        {"record": SimpleNamespace(id=2, name="b.mkv", parent_rel="普通目录"), "media_type": "tv", "category": "综艺", "category_dir": "综艺", "state": {"title": "甲", "media_type": "tv", "tmdb_id": 111, "season": 1, "episode": 2}},
        {"record": SimpleNamespace(id=3, name="c.mkv", parent_rel="普通目录"), "media_type": "tv", "category": "综艺", "category_dir": "综艺", "state": {"title": "乙", "media_type": "tv", "tmdb_id": 222, "season": 1, "episode": 1}},
        {"record": SimpleNamespace(id=4, name="d.mkv", parent_rel="普通目录"), "media_type": None, "category": None, "category_dir": None, "state": {"title": "", "media_type": None, "tmdb_id": None, "season": None, "episode": 3}},
    ]
    planner.normalize_prepared_groups(half_prepared)
    assert half_prepared[3]["state"]["tmdb_id"] is None


def test_item7_header_probe_vision_guards_and_ai_circuit_breaker(db_session, tmp_path, monkeypatch):
    # 1) 纯 Python 解析 MKV EBML Title 与 MP4 ©nam + 伪装 ISO 检测
    title_bytes = "后会友期 第04期".encode("utf-8")
    mkv_blob = b"\x1a\x45\xdf\xa3" + b"\x00" * 12 + b"\x7b\xa9" + bytes([0x80 | len(title_bytes)]) + title_bytes + b"\x00" * 32
    t_mkv, c_mkv = media_probe.parse_embedded_title_from_bytes(mkv_blob)
    assert t_mkv == "后会友期 第04期" and c_mkv == "mkv"

    iso_fake = tmp_path / "01.iso"
    iso_fake.write_bytes(mkv_blob)
    probe_res = media_probe.probe_video_header_metadata(None, local_path=str(iso_fake), file_name="01.iso")
    assert probe_res.ok is True
    assert probe_res.embedded_title == "后会友期 第04期"
    assert probe_res.disguised_ext == ".mkv"

    # MP4 ©nam
    mp4_title = "庆余年".encode("utf-8")
    data_atom = struct.pack(">I", 16 + len(mp4_title)) + b"data" + b"\x00" * 8 + mp4_title
    mp4_blob = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 12 + b"\xa9nam" + data_atom
    t_mp4, c_mp4 = media_probe.parse_embedded_title_from_bytes(mp4_blob)
    assert t_mp4 == "庆余年" and c_mp4 == "mp4"

    # 2) AI 看图防护 1：未配置 AI -> AI_NOT_CONFIGURED
    with pytest.raises(ApiError) as exc1:
        media_probe.vision_identify_media(db_session, local_path=str(iso_fake), file_name="01.iso")
    assert exc1.value.code == "AI_NOT_CONFIGURED"

    # 3) AI 看图防护 2：纯文本模型（deepseek-chat）前置阻断 -> AI_VISION_NOT_SUPPORTED
    ai_provider.save_ai_config(
        db_session,
        {"enabled": True, "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "api_key": "sk-test-key"},
    )
    db_session.commit()
    with pytest.raises(ApiError) as exc2:
        media_probe.vision_identify_media(db_session, local_path=str(iso_fake), file_name="01.iso")
    assert exc2.value.code == "AI_VISION_NOT_SUPPORTED"

    # 4) AI 单轮熔断器：连续 3 次失败即熔断，第 4 次跳过实际 HTTP 请求，reset 后恢复
    ai_provider.reset_ai_circuit_breaker()
    call_count = {"n": 0}

    def _always_fail(**_kw):
        call_count["n"] += 1
        return None, "模拟上游 503", {"status_code": 503}

    monkeypatch.setattr(ai_provider, "post_openai_compatible", _always_fail)
    cfg = ai_provider.AIConfig(enabled=True, base_url="https://api.openai.com/v1", model="gpt-4o-mini", api_key="sk-test")
    for _ in range(5):
        assert ai_provider.chat_json([{"role": "user", "content": "hi"}], config=cfg) is None
    assert call_count["n"] == 3
    assert ai_provider.is_ai_circuit_open() is True
    ai_provider.reset_ai_circuit_breaker()
    assert ai_provider.is_ai_circuit_open() is False


def test_item8_naming_center_advanced_settings_roundtrip(db_session):
    default_cfg = system_settings.get_naming_center_advanced_config(db_session)
    assert default_cfg["tv_special_policy"] == "season00"
    assert default_cfg["allow_hdr_variants_coexist"] is False

    saved = system_settings.update_naming_center_advanced_config(
        db_session,
        naming_style_preset="multi_version",
        tv_special_policy="same_season",
        allow_hdr_variants_coexist=True,
        restore_disguised_iso=True,
    )
    db_session.commit()
    for k, v in {
        "naming_style_preset": "multi_version",
        "tv_special_policy": "same_season",
        "allow_hdr_variants_coexist": True,
        "restore_disguised_iso": True,
    }.items():
        assert saved[k] == v
    assert system_settings.get_naming_center_advanced_config(db_session) == saved
