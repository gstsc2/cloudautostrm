"""v2.23.0 验收测试：
- R2-143 (P1): get_source_adapter() 启动/重启冷态先调用 init_for_tasks() 登录，不再哑火；Cookie 失效时透出真实错误原因
- F-145 (P3): POST /api/monitor-organize/identify/test 走缓存并落库 commit，连测两次第二次 cache.hit=True 且 cache/stats.total 不增长
- F-146 (P3): /api/dl2/stats 新增 cold_miss_samples（环形保留 20 条，首访冷 miss 追加 1 条，热命中不新增）
- F-147 (P2): scripts/deploy.sh 存在、LF 换行且包含版本断言与健康轮询
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.deps import CurrentUser, get_current_user
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.services import dl2_redirect
from app.services.monitor_organize import identify_cache, runner


def _make_session(tmp_path: Path):
    db_path = tmp_path / "v2230.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionLocal


def _fake_admin() -> CurrentUser:
    user = SimpleNamespace(id=1, username="admin", is_active=True, role="admin")
    return CurrentUser(user=user, roles=["admin"], permissions={TASK_READ, TASK_WRITE})


# ---------------------------------------------------------------- R2-143


def test_r2_143_get_source_adapter_inits_cold_adapter_on_restart():
    """R2-143: 冷态重启后 get_source_adapter() 必先 init_for_tasks([task_spec]) 将 is_active 刷为 True。"""
    fake_source = SimpleNamespace(source_type="account", account_name="夸克主号", dir_path="/待整理")
    state = {"active": False, "init_called": 0}
    fake_adapter = SimpleNamespace(DRIVE_TYPE="quark", cookie="valid_cookie=1", is_active=False)

    def _init_for_tasks(tasks):
        state["init_called"] += 1
        assert tasks == [{"account_name": "夸克主号"}]
        state["active"] = True
        fake_adapter.is_active = True

    def _get_adapter_for_task(task, *, allow_inactive=False, exclude=None):
        if state["active"] or allow_inactive:
            return fake_adapter
        return None

    fake_mgr = SimpleNamespace(
        init_for_tasks=_init_for_tasks,
        get_adapter_for_task=_get_adapter_for_task,
        get_last_init_error=lambda *a, **kw: None,
    )
    with patch("app.services.monitor_organize.runner.DatabaseAccountManager", return_value=fake_mgr):
        adapter = runner.get_source_adapter(MagicMock(), fake_source)
        assert adapter is fake_adapter
        assert state["init_called"] == 1
        assert adapter.is_active is True


def test_r2_143_corrupted_cookie_surfaces_real_init_error():
    """R2-143 + R2-120: Cookie 改坏导致 init 失败时，报错必须透出具体原因（如 Cookie 已失效）而非模糊文案。"""
    fake_source = SimpleNamespace(source_type="account", account_name="夸克主号", dir_path="/待整理")
    fake_adapter = SimpleNamespace(
        DRIVE_TYPE="quark",
        cookie="bad_cookie",
        is_active=False,
        last_init_error="夸克网页 Cookie 已失效或认证未通过，请重新扫码登录",
    )

    fake_mgr = SimpleNamespace(
        init_for_tasks=lambda tasks: None,
        get_adapter_for_task=lambda task, *, allow_inactive=False, exclude=None: fake_adapter if allow_inactive else None,
        get_last_init_error=lambda task: "夸克主号: 夸克网页 Cookie 已失效或认证未通过，请重新扫码登录",
    )
    with patch("app.services.monitor_organize.runner.DatabaseAccountManager", return_value=fake_mgr):
        try:
            runner.get_source_adapter(MagicMock(), fake_source)
            assert False, "expected MonitorOrganizeError"
        except runner.MonitorOrganizeError as exc:
            msg = str(exc)
            assert "夸克主号" in msg
            assert "Cookie 已失效" in msg


def test_r2_143_allow_inactive_fallback_when_no_init_error():
    """R2-143: 若无明确登录错误但适配器未标记 is_active，兜底按 allow_inactive=True 继续。"""
    fake_source = SimpleNamespace(source_type="account", account_name="天翼主号", dir_path="/待整理")
    fake_adapter = SimpleNamespace(DRIVE_TYPE="cloud189", cookie="c=1", is_active=False, last_init_error=None)

    fake_mgr = SimpleNamespace(
        init_for_tasks=lambda tasks: None,
        get_adapter_for_task=lambda task, *, allow_inactive=False, exclude=None: fake_adapter if allow_inactive else None,
        get_last_init_error=lambda task: None,
    )
    with patch("app.services.monitor_organize.runner.DatabaseAccountManager", return_value=fake_mgr):
        adapter = runner.get_source_adapter(MagicMock(), fake_source)
        assert adapter is fake_adapter


# ---------------------------------------------------------------- F-145


def test_f145_identify_test_uses_cache_and_commits(tmp_path: Path):
    """F-145: POST /api/monitor-organize/identify/test 连测两次，第二次命中缓存（memory/db）且 total 不增长。"""
    identify_cache.clear_memory_cache()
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
        search_calls = 0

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
            return (
                True,
                {
                    "id": 197067,
                    "name": "三体",
                    "first_air_date": "2023-01-15",
                    "genres": [{"id": 10765, "name": "Sci-Fi"}],
                    "original_language": "zh",
                    "origin_country": ["CN"],
                },
                False,
                None,
                None,
            )

        client = TestClient(app)
        payload = {"filename": "三体.2023.S01E01.2160p.mkv", "use_tmdb": True, "ai_enabled": False}
        with (
            patch("app.services.monitor_organize.identify.tmdb_search", side_effect=fake_tmdb_search),
            patch("app.services.monitor_organize.identify.get_tmdb_detail_cached", side_effect=fake_tmdb_detail),
        ):
            r1 = client.post("/api/monitor-organize/identify/test", json=payload)
            assert r1.status_code == 200, r1.text
            d1 = r1.json()
            assert d1["tmdb_id"] == "197067"
            assert d1["cache"]["hit"] is False
            assert search_calls >= 1
            calls_after_first = search_calls

            stats1 = client.get("/api/monitor-organize/identify/cache/stats").json()
            assert stats1["total"] == 1
            assert stats1["total_hits"] == 0

            # 第二次测试：命中内存缓存，0 次新增 TMDB 请求，total 不增长
            r2 = client.post("/api/monitor-organize/identify/test", json=payload)
            assert r2.status_code == 200, r2.text
            d2 = r2.json()
            assert d2["tmdb_id"] == "197067"
            assert d2["cache"]["hit"] is True
            assert d2["cache"]["source"] == "memory"
            assert search_calls == calls_after_first

            stats2 = client.get("/api/monitor-organize/identify/cache/stats").json()
            assert stats2["total"] == 1
            assert stats2["total_hits"] == 1

            # 清空内存模拟重启后第三次测试：命中 DB 缓存，source == "db"
            identify_cache.clear_memory_cache()
            r3 = client.post("/api/monitor-organize/identify/test", json=payload)
            assert r3.status_code == 200
            d3 = r3.json()
            assert d3["cache"]["hit"] is True
            assert d3["cache"]["source"] == "db"
            assert search_calls == calls_after_first
    finally:
        identify_cache.clear_memory_cache()
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


# ---------------------------------------------------------------- F-146


def test_f146_dl2_stats_cold_miss_samples_ring_and_hit_dedup(tmp_path: Path):
    """F-146: 新文件冷 miss 后 cold_miss_samples 增加 1 条；热命中不新增；环形最多保留 20 条。"""
    dl2_redirect.dl2_stats.reset()
    dl2_redirect.dl2_link_cache.clear()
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
        fake_link = dl2_redirect.DirectLink(
            url="https://cdn.example.com/video.mkv",
            fid="fid-1",
            account_name="天翼主号",
        )
        call_seq = {"n": 0}

        def _fake_resolve(db, drive, path, **kwargs):
            call_seq["n"] += 1
            if call_seq["n"] == 1:
                return fake_link, "miss", 42.5, 118.2
            return fake_link, "hit", 0.0, 0.0

        client = TestClient(app)
        with SessionLocal() as _tok_db:
            dl2_tok = dl2_redirect.get_dl2_playback_options(_tok_db).get("dl2_url_token") or ""
        tok_hdr = {"X-DL2-Token": dl2_tok} if dl2_tok else {}
        with patch("app.api.routes.dl2.resolve_for_redirect", side_effect=_fake_resolve):
            r1 = client.get("/dl2/189/tv/show/ep01.mkv", headers=tok_hdr, follow_redirects=False)
            assert r1.status_code == 307
            r2 = client.get("/dl2/189/tv/show/ep01.mkv", headers=tok_hdr, follow_redirects=False)
            assert r2.status_code == 307

        stats = client.get("/api/dl2/stats").json()
        samples = stats["cold_miss_samples"]
        assert len(samples) == 1
        assert samples[0]["path"] == "/189/tv/show/ep01.mkv"
        assert samples[0]["resolve_ms"] == 42.5
        assert samples[0]["hop_ms"] == 118.2
        assert samples[0]["at"].endswith("Z")

        # 环形上限 20 条
        for idx in range(25):
            dl2_redirect.dl2_stats.record_cold_miss(path=f"/189/f{idx}.mkv", resolve_ms=10.0 + idx, hop_ms=20.0)
        snap = dl2_redirect.dl2_stats.snapshot()
        assert len(snap["cold_miss_samples"]) == 20
        assert snap["cold_miss_samples"][-1]["path"] == "/189/f24.mkv"
    finally:
        dl2_redirect.dl2_stats.reset()
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


# ---------------------------------------------------------------- F-147


def test_f147_deploy_script_exists_and_checks_version():
    """F-147: scripts/deploy.sh 存在且包含镜像版本断言与健康检查轮询逻辑。"""
    repo_root = Path(__file__).resolve().parents[2]
    deploy_sh = repo_root / "scripts" / "deploy.sh"
    assert deploy_sh.exists(), f"missing {deploy_sh}"
    text = deploy_sh.read_text(encoding="utf-8")
    assert "\r\n" not in text
    assert "grep APP_VERSION /app/backend/app/core/version.py" in text
    assert "docker compose -f" in text
    assert "build_tag" in text
    assert "ImageID" in text
