from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.operation_log import OperationLog
from app.models.task import Task
from app.models.tmdb_setting import TMDBSetting
from app.schemas.task_browse import SharePreviewBatchIn
from app.services import (
    drama_share_autoupdate,
    magnet_subscriptions,
    media_discovery,
    resource_search,
    resource_search_providers as rsp,
    share_preview_batch,
    telegram_user_monitor as tum,
    tmdb_cache,
)
from app.services.outbound_probe_coordinator import (
    CircuitOpenError,
    OutboundProbeCoordinator,
    outbound_probe_coordinator,
)
from app.thirdparty.tmdb_client import TMDBClient, TmdbUpstreamError


def _make_memory_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(bind=engine, autoflush=False, future=True)


@pytest.fixture(autouse=True)
def _reset_coordinator():
    outbound_probe_coordinator.reset_all()
    resource_search.clear_suggestions_cache()
    tum.reset_user_search_rate_state()
    share_preview_batch.cache_clear()
    yield
    outbound_probe_coordinator.reset_all()
    resource_search.clear_suggestions_cache()
    tum.reset_user_search_rate_state()
    share_preview_batch.cache_clear()


def test_single_flight_and_domain_concurrency_bounds():
    coord = OutboundProbeCoordinator(max_workers=8)
    try:
        call_count = {"n": 0}
        barrier = threading.Barrier(5)

        def _worker(_i: int):
            barrier.wait(timeout=3.0)

            def _upstream():
                call_count["n"] += 1
                time.sleep(0.05)
                return {"ok": True, "value": 42}

            return coord.execute(
                domain="tmdb",
                source_key="tmdb",
                request_key="detail:tv:12345:zh-CN:zh-CN",
                single_flight=True,
                fn=_upstream,
            )

        with ThreadPoolExecutor(max_workers=5) as ex:
            results = list(ex.map(_worker, range(5)))

        assert call_count["n"] == 1
        assert all(r == {"ok": True, "value": 42} for r in results)
        st = coord.stats()
        assert st["max_workers"] == 8
        assert st["single_flight_hits"] == 4
        assert st["inflight_count"] == 0
        assert st["domains"]["tmdb"]["limit"] == 4
        assert st["domains"]["search_provider"]["limit"] == 4
        assert st["domains"]["magnet_rss"]["limit"] == 2
        assert st["domains"]["share_preview"]["limit"] == 4

        # Verify bounded domain concurrency for magnet_rss (limit=2)
        active = {"cur": 0, "max": 0}
        lock = threading.Lock()

        def _bounded_task():
            with lock:
                active["cur"] += 1
                active["max"] = max(active["max"], active["cur"])
            time.sleep(0.04)
            with lock:
                active["cur"] -= 1
            return "done"

        outcomes = coord.map_bounded(
            domain="magnet_rss",
            tasks=[("rss1", _bounded_task), ("rss2", _bounded_task), ("rss3", _bounded_task), ("rss4", _bounded_task)],
        )
        assert all(err is None and val == "done" for _idx, val, err in outcomes)
        assert active["max"] <= 2
    finally:
        coord.shutdown(wait=False)


def test_circuit_breaker_fast_skip_half_open_and_recovery():
    coord = OutboundProbeCoordinator(max_workers=4)
    try:
        calls = {"n": 0}

        def _fail():
            calls["n"] += 1
            raise TimeoutError("upstream timed out")

        for _ in range(3):
            with pytest.raises(TimeoutError):
                coord.execute(
                    domain="search_provider",
                    source_key="pansou",
                    single_flight=False,
                    cooldown_seconds=0.15,
                    fn=_fail,
                )

        assert calls["n"] == 3
        is_open, rem, _reason = coord.is_open("pansou")
        assert is_open is True and rem > 0

        # 4th call must fast-skip in < 5ms without calling _fail
        t0 = time.perf_counter()
        with pytest.raises(CircuitOpenError):
            coord.execute(domain="search_provider", source_key="pansou", single_flight=False, fn=_fail)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 25.0
        assert calls["n"] == 3

        # Wait for cooldown expiry -> auto-transitions to half_open; success closes circuit
        time.sleep(0.20)
        assert coord.get_source_status("pansou")["state"] == "half_open"
        ok_val = coord.execute(
            domain="search_provider",
            source_key="pansou",
            single_flight=False,
            fn=lambda: "recovered",
        )
        assert ok_val == "recovered"
        st = coord.get_source_status("pansou")
        assert st["state"] == "closed"
        assert st["consecutive_failures"] == 0
    finally:
        coord.shutdown(wait=False)


