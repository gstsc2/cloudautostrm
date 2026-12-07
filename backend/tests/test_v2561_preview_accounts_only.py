"""v2.56.1 回归测试：
验证 GET /api/dl302/strm/preview?accounts_only=true 毫秒极速通道：
1. 跳过磁盘目录遍历（directories=[] / files=[] / total_files_in_dir=0）；
2. 禁止拉起后台整库差异统计（spawn_bg=False）；
3. 正常返回 config_snapshot 与 accounts_cache；
4. 向后兼容默认 accounts_only=false 仍可正常列举磁盘目录。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.router import api_router
from app.core.deps import CurrentUser, get_current_user
from app.core.errors import ApiError
from app.core.exception_handlers import api_error_handler, http_error_handler, validation_error_handler
from app.core.permission_seed import PERMISSIONS_SEED
from app.db.base import Base
from app.db.session import get_db
import app.models  # noqa: F401
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.dl302_settings import get_or_create_dl302_setting, parse_dl302_config_kv, serialize_dl302_config_kv
from app.services.dl302_strm_parts import preview as strm_preview


def _make_memory_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionCls = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    return engine, SessionCls


def _seed_strm_env(db, strm_root: Path) -> None:
    st = get_or_create_dl302_setting(db)
    kv = parse_dl302_config_kv(st.config_kv)
    kv["StrmEnabled"] = "true"
    kv["StrmMode"] = "independent"
    kv["StrmLayout"] = "account"
    kv["StrmRootDir"] = str(strm_root)
    kv["StrmPrefixURL"] = "http://127.0.0.1:5116"
    st.config_kv = serialize_dl302_config_kv(kv)

    acc = DriveAccount(
        name="115测试号",
        drive_type="115",
        cookie="UID=1_A1_1; CID=2; SEID=3",
        enabled=True,
        runtime_status="active",
        priority=1,
        config_json=json.dumps({"cookie": "UID=1_A1_1; CID=2; SEID=3", "strm_scan_path": "/Emby"}),
    )
    db.add(acc)
    db.flush()

    db.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            drive_type="115",
            full_path="/Emby/电影/测试片 (2025)/测试片 (2025).mkv",
            name="测试片 (2025).mkv",
            fid="fid_1001",
            parent_fid="fid_dir_1",
            is_dir=False,
            size=1024 * 1024 * 500,
        )
    )
    db.commit()


def _build_client(SessionCls):
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, http_error_handler)
    app.include_router(api_router, prefix="/api")

    def _override_db():
        s = SessionCls()
        try:
            yield s
        finally:
            s.close()

    def _override_user():
        return CurrentUser(
            user=SimpleNamespace(id=1, username="admin", is_active=True),
            roles=["admin"],
            permissions={p[0] for p in PERMISSIONS_SEED},
        )

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    return TestClient(app)


def test_preview_accounts_only_skips_disk_and_bg_diff(tmp_path, monkeypatch):
    strm_root = tmp_path / "strm"
    movie_dir = strm_root / "115测试号" / "电影"
    movie_dir.mkdir(parents=True)
    (movie_dir / "测试片.strm").write_text("http://127.0.0.1:5116/dl2/115/Emby/test.mkv\n", encoding="utf-8")

    _, SessionCls = _make_memory_session()
    with SessionCls() as db:
        _seed_strm_env(db, strm_root)

    spawn_flags: list[bool] = []
    orig_get_diff = strm_preview._get_preview_diff_summary

    def _spy_get_diff(derived_prefix: str, *, spawn_bg: bool):
        spawn_flags.append(bool(spawn_bg))
        return orig_get_diff(derived_prefix, spawn_bg=False)

    monkeypatch.setattr(strm_preview, "_get_preview_diff_summary", _spy_get_diff)
    monkeypatch.setattr("app.core.net_safety.validate_strm_root_path", lambda p: str(p))
    monkeypatch.setattr("app.db.session.SessionLocal", SessionCls)

    client = _build_client(SessionCls)

    # 1. accounts_only=true 极速通道
    r_fast = client.get("/api/dl302/strm/preview", params={"accounts_only": "true", "limit": 10})
    assert r_fast.status_code == 200, r_fast.text
    data_fast = r_fast.json()
    assert data_fast["directories"] == []
    assert data_fast["files"] == []
    assert data_fast["total_files_in_dir"] == 0
    assert data_fast["config_snapshot"]["strm_root_dir"] == str(strm_root)
    assert data_fast["config_snapshot"]["root_exists"] is True
    assert len(data_fast["accounts_cache"]) == 1
    assert data_fast["accounts_cache"][0]["account_name"] == "115测试号"
    assert spawn_flags == [False]

    # 2. 向后兼容默认 accounts_only=false 仍返回目录列表
    r_full = client.get("/api/dl302/strm/preview", params={"limit": 10})
    assert r_full.status_code == 200, r_full.text
    data_full = r_full.json()
    assert [d["name"] for d in data_full["directories"]] == ["115测试号"]
    assert spawn_flags == [False, True]
