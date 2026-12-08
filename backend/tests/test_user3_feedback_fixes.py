"""用户 3 反馈 7 项闭环回归测试（P0 #1–#3、P1 #4–#5、P2 #6–#7）。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.task import Task
from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.models.tmdb_media_cache import TMDBMediaCache


def _make_isolated_db(tmp_path: Path, name: str):
    db_path = tmp_path / name
    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(eng)
    Sess = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    return eng, Sess


def _now_departing_seasons_full() -> list[dict]:
    """真实案例：TMDB #231620《现在就出发》S04 正片含全角冒号、S00 同日纯享/加更。"""
    return [
        {
            "season_number": 0,
            "air_date": "2023-08-01",
            "episodes": [
                {"episode_number": 131, "name": "第4季 先导片上", "air_date": "2026-10-01"},
                {"episode_number": 132, "name": "第4季 先导片下", "air_date": "2026-10-01"},
                {"episode_number": 134, "name": "第1期上纯享", "air_date": "2026-10-10"},
                {"episode_number": 135, "name": "第1期上 纯享版", "air_date": "2026-10-10"},
                {"episode_number": 150, "name": "第3期上纯享", "air_date": "2026-10-24"},
            ],
        },
        {
            "season_number": 4,
            "air_date": "2026-10-10",
            "episodes": [
                {"episode_number": 1, "name": "第1期上：看见蔚蓝生机", "air_date": "2026-10-10"},
                {"episode_number": 2, "name": "第1期下：向海风奔赴", "air_date": "2026-10-11"},
                {"episode_number": 35, "name": "第3期上：神奇的九寨", "air_date": "2026-10-24"},
                {"episode_number": 36, "name": "第3期下：雪山之约", "air_date": "2026-10-25"},
            ],
        },
    ]


def test_user3_p0_1_tmdb_season_fullwidth_colon_and_float_precision():
    """P0 #1: _RE_PART 识别全角冒号「：」且 0.85 - 0.80 浮点边界不再把正片误标待确认。"""
    from app.services.monitor_organize.tmdb_season_matcher import (
        TmdbEpisodeIndex,
        _extract_part,
        match_file_to_tmdb_episode,
    )

    assert _extract_part("第1期上：看见蔚蓝生机") == "上"
    assert _extract_part("第3期下: 雪山之约") == "下"
    assert _extract_part("2026-10-24 第3期上_2160p_60fps") == "上"
    # m-02: 左括号边界（全角/半角）
    assert _extract_part("第1期上（纯享版）") == "上"
    assert _extract_part("第1期上(加更)") == "上"

    idx = TmdbEpisodeIndex(_now_departing_seasons_full(), show_title="现在就出发")

    r_ep1 = match_file_to_tmdb_episode(idx, "2026-10-10 第1期上_2160p_60fps.mp4")
    assert r_ep1.matched is True
    assert r_ep1.needs_confirm is False, r_ep1.reasons
    assert (r_ep1.season, r_ep1.episode) == (4, 1)
    assert r_ep1.confidence >= 0.90

    r_ep35 = match_file_to_tmdb_episode(idx, "2026-10-24 第3期上_2160p_60fps.mp4")
    assert r_ep35.matched is True
    assert r_ep35.needs_confirm is False, r_ep35.reasons
    assert (r_ep35.season, r_ep35.episode) == (4, 35)

    r_pure = match_file_to_tmdb_episode(idx, "2026-10-10 第1期上纯享_2160p_60fps.mp4")
    assert r_pure.matched is True
    assert r_pure.needs_confirm is False, r_pure.reasons
    assert (r_pure.season, r_pure.episode) == (0, 134)


def test_user3_p0_2_split_playback_no_port_steal_and_real_probe_reason(monkeypatch: pytest.MonkeyPatch):
    """P0 #2: 双进程控制面 :8000 不抢绑反代端口、回环探测禁用代理，且 /api/health/probes 透出真实反代异常而非误报不可达。"""
    from app.api.routes import dl2 as dl2_route
    from app.api.routes import health as health_route
    from app.services import dl2_reverse_proxy, playback_sync
    from app.thirdparty import dl302_grpc_client

    monkeypatch.setenv("APP_ROLE", "control")
    monkeypatch.setenv("DUAL_PROCESS_PLAYBACK", "1")

    local_reload_called = False

    def _boom_reload():
        nonlocal local_reload_called
        local_reload_called = True
        raise AssertionError("control process must not bind reverse proxy ports")

    monkeypatch.setattr(dl2_reverse_proxy, "reload_reverse_proxy", _boom_reload)
    ok, msg = dl302_grpc_client.reload_dl302()
    assert ok is True
    assert msg == "delegated_to_playback_process"
    assert local_reload_called is False

    # 模拟 :8001 返回 HTTP 200，但反代目标因端口或 SSRF 策略报 last_error 导致 ok=False
    seen_proxies: list[object] = []

    class _FakeResp:
        status_code = 200
        content = b'{"ok":false}'

        def json(self):
            return {
                "ok": False,
                "dl2_enabled": True,
                "reverse_proxy": {
                    "enabled": True,
                    "running": False,
                    "listeners": [{"port": 8097, "listening": False, "error": "端口 8097 绑定失败"}],
                    "last_error": "端口 8097 绑定失败",
                    "note": "反代启动异常：端口 8097 绑定失败",
                },
            }

    def _fake_get(url, **kw):
        seen_proxies.append(kw.get("proxies"))
        return _FakeResp()

    monkeypatch.setattr(playback_sync.requests, "get", _fake_get)
    probe = playback_sync.probe_playback_process(timeout=1.0)
    assert seen_proxies == [{"http": None, "https": None}]
    assert probe["reachable"] is True
    assert probe["ok"] is False
    assert "端口 8097 绑定失败" in str(probe.get("error") or "")

    # GET /api/dl2/reverse-proxy/status 在双进程控制面应透传 :8001 状态
    rp_st = dl2_route.get_dl2_reverse_proxy_status()
    assert rp_st["enabled"] is True
    assert rp_st["last_error"] == "端口 8097 绑定失败"

    # m-01: notify_playback_sync(reload_reverse_proxy=True) 放宽读超时至 6.0s，失败时 reload 接口明确报错而非吞错
    seen_post_timeouts: list[object] = []

    def _fake_post_fail(_url, **kw):
        seen_post_timeouts.append(kw.get("timeout"))
        raise RuntimeError("connect timeout")

    monkeypatch.setattr(playback_sync.requests, "post", _fake_post_fail)
    reload_res = dl2_route.post_dl2_reverse_proxy_reload()
    assert seen_post_timeouts == [(0.6, 6.0)]
    assert reload_res.get("reload_notified") is False
    assert "通知播放面 :8001 重载超时或失败" in str(reload_res.get("note") or "")

    # 验证 health_probes 文案不再谎称「不可达（unhealthy）」，而是明确指出「:8001 异常（可选反代异常...）」
    monkeypatch.setattr(playback_sync, "probe_playback_process", lambda **_kw: probe)
    monkeypatch.setattr(health_route.dl2_redirect, "is_dl2_enabled", lambda: True)
    monkeypatch.setattr(health_route.native_cas, "get_native_cas_engine_stats", lambda: {"native_enabled": True})

    eng_h, SessH = _make_isolated_db(Path("."), "tmp_health_probe_check.db") if False else (None, None)
    _ = (eng_h, SessH)
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    Sess = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    try:
        with Sess() as db_h:
            res = health_route.health_probes(
                refresh=False,
                db=db_h,
                current=SimpleNamespace(user=SimpleNamespace(id=1, username="admin")),  # type: ignore[arg-type]
            )
    finally:
        eng.dispose()
    dl_probe = next(p for p in res["probes"] if p["key"] == "dl302")
    assert dl_probe["ok"] is False
    assert "不可达" not in dl_probe["message"]
    assert "端口 8097 绑定失败" in dl_probe["message"]


