"""诊断模式与一键脱敏诊断包 ZIP 回归测试。"""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path
import zipfile

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.system_config import SystemConfig
from app.services import diagnostics as diag


def test_diagnostics_mode_bundle_redaction_and_clear(tmp_path: Path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'diag.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    logs_dir = tmp_path / "logs"
    monkeypatch.setattr(diag, "resolve_logs_dir", lambda: logs_dir)

    try:
        with Session() as db:
            db.add(
                SystemConfig(
                    config_key="my_webhook_token",
                    config_json=json.dumps({"token": "super-secret-tok-123", "url": "https://example.com"}),
                )
            )
            db.add(
                DriveAccount(
                    name="夸克测试",
                    drive_type="quark",
                    cookie="b-user-id=secret_cookie_999; __pus=secret_pus",
                    enabled=True,
                )
            )
            db.commit()

            # 1. 开启诊断模式 → 写入 DEBUG 日志（含待脱敏字段）
            st_on = diag.set_diagnostic_mode(db, enabled=True)
            db.commit()
            assert st_on["enabled"] is True
            assert st_on["current_level"] == "DEBUG"

            logging.getLogger("app.test_diag").debug("diag probe line cookie=secret_cookie_999 token=abc1234567890")
            assert (logs_dir / "diagnostic.log").exists()

            # 2. 关闭诊断模式 → 恢复默认级别但保留已采集日志供下载
            st_off = diag.set_diagnostic_mode(db, enabled=False)
            db.commit()
            assert st_off["enabled"] is False
            assert st_off["collected_files"] >= 1
            assert st_off["collected_bytes"] > 0

            # 3. 打包诊断包 ZIP：不清理原日志，且严格脱敏
            zip_bytes, fname = diag.build_diagnostic_bundle_zip(db)
            assert fname.startswith("cloudautostrm-diagnostic-") and fname.endswith(".zip")
            assert (logs_dir / "diagnostic.log").exists()

            with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                names = set(zf.namelist())
                assert {"system_info.json", "recent_failures.json", "config_snapshot.json", "logs_manifest.json"}.issubset(names)
                assert "logs/diagnostic.log" in names

                cfg_snap = json.loads(zf.read("config_snapshot.json").decode("utf-8"))
                assert cfg_snap["system_configs"]["my_webhook_token"] == "***REDACTED***"
                cfg_raw = zf.read("config_snapshot.json").decode("utf-8")
                assert "secret_cookie_999" not in cfg_raw
                assert "super-secret-tok-123" not in cfg_raw

                log_text = zf.read("logs/diagnostic.log").decode("utf-8")
                assert "diag probe line" in log_text
                assert "secret_cookie_999" not in log_text

            # 4. 清理日志
            clr = diag.clear_diagnostic_logs(db)
            assert clr["ok"] is True
            assert clr["deleted_files"] >= 1
            assert clr["status"]["collected_files"] == 0

            # 5. 持久化重启恢复验证
            diag.set_diagnostic_mode(db, enabled=True)
            db.commit()
            diag._apply_runtime_diagnostic_mode(False)
            assert diag._DIAGNOSTIC_ENABLED is False
            assert diag.restore_diagnostic_mode_on_startup(db) is True
            assert diag._DIAGNOSTIC_ENABLED is True

            # 6. 路由层端到端审计落库校验（防止 detail 传非字符串触发 500）
            from types import SimpleNamespace
            from app.api.routes import diagnostics as diag_routes
            from app.models.audit_log import AuditLog

            dummy_req = SimpleNamespace(headers={"user-agent": "pytest"}, client=SimpleNamespace(host="127.0.0.1"))
            dummy_cur = SimpleNamespace(user=SimpleNamespace(id=None))
            mode_out = diag_routes.update_diagnostics_mode(
                request=dummy_req,
                payload=diag_routes.DiagnosticModeIn(enabled=False),
                current=dummy_cur,
                db=db,
            )
            assert mode_out["enabled"] is False
            bundle_resp = diag_routes.download_diagnostics_bundle(
                request=dummy_req,
                current=dummy_cur,
                db=db,
            )
            assert bundle_resp.media_type == "application/zip"
            bundle_path = Path(bundle_resp.path)
            assert bundle_path.exists() and bundle_path.stat().st_size > 0
            # 模拟 Starlette BackgroundTask 执行清理，确认不留临时文件
            assert bundle_resp.background is not None
            diag.cleanup_temp_bundle_file(bundle_path)
            assert not bundle_path.exists()
            clr_out = diag_routes.post_clear_diagnostics_logs(
                request=dummy_req,
                current=dummy_cur,
                db=db,
            )
            assert clr_out["ok"] is True
            audit_rows = db.query(AuditLog).all()
            assert {r.action for r in audit_rows} >= {
                "diagnostics.mode",
                "diagnostics.bundle_download",
                "diagnostics.clear_logs",
            }
    finally:
        diag._apply_runtime_diagnostic_mode(False)


def test_diagnostics_major1_redacts_all_6_secret_types_rbac_and_no_dup_logs(tmp_path: Path, monkeypatch):
    """Major-1 PoC 回归：6 类真实凭据 + enc:v1: 密文零泄漏、/bundle 需 USER_WRITE、propagate=True 不双写。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'diag_m1.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    logs_dir = tmp_path / "logs"
    monkeypatch.setattr(diag, "resolve_logs_dir", lambda: logs_dir)

    from app.api.routes import diagnostics as diag_routes
    from app.core.permissions import USER_WRITE
    from app.services.mediainfo_sync import _atomic_write_json, _inspect_existing_sidecar

    # Blocker-1 PoC：mediainfo_sync 读写 sidecar 不再抛 AttributeError
    sidecar = tmp_path / "movie-mediainfo.json"
    _atomic_write_json(sidecar, {"bit_rate": 4500000, "width": 1920}, strm_root_resolved=tmp_path.resolve())
    existing, has_br = _inspect_existing_sidecar(sidecar)
    assert isinstance(existing, dict) and existing.get("width") == 1920 and has_br is True

    # Major-1 RBAC：/bundle 必须要求 USER_WRITE
    bundle_route = next(r for r in diag_routes.router.routes if getattr(r, "path", "") == "/bundle")
    dep_repr = " ".join(repr(getattr(d, "dependency", d)) for d in bundle_route.dependencies)
    # 通过闭包变量核验绑定的权限常量
    bound_perms = [
        cell.cell_contents
        for d in bundle_route.dependencies
        for cell in (getattr(getattr(d, "dependency", None), "__closure__", None) or ())
    ]
    assert any(USER_WRITE in str(p) for p in bound_perms) or USER_WRITE in dep_repr

    try:
        with Session() as db:
            db.add(
                SystemConfig(
                    config_key="telegram_mtproto_cfg",
                    config_json=json.dumps(
                        {
                            "api_hash": "POC_TG_API_HASH_999",
                            "session_string": "POC_TG_SESSION_STR_888",
                            "qywx_am": "ww123,POC_QYWX_SECRET_777,1000002",
                            "bark_push": "https://api.day.app/POC_BARK_KEY_666/",
                            "dd_bot_sign": "SEC_POC_DINGTALK_SIGN_555",
                            "innocent_field": "enc:v1:gAAAAABnPOC_FERNET_CIPHER_444==",
                            "safe_flag": True,
                        }
                    ),
                )
            )
            db.commit()

            # Major-1 防双写：propagate=True 的子 logger（uvicorn.access）在开启诊断模式后仅写入 1 条
            child_lg = logging.getLogger("uvicorn.access")
            prev_prop = child_lg.propagate
            child_lg.propagate = True
            try:
                diag.set_diagnostic_mode(db, enabled=True)
                db.commit()
                marker = "UNIQUE_SINGLE_WRITE_MARKER_2431"
                child_lg.info(marker)
                diag.set_diagnostic_mode(db, enabled=False)
                db.commit()
            finally:
                child_lg.propagate = prev_prop

            zip_bytes, _ = diag.build_diagnostic_bundle_zip(db)
            with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                cfg_raw = zf.read("config_snapshot.json").decode("utf-8")
                for leak in (
                    "POC_TG_API_HASH_999",
                    "POC_TG_SESSION_STR_888",
                    "POC_QYWX_SECRET_777",
                    "POC_BARK_KEY_666",
                    "SEC_POC_DINGTALK_SIGN_555",
                    "POC_FERNET_CIPHER_444",
                ):
                    assert leak not in cfg_raw, f"leaked secret {leak}"
                cfg_obj = json.loads(cfg_raw)
                assert cfg_obj["system_configs"]["telegram_mtproto_cfg"]["safe_flag"] is True
                assert cfg_obj["system_configs"]["telegram_mtproto_cfg"]["innocent_field"] == "***ENCRYPTED***"

                log_text = zf.read("logs/diagnostic.log").decode("utf-8")
                assert log_text.count("UNIQUE_SINGLE_WRITE_MARKER_2431") == 1
    finally:
        diag._apply_runtime_diagnostic_mode(False)


def test_batch1_active_writes_and_config_store_and_public_helpers(tmp_path: Path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'batch1.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(diag, "resolve_logs_dir", lambda: tmp_path / "logs")

    from app.extensions.runtime.drama_executor import _get_fid, _get_name, _get_updated_at, _is_dir, get_fid, get_name, get_updated_at, is_dir
    from app.extensions.runtime.sync_executor_dl302 import _apply_fake_ext, _match_only_paths, apply_fake_ext, match_only_paths
    from app.services.account_write_coordinator import acquire_account_write
    from app.services.dl302_strm import DRIVE_TYPE_ROUTE_MAP, _DRIVE_TYPE_ROUTE_MAP, _iter_safe_strm_files, iter_safe_strm_files
    from app.services.emby_drift import _emby_libraries, _local_strm_paths, _suffix_index, _text, emby_libraries, local_strm_paths, suffix_index, text
    from app.services.monitor_organize.identify import _clean_tokens, _tokenize, clean_tokens, tokenize
    from app.services.offline_downloads import _build_offline_adapter, _extract_info_hash, _resolve_offline_account, build_offline_adapter, extract_info_hash, resolve_offline_account
    from app.services.plugin_hub import list_market_sources, save_market_sources

    assert get_fid is _get_fid and get_name is _get_name and get_updated_at is _get_updated_at and is_dir is _is_dir
    assert emby_libraries is _emby_libraries and local_strm_paths is _local_strm_paths and suffix_index is _suffix_index and text is _text
    assert build_offline_adapter is _build_offline_adapter and extract_info_hash is _extract_info_hash and resolve_offline_account is _resolve_offline_account
    assert DRIVE_TYPE_ROUTE_MAP is _DRIVE_TYPE_ROUTE_MAP and iter_safe_strm_files is _iter_safe_strm_files
    assert apply_fake_ext is _apply_fake_ext and match_only_paths is _match_only_paths
    assert clean_tokens is _clean_tokens and tokenize is _tokenize

    with Session() as db:
        saved = save_market_sources(db, [{"name": "示例源", "repo_url": "https://github.com/org/repo"}])
        db.commit()
        assert len(saved) == 1
        loaded = list_market_sources(db)
        assert len(loaded) == 1 and loaded[0]["name"] == "示例源"

        with acquire_account_write("测试账号", paths=["/媒体库/测试"], owner="pytest:diag"):
            status_during_write = diag.get_diagnostic_status(db)
            status_writes = status_during_write.get("active_writes") or []
            assert any(
                w.get("owner") == "pytest:diag" and "/媒体库/测试" in (w.get("paths") or [])
                for w in status_writes
            )
            zip_bytes, _ = diag.build_diagnostic_bundle_zip(db)
            with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                sinfo = json.loads(zf.read("system_info.json").decode("utf-8"))
                writes = sinfo.get("active_writes") or []
                assert any(w.get("owner") == "pytest:diag" and "/媒体库/测试" in (w.get("paths") or []) for w in writes)


def test_diagnostics_v2432_standalone_bearer_mask_and_bundle_lock(tmp_path: Path, monkeypatch):
    """v2.43.2 A-3 Minor: 独立 Bearer/Basic 令牌脱敏与 _BUNDLE_LOCK 并发打包防重入（409 DIAGNOSTIC_BUNDLE_BUSY）。"""
    import pytest
    from app.core.errors import ApiError

    engine = create_engine(f"sqlite:///{tmp_path / 'diag_v2432.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(diag, "resolve_logs_dir", lambda: tmp_path / "logs")

    # 1) 独立打印的 Bearer / Basic 令牌必须脱敏
    sample = "token leaked: Bearer eyJhbGciOiJIUzI1NiJ9.payloadSecretToken123 and Basic dXNlcjpwYXNzMTIzNDU2Nzg="
    masked = diag._mask_diagnostic_text(sample)
    assert "eyJhbGciOiJIUzI1NiJ9" not in masked
    assert "payloadSecretToken123" not in masked
    assert "dXNlcjpwYXNzMTIzNDU2Nzg=" not in masked
    assert "Bearer ***" in masked
    assert "Basic ***" in masked

    # 2) _BUNDLE_LOCK 被占用时并发打包抛 409 DIAGNOSTIC_BUNDLE_BUSY
    with Session() as db:
        assert diag._BUNDLE_LOCK.acquire(blocking=False) is True
        try:
            with pytest.raises(ApiError) as exc_info:
                diag.build_diagnostic_bundle_file(db, lock_timeout_s=0.05)
            assert exc_info.value.http_status == 409
            assert exc_info.value.code == "DIAGNOSTIC_BUNDLE_BUSY"
        finally:
            diag._BUNDLE_LOCK.release()
