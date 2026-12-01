"""v2.22.0 验收测试：
- Block A (F-062-UI): library_repair.preview 返回 item_total 并放宽截断至 max(200, max_items)
- Block B (F-046): identify_cache 缓存命中/不缓存 AI/目标目录一致/stats+purge 幂等/人工纠正 identify-override + operation_logs/迁移单 head 可回滚
- Block C: R2-142 (stream=False) / R2-119 (tmdb_unmatched) / R2-120 (adapter last_init_error) / R2-121 (零链接首次搜源绝对门槛) / R2-123 (24h 异常排除 probe 与 4xx)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import sessionmaker

from app.core.deps import CurrentUser, get_current_user
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.identify_cache import IdentifyCache
from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.operation_log import OperationLog
from app.services import drama_share_autoupdate, operation_logs
from app.services.monitor_organize import classify, identify, identify_cache, naming, runner


def _make_session(tmp_path: Path):
    db_path = tmp_path / "v2220.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionLocal


def _fake_admin() -> CurrentUser:
    user = SimpleNamespace(id=1, username="admin", is_active=True, role="admin")
    return CurrentUser(user=user, roles=["admin"], permissions={TASK_READ, TASK_WRITE})


# ---------------------------------------------------------------- Block B: F-046 识别缓存


def test_f046_identify_cache_hit_skips_tmdb_and_keeps_target_dir_identical(tmp_path: Path):
    """同一部剧连扫两次：第二次命中 identify_cache，TMDB 检索次数不再增长，且 target_dir 完全一致。"""
    _engine, SessionLocal = _make_session(tmp_path)
    db = SessionLocal()
    try:
        search_calls = 0
        detail_calls = 0

        def fake_tmdb_search(_db, *, q: str, search_type: str = "multi", year: str | None = None):
            nonlocal search_calls
            search_calls += 1
            return (
                True,
                [
                    {
                        "id": 197067,
                        "media_type": "tv",
                        "name": "三体",
                        "original_name": "三体",
                        "first_air_date": "2023-01-15",
                    }
                ],
                1,
                1,
                1,
            )

        def fake_tmdb_detail(_db, *, media_type: str, tmdb_id: int):
            nonlocal detail_calls
            detail_calls += 1
            return (
                True,
                {
                    "id": 197067,
                    "name": "三体",
                    "first_air_date": "2023-01-15",
                    "genres": [{"id": 10765, "name": "Sci-Fi & Fantasy"}],
                    "original_language": "zh",
                    "origin_country": ["CN"],
                },
                False,
                None,
                None,
            )

        with (
            patch("app.services.monitor_organize.identify.tmdb_search", side_effect=fake_tmdb_search),
            patch("app.services.monitor_organize.identify.get_tmdb_detail_cached", side_effect=fake_tmdb_detail),
        ):
            r1 = identify.identify_file(
                db,
                file_name="三体.2023.S01E01.2160p.WEB-DL.mkv",
                use_tmdb=True,
                ai_enabled=False,
            )
            assert r1.stage == "tmdb"
            assert r1.tmdb_id == "197067"
            assert search_calls >= 1
            first_search_calls = search_calls
            first_detail_calls = detail_calls

            # 第二次扫描同剧同季（甚至不同画质/集数）→ 必须命中缓存，不再打 TMDB
            r2 = identify.identify_file(
                db,
                file_name="三体.2023.S01E02.1080p.mkv",
                use_tmdb=True,
                ai_enabled=False,
            )
            assert r2.stage == "tmdb"
            assert r2.tmdb_id == "197067"
            assert "identify_cache 命中" in (r2.reason or "")
            assert search_calls == first_search_calls
            assert detail_calls == first_detail_calls
            assert r2.details == r1.details

            # 校验缓存命中前后 target_dir 100% 一致
            classify.upgrade_legacy_defaults(db)
            rules = classify.load_rules(db).get("tv", [])
            rule1, _ = classify.match_rule(rules, r1.details)
            rule2, _ = classify.match_rule(rules, r2.details)
            assert (rule1.name if rule1 else "") == (rule2.name if rule2 else "")
            p1 = naming.build_name_plan(
                media_type="tv",
                title=r1.title or "",
                year=r1.year,
                season=r1.season,
                episode=1,
                ext=".mkv",
                category=rule1.target if rule1 else "",
                tmdb_id=r1.tmdb_id,
            )
            p2 = naming.build_name_plan(
                media_type="tv",
                title=r2.title or "",
                year=r2.year,
                season=r2.season,
                episode=1,
                ext=".mkv",
                category=rule2.target if rule2 else "",
                tmdb_id=r2.tmdb_id,
            )
            assert p1.folder_name == p2.folder_name
            assert p1.season_folder == p2.season_folder
            assert p1.file_name == p2.file_name

            stats = identify_cache.get_identify_cache_stats(db)
            assert stats["total"] == 1
            assert stats["total_hits"] == 1
            assert stats["hit_rate"] == 0.5
            assert stats["oldest_at"] is not None
    finally:
        db.close()


def test_f046_ai_and_rule_results_are_not_cached(tmp_path: Path):
    """AI 兜底或规则兜底结果严禁写入 identify_cache，避免固化错答案。"""
    _engine, SessionLocal = _make_session(tmp_path)
    db = SessionLocal()
    try:
        saved_ai = identify_cache.save_identify_cache(
            db,
            cache_key="deadbeef" * 8,
            media_type="movie",
            title="AI 猜的片名",
            year=2025,
            tmdb_id="999",
            season=None,
            stage="ai",
            confidence=0.8,
        )
        saved_rule = identify_cache.save_identify_cache(
            db,
            cache_key="cafebabe" * 8,
            media_type="movie",
            title="规则片名",
            year=2025,
            tmdb_id=None,
            season=None,
            stage="rule",
            confidence=0.6,
        )
        assert saved_ai is None
        assert saved_rule is None
        assert identify_cache.get_identify_cache_stats(db)["total"] == 0
    finally:
        db.close()


def test_f046_cache_purge_and_identify_override_api(tmp_path: Path):
    """验证 cache stats/purge 幂等，以及 POST /items/{item_id}/identify-override 完整链路。"""
    _engine, SessionLocal = _make_session(tmp_path)

    def _override_get_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = _fake_admin
    try:
        db = SessionLocal()
        now = datetime.now(timezone.utc)
        db.add(
            IdentifyCache(
                cache_key="old" + "0" * 37,
                media_type="movie",
                title="旧电影",
                year=2020,
                tmdb_id="1001",
                stage="tmdb",
                confidence=0.9,
                hits=2,
                created_at=now - timedelta(days=120),
                updated_at=now - timedelta(days=120),
            )
        )
        db.add(
            IdentifyCache(
                cache_key="new" + "1" * 37,
                media_type="tv",
                title="新剧集",
                year=2025,
                tmdb_id="2002",
                season=1,
                stage="tmdb",
                confidence=0.95,
                hits=3,
                created_at=now - timedelta(days=5),
                updated_at=now - timedelta(days=5),
            )
        )
        src = MonitorSource(name="测试源", account_name="quark_test", dir_path="/待整理", enabled=True)
        db.add(src)
        db.flush()
        task = MonitorOrganizeTask(
            name="测试整理",
            source_id=src.id,
            target_root="/媒体库",
            mode="dry_run",
            action_type="move",
            media_type="auto",
            use_tmdb=True,
            enabled=True,
        )
        db.add(task)
        db.flush()
        run = MonitorOrganizeRun(task_id=task.id, source_id=src.id, mode="dry_run", status="success")
        db.add(run)
        db.flush()
        item = MonitorOrganizePlanItem(
            run_id=run.id,
            fid="fid-needs-confirm-1",
            origin_name="mystery_ep03.mkv",
            origin_path="/待整理/mystery_ep03.mkv",
            action="none",
            status="needs_confirm",
            media_type="tv",
            title="",
            season=1,
            episode=3,
            identify_stage="none",
            reason="TMDB 无候选",
        )
        db.add(item)
        db.commit()
        item_id = item.id
        db.close()

        client = TestClient(app)

        # 1. stats & purge 幂等
        r_stats = client.get("/api/monitor-organize/identify/cache/stats")
        assert r_stats.status_code == 200
        body = r_stats.json()
        assert body["total"] == 2
        assert body["total_hits"] == 5

        r_purge1 = client.post("/api/monitor-organize/identify/cache/purge", json={"older_than_days": 90})
        assert r_purge1.status_code == 200
        assert r_purge1.json()["deleted"] == 1
        assert r_purge1.json()["remaining"] == 1

        # 第二次相同参数清理 → 幂等，deleted == 0
        r_purge2 = client.post("/api/monitor-organize/identify/cache/purge", json={"older_than_days": 90})
        assert r_purge2.status_code == 200
        assert r_purge2.json()["deleted"] == 0
        assert r_purge2.json()["remaining"] == 1

        # 2. identify-override 人工纠正
        with patch("app.services.monitor_organize.runner._fetch_override_tmdb_details", return_value=None):
            r_ov = client.post(
                f"/api/monitor-organize/items/{item_id}/identify-override",
                json={
                    "title": "三体",
                    "year": 2023,
                    "tmdb_id": 197067,
                    "media_type": "tv",
                    "season": 1,
                    "episode": 3,
                },
            )
        assert r_ov.status_code == 200, r_ov.text
        ov_data = r_ov.json()
        assert ov_data["identify_stage"] == "manual"
        assert ov_data["status"] == "planned"
        assert ov_data["title"] == "三体"
        assert ov_data["tmdb_id"] == 197067
        assert "三体" in (ov_data["target_dir"] or "")
        assert "S01E03" in (ov_data["target_name"] or "")

        # 校验已写入 operation_logs(module='monitor_organize', action='identify_override')
        db2 = SessionLocal()
        try:
            op = db2.scalars(
                select(OperationLog).where(
                    OperationLog.module == "monitor_organize",
                    OperationLog.action == "identify_override",
                )
            ).first()
            assert op is not None
            assert op.status == "success"
            assert "三体" in (op.summary or "")
        finally:
            db2.close()
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


def test_f046_alembic_single_head_and_reversible(tmp_path: Path):
    """迁移保持单一 head 且包含 20260908_identify_cache，支持 upgrade -> downgrade -> upgrade 幂等。"""
    import os
    import subprocess
    import sys

    backend_dir = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"Unexpected multiple Alembic heads: {heads}"
    assert script.get_revision("20260908_identify_cache") is not None

    db_file = tmp_path / "alembic_v2220.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"

    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(backend_dir), env=env, check=True)
    eng = create_engine(f"sqlite:///{db_file.as_posix()}")
    assert inspect(eng).has_table("identify_cache")
    eng.dispose()

    subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "20260907_push_subscriptions"],
        cwd=str(backend_dir),
        env=env,
        check=True,
    )
    eng2 = create_engine(f"sqlite:///{db_file.as_posix()}")
    assert not inspect(eng2).has_table("identify_cache")
    eng2.dispose()

    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=str(backend_dir), env=env, check=True)
    eng3 = create_engine(f"sqlite:///{db_file.as_posix()}")
    assert inspect(eng3).has_table("identify_cache")
    eng3.dispose()


# ---------------------------------------------------------------- Block C 小缺陷批


def test_r2_120_adapter_error_includes_underlying_reason():
    """R2-120: 适配器初始化失败时拼接 last_init_error，不裸报'取不到网盘账号适配器'。"""
    fake_source = SimpleNamespace(source_type="account", account_name="夸克主号", dir_path="/待整理")
    fake_mgr = SimpleNamespace(
        get_adapter_for_task=lambda *a, **kw: None,
        get_last_init_error=lambda *a, **kw: "Cookie 已失效（401）",
    )
    with patch("app.services.monitor_organize.runner.DatabaseAccountManager", return_value=fake_mgr):
        try:
            runner.get_source_adapter(MagicMock(), fake_source)
            assert False, "expected MonitorOrganizeError"
        except runner.MonitorOrganizeError as exc:
            assert "夸克主号" in str(exc)
            assert "Cookie 已失效（401）" in str(exc)


def test_r2_121_zero_link_initial_search_requires_quality_floor():
    """R2-121: 零链接首次搜源低于 min_files(10) 且低于 min_bytes(5GiB) 时转 needs_manual，不自动采纳。"""
    low_candidate = {"files": 2, "bytes": int(2.3 * 1024 * 1024 * 1024), "season": 1, "episode": 2, "max_ep": "S01E02"}
    ok_low, reason_low, _diff = drama_share_autoupdate.evaluate_share_candidate_upgrade({}, low_candidate)
    assert ok_low is False
    assert reason_low == "needs_manual"

    # 满足文件数 >= 10 → 可采纳
    enough_files = {"files": 12, "bytes": int(1.5 * 1024 * 1024 * 1024), "season": 1, "episode": 12, "max_ep": "S01E12"}
    ok_files, _reason_files, _ = drama_share_autoupdate.evaluate_share_candidate_upgrade({}, enough_files)
    assert ok_files is True

    # 满足体积 >= 5 GiB → 可采纳
    enough_bytes = {"files": 2, "bytes": int(6 * 1024 * 1024 * 1024), "season": 1, "episode": 2, "max_ep": "S01E02"}
    ok_bytes, _reason_bytes, _ = drama_share_autoupdate.evaluate_share_candidate_upgrade({}, enough_bytes)
    assert ok_bytes is True


def test_r2_123_summary_excludes_probe_and_expected_4xx(tmp_path: Path):
    """R2-123: 24h 异常汇总排除 probe 与 4xx 预期失败，并标注 expected_failed_excluded。"""
    _engine, SessionLocal = _make_session(tmp_path)
    db = SessionLocal()
    try:
        operation_logs.write_operation_log(
            db,
            module="drive_probe",
            action="health_probe",
            status="failed",
            summary="定时探针失败",
            error_message="probe timeout",
        )
        operation_logs.write_operation_log(
            db,
            module="sync",
            action="manual_check",
            status="failed",
            summary="参数校验失败",
            error_message="HTTP 400 Bad Request",
        )
        operation_logs.write_operation_log(
            db,
            module="monitor_organize",
            action="apply",
            status="failed",
            summary="网盘写入 500 内部异常",
            error_message="500 Internal Server Error",
        )
        db.commit()

        summary = operation_logs.get_operation_logs_summary(db, hours=24)
        assert summary["by_status"]["failed"] == 1
        assert summary["expected_failed_excluded"] == 2
        assert "probe" in summary["scope_detail"]
    finally:
        db.close()


def test_r2_119_build_run_board_includes_tmdb_unmatched():
    """R2-119: build_run_board 同时返回 tmdb_unmatched 与旧别名 unmatched。"""
    fake_item = SimpleNamespace(
        id=1,
        media_type="movie",
        title="某电影",
        origin_name="movie.mkv",
        year=2024,
        season=None,
        episode=None,
        tmdb_id=None,
        category="外语电影",
        status="planned",
        is_override=False,
        quality_flag="unmatched",
    )
    fake_run = SimpleNamespace(id=1, task_id=1, status="success", mode="dry_run", items=[fake_item])
    board = runner.build_run_board(fake_run)
    assert board["precheck"]["unmatched"] == 1
    assert board["precheck"]["tmdb_unmatched"] == 1
    assert "TMDB" in board["precheck"]["unmatched_label"]