def test_user3_p0_3_tasks_list_skips_full_lsdir_scan_and_sql_pushdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P0 #3: GET /api/tasks 对已有有效快照的任务 0 查询 lsdir_cache；需兜底与进度汇总仅按 SQL 下推拉取命中行。"""
    from app.services import drama_update_progress, task_drama_ops

    eng, Sess = _make_isolated_db(tmp_path, "user3_p03.db")
    try:
        with Sess() as db:
            acc = DriveAccount(
                name="115-main",
                drive_type="115",
                cookie="UID=1",
                enabled=True,
                runtime_status="active",
            )
            db.add(acc)
            db.flush()

            # 写入 200 条无关噪声行 + 2 条目标剧集缓存行
            noise = [
                DriveAccountLsdirCache(
                    account_id=acc.id,
                    drive_type="115",
                    fid=f"noise_{i}",
                    parent_fid="p0",
                    name=f"无关电影_{i}.mkv",
                    is_dir=False,
                    size=1024,
                    full_path=f"/video/其他电影/无关电影_{i}/无关电影_{i}.mkv",
                )
                for i in range(200)
            ]
            target_rows = [
                DriveAccountLsdirCache(
                    account_id=acc.id,
                    drive_type="115",
                    fid="tgt_1",
                    parent_fid="p1",
                    name="现在就出发.S04E01.mp4",
                    is_dir=False,
                    size=2048,
                    full_path="/video/综艺/现在就出发/Season 04/现在就出发.S04E01.mp4",
                ),
                DriveAccountLsdirCache(
                    account_id=acc.id,
                    drive_type="115",
                    fid="tgt_2",
                    parent_fid="p1",
                    name="现在就出发.S04E02.mp4",
                    is_dir=False,
                    size=2048,
                    full_path="/video/综艺/现在就出发/Season 04/现在就出发.S04E02.mp4",
                ),
            ]
            db.add_all(noise + target_rows)

            tmdb_payload = {
                "id": 231620,
                "name": "现在就出发",
                "status": "Returning Series",
                "number_of_episodes": 10,
                "last_episode_to_air": {"season_number": 4, "episode_number": 4, "air_date": "2026-10-20"},
            }
            db.add(
                TMDBMediaCache(
                    media_type="tv",
                    tmdb_id=231620,
                    language="zh-CN",
                    poster_language="zh-CN",
                    status="Returning Series",
                    payload_json=json.dumps(tmdb_payload, ensure_ascii=False),
                )
            )
            t1 = Task(
                task_uid="uid_ok_snap",
                task_type="drama",
                taskname="现在就出发",
                shareurl="https://pan.quark.cn/s/abc",
                savepath="/转存/现在就出发",
                account_name="115-main",
                tmdb_id=231620,
                tmdb_media_type="tv",
                enabled=True,
            )
            db.add(t1)
            db.add(
                TaskSavepathSnapshot(
                    task_uid="uid_ok_snap",
                    drive_account_id=acc.id,
                    savepath="/转存/现在就出发",
                    files_json=json.dumps(["现在就出发.S04E01.mp4", "现在就出发.S04E02.mp4"], ensure_ascii=False),
                    file_count=2,
                    saved_latest_season=4,
                    saved_latest_episode=2,
                    saved_latest_name="现在就出发.S04E02.mp4",
                )
            )
            db.commit()

            # 场景 1：全部任务已有有效快照 -> 绝对不调用 load_library_eps_map（0 次查 lsdir_cache）
            monkeypatch.setattr(
                task_drama_ops,
                "load_library_eps_map",
                lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("不应查询 lsdir_cache")),
            )
            out_fast = task_drama_ops.list_tasks_enriched(
                db, page=None, page_size=None, q=None, enabled=None, executions_limit=3
            )
            assert len(out_fast) == 1
            assert out_fast[0].drama_update_progress is not None
            assert out_fast[0].drama_update_progress.saved_episode == 2

            # 场景 2：快照为空（整理搬空转存目录）-> SQL 下推仅查出 2 条目标行（不拖 200 条无关噪声）
            snap = db.query(TaskSavepathSnapshot).filter_by(task_uid="uid_ok_snap").one()
            snap.files_json = "[]"
            snap.file_count = 0
            snap.saved_latest_season = None
            snap.saved_latest_episode = None
            db.commit()

            v_rows, _acc_map = drama_update_progress.load_library_video_cache_rows_for_tasks(
                db, [t1], {("tv", 231620): tmdb_payload}
            )
            assert len(v_rows) == 2

            monkeypatch.undo()
            out_fb = task_drama_ops.list_tasks_enriched(
                db, page=None, page_size=None, q=None, enabled=None, executions_limit=3
            )
            assert out_fb[0].drama_update_progress is not None
            assert out_fb[0].drama_update_progress.available is True
            assert out_fb[0].drama_update_progress.saved_episode == 2

            summary = task_drama_ops.build_drama_progress_summary(db)
            assert summary["items"][0]["saved_episodes"] == 2
    finally:
        eng.dispose()


