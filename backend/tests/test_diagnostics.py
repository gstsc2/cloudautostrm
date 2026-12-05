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
            assert len(bundle_resp.body) > 0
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
