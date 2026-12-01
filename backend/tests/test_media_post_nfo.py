"""NFO 生成测试：内容字段、路径推导、幂等、异常/越界处理。

约定：NFO 只写本地 STRM 输出目录（`StrmRootDir`），网盘侧一个字节都不写。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.media_post import nfo as nfo_module

MOVIE_DETAILS = {
    "id": 603,
    "title": "黑客帝国",
    "original_title": "The Matrix",
    "release_date": "1999-03-31",
    "runtime": 136,
    "vote_average": 8.2,
    "overview": "程序员发现世界是虚拟的。",
    "genres": [{"name": "动作"}, {"name": "科幻"}],
}

TV_DETAILS = {
    "id": 1399,
    "name": "权力的游戏",
    "original_name": "Game of Thrones",
    "first_air_date": "2011-04-17",
    "vote_average": 8.4,
    "overview": "七大王国的故事。",
    "genres": [{"name": "剧情"}],
    "episode_run_time": [60],
    "seasons_full": [
        {
            "season_number": 1,
            "episodes": [
                {
                    "episode_number": 3,
                    "name": "雪诺大人",
                    "overview": "第三集剧情。",
                    "air_date": "2011-05-01",
                    "runtime": 58,
                    "vote_average": 8.9,
                }
            ],
        }
    ],
}


def _movie_item(**overrides):
    base = dict(
        id=1,
        origin_name="The.Matrix.1999.mkv",
        media_type="movie",
        tmdb_id=603,
        title="黑客帝国",
        year=1999,
        season=None,
        episode=None,
        status="applied",
        action="move",
        target_dir="/媒体库/电影/黑客帝国 (1999)",
        target_name="黑客帝国.The.Matrix.1999.mkv",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _episode_item(season=1, episode=3, **overrides):
    base = dict(
        id=2,
        origin_name="Game.of.Thrones.S01E03.mkv",
        media_type="tv",
        tmdb_id=1399,
        title="权力的游戏",
        year=2011,
        season=season,
        episode=episode,
        status="applied",
        action="move",
        target_dir="/媒体库/电视剧/权力的游戏 (2011)/Season 01",
        target_name="权力的游戏.S01E03.mkv",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture()
def strm_root(tmp_path, monkeypatch):
    root = tmp_path / "strm"
    monkeypatch.setattr(nfo_module, "load_strm_config_snapshot", lambda db: {"strm_root_dir": str(root)})

    def fake_tmdb(db, *, media_type, tmdb_id, force_refresh=False):
        details = {"movie": MOVIE_DETAILS, "tv": TV_DETAILS}.get(media_type)
        return (True, details, [], [], None)

    monkeypatch.setattr(nfo_module, "get_tmdb_detail_cached", fake_tmdb)
    return root


def test_relative_dir_strips_target_root():
    assert nfo_module.relative_dir_of("/媒体库/电影/A", "/媒体库") == "电影/A"
    assert nfo_module.relative_dir_of("媒体库/电影/B", "/媒体库") == "电影/B"
    assert nfo_module.relative_dir_of("/x/y", None) == "x/y"
    assert nfo_module.relative_dir_of("/媒体库/../etc", "/媒体库") is None


def test_movie_nfo_content_and_idempotency(db_session, strm_root):
    log: list[str] = []
    item = _movie_item()
    first = nfo_module.write_nfo_for_items(db_session, [item], log=log, target_root="/媒体库")
    assert first["ok"] is True
    assert first["written"] == 1
    assert first["failed"] == 0

    target = strm_root / "电影" / "黑客帝国 (1999)" / "movie.nfo"
    assert target.exists()
    text = target.read_text(encoding="utf-8")
    assert text.startswith('<?xml version="1.0" encoding="utf-8" standalone="yes"?>')
    assert "<movie>" in text and "</movie>" in text
    assert "<title>黑客帝国</title>" in text
    assert "<originaltitle>The Matrix</originaltitle>" in text
    assert "<year>1999</year>" in text
    assert '<uniqueid type="tmdb" default="true">603</uniqueid>' in text
    assert "<tmdbid>603</tmdbid>" in text
    assert "<rating>8.2</rating>" in text
    assert "<runtime>136</runtime>" in text
    assert "<genre>动作</genre>" in text and "<genre>科幻</genre>" in text

    # 幂等：内容一致不重写
    before = target.stat().st_mtime_ns
    second = nfo_module.write_nfo_for_items(db_session, [item], log=log, target_root="/媒体库")
    assert second["written"] == 0
    assert second["unchanged"] == 1
    assert target.stat().st_mtime_ns == before
    assert target.read_text(encoding="utf-8") == text


def test_tvshow_and_episode_nfo(db_session, strm_root):
    log: list[str] = []
    result = nfo_module.write_nfo_for_items(db_session, [_episode_item()], log=log, target_root="/媒体库")
    assert result["ok"] is True
    assert result["written"] == 2  # tvshow.nfo + 单集 nfo

    show_dir = strm_root / "电视剧" / "权力的游戏 (2011)" / "Season 01"
    tvshow = show_dir.parent / "tvshow.nfo"
    episode = show_dir / "权力的游戏.S01E03.nfo"
    assert tvshow.exists() and episode.exists()

    show_text = tvshow.read_text(encoding="utf-8")
    assert "<tvshow>" in show_text
    assert "<title>权力的游戏</title>" in show_text
    assert "<originaltitle>Game of Thrones</originaltitle>" in show_text
    assert '<uniqueid type="tmdb" default="true">1399</uniqueid>' in show_text

    ep_text = episode.read_text(encoding="utf-8")
    assert "<episodedetails>" in ep_text
    assert "<season>1</season>" in ep_text
    assert "<episode>3</episode>" in ep_text
    assert "<aired>2011-05-01</aired>" in ep_text
    assert "<title>雪诺大人</title>" in ep_text
    assert "<runtime>58</runtime>" in ep_text

    # 同一部剧的两集只写一次 tvshow.nfo
    second = nfo_module.write_nfo_for_items(
        db_session,
        [_episode_item(), _episode_item(id=3, episode=4, target_name="权力的游戏.S01E04.mkv")],
        log=log,
        target_root="/媒体库",
    )
    assert second["written"] == 1  # 只多了 S01E04 的单集 nfo
    assert second["unchanged"] == 2  # tvshow.nfo + S01E03.nfo


def test_skips_items_without_tmdb_data(db_session, strm_root, monkeypatch):
    monkeypatch.setattr(
        nfo_module,
        "get_tmdb_detail_cached",
        lambda db, *, media_type, tmdb_id, force_refresh=False: (True, None, [], [], None),
    )
    log: list[str] = []
    result = nfo_module.write_nfo_for_items(db_session, [_movie_item()], log=log, target_root="/媒体库")
    assert result["written"] == 0
    assert result["skipped"] == 1
    assert any("TMDB" in line for line in log)
    assert not (strm_root / "电影").exists()


def test_skips_unsafe_and_unfinished_items(db_session, strm_root):
    log: list[str] = []
    items = [
        _movie_item(id=10, target_dir="/媒体库/../evil"),
        _movie_item(id=11, status="failed"),
        _movie_item(id=12, action="skip"),
        _movie_item(id=13, tmdb_id=None),
    ]
    result = nfo_module.write_nfo_for_items(db_session, items, log=log, target_root="/媒体库")
    assert result["written"] == 0
    assert result["skipped"] >= 2  # 越界 + 缺 TMDB
    assert not (strm_root.parent / "evil").exists()


def test_write_failure_is_counted_not_raised(db_session, tmp_path, monkeypatch):
    # 让根目录是一个已存在的「文件」，mkdir / 写文件都会失败
    bogus = tmp_path / "not-a-dir"
    bogus.write_text("x", encoding="utf-8")
    monkeypatch.setattr(nfo_module, "load_strm_config_snapshot", lambda db: {"strm_root_dir": str(bogus)})
    monkeypatch.setattr(
        nfo_module,
        "get_tmdb_detail_cached",
        lambda db, *, media_type, tmdb_id, force_refresh=False: (True, MOVIE_DETAILS, [], [], None),
    )
    log: list[str] = []
    result = nfo_module.write_nfo_for_items(db_session, [_movie_item()], log=log, target_root="/媒体库")
    assert result["ok"] is False
    assert result["failed"] == 0  # 目录不可用时直接短路，不算「写入失败」
    assert any("不可用" in line for line in log)


def test_items_looked_up_from_db_by_run(db_session, strm_root):
    """items 为 None 时按 run 从数据库补查计划明细。"""
    from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun

    run = MonitorOrganizeRun(task_id=1, source_id=1, mode="apply", status="running", trigger="manual")
    db_session.add(run)
    db_session.flush()
    db_session.add(
        MonitorOrganizePlanItem(
            run_id=run.id,
            fid="fid-matrix",
            origin_name="The.Matrix.1999.mkv",
            origin_path="/网盘/电影/The.Matrix.1999.mkv",
            action="move",
            status="applied",
            media_type="movie",
            title="黑客帝国",
            year=1999,
            tmdb_id=603,
            target_dir="/媒体库/电影/黑客帝国 (1999)",
            target_name="黑客帝国.The.Matrix.1999.mkv",
        )
    )
    db_session.flush()

    log: list[str] = []
    result = nfo_module.write_nfo_for_items(
        db_session, None, log=log, run=SimpleNamespace(id=run.id), target_root="/媒体库"
    )
    assert result["written"] == 1
    assert (strm_root / "电影" / "黑客帝国 (1999)" / "movie.nfo").exists()


def test_empty_items_and_no_run_is_noop(db_session, strm_root):
    result = nfo_module.write_nfo_for_items(db_session, [], log=[], run=None)
    assert result["ok"] is True
    assert result["written"] == 0