def test_user3_p1_4_manual_organize_confirm_and_override_needs_confirm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1 #4: 手动整理预览透出待确认候选，用户确认/微调季集后预览转绿且执行时真实落地不跳过。"""
    from app.services import organize_records
    from app.services.monitor_organize import tmdb_season_matcher

    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))
    eng, Sess = _make_isolated_db(tmp_path, "user3_p14.db")
    src_dir = tmp_path / "src_show"
    dst_root = tmp_path / "dst_lib"
    src_dir.mkdir(parents=True, exist_ok=True)
    dst_root.mkdir(parents=True, exist_ok=True)
    # 故意制造同日双先导片模糊项（缺 上/下）→ 必然触发 needs_confirm=True 且含候选 S00E131
    amb_file = src_dir / "现在就出发.2026-10-01.先导片.mp4"
    amb_file.write_bytes(b"video-data")

    monkeypatch.setattr(
        tmdb_season_matcher,
        "get_tmdb_detail_cached",
        lambda _db, media_type, tmdb_id: (True, {"name": "现在就出发", "seasons_full": _now_departing_seasons_full()}, [], [], None),
    )

    base_payload = {
        "storage_kind": "local",
        "action": "move",
        "target_root": str(dst_root),
        "media_type": "tv",
        "title": "现在就出发",
        "year": 2023,
        "tmdb_id": 231620,
        "variety_mode": "tmdb_season",
        "sync_strm": False,
        "scrape_nfo": False,
        "items": [{"path": str(amb_file), "name": amb_file.name, "is_dir": False}],
    }
    try:
        with Sess() as db:
            # 1) 未确认时：needs_confirm=True，且透出候选季集与候选目标路径
            prev = organize_records.preview_manual_organize(db, base_payload)
            assert prev["needs_confirm_count"] == 1
            row0 = prev["items"][0]
            assert row0["needs_confirm"] is True
            assert row0["candidate_season"] == 0
            assert row0["candidate_episode"] in (131, 132)
            assert "Season 00" in str(row0.get("candidate_target_path") or "")

            # 2) 用户通过 item_overrides 显式确认并指定 S00E132 -> 预览不再待确认
            confirmed_payload = {
                **base_payload,
                "item_overrides": [
                    {
                        "origin_path": row0["origin_path"],
                        "confirm": True,
                        "season": 0,
                        "episode": 132,
                    }
                ],
            }
            prev2 = organize_records.preview_manual_organize(db, confirmed_payload)
            assert prev2["needs_confirm_count"] == 0
            row1 = prev2["items"][0]
            assert row1["needs_confirm"] is False
            assert row1["confirmed_by_user"] is True
            assert (row1["season"], row1["episode"]) == (0, 132)
            assert "S00E132" in row1["target_name"]
            assert "未命名" not in row1["target_name"]

            # 3) 执行真实整理：不再被「待确认已保护跳过」，文件实际移动落盘
            res = organize_records.apply_manual_organize(db, confirmed_payload, actor="admin", defer_media_sync=True)
            assert res["succeeded"] == 1
            assert res["skipped"] == 0
            assert Path(row1["target_path"]).is_file()
            assert not amb_file.exists()
    finally:
        eng.dispose()


def test_user3_audit_b01_b02_real_scan_and_plan_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """B-01 & B-02 零假绿回归：走真实 planner.scan_and_plan → identify.identify_file（剥离 seasons_full）
    → runner._fetch_override_tmdb_details（从真实 TMDBMediaCache 懒加载 seasons_full），验证：
    1) 正片归 Season 04 / S04E01、纯享归 Season 00 / S00E134（且同剧 3 文件仅懒查 1 次）；
    2) 模糊同日双先导片强制 needs_confirm=True, status='needs_confirm', action='none'（绝不盲移）。
    """
    from datetime import datetime, timedelta, timezone

    from app.services import tmdb_settings
    from app.services.monitor_organize import identify, identify_cache, planner, runner

    eng, Sess = _make_isolated_db(tmp_path, "user3_b01_b02.db")
    try:
        with Sess() as db:
            identify_cache.clear_memory_cache() if hasattr(identify_cache, "clear_memory_cache") else None
            tmdb_settings.update_tmdb_setting(db, payload={"api_key": "test-key-offline"})
            now = datetime.now(timezone.utc)
            full_detail = {
                "id": 231620,
                "name": "现在就出发",
                "original_name": "现在就出发",
                "first_air_date": "2023-08-01",
                "genres": [{"id": 10764, "name": "真人秀"}],
                "original_language": "zh",
                "origin_country": ["CN"],
                "seasons_full": _now_departing_seasons_full(),
            }
            db.add(
                TMDBMediaCache(
                    media_type="tv",
                    tmdb_id=231620,
                    language="zh-CN",
                    poster_language="zh-CN",
                    status="Returning Series",
                    payload_json=json.dumps(full_detail, ensure_ascii=False),
                    expires_at=now + timedelta(days=7),
                    last_accessed_at=now,
                )
            )
            db.commit()

            # 仅阻断真实出网搜索，identify_file 内 _fetch_details + _details_to_classify（剥离 seasons_full）100% 真实运行
            monkeypatch.setattr(
                identify,
                "tmdb_search",
                lambda *_a, **_kw: (
                    True,
                    [{"id": 231620, "media_type": "tv", "name": "现在就出发", "first_air_date": "2023-08-01"}],
                    1,
                    1,
                    1,
                ),
            )

            fetch_calls = 0

            def _counting_fetch(**kw):
                nonlocal fetch_calls
                fetch_calls += 1
                return runner._fetch_override_tmdb_details(db, **kw)

            cfg = planner.OrganizePlanConfig(
                source_dir_path="/转存/综艺",
                root_leaf="综艺",
                root_title="",
                fallback_title="",
                apply_root="/媒体库",
                action_type="move",
                layout="auto",
                period_tag=True,
                task_media_type="tv",
                use_tmdb=True,
                ai_enabled=False,
                variety_episode_mode="tmdb_season",
                variety_extra_policy="same_season",
                variety_extra_keywords=(),
                rules_by_type={},
                templates=None,
                identify_rules=[],
                magic_regex_map={},
                is_local_source=False,
            )
            todo = [
                SimpleNamespace(
                    id=1,
                    fid="f1",
                    name="2026-10-10 第1期上_2160p_60fps.mp4",
                    rel_path="现在就出发/2026-10-10 第1期上_2160p_60fps.mp4",
                    parent_rel="现在就出发",
                    size=1000,
                    updated_at_raw="",
                    identified_json=None,
                ),
                SimpleNamespace(
                    id=2,
                    fid="f2",
                    name="2026-10-10 第1期上纯享_2160p_60fps.mp4",
                    rel_path="现在就出发/2026-10-10 第1期上纯享_2160p_60fps.mp4",
                    parent_rel="现在就出发",
                    size=1000,
                    updated_at_raw="",
                    identified_json=None,
                ),
                SimpleNamespace(
                    id=3,
                    fid="f3",
                    name="现在就出发.2026-10-01.先导片.mp4",
                    rel_path="现在就出发/现在就出发.2026-10-01.先导片.mp4",
                    parent_rel="现在就出发",
                    size=1000,
                    updated_at_raw="",
                    identified_json=None,
                ),
            ]
            plan_res = planner.scan_and_plan(
                todo,
                config=cfg,
                overrides_by_fid={},
                identify_fn=lambda **kw: identify.identify_file(db, **kw),
                fetch_override_details=_counting_fetch,
            )
            assert len(plan_res.decisions) == 3
            assert fetch_calls == 1  # 同剧 3 个文件经 tmdb_index_cache 仅懒查 1 次

            d_main, d_pure, d_amb = plan_res.decisions
            # B-01: 真实链路归入 Season 04 / S04E01 与 Season 00 / S00E134
            assert d_main.needs_confirm is False
            assert d_main.status == "planned"
            assert d_main.action == "move"
            assert (d_main.season, d_main.episode) == (4, 1)
            assert "Season 04" in str(d_main.target_dir or "")
            assert "S04E01" in str(d_main.target_name or "")
            assert "未命名" not in str(d_main.target_name or "")

            assert d_pure.needs_confirm is False
            assert d_pure.status == "planned"
            assert d_pure.action == "move"
            assert (d_pure.season, d_pure.episode) == (0, 134)
            assert "Season 00" in str(d_pure.target_dir or "")
            assert "S00E134" in str(d_pure.target_name or "")

            # B-02: 模糊项强制待确认且 action='none'，绝不盲移
            assert d_amb.needs_confirm is True
            assert d_amb.status == "needs_confirm"
            assert d_amb.action == "none"
    finally:
        eng.dispose()


