"""网盘签到可选项（默认不勾选）与各网盘签到支持度前置校验回归测试。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
import pytest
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
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter
from app.extensions.runtime import task_scheduler
from app.extensions.runtime.adapter_registry import AdapterRegistry
import app.models  # noqa: F401
from app.models.drive_account import DriveAccount
from app.services.drive_account_probe_scheduler import (
    get_or_create_drive_account_probe_scheduler_setting,
    update_drive_account_probe_scheduler_setting,
)
from app.services.telegram_bot.actions import TelegramBotActions
from app.services.telegram_bot.formatters import account_detail_keyboard


@pytest.fixture()
def isolated_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionTesting = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = SessionTesting()
    try:
        yield db, SessionTesting
    finally:
        db.close()
        engine.dispose()


def _make_client(db_session) -> TestClient:
    all_perms = {code for code, _desc in PERMISSIONS_SEED}
    fake_user = CurrentUser(
        user=SimpleNamespace(id=1, username="signin_admin", is_active=True),
        roles=["admin"],
        permissions=all_perms,
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, http_error_handler)
    app.include_router(api_router, prefix="/api")

    def _override_db():
        yield db_session

    def _override_user():
        return fake_user

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    return TestClient(app)


def test_adapter_signin_capability_matrix():
    expected_supported = {"quark", "cloud189", "cloud139", "baidu"}
    expected_unsupported = {"115", "uc", "aliyun", "123pan", "guangya", "xunlei"}

    assert set(AdapterFactory.ADAPTER_MAP.keys()) == expected_supported | expected_unsupported
    assert set(AdapterFactory.sign_in_supported_drive_types()) == expected_supported

    for code in expected_supported:
        assert AdapterFactory.supports_sign_in(code) is True
        assert AdapterFactory.ADAPTER_MAP[code].sign_in is not BaseCloudDriveAdapter.sign_in

    for code in expected_unsupported:
        assert AdapterFactory.supports_sign_in(code) is False
        assert AdapterFactory.ADAPTER_MAP[code].sign_in is BaseCloudDriveAdapter.sign_in

    assert AdapterFactory.supports_sign_in("189") is True
    assert AdapterFactory.supports_sign_in("local") is False
    assert AdapterFactory.supports_sign_in("nonexistent") is False

    meta_by_code = {item["code"]: item for item in AdapterRegistry.supported_drive_types()}
    assert meta_by_code["quark"]["supports_sign_in"] is True
    assert "kps" in meta_by_code["quark"]["sign_in_note"]
    assert meta_by_code["115"]["supports_sign_in"] is False
    assert meta_by_code["aliyun"]["supports_sign_in"] is False


def test_probe_scheduler_sign_in_opt_in_default_false_and_api_contract(isolated_db, monkeypatch):
    db, _ = isolated_db
    monkeypatch.setattr(task_scheduler.task_scheduler_manager, "reload", lambda: None)
    client = _make_client(db)

    # 1. 默认不勾选自动签到
    resp = client.get("/api/drive-accounts/probe/scheduler")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["enabled"] is True
    assert body["enabled_only"] is True
    assert body["sign_in_enabled"] is False

    # 2. 可通过 PATCH 显式开启再关闭
    resp_on = client.patch("/api/drive-accounts/probe/scheduler", json={"sign_in_enabled": True})
    assert resp_on.status_code == 200, resp_on.text
    assert resp_on.json()["sign_in_enabled"] is True

    resp_off = client.patch("/api/drive-accounts/probe/scheduler", json={"sign_in_enabled": False})
    assert resp_off.status_code == 200, resp_off.text
    assert resp_off.json()["sign_in_enabled"] is False

    # 3. /types 透出 supports_sign_in 与 sign_in_note
    types_resp = client.get("/api/drive-accounts/types")
    assert types_resp.status_code == 200, types_resp.text
    by_code = {item["code"]: item for item in types_resp.json()}
    assert by_code["cloud189"]["supports_sign_in"] is True
    assert by_code["cloud139"]["supports_sign_in"] is True
    assert by_code["baidu"]["supports_sign_in"] is True
    assert by_code["quark"]["supports_sign_in"] is True
    assert "kps" in by_code["quark"]["sign_in_note"]
    for unsupported in ("115", "uc", "aliyun", "123pan", "guangya", "xunlei"):
        assert by_code[unsupported]["supports_sign_in"] is False

    # 4. 账号列表透出 supports_sign_in，且对不支持网盘提交异步签到直接 400 拦截
    acc_115 = DriveAccount(name="我的115", drive_type="115", cookie="UID=1", enabled=True)
    acc_189 = DriveAccount(name="我的天翼", drive_type="cloud189", cookie="SSON=1", enabled=True)
    db.add_all([acc_115, acc_189])
    db.commit()
    db.refresh(acc_115)
    db.refresh(acc_189)

    list_resp = client.get("/api/drive-accounts")
    assert list_resp.status_code == 200, list_resp.text
    acc_by_name = {item["name"]: item for item in list_resp.json()}
    assert acc_by_name["我的115"]["supports_sign_in"] is False
    assert acc_by_name["我的天翼"]["supports_sign_in"] is True

    enqueued = []
    monkeypatch.setattr(
        "app.api.routes.drive_accounts.submit_drive_account_signin_job",
        lambda account_id: enqueued.append(account_id) or {"job_id": "should-not-run"},
    )
    signin_resp = client.post(f"/api/drive-accounts/{acc_115.id}/sign-in?async=true")
    assert signin_resp.status_code == 400
    assert signin_resp.json()["code"] == "DRIVE_SIGNIN_UNSUPPORTED"
    assert enqueued == []


def test_scheduler_probe_respects_sign_in_enabled_and_skips_unsupported(isolated_db, monkeypatch):
    db, SessionTesting = isolated_db
    accs = [
        DriveAccount(name="A115", drive_type="115", cookie="UID=1", enabled=True),
        DriveAccount(name="AAli", drive_type="aliyun", cookie="rt=1", enabled=True),
        DriveAccount(name="A189", drive_type="cloud189", cookie="SSON=1", enabled=True),
        DriveAccount(name="ABaidu", drive_type="baidu", cookie="BDUSS=1", enabled=True),
    ]
    db.add_all(accs)
    get_or_create_drive_account_probe_scheduler_setting(db)
    db.commit()
    for a in accs:
        db.refresh(a)

    monkeypatch.setattr(task_scheduler, "SessionLocal", SessionTesting)

    def _fake_probe(sdb, account_id: int):
        acc = sdb.get(DriveAccount, account_id)
        acc.runtime_status = "active"
        sdb.commit()
        return acc

    signed_calls: list[tuple[int, str]] = []

    def _fake_signin(_sdb, account_id: int, *, trigger: str = "api"):
        signed_calls.append((int(account_id), trigger))
        return {"supported": True, "ok": True, "message": "ok"}

    monkeypatch.setattr(task_scheduler, "probe_drive_account", _fake_probe)
    monkeypatch.setattr(task_scheduler, "sign_in_drive_account", _fake_signin)

    # 1. 默认 sign_in_enabled=False -> 一次也不调用 sign_in_drive_account
    task_scheduler._run_drive_account_probe_body()
    assert signed_calls == []

    # 2. 手动开启 sign_in_enabled=True -> 仅对 cloud189 / baidu 调用，115 / aliyun 直接前置跳过
    update_drive_account_probe_scheduler_setting(db, sign_in_enabled=True)
    db.commit()
    task_scheduler._run_drive_account_probe_body()
    expected_ids = {accs[2].id, accs[3].id}
    assert {aid for aid, _ in signed_calls} == expected_ids
    assert all(trig == "scheduler" for _, trig in signed_calls)


def test_telegram_bot_keyboard_and_probe_setting_domain(isolated_db):
    db, _ = isolated_db
    kb_supported = account_detail_keyboard(1, True, False, supports_sign_in=True)
    kb_unsupported = account_detail_keyboard(2, True, False, supports_sign_in=False)

    def _btn_texts(kb: dict) -> list[str]:
        return [btn["text"] for row in kb["inline_keyboard"] for btn in row]

    assert "🪪 签到" in _btn_texts(kb_supported)
    assert "🪪 签到" not in _btn_texts(kb_unsupported)

    domain = TelegramBotActions(db).get_setting_domain("probe_scheduler")
    assert domain["values"]["sign_in_enabled"] is False
