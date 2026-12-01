from __future__ import annotations

from app.schemas.task import DramaUpdateProgressOut
from app.services.drama_update_progress import apply_library_fallback


def _unavailable(tmdb_season=1, tmdb_episode=12, reason="快照未记录已存最新集数") -> DramaUpdateProgressOut:
    return DramaUpdateProgressOut(
        available=False,
        tmdb_season=tmdb_season,
        tmdb_episode=tmdb_episode,
        snapshot_captured_at=None,
        reason=reason,
    )


def test_library_fallback_fills_when_snapshot_empty():
    out = apply_library_fallback(_unavailable(), library_episode_numbers=[1, 2, 3])
    assert out.available is True
    assert out.saved_season == 1
    assert out.saved_episode == 3
    assert out.behind_episodes == 9
    assert out.is_latest is False
    assert "媒体库缓存" in (out.reason or "")


def test_library_fallback_marks_latest_when_all_aired_present():
    out = apply_library_fallback(_unavailable(tmdb_episode=12), library_episode_numbers=list(range(1, 13)))
    assert out.available is True
    assert out.saved_episode == 12
    assert out.behind_episodes == 0
    assert out.is_latest is True


def test_library_fallback_caps_at_tmdb_episode_for_variety_per_file():
    """综艺「每文件一集」库内集号可能超过已播期数，按已播封顶避免显示 36/12。"""
    out = apply_library_fallback(_unavailable(tmdb_episode=12), library_episode_numbers=list(range(1, 37)))
    assert out.saved_episode == 12
    assert out.behind_episodes == 0
    assert out.is_latest is True


def test_library_fallback_noop_when_available():
    ok = DramaUpdateProgressOut(
        available=True,
        tmdb_season=1,
        tmdb_episode=12,
        saved_season=1,
        saved_episode=5,
        behind_episodes=7,
        is_latest=False,
    )
    out = apply_library_fallback(ok, library_episode_numbers=[1, 2, 3, 9])
    assert out is ok


def test_library_fallback_noop_without_rows_or_tmdb():
    empty = _unavailable()
    assert apply_library_fallback(empty, library_episode_numbers=[]) is empty
    assert apply_library_fallback(empty, library_episode_numbers=None) is empty
    no_ep = _unavailable(tmdb_season=None, tmdb_episode=None)
    assert apply_library_fallback(no_ep, library_episode_numbers=[1, 2]) is no_ep
