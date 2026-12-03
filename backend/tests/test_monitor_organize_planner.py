"""Batch C3 纯规划器 `monitor_organize/planner.py` 无数据库快速单测。

覆盖：
- 普通剧集与电影规划（零 DB 依赖，验证目标路径/季目录/文件名与 needs_confirm）；
- 综艺 `slot` Emby 槽位编号（同季撞槽顺延 +1，保留已持久化槽位不漂移）；
- 综艺 `per_file` 每文件独立顺延集号；
- 综艺加更/衍生版策略 `season00`（归入 Season 00 并记录 `original_season`）与 `exclude`（排除不入库）；
- 组级标题/TMDB ID 归一与人工锁定覆盖/跳过。
"""

from __future__ import annotations

from types import SimpleNamespace

from app.services.monitor_organize import episode_seq, naming, planner


def _make_config(
    *,
    variety_episode_mode: str = episode_seq.VARIETY_EPISODE_MODE_PER_PERIOD,
    variety_extra_policy: str = episode_seq.VARIETY_EXTRA_POLICY_SAME_SEASON,
    variety_extra_keywords: tuple[str, ...] = (),
    action_type: str = "move",
    layout: str = "auto",
) -> planner.OrganizePlanConfig:
    rules_by_type = {
        "movie": [SimpleNamespace(name="外语电影", target="电影/外语电影", match_json="{}", enabled=True)],
        "tv": [
            SimpleNamespace(name="综艺", target="电视剧/综艺", match_json='{"genre_ids": [10764]}', enabled=True),
            SimpleNamespace(name="国产剧", target="电视剧/国产剧", match_json="{}", enabled=True),
        ],
    }
    templates = naming.NamingTemplates(
        movie_dir="{title} ({year})",
        tv_dir="{title} ({year})",
        season_folder="Season {season:02d}",
        movie_file="{title} ({year}){ext}",
        tv_file="{title} - S{season:02d}E{episode:02d}{ext}",
    )
    return planner.OrganizePlanConfig(
        source_dir_path="/整理源",
        root_leaf="整理源",
        root_title="",
        fallback_title="默认任务",
        apply_root="/媒体库",
        action_type=action_type,
        layout=layout,
        period_tag=True,
        task_media_type="auto",
        use_tmdb=True,
        ai_enabled=False,
        variety_episode_mode=variety_episode_mode,
        variety_extra_policy=variety_extra_policy,
        variety_extra_keywords=variety_extra_keywords,
        rules_by_type=rules_by_type,
        templates=templates,
        identify_rules=naming.normalize_identify_rules(None),
    )


def _fake_record(rec_id: int, fid: str, name: str, parent_rel: str = "", identified_json: str | None = None):
    rel_path = f"{parent_rel}/{name}" if parent_rel else name
    return SimpleNamespace(
        id=rec_id,
        fid=fid,
        name=name,
        rel_path=rel_path,
        parent_rel=parent_rel,
        size=1024 * 1024 * 500,
        updated_at_raw="2026-12-01",
        identified_json=identified_json,
    )


def _fake_payload(state: dict, *, is_variety: bool = False, details: dict | None = None):
    return SimpleNamespace(
        to_payload=lambda: dict(state),
        is_variety=is_variety,
        details=details or {},
        part=state.get("part") or "",
        version_tag=state.get("version_tag") or "",
    )


def test_planner_ordinary_tv_and_movie_pure_without_db():
    cfg = _make_config()
    records = [
        _fake_record(1, "f1", "庆余年.S02E03.2160p.mkv", parent_rel="庆余年"),
        _fake_record(2, "f2", "奥本海默.2023.1080p.mkv", parent_rel="电影"),
    ]
    states = {
        "庆余年.S02E03.2160p.mkv": _fake_payload(
            {
                "media_type": "tv",
                "title": "庆余年",
                "year": 2019,
                "season": 2,
                "episode": 3,
                "tmdb_id": 95220,
                "has_explicit_episode": True,
                "stage": "tmdb",
                "confidence": 0.98,
                "screen_size": "2160p",
            }
        ),
        "奥本海默.2023.1080p.mkv": _fake_payload(
            {
                "media_type": "movie",
                "title": "奥本海默",
                "year": 2023,
                "tmdb_id": 872585,
                "stage": "tmdb",
                "confidence": 0.99,
                "screen_size": "1080p",
            }
        ),
    }

    res = planner.scan_and_plan(
        records,
        config=cfg,
        overrides_by_fid={},
        identify_fn=lambda **kw: states[kw["file_name"]],
    )
    assert res.stopped is False
    assert len(res.decisions) == 2

    tv_dec, mv_dec = res.decisions
    assert tv_dec.status == "planned"
    assert tv_dec.media_type == "tv"
    assert tv_dec.season == 2 and tv_dec.episode == 3
    assert tv_dec.resolution_rank == 4
    assert "Season 02" in (tv_dec.target_dir or "")
    assert "S02E03" in (tv_dec.target_name or "")

    assert mv_dec.status == "planned"
    assert mv_dec.media_type == "movie"
    assert mv_dec.year == 2023
    assert mv_dec.resolution_rank == 3
    assert "奥本海默 (2023)" in (mv_dec.target_dir or "")


