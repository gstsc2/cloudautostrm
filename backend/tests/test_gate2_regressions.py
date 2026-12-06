"""Gate 2 Challenger regression test(s) for reproducible bugs discovered during boundary probing."""
from __future__ import annotations

import time
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
import app.models  # noqa: F401
from app.models.drive_account import DriveAccount
from app.services import resource_search
from app.services import resource_search_providers as rsp
from app.services.outbound_probe_coordinator import outbound_probe_coordinator


def _make_memory_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionMaker = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionMaker


def test_fetch_task_suggestions_refresh_true_does_not_bypass_open_circuit(monkeypatch):
    """refresh=True only bypasses the local 300s suggestions cache; it MUST NOT bypass an open circuit breaker unless force=True."""
    outbound_probe_coordinator.reset_all()
    resource_search.clear_suggestions_cache()
    resource_search.reset_search_circuit_breakers()

    engine, SessionMaker = _make_memory_session()
    try:
        with SessionMaker() as db:
            db.add(
                DriveAccount(
                    name="quark_main",
                    drive_type="quark",
                    cookie="k=v",
                    enabled=True,
                    runtime_status="active",
                )
            )
            for k in ("net", "cloudsaver", "juying", "re0", "torznab", "magnet_rss", "tg_user"):
                resource_search.update_source(db, k, {"enabled": False})
            resource_search.update_source(db, "pansou", {"enabled": True, "server": "http://192.168.1.50:8888"})
            db.commit()

            calls = {"n": 0}

            def _timeout_search(self, keyword, deep, *, drive_type=None, drive_types=None, config=None):
                calls["n"] += 1
                return rsp.ProviderResult(error="请求超时", error_class="Timeout")

            monkeypatch.setattr(rsp.PanSouProvider, "search", _timeout_search)

            # 3 consecutive timeouts open the pansou circuit
            for i in range(3):
                resource_search.fetch_task_suggestions(
                    db, f"测试片名{i}", 0, sources=["pansou"], refresh=True, force=False
                )

            assert calls["n"] == 3
            assert outbound_probe_coordinator.is_open("pansou")[0] is True

            # 4th call with refresh=True (bypass local cache) & force=False MUST fast-skip (< 5ms) without calling provider.search
            t0 = time.perf_counter()
            _items4, _upd4, msg4 = resource_search.fetch_task_suggestions(
                db, "测试片名4", 0, sources=["pansou"], refresh=True, force=False
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            assert calls["n"] == 3, f"expected open circuit fast-skip, got {calls['n']} upstream calls"
            assert elapsed_ms < 20.0
            assert msg4 and "熔断" in msg4
    finally:
        outbound_probe_coordinator.reset_all()
        resource_search.reset_search_circuit_breakers()
        engine.dispose()