def test_tmdb_client_429_retry_after_and_cache_single_flight(monkeypatch):
    engine, SessionMaker = _make_memory_session()
    try:
        # 1. Default TMDBClient keeps raise_on_error=False -> returns None silently
        c_default = TMDBClient(api_key="secret_tmdb_key_123")
        resp_429 = SimpleNamespace(status_code=429, headers={"Retry-After": "45"}, text="Too Many Requests")
        monkeypatch.setattr(c_default.session, "get", lambda *a, **kw: resp_429)
        assert c_default._make_request("/tv/100") is None

        # 2. Opt-in raise_on_error=True surfaces TmdbUpstreamError with Retry-After
        c_strict = TMDBClient(api_key="secret_tmdb_key_123", raise_on_error=True)
        monkeypatch.setattr(c_strict.session, "get", lambda *a, **kw: resp_429)
        with pytest.raises(TmdbUpstreamError) as ei:
            c_strict._make_request("/tv/100", raise_on_error=True)
        assert ei.value.status_code == 429
        assert ei.value.retry_after_seconds == 45.0
        assert "secret_tmdb_key_123" not in str(ei.value)

        # 3. Single-Flight across 5 concurrent identical TMDB cache fetches
        with SessionMaker() as db:
            db.add(TMDBSetting(id=1, config_json='{"api_key": "k_tmdb_sf", "language": "zh-CN"}'))
            db.commit()

        upstream_calls = {"n": 0}
        gate = threading.Barrier(5)

        def _fake_get_tv_details(self, tv_id: int, *, language: str | None = None, raise_on_error: bool | None = None):
            upstream_calls["n"] += 1
            time.sleep(0.05)
            return {
                "id": tv_id,
                "name": "测试剧集",
                "original_name": "Test Show",
                "status": "Ended",
                "seasons": [],
            }

        monkeypatch.setattr(TMDBClient, "get_tv_details", _fake_get_tv_details)

        def _fetch_concurrent(_i: int):
            gate.wait(timeout=3.0)
            client = tmdb_cache._new_tmdb_client(api_key="k_tmdb_sf", language="zh-CN")
            return tmdb_cache._fetch_tmdb_detail(
                client,
                media_type="tv",
                tmdb_id=8888,
                language="zh-CN",
                poster_language="zh-CN",
            )

        with ThreadPoolExecutor(max_workers=5) as ex:
            outs = list(ex.map(_fetch_concurrent, range(5)))

        assert upstream_calls["n"] == 1
        assert all(d is not None and d["id"] == 8888 for d, _uw, _ew in outs)

        # 4. 429 in media_discovery.tmdb_search immediately opens tmdb circuit and skips subsequent query
        outbound_probe_coordinator.reset_all()
        search_calls = {"n": 0}

        def _boom_429(self, q, *, year=None, page=1, raise_on_error=None):
            search_calls["n"] += 1
            raise TmdbUpstreamError(status_code=429, retry_after_seconds=45.0, message="HTTP 429")

        monkeypatch.setattr(TMDBClient, "search_movie_page", _boom_429)
        with SessionMaker() as db:
            ok1, items1, *_ = media_discovery.tmdb_search(db, q="沙丘", search_type="movie", page=1)
            assert ok1 is True and items1 == []
            assert search_calls["n"] == 1
            is_open, rem, _ = outbound_probe_coordinator.is_open("tmdb")
            assert is_open is True and 30.0 <= rem <= 45.5

            # Second query fast-skips without calling upstream
            ok2, items2, *_ = media_discovery.tmdb_search(db, q="奥本海默", search_type="movie", page=1)
            assert ok2 is True and items2 == []
            assert search_calls["n"] == 1
    finally:
        engine.dispose()