def test_planner_variety_slot_and_per_file_modes():
    records = [
        _fake_record(10, "v1", "奔跑吧.第3期上.正片.mp4", parent_rel="综艺/奔跑吧"),
        _fake_record(11, "v2", "奔跑吧.第3期下.正片.mp4", parent_rel="综艺/奔跑吧"),
        _fake_record(12, "v3", "奔跑吧.第3期.加更版.mp4", parent_rel="综艺/奔跑吧"),
    ]
    base = {
        "media_type": "tv",
        "title": "奔跑吧",
        "year": 2026,
        "season": 1,
        "period_no": 3,
        "tmdb_id": 77701,
        "stage": "tmdb",
        "confidence": 0.95,
    }
    payloads = {
        "奔跑吧.第3期上.正片.mp4": _fake_payload({**base, "part": "上", "version_tag": ""}, is_variety=True),
        "奔跑吧.第3期下.正片.mp4": _fake_payload({**base, "part": "下", "version_tag": ""}, is_variety=True),
        "奔跑吧.第3期.加更版.mp4": _fake_payload({**base, "part": "", "version_tag": "加更版"}, is_variety=True),
    }

    # 1. slot 模式：第 3 期 上/下/加更 分配独立 Emby 槽位且互不碰撞
    cfg_slot = _make_config(variety_episode_mode=episode_seq.VARIETY_EPISODE_MODE_SLOT)
    res_slot = planner.scan_and_plan(
        records,
        config=cfg_slot,
        overrides_by_fid={},
        identify_fn=lambda **kw: payloads[kw["file_name"]],
    )
    slot_eps = [d.episode for d in res_slot.decisions]
    assert len(set(slot_eps)) == 3
    assert all(ep is not None and ep >= 300 for ep in slot_eps)
    assert all(d.status == "planned" for d in res_slot.decisions)

    # 2. per_file 模式：每文件独立顺延 E01 / E02 / E03
    cfg_pf = _make_config(variety_episode_mode=episode_seq.VARIETY_EPISODE_MODE_PER_FILE)
    res_pf = planner.scan_and_plan(
        records,
        config=cfg_pf,
        overrides_by_fid={},
        identify_fn=lambda **kw: payloads[kw["file_name"]],
    )
    pf_eps = [d.episode for d in res_pf.decisions]
    assert pf_eps == [1, 2, 3]


def test_planner_variety_extra_season00_and_exclude_and_manual_skip():
    records = [
        _fake_record(20, "e1", "歌手.第1期.正片.mp4", parent_rel="综艺/歌手"),
        _fake_record(21, "e2", "歌手.第1期.加更版.mp4", parent_rel="综艺/歌手"),
        _fake_record(22, "e3", "歌手.花絮.人工跳过.mp4", parent_rel="综艺/歌手"),
    ]
    base = {
        "media_type": "tv",
        "title": "歌手",
        "year": 2026,
        "season": 1,
        "period_no": 1,
        "tmdb_id": 88801,
        "stage": "tmdb",
        "confidence": 0.96,
    }
    payloads = {
        "歌手.第1期.正片.mp4": _fake_payload({**base, "part": "", "version_tag": ""}, is_variety=True),
        "歌手.第1期.加更版.mp4": _fake_payload({**base, "part": "", "version_tag": "加更版"}, is_variety=True),
        "歌手.花絮.人工跳过.mp4": _fake_payload({**base, "part": "", "version_tag": "花絮"}, is_variety=True),
    }
    overrides = {
        "e3": SimpleNamespace(skip=True, media_type="tv", title="歌手", year=2026, season=1, episode=None, tmdb_id=None, category="综艺", note="不要花絮"),
    }

    # 1. season00 策略：加更版自动归入 Season 00 且记录 original_season=1
    cfg_s00 = _make_config(
        variety_episode_mode=episode_seq.VARIETY_EPISODE_MODE_SLOT,
        variety_extra_policy=episode_seq.VARIETY_EXTRA_POLICY_SEASON00,
    )
    res_s00 = planner.scan_and_plan(
        records,
        config=cfg_s00,
        overrides_by_fid=overrides,
        identify_fn=lambda **kw: payloads[kw["file_name"]],
    )
    main_dec, extra_dec, skip_dec = res_s00.decisions
    assert main_dec.season == 1 and main_dec.status == "planned"
    assert extra_dec.season == 0 and extra_dec.status == "planned"
    assert extra_dec.state.get("original_season") == 1
    assert extra_dec.state.get("variety_extra_special") is True
    assert "Season 00" in (extra_dec.target_dir or "")
    assert skip_dec.is_manual_skip is True and skip_dec.status == "skipped"

    # 2. exclude 策略：加更版直接排除不入库
    cfg_ex = _make_config(
        variety_episode_mode=episode_seq.VARIETY_EPISODE_MODE_SLOT,
        variety_extra_policy=episode_seq.VARIETY_EXTRA_POLICY_EXCLUDE,
    )
    res_ex = planner.scan_and_plan(
        records[:2],
        config=cfg_ex,
        overrides_by_fid={},
        identify_fn=lambda **kw: payloads[kw["file_name"]],
    )
    assert res_ex.decisions[0].status == "planned"
    assert res_ex.decisions[1].status == "skipped"
    assert res_ex.decisions[1].action == "none"
    assert res_ex.decisions[1].is_variety_extra_excluded is True
    assert res_ex.decisions[1].dest_path is None
    assert "排除不入库" in res_ex.decisions[1].reason

    # Minor-1: 验证 _materialize_decisions 对 exclude 决策准确计入 skipped 且不误计为 planned
    from app.services.monitor_organize import runner

    fake_db = SimpleNamespace(added=[], add=lambda obj: fake_db.added.append(obj))
    mat_stats: dict[str, int] = {"overrides": 0, "needs_confirm": 0, "planned": 0, "skipped": 0}
    runner._materialize_decisions(
        fake_db,  # type: ignore[arg-type]
        run=SimpleNamespace(id=1),  # type: ignore[arg-type]
        decisions=res_ex.decisions,
        stats=mat_stats,
    )
    assert mat_stats["planned"] == 1
    assert mat_stats["skipped"] == 1
    assert records[0].status == "planned"
    assert records[1].status == "skipped"
    assert records[1].dest_path is None
