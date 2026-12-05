"""TMDB 全季与特别篇绝对集号精准匹配引擎回归测试（参考案例：TMDB 231620《现在就出发》）。"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.services.monitor_organize.tmdb_season_matcher import (
    TmdbEpisodeIndex,
    format_tmdb_season_filename,
    match_file_to_tmdb_episode,
)


def _sample_seasons_full() -> list[dict]:
    return [
        {
            "season_number": 0,
            "air_date": "2023-08-01",
            "episodes": [
                {"episode_number": 131, "name": "第4季 先导片上", "air_date": "2026-10-01"},
                {"episode_number": 132, "name": "第4季 先导片下", "air_date": "2026-10-01"},
                {"episode_number": 138, "name": "第4季 第1期加更", "air_date": "2026-10-12"},
                {"episode_number": 148, "name": "第4季 第3期超前彩蛋", "air_date": "2026-10-23"},
                {"episode_number": 201, "name": "第4季 第9期超前彩蛋", "air_date": "2026-12-04"},
            ],
        },
        {
            "season_number": 4,
            "air_date": "2026-10-10",
            "episodes": [
                {"episode_number": 1, "name": "第1期 上", "air_date": "2026-10-10"},
                {"episode_number": 2, "name": "第1期 下", "air_date": "2026-10-11"},
                {"episode_number": 16, "name": "第8期 下", "air_date": "2026-11-29"},
            ],
        },
    ]


def test_tmdb_season_matcher_specials_and_regular_cases():
    idx = TmdbEpisodeIndex(_sample_seasons_full(), show_title="现在就出发")

    # 1. 同日双先导片（上 / 下）精准区分绝对集号 S00E131 / S00E132（即便原文件已是错号 S00E01 / S00E02）
    r1 = match_file_to_tmdb_episode(idx, "现在就出发.S00E01.2026-10-01.先导片.上.2160p.60fps.mp4")
    assert r1.matched and not r1.needs_confirm
    assert (r1.season, r1.episode) == (0, 131)
    assert r1.confidence >= 0.80
    assert r1.quality == "2160p.60fps"

    r2 = match_file_to_tmdb_episode(idx, "现在就出发.S00E02.2026-10-01.先导片.下.2160p.60fps.mp4")
    assert r2.matched and not r2.needs_confirm
    assert (r2.season, r2.episode) == (0, 132)

    # 2. 文件名带误导性「第4季」但实为 Season 0 特别篇 → 精准进 Season 00 绝对集号 S00E138
    r3 = match_file_to_tmdb_episode(idx, "现在就出发.第4季.2026-10-12.第1期加更.2160p.60fps.mp4")
    assert r3.matched and not r3.needs_confirm
    assert (r3.season, r3.episode) == (0, 138)

    r4 = match_file_to_tmdb_episode(idx, "现在就出发.S00E07.2026-10-23.第3期.超前彩蛋.2160p.60fps.mp4")
    assert r4.matched and not r4.needs_confirm
    assert (r4.season, r4.episode) == (0, 148)

    r5 = match_file_to_tmdb_episode(idx, "现在就出发.S00E24.2026-12-04.第9期.超前彩蛋.2160p.60fps.mp4")
    assert r5.matched and not r5.needs_confirm
    assert (r5.season, r5.episode) == (0, 201)

    # 3. 正片保持 Season 04
    r6 = match_file_to_tmdb_episode(idx, "现在就出发.S04E01.2026-10-10.第1期.上.2160p.60fps.mp4")
    assert r6.matched and not r6.needs_confirm
    assert (r6.season, r6.episode) == (4, 1)

    # 4. 目标文件名格式校验
    fname = format_tmdb_season_filename(
        show_title="现在就出发",
        season=0,
        episode=131,
        air_date="2026-10-01",
        tmdb_title="第4季 先导片上",
        quality="2160p.60fps",
        ext=".mp4",
        min_ep_width=3,
    )
    assert fname == "现在就出发.S00E131.2026-10-01.第4季 先导片上.2160p.60fps.mp4"


def test_tmdb_season_matcher_low_confidence_and_ambiguity_require_confirm():
    # 同日两条完全对称的候选，缺少 上/下 区分 → 必须标 needs_confirm
    idx = TmdbEpisodeIndex(_sample_seasons_full(), show_title="现在就出发")
    r_amb = match_file_to_tmdb_episode(idx, "现在就出发.2026-10-01.先导片.mp4")
    assert r_amb.needs_confirm is True

    # 无日期且无高匹配标题 → unmatched + needs_confirm
    r_none = match_file_to_tmdb_episode(idx, "现在就出发.未知片段.mp4")
    assert r_none.needs_confirm is True
    assert r_none.status in ("unmatched", "needs_confirm")


def test_manual_organize_preview_with_tmdb_season_archives_season00_and_season04(tmp_path: Path, monkeypatch):
    from app.services import organize_records
    from app.services.monitor_organize import tmdb_season_matcher

    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    monkeypatch.setattr(
        tmdb_season_matcher,
        "get_tmdb_detail_cached",
        lambda db, media_type, tmdb_id: (True, {"name": "现在就出发", "seasons_full": _sample_seasons_full()}, [], [], None),
    )

    with Session() as db:
        res = organize_records.preview_manual_organize(
            db,
            {
                "storage_kind": "cloud",
                "account_id": 1,
                "account_name": "夸克",
                "action": "move",
                "target_root": "/影视/综艺/现在就出发 (2023)",
                "media_type": "tv",
                "title": "现在就出发",
                "year": 2023,
                "tmdb_id": 231620,
                "variety_mode": "tmdb_season",
                "items": [
                    {
                        "fid": "f1",
                        "path": "/影视/综艺/现在就出发 (2023)/现在就出发.S00E01.2026-10-01.先导片.上.2160p.60fps.mp4",
                        "name": "现在就出发.S00E01.2026-10-01.先导片.上.2160p.60fps.mp4",
                    },
                    {
                        "fid": "f2",
                        "path": "/影视/综艺/现在就出发 (2023)/现在就出发.S04E01.2026-10-10.第1期.上.2160p.60fps.mp4",
                        "name": "现在就出发.S04E01.2026-10-10.第1期.上.2160p.60fps.mp4",
                    },
                    {
                        "fid": "f3",
                        "path": "/影视/综艺/现在就出发 (2023)/现在就出发.2026-10-01.先导片.mp4",
                        "name": "现在就出发.2026-10-01.先导片.mp4",
                    },
                ],
            },
        )
        assert res["total"] == 3
        assert res["needs_confirm_count"] == 1
        by_fid = {it["fid"]: it for it in res["items"]}

        assert by_fid["f1"]["season"] == 0
        assert by_fid["f1"]["episode"] == 131
        assert by_fid["f1"]["target_dir"].endswith("/Season 00")
        assert "S00E131" in by_fid["f1"]["target_name"]
        assert not by_fid["f1"].get("needs_confirm")

        assert by_fid["f2"]["season"] == 4
        assert by_fid["f2"]["episode"] == 1
        assert by_fid["f2"]["target_dir"].endswith("/Season 04")
        assert "S04E01" in by_fid["f2"]["target_name"]
        assert not by_fid["f2"].get("needs_confirm")

        # 歧义项自动保护不移动
        assert by_fid["f3"]["needs_confirm"] is True
        assert by_fid["f3"]["target_path"] == by_fid["f3"]["origin_path"]
