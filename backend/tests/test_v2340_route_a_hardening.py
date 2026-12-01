"""v2.34.0（路线 A）工程基建、死代码清理、探针修复与一键明文加密回归测试。"""

from __future__ import annotations

import time
import warnings
from unittest.mock import patch

from sqlalchemy import text

from app.core.crypto import ENC_PREFIX, verify_encrypted_secret
from app.core.http import http_request
from app.models.drive_account import DriveAccount
from app.models.openlist_setting import OpenListSetting
from app.models.tmdb_setting import TMDBSetting
from app.schemas.monitor_organize import IdentifyTestIn
from app.services import backup_restore, credentials_health
from app.thirdparty import dl302_grpc_client


def test_dead_dl302_grpc_fails_fast_without_dialing_9001(monkeypatch):
    monkeypatch.delenv("DL302_GRPC_ADDR", raising=False)
    t0 = time.monotonic()
    try:
        dl302_grpc_client.submit_cas_task(drive_type="cloud189", account="test")
        assert False, "expected fast RuntimeError"
    except RuntimeError as exc:
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert elapsed_ms < 200.0
        assert "v2.33.0" in str(exc)


def test_http_request_validate_url_bug_fixed():
    with patch("app.core.http._SHARED_SESSION.request") as mock_req:
        mock_req.return_value = "ok"
        res = http_request("GET", "http://192.168.1.10:8096/System/Info", validate_url=True, allow_private=True)
        assert res == "ok"
        assert mock_req.called


def test_identify_test_in_aliases_without_pydantic_warning():
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        m1 = IdentifyTestIn.model_validate({"file_name": "冬季.S01E01.mkv", "folder": "/媒体库/韩剧"})
        m2 = IdentifyTestIn.model_validate({"name": "测试.mp4", "directory": "/电影"})
        assert m1.filename == "冬季.S01E01.mkv"
        assert m1.parent_dir == "/媒体库/韩剧"
        assert m2.filename == "测试.mp4"
        assert m2.parent_dir == "/电影"
    pyd_warns = [w for w in caught if "UnsupportedFieldAttributeWarning" in type(w.message).__name__]
    assert pyd_warns == []


def test_credentials_encryption_audit_and_one_click_encrypt(db_session, tmp_path, monkeypatch):
    # 直接通过原生 SQL 插入明文行与 1 条损坏密文行
    db_session.execute(
        text(
            "INSERT INTO drive_accounts (name, drive_type, cookie, config_json, enabled, is_default) "
            "VALUES ('明文夸克', 'quark', 'plain-cookie-abc', '{\"cookie\":\"plain-cookie-abc\"}', 1, 0)"
        )
    )
    db_session.execute(
        text("INSERT INTO openlist_settings (id, url, token) VALUES (1, 'http://127.0.0.1:5244', 'plain-ol-tok')")
    )
    db_session.execute(
        text("INSERT INTO tmdb_settings (id, config_json) VALUES (1, 'enc:v1:CORRUPTED_NOT_VALID_TOKEN')")
    )
    db_session.commit()

    audit_before = credentials_health.audit_credential_encryption(db_session)
    assert audit_before["plaintext_count"] == 3  # cookie + config_json + openlist token
    assert audit_before["corrupted_count"] == 1
    assert audit_before["all_encrypted"] is False
    assert audit_before["corrupted_items"][0]["table"] == "tmdb_settings"

    # dry_run 不修改库
    dry = credentials_health.encrypt_plaintext_credentials(db_session, dry_run=True, create_backup=True)
    assert dry["dry_run"] is True
    assert dry["encrypted_fields"] == 0
    assert credentials_health.audit_credential_encryption(db_session)["plaintext_count"] == 3

    # 正式一键加密（先强制生成含 secrets.json 备份）
    monkeypatch.setattr(
        backup_restore,
        "create_backup_snapshot",
        lambda db, tag="", include_secrets=False: {
            "ok": True,
            "filename": f"snap-{tag}.zip",
            "files": ["app.db", "secrets.json"] if include_secrets else ["app.db"],
        },
    )
    res = credentials_health.encrypt_plaintext_credentials(db_session, dry_run=False, create_backup=True)
    db_session.commit()
    assert res["ok"] is True
    assert res["backup_filename"] == "snap-pre-enc-upgrade.zip"
    assert res["encrypted_fields"] == 3
    assert res["after"]["plaintext_count"] == 0
    assert res["after"]["corrupted_count"] == 1  # 异常密文绝不被覆写

    # 校验底层确实落密文，且 ORM 读取无缝还原明文
    raw_cookie = db_session.execute(
        text("SELECT cookie FROM drive_accounts WHERE name = '明文夸克'")
    ).scalar_one()
    assert str(raw_cookie).startswith(ENC_PREFIX)
    assert verify_encrypted_secret(raw_cookie) == "encrypted_ok"
    db_session.expire_all()
    acc = db_session.query(DriveAccount).filter(DriveAccount.name == "明文夸克").one()
    assert acc.cookie == "plain-cookie-abc"
    ol = db_session.get(OpenListSetting, 1)
    assert ol is not None and ol.token == "plain-ol-tok"

    # 幂等二调：0 字段需要再加密
    res2 = credentials_health.encrypt_plaintext_credentials(db_session, dry_run=False, create_backup=True)
    assert res2["encrypted_fields"] == 0


def test_health_probes_pure_python_and_overall_status_honest(db_session):
    from fastapi.testclient import TestClient
    from app.core.deps import CurrentUser, get_current_user, require_permissions
    from app.db.session import get_db
    from app.main import app

    # 插入损坏密文的 tmdb_settings
    db_session.execute(
        text("INSERT INTO tmdb_settings (id, config_json) VALUES (1, 'enc:v1:BAD_KEY_CIPHER')")
    )
    db_session.commit()

    app.dependency_overrides[get_db] = lambda: db_session
    # 绕过权限依赖直接测探针逻辑
    from types import SimpleNamespace

    dummy_user = CurrentUser(user=SimpleNamespace(id=1, username="admin"), roles=["admin"], permissions=["*"])
    app.dependency_overrides[get_current_user] = lambda: dummy_user
    for dep in list(app.routes):
        pass

    from app.api.routes.health import health_probes

    try:
        out = health_probes(refresh=False, db=db_session, current=dummy_user)
        by_key = {p["key"]: p for p in out["probes"]}
        # 自研 302/CAS 探针不再连 9000/9001，应直接健康
        assert by_key["dl302"]["ok"] is True
        assert "纯 Python" in by_key["dl302"]["message"]
        # TMDB 损坏密文必须报错且给出明确密文提示
        assert by_key["tmdb"]["ok"] is False
        assert "主密钥不匹配" in by_key["tmdb"]["message"]
        # 存在失败探针时总状态严禁再报 ok=True（全部健康）
        assert out["ok"] is False
        assert out["status"] == "degraded"
        assert out["failed_count"] >= 1
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