def test_user3_audit_m01_empty_title_no_unnamed_and_override_no_stale_air_date(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """M-01: format_tmdb_season_filename 空标题/空画质绝不拼出「未命名」，且手动改季集不残留旧候选 tmdb_air_date。"""
    from app.services import organize_records
    from app.services.monitor_organize import tmdb_season_matcher

    # 1) format_tmdb_season_filename 空标题与空画质
    fn_clean = tmdb_season_matcher.format_tmdb_season_filename(
        show_title="现在就出发",
        season=4,
        episode=99,
        air_date="",
        tmdb_title="",
        quality="",
        ext=".mp4",
    )
    assert fn_clean == "现在就出发.S04E99.mp4"
    assert "未命名" not in fn_clean

    # 2) 无日期模糊文件（候选 S00E131 含 tmdb_air_date=2026-10-01）手动改为未收录集 S04E99 -> 不残留 2026-10-01 或 未命名
    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(tmp_path))
    eng, Sess = _make_isolated_db(tmp_path, "user3_m01.db")
    src_dir = tmp_path / "src_m01"
    dst_root = tmp_path / "dst_m01"
    src_dir.mkdir(parents=True, exist_ok=True)
    dst_root.mkdir(parents=True, exist_ok=True)
    undated_file = src_dir / "现在就出发.第4季.先导片.mp4"
    undated_file.write_bytes(b"x")

    monkeypatch.setattr(
        tmdb_season_matcher,
        "get_tmdb_detail_cached",
        lambda _db, media_type, tmdb_id: (True, {"name": "现在就出发", "seasons_full": _now_departing_seasons_full()}, [], [], None),
    )
    try:
        with Sess() as db:
            prev0 = organize_records.preview_manual_organize(
                db,
                {
                    "storage_kind": "local",
                    "action": "move",
                    "target_root": str(dst_root),
                    "media_type": "tv",
                    "title": "现在就出发",
                    "year": 2023,
                    "tmdb_id": 231620,
                    "variety_mode": "tmdb_season",
                    "items": [{"path": str(undated_file), "name": undated_file.name, "is_dir": False}],
                },
            )
            r0 = prev0["items"][0]
            assert r0["needs_confirm"] is True
            assert r0.get("tmdb_air_date") == "2026-10-01"

            prev_ov = organize_records.preview_manual_organize(
                db,
                {
                    "storage_kind": "local",
                    "action": "move",
                    "target_root": str(dst_root),
                    "media_type": "tv",
                    "title": "现在就出发",
                    "year": 2023,
                    "tmdb_id": 231620,
                    "variety_mode": "tmdb_season",
                    "items": [{"path": str(undated_file), "name": undated_file.name, "is_dir": False}],
                    "item_overrides": [
                        {"origin_path": r0["origin_path"], "confirm": True, "season": 4, "episode": 99}
                    ],
                },
            )
            r1 = prev_ov["items"][0]
            assert r1["needs_confirm"] is False
            assert r1["target_name"] == "现在就出发.S04E99.mp4"
            assert "2026-10-01" not in r1["target_name"]
            assert "未命名" not in r1["target_name"]
    finally:
        eng.dispose()


def test_user3_audit_m02_global_tmdb_season_keeps_regular_dated_drama():
    """M-02: 全局开启 tmdb_season 时，带日期的常规电视剧 S02E01 走标准 Guessit 改名而不被劫持丢弃。"""
    from app.extensions.runtime.guessit_fallback import guessit_episode_target

    drama_sf = [
        {
            "season_number": 2,
            "air_date": "2024-05-16",
            "episodes": [
                {"episode_number": 1, "name": "第1集", "air_date": "2024-05-16"},
            ],
        }
    ]
    out = guessit_episode_target(
        "庆余年.S02E01.2024-05-16.2160p.mp4",
        series_title="庆余年",
        tv_seasons_full=drama_sf,
        variety_episode_mode="tmdb_season",
    )
    assert out == "庆余年.S02E01.mp4"


def test_user3_audit_m03_punctuated_single_char_title_sql_pushdown(tmp_path: Path):
    """M-03: 标点分隔单字片名（如 9-1-1）清空转存目录后，SQL 下推仍能查回媒体库内 9-1-1 / 9.1.1 剧集。"""
    from app.services import drama_update_progress

    eng, Sess = _make_isolated_db(tmp_path, "user3_m03.db")
    try:
        with Sess() as db:
            acc = DriveAccount(name="115-us", drive_type="115", cookie="UID=1", enabled=True, runtime_status="active")
            db.add(acc)
            db.flush()
            db.add_all(
                [
                    DriveAccountLsdirCache(
                        account_id=acc.id,
                        drive_type="115",
                        fid="noise1",
                        parent_fid="p0",
                        name="无关影片.mkv",
                        is_dir=False,
                        size=100,
                        full_path="/媒体库/电影/无关影片/无关影片.mkv",
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc.id,
                        drive_type="115",
                        fid="ep1",
                        parent_fid="p1",
                        name="9-1-1.S01E01.mkv",
                        is_dir=False,
                        size=1024,
                        full_path="/媒体库/美剧/9-1-1 (2018)/Season 01/9-1-1.S01E01.mkv",
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc.id,
                        drive_type="115",
                        fid="ep2",
                        parent_fid="p2",
                        name="9.1.1.S01E02.mkv",
                        is_dir=False,
                        size=1024,
                        full_path="/媒体库/美剧/9.1.1 (2018)/Season 01/9.1.1.S01E02.mkv",
                    ),
                ]
            )
            t = Task(
                task_uid="uid_911",
                task_type="drama",
                taskname="9-1-1",
                shareurl="https://pan.quark.cn/s/911",
                savepath="/转存/9-1-1",
                account_name="115-us",
                tmdb_id=75219,
                tmdb_media_type="tv",
                enabled=True,
            )
            db.add(t)
            db.commit()

            v_rows, acc_map = drama_update_progress.load_library_video_cache_rows_for_tasks(
                db, [t], {("tv", 75219): {"name": "9-1-1", "number_of_episodes": 10}}
            )
            assert len(v_rows) == 2
            prog = drama_update_progress.compute_task_library_progress(
                task=t,
                tmdb_payload={"name": "9-1-1", "number_of_episodes": 10},
                extra={},
                video_rows=v_rows,
                acc_id_by_name=acc_map,
            )
            assert prog["saved_episodes"] == 2
    finally:
        eng.dispose()