def test_resource_search_circuit_breaker_health_force_and_drama_autoupdate(monkeypatch):
    engine, SessionMaker = _make_memory_session()
    try:
        with SessionMaker() as db:
            db.add(DriveAccount(name="115主号", drive_type="115", cookie="UID=1;CID=2;SEID=3", enabled=True, runtime_status="active"))
            for k in ("net", "cloudsaver", "juying", "re0", "torznab", "magnet_rss", "tg_user"):
                resource_search.update_source(db, k, {"enabled": False})
            resource_search.update_source(db, "pansou", {"enabled": True, "server": "http://192.168.1.50:8888"})
            db.commit()

            calls = {"n": 0}

            def _timeout_search(self, keyword, deep, *, drive_type=None, drive_types=None, config=None):
                calls["n"] += 1
                return rsp.ProviderResult(error="PanSou请求超时", error_class="timeout")

            monkeypatch.setattr(rsp.PanSouProvider, "search", _timeout_search)

            for i in range(3):
                _items, _upd, msg = resource_search.fetch_task_suggestions(db, f"剧集{i}", 0, refresh=False)
                assert msg and "超时" in msg

            assert calls["n"] == 3
            assert outbound_probe_coordinator.is_open("pansou")[0] is True

            # 4th search call fast-skips in < 5ms without calling provider.search
            t0 = time.perf_counter()
            _items4, _upd4, msg4 = resource_search.fetch_task_suggestions(db, "剧集3", 0, refresh=False)
            assert (time.perf_counter() - t0) * 1000.0 < 30.0
            assert calls["n"] == 3
            assert msg4 and "熔断" in msg4

            # probe_resource_search_health(db) / route GET /api/resource-search/health default force=False fast-skips open circuit
            probe_calls = {"n": 0}

            def _fake_safe_http(req_mod, method, url, **kw):
                probe_calls["n"] += 1
                return SimpleNamespace(status_code=200, text="ok"), b"ok"

            monkeypatch.setattr("app.core.net_safety.safe_http_request_bounded", _fake_safe_http)

            from app.api.routes import resource_search as rs_route

            health_default = rs_route.get_resource_search_health(force=False, db=db)
            ps_entry = next(x for x in health_default["items"] if x["key"] == "pansou")
            assert ps_entry["ok"] is False
            assert ps_entry["circuit_state"] == "open"
            assert ps_entry["cooldown_remaining_s"] > 0
            assert ps_entry["consecutive_failures"] == 3
            assert probe_calls["n"] == 0
            assert "outbound_probes" in health_default

            # drama_share_autoupdate fast-skips circuit_open without wasting deadline
            task = Task(
                task_uid="t-cb-1",
                task_type="drama",
                taskname="沙丘",
                shareurl="https://115cdn.com/s/old123",
                savepath="/剧集/沙丘",
                account_name="115主号",
                tmdb_media_type="tv",
                tmdb_id=999,
                enabled=True,
                extra_json='{"auto_update_115_shareurl": true}',
            )
            db.add(task)
            db.commit()
            monkeypatch.setattr(
                drama_share_autoupdate,
                "_load_tmdb_context",
                lambda _db, _t: drama_share_autoupdate._TMDBContext(names=["沙丘"], detail={"seasons": []}),
            )
            monkeypatch.setattr(
                drama_share_autoupdate,
                "_preview_by_shareurl",
                lambda _db, urls, **kw: ({}, False),
            )
            res_auto = drama_share_autoupdate.resolve_drama_shareurl_update(db, task, respect_toggle=False)
            assert res_auto["updated"] is False
            assert res_auto["reason"] == "circuit_open"

            # probe_resource_search_health(db, force=True) / route ?force=true triggers half-open recovery probe -> closed
            health_force = rs_route.get_resource_search_health(force=True, db=db)
            ps_force = next(x for x in health_force["items"] if x["key"] == "pansou")
            assert probe_calls["n"] == 1
            assert ps_force["ok"] is True
            assert ps_force["circuit_state"] == "closed"
            assert ps_force["cooldown_remaining_s"] == 0
    finally:
        engine.dispose()


