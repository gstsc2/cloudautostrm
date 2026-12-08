"""监控整理模块的测试夹具：内存 SQLite + 假网盘适配器。"""

from __future__ import annotations

import os

os.environ.setdefault("XXM_TESTING", "1")

import pytest
from sqlalchemy import create_engine, inspect as sa_inspect
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
import app.models  # noqa: F401  确保所有模型都注册到 Base.metadata


def pytest_configure(config) -> None:  # noqa: ARG001
    """T17(G2): 在干净环境直接运行 `pytest -q` 时自动确保默认测试 SQLite 库具备完整表结构。"""
    try:
        from app.db.runtime import engine as default_engine

        if default_engine.dialect.name == "sqlite":
            insp = sa_inspect(default_engine)
            if not insp.has_table("permissions"):
                Base.metadata.create_all(bind=default_engine)
    except Exception:
        pass


class FakeAdapter:
    """内存版网盘适配器：只实现监控整理用到的原语，用来验证 plan/apply 流程。

    目录树用「路径 → fid」的字典维护，`ls_dir` 返回 `{"code": 0, "data": {"list": [...]}}`，
    与原项目适配器的返回结构一致。
    """

    def __init__(self) -> None:
        self._counter = 0
        self.by_path: dict[str, str] = {}
        self.children: dict[str, list[dict]] = {}
        self.calls: list[tuple] = []

    # -------------------------------------------------- 构造测试目录树
    def _new_fid(self) -> str:
        self._counter += 1
        return f"f{self._counter}"

    def add_dir(self, path: str) -> str:
        key = str(path).strip("/")
        if key in self.by_path:
            return self.by_path[key]
        if "/" in key:
            parent, name = key.rsplit("/", 1)
            parent_fid = self.add_dir(parent)
        else:
            name = key
            parent_fid = None
        fid = self._new_fid()
        self.by_path[key] = fid
        self.children[fid] = []
        if parent_fid:
            self.children[parent_fid].append({"fid": fid, "file_name": name, "is_dir": True})
        return fid

    def add_file(self, path: str, *, size: int = 1024, updated_at: str = "2026-11-01 10:00:00") -> str:
        parent, name = str(path).strip("/").rsplit("/", 1)
        parent_fid = self.add_dir(parent)
        fid = self._new_fid()
        self.by_path[f"{parent}/{name}".strip("/")] = fid
        self.children[parent_fid].append(
            {"fid": fid, "file_name": name, "size": size, "updated_at": updated_at, "is_dir": False}
        )
        return fid

    # -------------------------------------------------- 适配器原语
    def get_fids(self, file_paths):
        items = []
        for path in file_paths:
            key = str(path).strip("/")
            if key in self.by_path:
                items.append({"file_path": path, "fid": self.by_path[key]})
        return items

    def ls_dir(self, pdir_fid, max_items=0, **kwargs):
        return {"code": 0, "data": {"list": list(self.children.get(str(pdir_fid), []))}}

    def mkdir(self, dir_path):
        self.calls.append(("mkdir", dir_path))
        self.add_dir(dir_path)
        return {"code": 0}

    def rename(self, fid, file_name):
        self.calls.append(("rename", str(fid), file_name))
        return {"code": 0}

    def move_files(self, fids, to_pdir_fid):
        self.calls.append(("move_files", tuple(str(f) for f in fids), str(to_pdir_fid)))
        return {"code": 0, "message": "ok"}


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, future=True)
    db: Session = TestingSession()
    try:
        yield db
    finally:
        try:
            from app.services.background_jobs import background_job_manager

            background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True)
        except Exception:
            pass
        db.close()
        engine.dispose()


@pytest.fixture(autouse=True)
def _reset_global_runtime_state():
    """防止跨测试文件的进程内单例缓存与临时状态文件互相污染（仅在测试态清理）。"""
    yield
    if os.environ.get("XXM_TESTING") != "1":
        return
    try:
        from app.services.background_jobs import background_job_manager

        background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True)
    except Exception:
        pass
    try:
        from app.services import edge_gateway

        edge_gateway.reset_edge_gateway_state()
    except Exception:
        pass
    try:
        from app.services import cache_freshness_coordinator

        cache_freshness_coordinator.reset_coordinator_state()
    except Exception:
        pass
    try:
        from app.services import dl2_redirect

        dl2_redirect.invalidate_dl2_routing_policy_cache()
    except Exception:
        pass
    try:
        from app.services import drive_account_lsdir_refresh_status as _ref_st

        with _ref_st._lock:
            _ref_st._states.clear()
            _ref_st._recovered = False
    except Exception:
        pass
    try:
        import shutil
        from pathlib import Path as _Path
        from app.core.settings import settings as _settings
        from app.services.drive_account_lsdir_static_state import (
            resolve_drive_account_lsdir_refresh_state_dir,
            resolve_drive_account_lsdir_scan_state_dir,
        )

        for d in (
            resolve_drive_account_lsdir_scan_state_dir(),
            resolve_drive_account_lsdir_refresh_state_dir(),
            str(_Path(_settings.resolved_app_data_dir) / "cache" / "monitor_organize"),
        ):
            if d and os.path.isdir(d):
                shutil.rmtree(d, ignore_errors=True)
    except Exception:
        pass


@pytest.fixture()
def fake_adapter():
    return FakeAdapter()