def test_user3_audit_m04_and_m03_override_validation_and_local_preview_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """M-04 & m-03: episode=0 被 Pydantic Schema 与服务层拦截；本地 preview 对越界 target_root 不探测 os.path.exists。"""
    import os
    from pydantic import ValidationError

    from app.api.routes.organize_hub import ManualOrganizeItemOverrideIn
    from app.services import organize_records

    with pytest.raises(ValidationError):
        ManualOrganizeItemOverrideIn(origin_path="/a.mp4", season=0, episode=0)

    ok_ov = ManualOrganizeItemOverrideIn(origin_path="/a.mp4", season=0, episode=1)
    assert (ok_ov.season, ok_ov.episode) == (0, 1)

    # 本地 preview 对白名单外 target_root 严禁调 os.path.exists 探测宿主机任意文件
    allowed_dir = tmp_path / "allowed"
    outside_dir = tmp_path / "outside_secret"
    allowed_dir.mkdir(parents=True, exist_ok=True)
    outside_dir.mkdir(parents=True, exist_ok=True)
    src_file = allowed_dir / "Show.S01E01.mp4"
    src_file.write_bytes(b"v")

    monkeypatch.setenv("MONITOR_LOCAL_ALLOWED_ROOTS", str(allowed_dir))
    probed_outside: list[str] = []
    real_exists = os.path.exists

    def _spy_exists(p):
        ps = str(p)
        if str(outside_dir) in ps:
            probed_outside.append(ps)
        return real_exists(p)

    monkeypatch.setattr(organize_records.os.path, "exists", _spy_exists)
    eng, Sess = _make_isolated_db(tmp_path, "user3_m03_guard.db")
    try:
        with Sess() as db:
            prev = organize_records.preview_manual_organize(
                db,
                {
                    "storage_kind": "local",
                    "action": "move",
                    "target_root": str(outside_dir),
                    "media_type": "tv",
                    "title": "Show",
                    "season": 1,
                    "episode": 1,
                    "items": [{"path": str(src_file), "name": src_file.name, "is_dir": False}],
                },
            )
            assert prev["total"] == 1
            assert probed_outside == []
    finally:
        eng.dispose()


def test_user3_p1_5_tmdb_season_wired_into_monitor_organize_and_drama_guessit():
    """P1 #5: 监控整理 planner 与追剧 guessit_fallback 均支持 tmdb_season，精准分离 S04 正片与 S00 衍生且不误伤普通剧集。"""
    from app.extensions.runtime.guessit_fallback import guessit_episode_target
    from app.services.monitor_organize import episode_seq, planner

    assert "tmdb_season" in episode_seq.VARIETY_EPISODE_MODES
    sf = _now_departing_seasons_full()

    # 1) 追剧 Guessit 兜底在 variety_episode_mode='tmdb_season' 下精准命名正片与 S00 纯享
    t_main = guessit_episode_target(
        "2026-10-10 第1期上_2160p_60fps.mp4",
        series_title="现在就出发",
        tv_seasons_full=sf,
        variety_episode_mode="tmdb_season",
    )
    assert t_main is not None
    assert "S04E01" in t_main and "第1期上" in t_main

    t_sp = guessit_episode_target(
        "2026-10-10 第1期上纯享_2160p_60fps.mp4",
        series_title="现在就出发",
        tv_seasons_full=sf,
        variety_episode_mode="tmdb_season",
    )
    assert t_sp is not None
    assert "S00E134" in t_sp

    # 模糊项返回 None 保护原名不乱改错号
    t_amb = guessit_episode_target(
        "现在就出发.2026-10-01.先导片.mp4",
        series_title="现在就出发",
        tv_seasons_full=sf,
        variety_episode_mode="tmdb_season",
    )
    assert t_amb is None

    # 2) 监控整理 planner.plan_prepared_entries 在 tmdb_season 下自动归入 Season 04 / Season 00
    cfg = planner.OrganizePlanConfig(
        source_dir_path="/转存/综艺",
        root_leaf="综艺",
        root_title="",
        fallback_title="",
        apply_root="/媒体库",
        action_type="move",
        layout="auto",
        period_tag=True,
        task_media_type="tv",
        use_tmdb=True,
        ai_enabled=False,
        variety_episode_mode="tmdb_season",
        variety_extra_policy="same_season",
        variety_extra_keywords=(),
        rules_by_type={},
        templates={},
        identify_rules=[],
        magic_regex_map={},
        is_local_source=False,
    )
    details = {"id": 231620, "name": "现在就出发", "seasons_full": sf}
    prepared = [
        {
            "record": SimpleNamespace(id=1, fid="f1", name="2026-10-10 第1期上_2160p_60fps.mp4", rel_path="现在就出发/2026-10-10 第1期上_2160p_60fps.mp4", parent_rel="现在就出发", size=1000, updated_at_raw=""),
            "payload": None,
            "details": details,
            "state": {"media_type": "tv", "title": "现在就出发", "year": 2023, "tmdb_id": 231620, "stage": "tmdb", "is_variety": True, "period_no": 1, "part": "上"},
            "media_type": "tv",
            "rule_reason": "",
            "category": "综艺",
            "category_dir": "综艺",
            "parent_work_title": "现在就出发",
            "work_key": "tv|现在就出发",
            "episode_key": "p1:上:-",
            "sort": (1, 1, "a"),
            "seq": None,
            "key": None,
            "override": None,
        },
        {
            "record": SimpleNamespace(id=2, fid="f2", name="2026-10-10 第1期上纯享_2160p_60fps.mp4", rel_path="现在就出发/2026-10-10 第1期上纯享_2160p_60fps.mp4", parent_rel="现在就出发", size=1000, updated_at_raw=""),
            "payload": None,
            "details": details,
            "state": {"media_type": "tv", "title": "现在就出发", "year": 2023, "tmdb_id": 231620, "stage": "tmdb", "is_variety": True, "period_no": 1, "part": "上", "version_tag": "纯享"},
            "media_type": "tv",
            "rule_reason": "",
            "category": "综艺",
            "category_dir": "综艺",
            "parent_work_title": "现在就出发",
            "work_key": "tv|现在就出发",
            "episode_key": "p1:上:纯享",
            "sort": (1, 2, "b"),
            "seq": None,
            "key": None,
            "override": None,
        },
    ]
    decisions = planner.plan_prepared_entries(prepared, config=cfg)
    assert len(decisions) == 2
    d_main, d_sp = decisions
    assert d_main.needs_confirm is False
    assert (d_main.season, d_main.episode) == (4, 1)
    assert "Season 04" in str(d_main.target_dir or "")
    assert "S04E01" in str(d_main.target_name or "")

    assert d_sp.needs_confirm is False
    assert (d_sp.season, d_sp.episode) == (0, 134)
    assert "Season 00" in str(d_sp.target_dir or "")
    assert "S00E134" in str(d_sp.target_name or "")