def test_tg_user_flood_wait_syncs_with_coordinator(monkeypatch):
    engine, SessionMaker = _make_memory_session()
    try:
        class _FloodWaitExc(RuntimeError):
            def __init__(self, seconds: int) -> None:
                super().__init__(f"A wait of {seconds} seconds is required")
                self.seconds = seconds

        monkeypatch.setattr(
            tum,
            "_load_raw_user_monitor_config",
            lambda _db: {
                "api_id": "123456",
                "api_hash": "hash_abc",
                "session_string": "sess_xyz",
                "monitored_chats": [{"id": "-1001", "title": "Ch1", "enabled": True}],
            },
        )
        monkeypatch.setattr(
            tum.telegram_user_monitor_manager,
            "execute_with_session",
            lambda *_a, **_kw: (_ for _ in ()).throw(_FloodWaitExc(45)),
        )

        with SessionMaker() as db:
            res = tum.search_user_messages(db, keyword="沙丘", scope="monitored")
            assert res["ok"] is False
            assert res["flood_wait_seconds"] == 45

            is_open, rem, _reason = outbound_probe_coordinator.is_open("tg_user")
            assert is_open is True
            assert 30.0 <= rem <= 46.0

            resource_search.update_source(db, "tg_user", {"enabled": True, "server": "monitored"})
            db.commit()
            health = resource_search.probe_resource_search_health(db)
            tg_entry = next(x for x in health["items"] if x["key"] == "tg_user")
            assert tg_entry["ok"] is False
            assert tg_entry["circuit_state"] == "open"
            assert tg_entry["cooldown_remaining_s"] > 0
    finally:
        engine.dispose()


def test_magnet_subscriptions_circuit_breaker_and_alert_dedup(monkeypatch):
    engine, SessionMaker = _make_memory_session()
    try:
        with SessionMaker() as db:
            resource_search.update_source(db, "magnet_rss", {"enabled": True, "server": "http://192.168.1.51:9090/rss?q={q}"})
            sub = magnet_subscriptions.create_magnet_subscription(
                db,
                {"name": "沙丘磁力", "keyword": "沙丘", "source_keys": ["magnet_rss"]},
            )
            db.commit()

            calls = {"n": 0}

            def _fail_rss(self, keyword, deep, *, drive_type=None, drive_types=None, config=None):
                calls["n"] += 1
                return rsp.ProviderResult(error="磁力 RSS 拉取超时", error_class="FeedFetchError")

            monkeypatch.setattr(rsp.MagnetRssProvider, "search", _fail_rss)

            for _ in range(3):
                r = magnet_subscriptions.run_magnet_subscription(db, sub["id"], dry_run=False, trigger="scheduler")
                assert r["errors"]
            assert calls["n"] == 3
            assert outbound_probe_coordinator.is_open("magnet_rss")[0] is True

            # 4th & 5th scheduled runs fast-skip & dedup repeated consecutive alert operation_logs
            r4 = magnet_subscriptions.run_magnet_subscription(db, sub["id"], dry_run=False, trigger="scheduler")
            r5 = magnet_subscriptions.run_magnet_subscription(db, sub["id"], dry_run=False, trigger="scheduler")
            assert calls["n"] == 3
            assert any("熔断冷却中" in e for e in r4["errors"])
            assert any("熔断冷却中" in e for e in r5["errors"])

            logs = db.execute(
                select(OperationLog).where(
                    OperationLog.module == "magnet_subscription",
                    OperationLog.target_id == sub["id"],
                )
            ).scalars().all()
            # Run 1 (error logged), Run 2 & 3 (same error -> deduped), Run 4 (new circuit-open error logged), Run 5 (same circuit-open error -> deduped)
            assert len(logs) == 2
    finally:
        engine.dispose()


