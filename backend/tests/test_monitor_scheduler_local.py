"""定时调度层的监控源执行测试。

覆盖的 bug（2026-11-27 发现并修复）：
`app/extensions/runtime/monitor_organize_scheduler.py:run_monitor_source` 原来直接用
`DatabaseAccountManager(...).get_adapter_for_task(...)` 取适配器，没走
`app/services/monitor_organize/runner.py:get_source_adapter`，于是 `source_type=local`
的监控源到点必写 `last_error="无法访问监控目录：…"` 后返回 —— 手动触发正常、定时全废。
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  确保所有模型都注册到 Base.metadata
from app.db.base import Base
from app.extensions.runtime import monitor_organize_scheduler as sched
from app.models.monitor_organize_run import MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services.monitor_organize import runner
from app.services.monitor_organize.local_adapter import LocalAdapter


@pytest.fixture()
def session_factory(monkeypatch):
    """内存库 + 把调度模块里的 SessionLocal 换成测试工厂。"""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, future=True)
    monkeypatch.setattr(sched, "SessionLocal", factory)
    try:
        yield factory
    finally:
        engine.dispose()


def test_get_source_adapter_local_returns_local_adapter(session_factory, tmp_path):
    """get_source_adapter 对 local 源必须返回 LocalAdapter（而不是网盘适配器）。"""
    with session_factory() as db:
        source = MonitorSource(name="本地源", source_type="local", dir_path=str(tmp_path), account_name="")
        db.add(source)
        db.commit()
        db.refresh(source)
        assert isinstance(runner.get_source_adapter(db, source), LocalAdapter)


def test_run_monitor_source_local_source_scans_and_runs(session_factory, tmp_path):
    """定时任务对 local 源应能正常扫描并跑出一次 dry-run。"""
    media_dir = tmp_path / "in"
    media_dir.mkdir()
    (media_dir / "驯龙高手.2010.1080p.mkv").write_bytes(b"x" * 1024)

    with session_factory() as db:
        source = MonitorSource(
            name="本地监控",
            source_type="local",
            dir_path=str(media_dir),
            account_name="",
            poll_seconds=600,
            enabled=1,
        )
        db.add(source)
        db.commit()
        db.refresh(source)
        db.add(
            MonitorOrganizeTask(
                name="本地整理",
                source_id=source.id,
                target_root=str(tmp_path / "out"),
                mode="dry_run",
                use_tmdb=0,
                ai_enabled=0,
                enabled=1,
            )
        )
        db.commit()
        source_id = source.id

    sched.run_monitor_source(source_id)

    with session_factory() as db:
        source = db.get(MonitorSource, source_id)
        assert not source.last_error, f"定时执行不应报错：{source.last_error}"
        runs = db.scalars(select(MonitorOrganizeRun)).all()
        assert len(runs) == 1
        assert runs[0].status != "failed"
        assert runs[0].trigger == "schedule"