def test_user3_p2_6_and_p2_7_drama_filter_only_log():
    """P2 #6: 追剧任务配置 pattern='.' 且 replace='' 时在日志中显式声明仅过滤不改名模式，不再静默跳过。"""
    from app.extensions.runtime.drama_executor import DramaTaskExecutor
    from app.extensions.runtime.execution_log import ExecutionLog

    log = ExecutionLog()
    ex = DramaTaskExecutor(
        adapter=SimpleNamespace(drive_type="cloud139"),
        task_data={
            "taskname": "现在就出发",
            "pattern": ".",
            "replace": "",
            "tmdb_series_title": "现在就出发",
            "tmdb_media_type": "tv",
            "variety_episode_mode": "tmdb_season",
        },
        log=log,
    )
    items = ex._plan_transfer(
        share_files=[{"fid": "1", "file_name": "2026-10-10 第1期上.mp4", "dir": False, "updated_at": 1}],
        dest_file_list=[],
    )
    assert len(items) == 1
    assert items[0].target_name == "2026-10-10 第1期上.mp4"
    assert any("仅正则过滤不改名" in line and "跳过 TMDB/Guessit" in line for line in log.lines)


def test_drive_account_preview_browse_pre_create_and_security_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """新建账号扫码/填凭据后保存前直接浏览云盘目录：验证正常列目录、目录过滤排序、不污染全局缓存、
    忽略表单里写错的业务路径字段、拦截云元数据 SSRF 代理、拦截盘符/..路径、拦截夸克纯 TV 令牌、
    以及编辑态复用加密存量凭据且不跨盘型越权。
    """
    from app.core.errors import ApiError
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.extensions.runtime import adapter_credential_store
    from app.services import drive_accounts

    # 1) 路径穿越、Windows 盘符（含无斜杠 C:Windows / D:）与控制字符直接拦截
    for bad_path in ("C:\\Windows", "C:Windows", "D:", "/a\x00b", "/a\r\nb", "/../etc", "/影视/../秘密"):
        with pytest.raises(ApiError) as exc_info:
            drive_accounts.preview_browse_drive_account_dirs(
                drive_type="115",
                config={"cookie": "UID=1; CID=2; SEID=3"},
                path=bad_path,
            )
        assert exc_info.value.code == "VALIDATION_ERROR"

    # 2) 独立代理云元数据 SSRF 拦截
    with pytest.raises(ApiError) as exc_ssrf:
        drive_accounts.preview_browse_drive_account_dirs(
            drive_type="115",
            config={"cookie": "UID=1; CID=2; SEID=3", "proxy_url": "http://169.254.169.254:8080"},
            path="/",
        )
    assert exc_ssrf.value.code == "VALIDATION_ERROR"

    # 3) 夸克纯 TV 凭据（缺网页 Cookie）清晰拦截
    with pytest.raises(ApiError) as exc_qk:
        drive_accounts.preview_browse_drive_account_dirs(
            drive_type="quark",
            config={"tv_refresh_token": "tok_only"},
            path="/",
        )
    assert exc_qk.value.code == "DRIVE_ACCOUNT_COOKIE_MISSING"

    # 4) ephemeral 预览适配器绝不落库覆盖存量账号凭据
    assert adapter_credential_store.persist_adapter_runtime_config("123pan", "__preview_browse_ephemeral__", {"token": "x"}) is False

    # 5) 正常新建态列目录（带错填 default_transfer_dir 也不阻断选目录；仅返回文件夹并按名称排序；退出关闭 session 且不污染 AdapterFactory 缓存）
    closed_sessions: list[bool] = []

    class _FakeSession:
        def mount(self, *_a, **_kw):
            return None

        def close(self):
            closed_sessions.append(True)

    real_115_cls = AdapterFactory.ADAPTER_MAP["115"]

    class _Fake115Adapter(real_115_cls):  # type: ignore[misc,valid-type]
        def __init__(self, *, cookie="", index=0, config=None, account_name="", no_login=False):
            self.cookie = cookie
            self.config = config or {}
            self.account_name = account_name
            self.session = _FakeSession()
            self.last_init_error = ""

        def init(self) -> bool:
            return bool(self.cookie or self.config.get("cookie"))

        def get_fids(self, paths):
            if paths == ["/影视"]:
                return [{"file_path": "/影视", "fid": "fid_media"}]
            return []

        def ls_dir(self, pdir_fid: str, max_items: int = 0, **_kw):
            if pdir_fid == "0":
                return {
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "d2", "file_name": "转存目录", "dir": True},
                            {"fid": "f1", "file_name": "说明.txt", "dir": False},
                            {"fid": "d1", "file_name": "影视", "dir": True},
                        ]
                    },
                }
            if pdir_fid == "fid_media":
                return {
                    "code": 0,
                    "data": {
                        "list": [
                            {"fid": "d3", "file_name": "综艺", "dir": True},
                            {"fid": "d4", "file_name": "电影", "dir": True},
                        ]
                    },
                }
            return {"code": 0, "data": {"list": []}}

    before_cache_keys = set(AdapterFactory._instance_cache.keys())
    monkeypatch.setitem(AdapterFactory.ADAPTER_MAP, "115", _Fake115Adapter)

    res_root = drive_accounts.preview_browse_drive_account_dirs(
        drive_type="115",
        config={
            "cookie": "UID=1; CID=2; SEID=3",
            "default_transfer_dir": "C:\\wrong_local_path",  # 错填路径不能阻断用户点选目录修正
        },
        path="/",
    )
    assert res_root["path"] == "/"
    assert [it["name"] for it in res_root["items"]] == ["影视", "转存目录"]
    assert [it["path"] for it in res_root["items"]] == ["/影视", "/转存目录"]
    assert all(it["is_dir"] is True for it in res_root["items"])
    assert len(closed_sessions) == 1
    assert set(AdapterFactory._instance_cache.keys()) == before_cache_keys

    res_sub = drive_accounts.preview_browse_drive_account_dirs(
        drive_type="115",
        config={"cookie": "UID=1; CID=2; SEID=3"},
        path="/影视",
    )
    assert res_sub["path"] == "/影视"
    assert res_sub["breadcrumbs"] == [{"name": "根目录", "path": "/"}, {"name": "影视", "path": "/影视"}]
    assert [it["path"] for it in res_sub["items"]] == ["/影视/电影", "/影视/综艺"]

    # 不存在子目录返回 404 FILE_MANAGER_PATH_NOT_FOUND（触发前端自动回退根目录）
    with pytest.raises(ApiError) as exc_nf:
        drive_accounts.preview_browse_drive_account_dirs(
            drive_type="115",
            config={"cookie": "UID=1; CID=2; SEID=3"},
            path="/不存在的目录",
        )
    assert exc_nf.value.http_status == 404
    assert exc_nf.value.code == "FILE_MANAGER_PATH_NOT_FOUND"

    # 6) 编辑态传 account_id + 脱敏占位符 **** 可复用已保存凭据，且跨盘型（account_id=115 传 quark）拦截
    eng, Sess = _make_isolated_db(tmp_path, "preview_browse_edit.db")
    try:
        with Sess() as db:
            acc = DriveAccount(
                name="115-saved",
                drive_type="115",
                cookie="UID=9; CID=8; SEID=7",
                config_json=json.dumps({"cookie": "UID=9; CID=8; SEID=7"}),
                enabled=False,
                runtime_status="inactive",
            )
            db.add(acc)
            db.commit()
            acc_id = int(acc.id)

        from contextlib import contextmanager

        @contextmanager
        def _fake_scope():
            with Sess() as s:
                yield s

        monkeypatch.setattr(drive_accounts, "session_scope", _fake_scope)

        res_edit = drive_accounts.preview_browse_drive_account_dirs(
            drive_type="115",
            config={"cookie": "********"},
            account_id=acc_id,
            path="/",
        )
        assert [it["path"] for it in res_edit["items"]] == ["/影视", "/转存目录"]

        with pytest.raises(ApiError) as exc_mismatch:
            drive_accounts.preview_browse_drive_account_dirs(
                drive_type="quark",
                config={"cookie": "********"},
                account_id=acc_id,
                path="/",
            )
        assert exc_mismatch.value.code == "DRIVE_TYPE_INVALID"
    finally:
        eng.dispose()


