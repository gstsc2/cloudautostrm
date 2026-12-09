"""v2.35.1 回归测试：D-8 解密失败精准定位与坏密文一键清理 + 红队体检 6 项加固。"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

from cryptography.fernet import Fernet
import pytest
from sqlalchemy import select, text
from starlette.testclient import TestClient

from app.core.crypto import ENC_PREFIX, encrypt_secret, verify_encrypted_secret
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.permissions import PLUGIN_WRITE
from app.models.drive_account import DriveAccount
from app.models.drive_account_token_lock import DriveAccountTokenLock
from app.models.system_config import SystemConfig
from app.services import credentials_health, custom_plugins, dl2_reverse_proxy, native_cas
from app.services.drive_token_lock import acquire_token_lock


def _make_old_key_ciphertext(plaintext: str = '{"stale": 1}') -> str:
    old_f = Fernet(Fernet.generate_key())
    return f"{ENC_PREFIX}{old_f.encrypt(plaintext.encode('utf-8')).decode('ascii')}"


def test_d8_decrypt_failure_logs_table_field_row_id_and_hint(db_session, caplog):
    """D-8 ①: 坏密文读取时日志必须精准指出 table.field、id、label 及密文 key_hint。"""
    bad_cipher = _make_old_key_ciphertext('{"old": true}')
    db_session.execute(
        text("INSERT INTO system_configs (config_key, config_json) VALUES (:k, :v)"),
        {"k": "d8_test_broken_cfg", "v": bad_cipher},
    )
    db_session.commit()

    with caplog.at_level(logging.ERROR, logger="app.core.crypto"):
        row = db_session.execute(
            select(SystemConfig).where(SystemConfig.config_key == "d8_test_broken_cfg")
        ).scalar_one()
        assert row.config_json == ""

    err_msgs = [r.getMessage() for r in caplog.records if "凭据解密失败" in r.getMessage()]
    assert err_msgs, "应输出凭据解密失败 ERROR 日志"
    msg = err_msgs[-1]
    assert "system_configs.config_json" in msg
    assert f"id={row.id}" in msg
    assert "d8_test_broken_cfg" in msg
    assert "key_hint=" in msg


def test_d8_cleanup_undecryptable_and_token_lock_encryption(db_session):
    """D-8 ② + P2 #5: cleanup-undecryptable 仅重置坏密文，不碰正常加密与明文；token_lock.refresh_token 自动落密文。"""
    # 1. 创建正常加密行 + 坏密文行 + 令牌锁（验证 P2 #5 加密）
    acc = DriveAccount(
        name="d8_good_acc",
        drive_type="quark",
        cookie="valid_cookie=123",
        config_json='{"ok": true}',
    )
    db_session.add(acc)
    db_session.flush()
    assert acquire_token_lock(db_session, account_id=acc.id, owner="worker-1", refresh_token="secret_rt_xyz")

    raw_lock_rt = db_session.execute(
        text("SELECT refresh_token FROM drive_account_token_locks WHERE account_id = :aid"),
        {"aid": acc.id},
    ).scalar_one()
    assert str(raw_lock_rt).startswith(ENC_PREFIX), "drive_account_token_locks.refresh_token 应透明加密落库"
    assert verify_encrypted_secret(raw_lock_rt) == "encrypted_ok"
    loaded_lock = db_session.get(DriveAccountTokenLock, acc.id)
    assert loaded_lock is not None and loaded_lock.refresh_token == "secret_rt_xyz"

    bad_cipher = _make_old_key_ciphertext()
    db_session.execute(
        text("INSERT INTO system_configs (config_key, config_json) VALUES (:k, :v)"),
        {"k": "d8_corrupt_item", "v": bad_cipher},
    )
    good_cipher = encrypt_secret('{"keep": 1}')
    db_session.execute(
        text("INSERT INTO system_configs (config_key, config_json) VALUES (:k, :v)"),
        {"k": "d8_good_item", "v": good_cipher},
    )
    db_session.flush()

    # 2. dry_run 只扫描不改库
    preview = credentials_health.cleanup_undecryptable_credentials(
        db_session, dry_run=True, create_backup=False
    )
    assert preview["dry_run"] is True
    assert preview["cleaned_fields"] == 0
    assert any(it["label"] == "d8_corrupt_item" for it in preview["matched_items"])

    # 3. 真实清理（不碰正常加密项）
    res = credentials_health.cleanup_undecryptable_credentials(
        db_session, dry_run=False, create_backup=False
    )
    assert res["ok"] is True
    assert res["cleaned_fields"] >= 1
    assert res["after"]["corrupted_count"] == 0

    # 验证坏密文已重置为加密空 JSON，且正常行完全未受影响
    fixed_row = db_session.execute(
        select(SystemConfig).where(SystemConfig.config_key == "d8_corrupt_item")
    ).scalar_one()
    assert fixed_row.config_json == "{}"
    good_row = db_session.execute(
        select(SystemConfig).where(SystemConfig.config_key == "d8_good_item")
    ).scalar_one()
    assert good_row.config_json == '{"keep": 1}'
    assert db_session.get(DriveAccount, acc.id).cookie == "valid_cookie=123"