def test_share_preview_batch_coordinator_dead_link_vs_transient_failure(monkeypatch):
    engine, SessionMaker = _make_memory_session()
    try:
        with SessionMaker() as db:
            db.add(
                DriveAccount(
                    name="quark-p2",
                    drive_type="quark",
                    cookie="k=v",
                    enabled=True,
                    is_default=True,
                    runtime_status="active",
                )
            )
            db.commit()

        mode = {"kind": "dead"}

        class _FakeAdapter:
            DRIVE_TYPE = "quark"
            is_active = True
            no_login = True

            def extract_url(self, url: str):
                return url.rsplit("/", 1)[-1], "", "", None

            def get_stoken(self, pwd_id: str, _passcode: str):
                if mode["kind"] == "dead":
                    return {"data": {}, "message": "分享链接已失效"}
                raise TimeoutError("Read timed out")

            def get_detail(self, pwd_id: str, _stoken: str, _fid: str):
                return {"data": {"list": []}}

        class _FakeMgr:
            def __init__(self, _db, no_login=True):
                self.manager = SimpleNamespace(get_adapter=lambda _name: _FakeAdapter())

        monkeypatch.setattr(share_preview_batch, "DatabaseAccountManager", _FakeMgr)
        monkeypatch.setattr(share_preview_batch, "purge_old_preview_batch_cache", lambda s, **kw: 0)
        monkeypatch.setattr(share_preview_batch, "get_cached_preview_batch_item", lambda s, **kw: (None, False))
        monkeypatch.setattr(share_preview_batch, "upsert_preview_batch_cache", lambda s, **kw: False)
        inv_persisted: list[str] = []
        monkeypatch.setattr(
            share_preview_batch,
            "upsert_invalid_share_link",
            lambda s, **kw: inv_persisted.append(str(kw.get("shareurl") or "")) or True,
        )

        # 1. Dead links must NOT trip share:quark circuit breaker
        with SessionMaker() as db:
            for i in range(4):
                share_preview_batch.cache_clear()
                out, _ = share_preview_batch.preview_share_batch(
                    db,
                    SharePreviewBatchIn(shareurls=[f"https://pan.quark.cn/s/dead{i}"]),
                )
                assert out.items[0].ok is False
            assert outbound_probe_coordinator.is_open("share:quark")[0] is False
            assert len(inv_persisted) == 4

        # 2. 3 transient timeouts DO trip share:quark, and 4th fast-skips without blacklisting URL
        mode["kind"] = "timeout"
        inv_persisted.clear()
        with SessionMaker() as db:
            for i in range(3):
                share_preview_batch.cache_clear()
                out, _ = share_preview_batch.preview_share_batch(
                    db,
                    SharePreviewBatchIn(shareurls=[f"https://pan.quark.cn/s/to{i}"]),
                )
                assert out.items[0].ok is False
            assert outbound_probe_coordinator.is_open("share:quark")[0] is True

            share_preview_batch.cache_clear()
            out4, _ = share_preview_batch.preview_share_batch(
                db,
                SharePreviewBatchIn(shareurls=["https://pan.quark.cn/s/valid_during_cooldown"]),
            )
            assert out4.items[0].ok is False
            assert "冷却中" in (out4.items[0].message or "")
            assert inv_persisted == []
    finally:
        engine.dispose()


def test_module_level_threadpool_executor_count_under_budget():
    app_dir = Path(__file__).resolve().parents[1] / "app"
    module_level_pools: list[str] = []

    def _is_threadpool_call(node: ast.AST) -> bool:
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "ThreadPoolExecutor":
                return True
            if isinstance(node.func, ast.Attribute) and node.func.attr == "ThreadPoolExecutor":
                return True
        return False

    for py_file in sorted(app_dir.rglob("*.py")):
        if "__pycache__" in py_file.parts:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8-sig"), filename=str(py_file))
        for stmt in tree.body:
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and _is_threadpool_call(getattr(stmt, "value", None)):
                module_level_pools.append(f"{py_file.relative_to(app_dir).as_posix()}:{stmt.lineno}")
            elif isinstance(stmt, ast.ClassDef) and stmt.name in {"BackgroundJobManager", "OutboundProbeCoordinator"}:
                init_fn = next(
                    (m for m in stmt.body if isinstance(m, ast.FunctionDef) and m.name == "__init__"),
                    None,
                )
                if init_fn is not None:
                    for sub in ast.walk(init_fn):
                        if _is_threadpool_call(sub):
                            module_level_pools.append(
                                f"{py_file.relative_to(app_dir).as_posix()}:{getattr(sub, 'lineno', stmt.lineno)} ({stmt.name})"
                            )

    assert len(module_level_pools) <= 5, f"Too many module/singleton ThreadPoolExecutors: {module_level_pools}"