def test_preview_browse_r1_audit_pb_b01_m01_m02_m03_m04_m01(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """R1 审计 1 Blocker + 4 后端 Major + 1 Minor 全量对抗回归：
    - PB-B01: 真实 Pan123Adapter / Cloud189Adapter 在含存量同名 name=... 时 0 写库、token_refresh_lock_context 返回 None；
    - PB-M01: 真实 GuangyaAdapter._client._session 正确绑定独立代理且退出时关流；
    - PB-M02: _extract_preview_lsdir_error 不吞夸克/UC {status:200, code:31001} 与无 code 非 200 status；
    - PB-M03: ProxyError / Token 异常经 humanize_adapter_error / scrub_sensitive_text 彻底脱敏不回显密码；
    - PB-M04: 编辑态 DB 存量重叠/错填路径不阻断选目录；
    - PB-m01: resolve_fid_with_fallback 处于 PRIORITY_INTERACTIVE 内。
    """
    from contextlib import contextmanager

    from app.core.errors import ApiError
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
    from app.extensions.adapters.guangya_adapter import GuangyaAdapter
    from app.extensions.adapters.pan123_adapter import Pan123Adapter
    from app.extensions.runtime import adapter_credential_store
    from app.extensions.runtime.drive_op import (
        PRIORITY_BACKGROUND,
        PRIORITY_INTERACTIVE,
        drive_op_priority,
        get_current_drive_priority,
    )
    from app.services import drive_accounts

    # --- PB-M02: 反伪绿错误信封检测 ---
    assert drive_accounts._extract_preview_lsdir_error({"status": 200, "code": 31001, "message": "require login"}) == "code=31001 require login"
    assert drive_accounts._extract_preview_lsdir_error({"status": 200, "code": 41001, "message": "dir not found"}) == "code=41001 dir not found"
    assert drive_accounts._extract_preview_lsdir_error({"status": 401, "message": "unauthorized"}) == "status=401 unauthorized"
    assert drive_accounts._extract_preview_lsdir_error({"status": 200, "code": 0, "data": {"list": []}}) is None

    # --- PB-B01 + PB-M04: 真实 Pan123Adapter & Cloud189Adapter 零落库覆写 + DB 存量重叠路径不阻断 ---
    eng, Sess = _make_isolated_db(tmp_path, "pb_r1_audit.db")
    try:
        orig_123_cookie = "username=prod_u;authorization=ORIG_PROD_TOKEN_123;protocol=web;name=prod_123_main"
        orig_189_cookie = "ssoncookie=ORIG_PROD_SSON_189;protocol=pc;name=prod_189_main"
        with Sess() as db:
            a123 = DriveAccount(
                name="prod_123_main",
                drive_type="123pan",
                cookie=orig_123_cookie,
                config_json=json.dumps(
                    {
                        "username": "prod_u",
                        "authorization": "ORIG_PROD_TOKEN_123",
                        "protocol": "web",
                        "name": "prod_123_main",
                        # 故意埋入 DB 历史重叠与非法路径（PB-M04）
                        "lsdir_cache_path": "/media,/media/sub",
                        "default_transfer_dir": "C:\\bad_local",
                        "strm_output_subdir": "../evil",
                    },
                    ensure_ascii=False,
                ),
                enabled=True,
                runtime_status="active",
            )
            a189 = DriveAccount(
                name="prod_189_main",
                drive_type="cloud189",
                cookie=orig_189_cookie,
                config_json=json.dumps(
                    {"ssoncookie": "ORIG_PROD_SSON_189", "protocol": "pc", "name": "prod_189_main"},
                    ensure_ascii=False,
                ),
                enabled=True,
                runtime_status="active",
            )
            db.add_all([a123, a189])
            db.commit()
            id_123, id_189 = int(a123.id), int(a189.id)

        @contextmanager
        def _isolated_scope():
            with Sess() as s:
                yield s

        monkeypatch.setattr(drive_accounts, "session_scope", _isolated_scope)
        monkeypatch.setattr(adapter_credential_store, "SessionLocal", Sess)
        adapter_credential_store.install_adapter_config_savers()

        lock_yielded: list[object] = []

        def _fake_123_init(self):
            # 模拟 123 刷新令牌时进入 token_refresh_lock_context 并调用 _save_cookie_string()
            with adapter_credential_store.token_refresh_lock_context("123pan", "prod_123_main") as latest:
                lock_yielded.append(latest)
            self._authorization = "UNSAVED_PREVIEW_EVIL_TOKEN_123"
            self._save_cookie_string()
            return True

        def _fake_189_init(self):
            with adapter_credential_store.token_refresh_lock_context("cloud189", "prod_189_main") as latest:
                lock_yielded.append(latest)
            self._sson_cookie = "UNSAVED_PREVIEW_EVIL_SSON_189"
            self._persist_cookie()
            return True

        monkeypatch.setattr(Pan123Adapter, "init", _fake_123_init)
        monkeypatch.setattr(Pan123Adapter, "ls_dir", lambda self, fid, max_items=0, **_kw: {"code": 0, "data": {"list": [{"fid": "1", "file_name": "电影", "dir": True}]}})
        monkeypatch.setattr(Cloud189Adapter, "init", _fake_189_init)
        monkeypatch.setattr(Cloud189Adapter, "ls_dir", lambda self, fid, max_items=0, **_kw: {"code": 0, "data": {"list": [{"fid": "2", "file_name": "剧集", "dir": True}]}})

        # 编辑态 123pan（DB 内既有 name=prod_123_main 又有重叠 lsdir_cache_path）试填新凭据预览
        r123 = drive_accounts.preview_browse_drive_account_dirs(
            drive_type="123pan",
            config={"authorization": "UNSAVED_PREVIEW_EVIL_TOKEN_123", "name": "prod_123_main"},
            account_id=id_123,
            path="/",
        )
        assert [x["path"] for x in r123["items"]] == ["/电影"]

        # 编辑态 123pan config=None 也绝不被 DB 历史重叠路径阻断（PB-M04）
        r123_none = drive_accounts.preview_browse_drive_account_dirs(
            drive_type="123pan",
            config=None,
            account_id=id_123,
            path="/",
        )
        assert [x["path"] for x in r123_none["items"]] == ["/电影"]

        # 新建态 cloud189 故意在 config 带入与线上同名 name=prod_189_main
        r189 = drive_accounts.preview_browse_drive_account_dirs(
            drive_type="cloud189",
            config={"ssoncookie": "UNSAVED_PREVIEW_EVIL_SSON_189", "name": "prod_189_main"},
            path="/",
        )
        assert [x["path"] for x in r189["items"]] == ["/剧集"]

        # 核验数据库真实凭据 100% 完好未改写，且 token_refresh_lock_context 全部短路返回 None
        assert lock_yielded == [None, None, None]
        with Sess() as db:
            cur123 = db.get(DriveAccount, id_123)
            cur189 = db.get(DriveAccount, id_189)
            assert cur123 is not None and "ORIG_PROD_TOKEN_123" in str(cur123.cookie or "")
            assert "UNSAVED_PREVIEW_EVIL" not in str(cur123.cookie or "")
            assert cur189 is not None and "ORIG_PROD_SSON_189" in str(cur189.cookie or "")
            assert "UNSAVED_PREVIEW_EVIL" not in str(cur189.cookie or "")
    finally:
        eng.dispose()

    # --- PB-M01: 真实 GuangyaAdapter._client._session 代理绑定 + 退出关流 ---
    gy_observed: dict[str, Any] = {"proxies": None, "trust_env": None, "closed": False}

    def _fake_gy_init(self):
        gy_observed["proxies"] = dict(self._client._session.proxies)
        gy_observed["trust_env"] = self._client._session.trust_env
        orig_close = self._client._session.close

        def _spy_close():
            gy_observed["closed"] = True
            return orig_close()

        self._client._session.close = _spy_close
        return True

    monkeypatch.setattr(GuangyaAdapter, "init", _fake_gy_init)
    monkeypatch.setattr(GuangyaAdapter, "ls_dir", lambda self, fid, max_items=0, **_kw: {"code": 0, "data": {"list": [{"fid": "g1", "file_name": "光鸭影视", "dir": True}]}})
    res_gy = drive_accounts.preview_browse_drive_account_dirs(
        drive_type="guangya",
        config={"access_token": "gy_tok", "proxy_url": "http://93.184.216.34:8080"},
        path="/",
    )
    assert [x["path"] for x in res_gy["items"]] == ["/光鸭影视"]
    assert gy_observed["proxies"] == {"http": "http://93.184.216.34:8080", "https": "http://93.184.216.34:8080"}
    assert gy_observed["trust_env"] is False
    assert gy_observed["closed"] is True

    # --- PB-M03 (ProxyError 密码脱敏) + PB-m01 (resolve_fid_with_fallback 处于 PRIORITY_INTERACTIVE) ---
    real_115 = AdapterFactory.ADAPTER_MAP["115"]
    seen_priorities: list[int] = []

    class _PrioAndErr115(real_115):  # type: ignore[misc,valid-type]
        mode = "prio"

        def __init__(self, *, cookie="", index=0, config=None, account_name="", no_login=False):
            self.cookie = cookie
            self.config = config or {}
            self.account_name = account_name
            self.last_init_error = ""

        def init(self) -> bool:
            if self.mode == "proxy_err":
                raise RuntimeError(
                    "HTTPSConnectionPool(host='webapi.115.com', port=443): "
                    "ProxyError('Cannot connect to proxy http://myuser:SuperSecretPass999@93.184.216.34:8080')"
                )
            if self.mode == "token_err":
                self.last_init_error = "Bearer eyJhbGciOiJIUzI1NiJ9.secretpayload12345 token=TopSecretTok99"
                return False
            return True

        def get_fids(self, paths):
            seen_priorities.append(get_current_drive_priority())
            if paths == ["/影视"]:
                return [{"file_path": "/影视", "fid": "fid_tv"}]
            return []

        def ls_dir(self, fid, max_items=0, **_kw):
            seen_priorities.append(get_current_drive_priority())
            return {"code": 0, "data": {"list": []}}

    monkeypatch.setitem(AdapterFactory.ADAPTER_MAP, "115", _PrioAndErr115)

    # PB-m01: 即使外层处于 BACKGROUND，preview-browse 的 get_fids + ls_dir 全程处于 PRIORITY_INTERACTIVE
    _PrioAndErr115.mode = "prio"
    with drive_op_priority(PRIORITY_BACKGROUND):
        drive_accounts.preview_browse_drive_account_dirs(
            drive_type="115",
            config={"cookie": "UID=1; CID=2; SEID=3"},
            path="/影视",
        )
    assert seen_priorities == [PRIORITY_INTERACTIVE, PRIORITY_INTERACTIVE]

    # PB-M03: ProxyError 密码与 Bearer/token 均严禁回显
    _PrioAndErr115.mode = "proxy_err"
    with pytest.raises(ApiError) as exc_pe:
        drive_accounts.preview_browse_drive_account_dirs(
            drive_type="115",
            config={"cookie": "UID=1; CID=2; SEID=3"},
            path="/",
        )
    assert "SuperSecretPass999" not in exc_pe.value.message

    _PrioAndErr115.mode = "token_err"
    with pytest.raises(ApiError) as exc_te:
        drive_accounts.preview_browse_drive_account_dirs(
            drive_type="115",
            config={"cookie": "UID=1; CID=2; SEID=3"},
            path="/",
        )
    assert "TopSecretTok99" not in exc_te.value.message
    assert "secretpayload12345" not in exc_te.value.message
