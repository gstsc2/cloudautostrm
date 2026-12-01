"""T16 & T17 回归测试：单次 fetch 硬超时、fetch 后补 emit、候选预览递增、T4 守门不回退。"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import patch

from app.schemas.task_browse import SharePreviewBatchItemOut, SharePreviewBatchOut
from app.services import drama_share_autoupdate


def test_t16_single_fetch_timeout_continues_next_keyword_and_emits_monotonic(db_session):
    events: list[tuple[str, str | None, int | None, int | None]] = []

    def _fake_fetch(_db, *, keyword: str, deep: int = 0, drive_type=None):
        if keyword == "慢关键词":
            time.sleep(2.0)
            return ([], False, None)
        return (
            [
                {"shareurl": "https://115cdn.com/s/swfast001", "taskname": "好剧 S01E05"},
                {"shareurl": "https://115cdn.com/s/swfast002", "taskname": "好剧 S01E06"},
            ],
            False,
            None,
        )

    t0 = time.monotonic()
    with patch.object(drama_share_autoupdate, "fetch_task_suggestions", side_effect=_fake_fetch):
        filtered, _changed, stats = drama_share_autoupdate._search_candidates(
            db_session,
            names=["慢关键词", "好剧"],
            allowed_drives={"115"},
            on_progress=lambda stage, progress=None, done=None, total=None: events.append(
                (stage, progress, done, total)
            ),
            deep=0,
            deadline_mono=time.monotonic() + 10.0,
            fetch_timeout_s=1.0,
        )
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, f"单次 fetch 硬超时应 ~1s 截断并继续下一词，实际耗时 {elapsed:.2f}s"
    assert stats["fetch_timeout"] is True
    assert stats["budget_exhausted"] is False
    assert stats["fetched_total"] == 2
    assert len(filtered) == 2

    search_dones = [d for s, _m, d, _t in events if s.startswith("search:") and d is not None]
    assert search_dones == sorted(search_dones), f"search done 应单调递增: {events}"
    assert max(search_dones) == 2
    assert any("单次检索超时" in (m or "") for _s, m, _d, _t in events)
    assert any("已采集 2 条" in (m or "") for _s, m, _d, _t in events)


def test_t16_preview_candidates_emit_per_candidate_and_t4_guard_preserved(db_session):
    events: list[tuple[str, str | None, int | None, int | None]] = []
    task = SimpleNamespace(
        id=3,
        task_uid="uid-hh",
        taskname="后会友期",
        task_type="drama",
        shareurl="https://115cdn.com/s/c9a1e7d398af",
        shareurl_ban=False,
        extra_json=json.dumps(
            {
                "auto_search": {
                    "enabled": True,
                    "preferred_drives": ["115"],
                    "allow_downgrade": False,
                    "fetch_timeout_s": 5.0,
                }
            },
            ensure_ascii=False,
        ),
        tmdb_id=None,
    )

    cur_item = SharePreviewBatchItemOut(
        shareurl="https://115cdn.com/s/c9a1e7d398af",
        drive_type="115",
        ok=True,
        video_count=37,
        total_bytes=int(182.8 * (1024**3)),
        max_file_size=int(8.64 * (1024**3)),
        latest_video={"name": "2026.11.27_沉浸版第7期（上）_4K.mp4", "size": int(8.64 * (1024**3))},
        sample_names=["2026.11.27_沉浸版第7期（上）_4K.mp4"],
    )
    low_item = SharePreviewBatchItemOut(
        shareurl="https://115cdn.com/s/36f5f0a2e746",
        drive_type="115",
        ok=True,
        video_count=2,
        total_bytes=int(2.3 * (1024**3)),
        max_file_size=int(1.26 * (1024**3)),
        latest_video={"name": "20261128第8期上.mp4", "size": int(1.26 * (1024**3))},
        sample_names=["20261128第8期上.mp4", "20261128第8期下.mp4"],
    )

    def _fake_preview(_db, urls, *, on_progress=None, **_kwargs):
        out = {}
        total = max(1, len(urls))
        for idx, u in enumerate(urls, start=1):
            out[u] = cur_item if u == cur_item.shareurl else low_item
            if callable(on_progress):
                on_progress(idx, total, u)
        return out, False

    def _fake_fetch(_db, *, keyword: str, deep: int = 0, drive_type=None):
        return (
            [
                {
                    "shareurl": "https://115cdn.com/s/36f5f0a2e746",
                    "taskname": "后会友期 更新至第8期",
                    "datetime": "2026-11-28 20:00:00",
                }
            ],
            False,
            None,
        )

    with (
        patch.object(drama_share_autoupdate, "fetch_task_suggestions", side_effect=_fake_fetch),
        patch.object(drama_share_autoupdate, "_preview_by_shareurl", side_effect=_fake_preview),
    ):
        res = drama_share_autoupdate.resolve_drama_shareurl_update(
            db_session,
            task,
            respect_toggle=False,
            on_progress=lambda stage, progress=None, done=None, total=None: events.append(
                (stage, progress, done, total)
            ),
            trigger="manual",
        )

    assert res["updated"] is False
    assert res["reason"] == "skip_downgrade"
    assert task.shareurl == "https://115cdn.com/s/c9a1e7d398af"
    assert any(s == "preview:36f5f0a2" and d == 1 and t == 1 for s, _m, d, t in events), events
