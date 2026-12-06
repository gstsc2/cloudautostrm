"""v2.31.1 回归与新特性单测：
1. D-3: HEAD /dl2/189/... 返回 200 + Content-Length + Accept-Ranges（缓存快路径与 Range:0-0 兜底）
2. D-4: POST /api/dl2/resolve 默认脱敏 account_name、返回 expires_in/expires_at(Z)、?include_account=1 可选开启；/dl2/* 响应头改 X-DL2-Account-Id
3. 自定义插件上传：模板下载、上传校验、默认禁用、覆盖更新、内置防冲突、AST 危险代码拦截、超管权限/开关控制、删除自定义/禁止删内置、运行时超时/频控/熔断隔离
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.core.deps import CurrentUser, get_current_user
from app.core.permissions import PLUGIN_READ, PLUGIN_WRITE, ROLE_WRITE, TASK_READ
from app.db.session import get_db
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.plugin_hooks import PluginHookRunner
from app.main import app
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import custom_plugins, dl2_redirect


def _make_admin_user() -> CurrentUser:
    return CurrentUser(
        user=SimpleNamespace(id=1, username="admin", is_active=True),
        roles=["admin"],
        permissions={PLUGIN_READ, PLUGIN_WRITE, ROLE_WRITE, TASK_READ},
    )


def _make_non_admin_user() -> CurrentUser:
    return CurrentUser(
        user=SimpleNamespace(id=2, username="operator", is_active=True),
        roles=["operator"],
        permissions={PLUGIN_READ, PLUGIN_WRITE, TASK_READ},
    )


def test_d3_d4_dl2_head_200_and_resolve_privacy_and_expiry(db_session):
    from app.services import dl302_settings

    dl2_redirect.dl2_link_cache.clear()
    dl2_redirect.dl2_adapter_cache.clear()
    dl302_settings.update_dl302_setting(db_session, payload={"dl2_url_token": ""})
    db_session.commit()
    dl2_redirect.invalidate_dl2_routing_policy_cache()

    acc = DriveAccount(
        name="电信主号-私密名",
        drive_type="cloud189",
        cookie="COOKIE_LOGIN_USER=test",
        config_json='{"cookie": "COOKIE_LOGIN_USER=test"}',
        enabled=True,
        is_default=True,
    )
    db_session.add(acc)
    db_session.commit()
    db_session.refresh(acc)

    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            full_path="/媒体库/电视剧/冬季.S01E01.mkv",
            name="冬季.S01E01.mkv",
            fid="fid_189_ep1",
            is_dir=False,
            size=1714848346,
        )
    )
    db_session.commit()

    # 构造一个带 AWS S3 v4 签名有效期的直链（距今 420 秒后过期）
    amz_now = datetime.now(timezone.utc)
    amz_date = amz_now.strftime("%Y%m%dT%H%M%SZ")
    cdn_url = (
        f"https://m189.ctyunxs.cn/file/ep1.mkv"
        f"?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Date={amz_date}&X-Amz-Expires=420&X-Amz-Signature=deadbeef"
    )
    fake_189 = MagicMock()
    fake_189.get_download_url_by_fid.return_value = cdn_url

    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_current_user] = _make_admin_user
    try:
        client = TestClient(app, raise_server_exceptions=False)
        with (
            patch.object(AdapterFactory, "create_adapter", return_value=fake_189),
            patch.object(dl2_redirect, "_resolve_189_final_cdn_url", return_value=(cdn_url, 1.5, 200)),
        ):
            # 1) D-3 快路径（命中 lsdir size）：HEAD /dl2/189/... 返回 200 + 精确 Content-Length + Accept-Ranges
            r_head = client.head(
                "/dl2/189/%E5%AA%92%E4%BD%93%E5%BA%93/%E7%94%B5%E8%A7%86%E5%89%A7/%E5%86%AC%E5%AD%A3.S01E01.mkv",
                follow_redirects=False,
            )
            assert r_head.status_code == 200
            assert r_head.headers["content-length"] == "1714848346"
            assert r_head.headers["accept-ranges"] == "bytes"
            assert r_head.headers["content-type"] == "video/x-matroska"
            # D-4 / m5 响应头脱敏：默认不暴露 X-DL2-Account 与 X-DL2-Account-Id（仅 DL2_DEBUG_HEADERS=1 输出）
            assert "x-dl2-account" not in r_head.headers
            assert "x-dl2-account-id" not in r_head.headers

            # 2) GET /dl2/189/... 保持 307 重定向且同样不暴露内部账号标识
            r_get = client.get(
                "/dl2/189/%E5%AA%92%E4%BD%93%E5%BA%93/%E7%94%B5%E8%A7%86%E5%89%A7/%E5%86%AC%E5%AD%A3.S01E01.mkv",
                follow_redirects=False,
            )
            assert r_get.status_code == 307
            assert "x-dl2-account" not in r_get.headers
            assert "x-dl2-account-id" not in r_get.headers

            # 2b) 显式开启 DL2_DEBUG_HEADERS=1 时输出数字 X-DL2-Account-Id 便于运维排查
            with patch.dict("os.environ", {"DL2_DEBUG_HEADERS": "1"}):
                r_dbg = client.head(
                    "/dl2/189/%E5%AA%92%E4%BD%93%E5%BA%93/%E7%94%B5%E8%A7%86%E5%89%A7/%E5%86%AC%E5%AD%A3.S01E01.mkv",
                    follow_redirects=False,
                )
                assert r_dbg.status_code == 200
                assert r_dbg.headers["x-dl2-account-id"] == str(acc.id)

            # 3) D-4: POST /api/dl2/resolve 默认不含 account_name，返回 expires_in & expires_at(Z)
            r_res = client.post(
                "/api/dl2/resolve",
                json={"drive": "189", "path": "/媒体库/电视剧/冬季.S01E01.mkv"},
            )
            assert r_res.status_code == 200
            data = r_res.json()
            assert data["ok"] is True
            assert "account_name" not in data
            assert data["account_id"] == acc.id
            assert isinstance(data["expires_in"], int) and 350 <= data["expires_in"] <= 425
            assert str(data["expires_at"]).endswith("Z")

            # 4) D-4: ?include_account=1 显式返回 account_name
            r_res_inc = client.post(
                "/api/dl2/resolve?include_account=1",
                json={"drive": "189", "path": "/媒体库/电视剧/冬季.S01E01.mkv"},
            )
            assert r_res_inc.status_code == 200
            assert r_res_inc.json()["account_name"] == "电信主号-私密名"

            # 5) D-3 兜底路径（cached_size == 0 时服务端用 GET Range: bytes=0-0 取总大小）
            fake_probe_resp = MagicMock()
            fake_probe_resp.status_code = 206
            fake_probe_resp.headers = {
                "Content-Range": "bytes 0-0/987654321",
                "Content-Type": "video/mp4",
            }
            with patch.object(dl2_redirect._HOP_SESSION, "get", return_value=fake_probe_resp) as mock_get:
                size, ct = dl2_redirect.probe_redirect_head_meta(
                    cdn_url, cached_size=0, clean_path="movie.mp4"
                )
                assert size == 987654321
                assert ct == "video/mp4"
                assert mock_get.call_args.kwargs["headers"]["Range"] == "bytes=0-0"
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
        dl2_redirect.dl2_link_cache.clear()
        dl2_redirect.dl2_adapter_cache.clear()


def test_custom_plugin_upload_security_lifecycle(db_session, tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ALLOW_CUSTOM_PLUGIN_UPLOAD", raising=False)
    custom_plugins._UPLOAD_TIMESTAMPS.clear()

    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_current_user] = _make_admin_user
    try:
        client = TestClient(app, raise_server_exceptions=False)

        # 1) 查询防护策略与下载标准模板
        r_pol = client.get("/api/plugins/upload-policy")
        assert r_pol.status_code == 200
        pol = r_pol.json()
        assert pol["upload_enabled"] is True
        assert pol["strict_ast"] is True
        assert pol["default_disabled"] is True

        r_tpl = client.get("/api/plugins/template")
        assert r_tpl.status_code == 200
        assert "class MyCustomWebhook" in r_tpl.text

        # 2) 上传模板本身应一次通过，source_type=custom_py 且默认 enabled=False
        r_up = client.post(
            "/api/plugins/upload",
            files={"file": ("my_custom_webhook.py", r_tpl.content, "text/x-python")},
        )
        assert r_up.status_code == 200, r_up.text
        body = r_up.json()
        assert body["plugin_key"] == "my_custom_webhook"
        assert body["source_type"] == "custom_py"
        assert body["enabled"] is False
        assert any(f["key"] == "webhook_url" for f in body["config_fields"])
        assert (tmp_path / "custom_plugins" / "cas" / "my_custom_webhook.py").exists()

        # 3) 重复上传未勾选 overwrite -> 400 PLUGIN_ALREADY_EXISTS；overwrite=true -> 200
        r_dup = client.post(
            "/api/plugins/upload",
            files={"file": ("my_custom_webhook.py", r_tpl.content, "text/x-python")},
        )
        assert r_dup.status_code == 400
        assert r_dup.json()["code"] == "PLUGIN_ALREADY_EXISTS"

        r_ov = client.post(
            "/api/plugins/upload?overwrite=true",
            files={"file": ("my_custom_webhook.py", r_tpl.content, "text/x-python")},
        )
        assert r_ov.status_code == 200

        # 4) AST 安全扫描：拦截 subprocess / os.system / eval / shutil.rmtree / 顶层 while True
        dangerous_samples = [
            b"import subprocess\nclass BadA:\n    def run(self, t, **k): return t\n",
            b"import os\nclass BadB:\n    def run(self, t, **k):\n        os.system('id')\n        return t\n",
            b"class BadC:\n    def run(self, t, **k):\n        eval('1+1')\n        return t\n",
            b"while True:\n    pass\nclass BadD:\n    def run(self, t, **k): return t\n",
        ]
        for idx, sample in enumerate(dangerous_samples):
            r_bad = client.post(
                "/api/plugins/upload",
                files={"file": (f"bad_{idx}.py", sample, "text/x-python")},
            )
            assert r_bad.status_code == 400
            assert r_bad.json()["code"] == "PLUGIN_UNSAFE_CODE"

        # 5) 禁止覆盖系统内置插件
        builtin_conflict = b"class Openlist:\n    plugin_name = 'openlist'\n    def run(self, t, **k): return t\n"
        r_conf = client.post(
            "/api/plugins/upload",
            files={"file": ("openlist.py", builtin_conflict, "text/x-python")},
        )
        assert r_conf.status_code == 400
        assert r_conf.json()["code"] == "PLUGIN_BUILTIN_CONFLICT"

        # 6) 禁止删除系统内置插件
        r_del_builtin = client.delete("/api/plugins/openlist")
        assert r_del_builtin.status_code == 400
        assert r_del_builtin.json()["code"] == "PLUGIN_BUILTIN_READONLY"

        # 7) 删除自定义插件成功并清理磁盘文件
        r_del = client.delete("/api/plugins/my_custom_webhook")
        assert r_del.status_code == 200
        assert r_del.json()["ok"] is True
        assert not (tmp_path / "custom_plugins" / "cas" / "my_custom_webhook.py").exists()

        # 8) 非超管不可上传；ALLOW_CUSTOM_PLUGIN_UPLOAD=0 不可上传
        app.dependency_overrides[get_current_user] = _make_non_admin_user
        r_non_admin = client.post(
            "/api/plugins/upload",
            files={"file": ("my_custom_webhook.py", r_tpl.content, "text/x-python")},
        )
        assert r_non_admin.status_code == 403
        assert r_non_admin.json()["code"] == "PLUGIN_UPLOAD_ADMIN_ONLY"

        app.dependency_overrides[get_current_user] = _make_admin_user
        monkeypatch.setenv("ALLOW_CUSTOM_PLUGIN_UPLOAD", "0")
        r_disabled = client.post(
            "/api/plugins/upload",
            files={"file": ("my_custom_webhook.py", r_tpl.content, "text/x-python")},
        )
        assert r_disabled.status_code == 403
        assert r_disabled.json()["code"] == "PLUGIN_CUSTOM_UPLOAD_DISABLED"
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
        custom_plugins.unload_custom_plugin_module("cas", "my_custom_webhook")


def test_custom_plugin_runtime_timeout_ratelimit_and_circuit_breaker(monkeypatch):
    key = "guard_demo_plugin"
    custom_plugins.reset_custom_plugin_guard(key)
    monkeypatch.setenv("CUSTOM_PLUGIN_MAX_CALLS_PER_MIN", "2")
    monkeypatch.setenv("CUSTOM_PLUGIN_MAX_CONSECUTIVE_ERRORS", "2")

    # 1) 频控：前 2 次成功，第 3 次跳过防爆破
    ok1, r1 = custom_plugins.run_custom_plugin_safely(key, "run", lambda: "v1")
    ok2, r2 = custom_plugins.run_custom_plugin_safely(key, "run", lambda: "v2")
    ok3, r3 = custom_plugins.run_custom_plugin_safely(key, "run", lambda: "v3")
    assert (ok1, r1) == (True, "v1")
    assert (ok2, r2) == (True, "v2")
    assert (ok3, r3) == (False, None)

    # 2) 超时隔离 + 连续失败自动熔断（且不阻塞后续内置插件）
    custom_plugins.reset_custom_plugin_guard(key)
    monkeypatch.setenv("CUSTOM_PLUGIN_MAX_CALLS_PER_MIN", "20")
    with patch.object(custom_plugins, "_trip_circuit_breaker_in_db") as mock_trip:
        calls = {"n": 0}

        def _slow_or_boom():
            calls["n"] += 1
            if calls["n"] == 1:
                time.sleep(0.35)
                return "late"
            raise RuntimeError("boom")

        ok_t, _ = custom_plugins.run_custom_plugin_safely(key, "run", _slow_or_boom, timeout_sec=0.05)
        assert ok_t is False
        ok_e, _ = custom_plugins.run_custom_plugin_safely(key, "run", _slow_or_boom, timeout_sec=0.5)
        assert ok_e is False
        assert mock_trip.called  # 第 2 次失败触发自动熔断

        # 熔断后不再实际调用业务函数
        before = calls["n"]
        ok_cb, _ = custom_plugins.run_custom_plugin_safely(key, "run", _slow_or_boom, timeout_sec=0.5)
        assert ok_cb is False
        assert calls["n"] == before

    # 3) PluginHookRunner 中自定义插件抛错绝不影响后续内置插件执行
    custom_plugins.reset_custom_plugin_guard("broken_custom")

    class _BrokenCustom:
        is_active = True

        def run(self, task, **kwargs):
            raise ValueError("custom exploded")

    class _HealthyBuiltin:
        is_active = True

        def run(self, task, **kwargs):
            task["builtin_ran"] = True
            return task

    out = PluginHookRunner.run(
        [
            {"definition": {"plugin_key": "broken_custom", "source_type": "custom_py"}, "instance": _BrokenCustom()},
            {"definition": {"plugin_key": "emby", "source_type": "py"}, "instance": _HealthyBuiltin()},
        ],
        {"taskname": "test"},
        account=None,
        tree=None,
    )
    assert out["builtin_ran"] is True
    custom_plugins.reset_custom_plugin_guard(key)
    custom_plugins.reset_custom_plugin_guard("broken_custom")
