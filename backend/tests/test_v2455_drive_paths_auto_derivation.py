from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.db import session as db_session_mod
from app.db.base import Base
from app.db.session import SessionLocal
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.services import dl302_settings
from app.services.background_jobs import background_job_manager


@pytest.fixture(autouse=True)
def _isolate_v2455_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eng = create_engine(
        f"sqlite:///{(tmp_path / 'v2455.db').as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
        future=True,
    )
    Base.metadata.create_all(eng)
    LocalSess = sessionmaker(bind=eng, autoflush=False, future=True)
    monkeypatch.setattr(sys.modules[__name__], "SessionLocal", LocalSess)
    monkeypatch.setattr(db_session_mod, "SessionLocal", LocalSess)
    try:
        yield
    finally:
        background_job_manager.wait_idle(timeout_seconds=5.0, include_ephemeral=True)
        eng.dispose()


def _make_account(drive_type: str, cfg: dict[str, object], name: str = "test_acc") -> DriveAccount:
    return DriveAccount(
        name=name,
        drive_type=drive_type,
        cookie="token=ok",
        config_json=json.dumps(cfg, ensure_ascii=False),
        enabled=True,
    )


def test_all_ten_adapters_expose_path_config_fields() -> None:
    expected_keys = {"lsdir_cache_path", "static_lsdir_cache_path", "strm_scan_path"}
    for drive_type in ("123pan", "aliyun", "baidu", "xunlei", "quark", "uc", "115", "cloud189", "cloud139", "guangya"):
        meta = AdapterRegistry.get_drive_type_meta(drive_type)
        field_keys = {str(f.get("key") or "") for f in (meta.get("config_fields") or [])}
        default_keys = set((meta.get("default_config") or {}).keys())
        assert expected_keys.issubset(field_keys), f"{drive_type} missing config_fields: {expected_keys - field_keys}"
        assert expected_keys.issubset(default_keys), f"{drive_type} missing default_config: {expected_keys - default_keys}"


def test_auto_derivation_from_default_business_dirs() -> None:
    acc = _make_account(
        "quark",
        {
            "cookie": "__puus=abc",
            "default_transfer_dir": "/转存目录",
            "default_library_root": "/媒体库",
        },
    )
    assert dl302_settings.extract_dl302_cache_base_paths(acc) == ["/转存目录"]
    assert dl302_settings.extract_dl302_static_cache_base_path(acc) == "/媒体库"
    assert dl302_settings.extract_dl302_strm_scan_base_paths(acc) == ["/媒体库"]


def test_explicit_advanced_paths_override_auto_derivation() -> None:
    acc = _make_account(
        "123pan",
        {
            "authorization": "Bearer xyz",
            "default_transfer_dir": "/转存目录",
            "default_library_root": "/媒体库",
            "lsdir_cache_path": "/自定义动态",
            "static_lsdir_cache_path": "/自定义静态",
            "strm_scan_path": "/影视,/动漫",
        },
    )
    assert dl302_settings.extract_dl302_cache_base_paths(acc) == ["/自定义动态"]
    assert dl302_settings.extract_dl302_static_cache_base_path(acc) == "/自定义静态"
    assert dl302_settings.extract_dl302_strm_scan_base_paths(acc) == ["/影视", "/动漫"]


def test_explicit_dynamic_covering_library_root_not_hijacked_to_static() -> None:
    acc = _make_account(
        "quark",
        {
            "cookie": "__puus=abc",
            "lsdir_cache_path": "/媒体库",
            "static_lsdir_cache_path": "",
            "default_library_root": "/媒体库",
        },
    )
    assert dl302_settings.extract_dl302_cache_base_paths(acc) == ["/媒体库"]
    assert dl302_settings.extract_dl302_static_cache_base_path(acc) is None
    assert dl302_settings.extract_dl302_strm_scan_base_paths(acc) == ["/媒体库"]


def test_strm_scan_prefers_static_over_dynamic_when_empty() -> None:
    acc = _make_account(
        "cloud189",
        {
            "lsdir_cache_path": "/待整理",
            "static_lsdir_cache_path": "/媒体库",
            "strm_scan_path": "",
        },
    )
    assert dl302_settings.extract_dl302_strm_scan_base_paths(acc) == ["/媒体库"]


def test_list_supported_dl302_drivers_includes_123pan_and_aliyun() -> None:
    db = SessionLocal()
    try:
        acc_123 = _make_account(
            "123pan",
            {"authorization": "Bearer demo", "default_library_root": "/媒体库"},
            name="__test_123pan_overview__",
        )
        db.add(acc_123)
        db.flush()
        drivers = dl302_settings.list_supported_dl302_drivers(db)
        by_code = {str(d["code"]): d for d in drivers}
        assert "123pan" in by_code and "aliyun" in by_code
        matched = [a for a in by_code["123pan"]["accounts"] if a["account_name"] == "__test_123pan_overview__"]
        assert len(matched) == 1
        assert matched[0]["supports_302"] is True
        assert matched[0]["supports_cas"] is True
        assert matched[0]["supports_cas_source"] is True
        assert matched[0]["supports_cas_target"] is True
        assert matched[0]["has_302_path"] is True
        assert matched[0]["strm_scan_base_path"] == "/媒体库"
    finally:
        db.rollback()
        db.close()