def test_p1_native_cas_windowed_stream_for_proxy_drive(monkeypatch):
    """红队 P1 #1: 夸克/UC 等 proxy 盘在 CAS 算哈希时必须走有界 Range 窗口并支持中途 403 续链。"""
    payload = b"0123456789" * 10  # 100 bytes
    seen_ranges: list[str] = []
    refreshed = {"count": 0}

    class _FakeResp:
        def __init__(self, status: int, body: bytes, start: int = 0, end: int = 0, total: int = 0):
            self.status_code = status
            self._body = body
            self.headers = {}
            if status == 206:
                self.headers["Content-Range"] = f"bytes {start}-{end}/{total}"

        def iter_content(self, chunk_size=1024):
            yield self._body

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers=None, stream=True, timeout=None):
            rng = (headers or {}).get("Range", "")
            seen_ranges.append(rng)
            # 模拟第二段遇到 403 链接过期，验证续链一次后成功
            if rng == "bytes=32-63" and refreshed["count"] == 0:
                return _FakeResp(403, b"")
            s_str, e_str = rng.replace("bytes=", "").split("-")
            s, e = int(s_str), min(int(e_str), len(payload) - 1)
            return _FakeResp(206, payload[s : e + 1], start=s, end=e, total=len(payload))

    monkeypatch.setattr(native_cas.requests, "Session", _FakeSession)

    def _refresh():
        refreshed["count"] += 1
        return "https://fresh.example/video.mkv", {"Cookie": "fresh=1"}

    chunks = list(
        native_cas._iter_source_stream_chunks(
            "https://old.example/video.mkv",
            {"Cookie": "old=1"},
            drive_key="quark",
            expected_size=len(payload),
            window_bytes=32,
            refresh_fn=_refresh,
        )
    )
    assert b"".join(chunks) == payload
    assert refreshed["count"] == 1
    assert seen_ranges[0] == "bytes=0-31"
    assert "bytes=32-63" in seen_ranges
    assert seen_ranges[-1] == "bytes=96-99"


def test_p2_plugin_test_requires_admin_and_rate_limit():
    """红队 P2 #4: 自定义插件 /test 必须校验超管并执行频控。"""
    non_admin = CurrentUser(
        user=SimpleNamespace(id=99, username="editor"),
        roles=["editor"],
        permissions={PLUGIN_WRITE},
    )
    with pytest.raises(ApiError) as exc_info:
        custom_plugins.ensure_custom_plugin_upload_allowed(non_admin)
    assert exc_info.value.code == "PLUGIN_UPLOAD_ADMIN_ONLY"

    # 验证 dry_run 频控触发
    custom_plugins._DRY_RUN_TIMESTAMPS.pop(777, None)
    for _ in range(3):
        custom_plugins.check_dry_run_rate_limit(777, limit_per_min=3)
    with pytest.raises(ApiError) as rate_exc:
        custom_plugins.check_dry_run_rate_limit(777, limit_per_min=3)
    assert rate_exc.value.code == "PLUGIN_UPLOAD_RATE_LIMITED"
    custom_plugins._DRY_RUN_TIMESTAMPS.pop(777, None)


def test_p3_reverse_proxy_rejects_oversized_body(monkeypatch):
    """红队 P3 #6: 反代非 GET 请求体超过上限必须返回 413 防止内存打爆。"""
    monkeypatch.setattr(dl2_reverse_proxy, "MAX_REVERSE_PROXY_BODY_BYTES", 16)
    app = dl2_reverse_proxy._build_proxy_asgi_app(
        {
            "name": "test",
            "target_url": "http://127.0.0.1:19999",
            "target_type": "emby",
        },
        [],
    )
    with TestClient(app) as client:
        resp = client.post("/Items/1/Upload", content=b"x" * 64)
        assert resp.status_code == 413


def test_p2_dl2_endpoint_offloads_resolve_via_to_thread_without_shadowing(monkeypatch):
    """红队 P2 #3 + P1-2 (B-03): 验证生产分支（无 get_db override）走 asyncio.to_thread + 短 session_scope + fresh_session 无 NameError。"""
    from contextlib import contextmanager
    from app.api.routes import dl2 as dl2_route
    from app.services import dl2_redirect as dl2_redirect_svc
    from app.services.dl2_redirect import DirectLink

    dl2_redirect_svc.invalidate_dl2_routing_policy_cache()
    called = {"in_thread": False, "fresh_resolve": False}

    @contextmanager
    def _fake_session_scope(*, auto_commit=False):
        called["in_thread"] = True
        yield MagicMock()

    fake_link = DirectLink(
        url="https://cdn.example/video.mkv",
        fid="f1",
        account_name="acc1",
        account_id=1,
        mode="redirect",
        size=1024,
    )
    monkeypatch.setattr(dl2_route, "session_scope", _fake_session_scope)
    monkeypatch.setattr(dl2_route, "get_dl2_playback_options", lambda _db: {"token_state": "empty", "dl2_url_token": ""})
    monkeypatch.setattr(dl2_route, "is_dl2_enabled", lambda: True)

    def _fake_fresh_resolve(bind, drive_key, clean_path, **kw):
        called["fresh_resolve"] = True
        return (fake_link, "hit", 1.0, 0.0)

    monkeypatch.setattr(dl2_route, "resolve_for_redirect_in_fresh_session", _fake_fresh_resolve)
    monkeypatch.setattr(dl2_route, "schedule_next_episode_prewarm", lambda **kw: None)

    fake_req = SimpleNamespace(
        method="GET",
        headers={"user-agent": "pytest"},
        app=SimpleNamespace(dependency_overrides={}),
    )
    resp = asyncio.run(
        dl2_route.dl2_redirect_endpoint(
            "189",
            "test/video.mkv",
            fake_req,
            nocache=0,
            v=None,
            db=None,
        )
    )
    assert called["in_thread"] is True
    assert called["fresh_resolve"] is True
    assert resp.status_code == 302
    assert resp.headers["location"] == "https://cdn.example/video.mkv"
