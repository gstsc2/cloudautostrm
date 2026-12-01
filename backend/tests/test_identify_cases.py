"""T1: 媒体识别 40 例参数化回归测试（覆盖剧集/电影/综艺/动漫/多集/预告花絮/追更噪声/边界命名）。"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
import app.models  # noqa: F401
from app.services.monitor_organize import identify


@pytest.fixture(scope="module")
def identify_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    with Session() as db:
        yield db
    engine.dispose()


# (file_name, parent_dir, expected_media_type, expected_season, expected_episode, expected_range, expected_needs_confirm)
IDENTIFY_CASES: list[tuple[str, str, str | None, int | None, int | None, str | None, bool | None]] = [
    # --- 1~10: 核心必测与常见剧集 ---
    ("Nocturne S01E02 - 第 2 集 - 2160p WEB-DL HDR DV H265 DDP 5.1.mkv", "", "tv", 1, 2, None, False),
    ("11.26上.mp4", "", "tv", 1, None, None, True),
    ("预告片-某剧.S01E01.mkv", "", None, None, None, None, True),
    ("庆余年 第01-03集 1080p.mkv", "", "tv", 1, 1, "1-3", True),
    ("Friends.S01E01E02.1080p.BluRay.mkv", "", "tv", 1, 1, "1-2", True),
    ("怪奇物语.S04E05.2160p.UHD.BluRay.x265.mkv", "电视剧/怪奇物语", "tv", 4, 5, None, False),
    ("Breaking.Bad.S05E14.Ozymandias.1080p.BluRay.x264.mkv", "", "tv", 5, 14, None, False),
    ("Game.of.Thrones.S01E09.Baelor.2160p.UHD.mkv", "", "tv", 1, 9, None, False),
    ("The.Last.of.Us.S01E03.1080p.WEB-DL.DDP5.1.H264.mkv", "", "tv", 1, 3, None, False),
    ("三体.Three.Body.S01E30.2023.2160p.WEB-DL.H265.mp4", "", "tv", 1, 30, None, False),
    # --- 11~18: 电影 ---
    ("沙丘2.Dune.Part.Two.2024.2160p.UHD.BluRay.x265.mkv", "电影", "movie", None, None, None, False),
    ("Oppenheimer.2023.2160p.UHD.BluRay.REMUX.HEVC.mkv", "电影", "movie", None, None, None, False),
    ("流浪地球2.The.Wandering.Earth.II.2023.1080p.WEB-DL.mp4", "", "movie", None, None, None, False),
    ("Interstellar.2014.IMAX.2160p.BluRay.x265.mkv", "", "movie", None, None, None, False),
    ("Inception.2010.1080p.BluRay.x264-GROUP.mkv", "", "movie", None, None, None, False),
    ("周处除三害.2023.1080p.WEB-DL.H264.AAC.mp4", "", "movie", None, None, None, False),
    ("Spirited.Away.2001.1080p.BluRay.FLAC.mkv", "电影/动画电影", "movie", None, None, None, False),
    ("疯狂动物城.Zootopia.2016.2160p.HDR.x265.mkv", "电影", "movie", None, None, None, False),
    # --- 19~26: 综艺 / 期号 / 沉浸加更 ---
    ("2026.11.27_沉浸版第7期（上）_4K.mp4", "综艺/后会友期", "tv", 1, 7, None, False),
    ("2026.11.05_第4期（上）_4K.mp4", "综艺/后会友期", "tv", 1, 4, None, False),
    ("2026.11.05_加更版第4期_4K.mp4", "综艺/后会友期", "tv", 1, 4, None, False),
    ("2026.11.05_抢鲜版第4期_4K.mp4", "综艺/后会友期", "tv", 1, 4, None, False),
    ("披荆斩棘 第20240815期 1080p.mp4", "综艺/披荆斩棘", "tv", 1, 20240815, None, False),
    ("你好星期六 第12期 2160p.mp4", "综艺/你好星期六", "tv", 1, 12, None, False),
    ("花儿与少年 第08期（下）4K.mp4", "综艺/花儿与少年", "tv", 1, 8, None, False),
    ("歌手2024 第10期 4K HDR.mp4", "综艺/歌手2024", "tv", 1, 10, None, False),
    # --- 27~32: 动漫 / 字幕组前缀 / 中文季集 ---
    ("[LoliHouse] 葬送的芙莉莲 - 07 [WebRip 1080p HEVC].mkv", "动漫", "tv", 1, 7, None, False),
    ("[ANi] 鬼灭之刃 柱训练篇 - 05 [1080P][Baha].mp4", "动漫", "tv", 1, 5, None, False),
    ("【幻樱字幕组】【进击的巨人】【第04集】【1080P】.mp4", "动漫", "tv", 1, 4, None, False),
    ("凡人修仙传 第120集 4K.mp4", "国漫/凡人修仙传", "tv", 1, 120, None, False),
    ("庆余年 第二季 第15集 2160p.mkv", "电视剧", "tv", 2, 15, None, False),
    ("繁花.EP28.2023.4K.WEB-DL.H265.mp4", "电视剧", "tv", 1, 28, None, False),
    # --- 33~36: 多集区间 & 1x02 格式 ---
    ("Severance.S02E01-E02.2160p.WEB-DL.mkv", "", "tv", 2, 1, "1-2", True),
    ("Silo.S01E03-04.1080p.WEB-DL.mkv", "", "tv", 1, 3, "3-4", True),
    ("Lost.2x05.1080p.BluRay.mkv", "", "tv", 2, 5, None, False),
    ("某古装剧 EP05-EP06 1080p.mp4", "", "tv", 1, 5, "5-6", True),
    # --- 37~40: 非正片（预告/花絮/特辑/彩蛋） ---
    ("先导片-后会友期.4K.mp4", "综艺/后会友期", None, None, None, None, True),
    ("制作特辑.沙丘2.2024.1080p.mkv", "电影", None, None, None, None, True),
    ("花絮_庆余年S02E01.mp4", "电视剧", None, None, None, None, True),
    ("Dune.2024.Official.Trailer.1080p.mp4", "电影", None, None, None, None, True),
]


assert len(IDENTIFY_CASES) == 40


@pytest.mark.parametrize(
    ("file_name", "parent_dir", "exp_mt", "exp_s", "exp_e", "exp_range", "exp_nc"),
    IDENTIFY_CASES,
    ids=[f"case_{i + 1:02d}" for i in range(len(IDENTIFY_CASES))],
)
def test_identify_40_cases(
    identify_db,
    file_name: str,
    parent_dir: str,
    exp_mt: str | None,
    exp_s: int | None,
    exp_e: int | None,
    exp_range: str | None,
    exp_nc: bool | None,
):
    res = identify.identify_file(
        identify_db,
        file_name=file_name,
        parent_dir=parent_dir,
        path_hint=parent_dir,
        use_tmdb=False,
        ai_enabled=False,
    )
    assert res.media_type == exp_mt, f"{file_name}: media_type {res.media_type!r} != {exp_mt!r}"
    assert res.season == exp_s, f"{file_name}: season {res.season!r} != {exp_s!r}"
    assert res.episode == exp_e, f"{file_name}: episode {res.episode!r} != {exp_e!r}"
    assert res.episode_range == exp_range, f"{file_name}: episode_range {res.episode_range!r} != {exp_range!r}"
    if exp_nc is not None:
        assert res.needs_confirm is exp_nc, f"{file_name}: needs_confirm {res.needs_confirm!r} != {exp_nc!r}"
