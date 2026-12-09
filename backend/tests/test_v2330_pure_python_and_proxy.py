"""v2.33.0 纯 Python 架构里程碑回归测试：
1. /dl/{drive}/{path} 与 /dl/auto/{path} 完全由 Python /dl2/ 引擎接管（零 Go dl302 依赖）
2. 可选纯 Python 反代 302 插件默认关闭（零开销）、CIDR 内网旁路与 .strm 目标解析
3. 全部 10 大网盘默认启用 Fernet 落库加密（并保持向后兼容读取存量明文）
4. reload_dl302() 零报错热重载可选反代插件（不再连接 127.0.0.1:9001）
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.core.crypto import decrypt_secret, encrypt_secret, is_encrypted, should_encrypt_drive_credentials
from app.db.session import get_db
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.main import app
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import dl2_redirect, dl2_reverse_proxy
from app.thirdparty.dl302_grpc_client import reload_dl302


def test_all_10_drives_fernet_encrypted_by_default(monkeypatch):
    monkeypatch.delenv("DRIVE_CREDENTIALS_ENCRYPT_ALL", raising=False)
    for dt in ("115", "aliyun", "123pan", "cloud189", "cloud139", "guangya", "quark", "uc", "baidu", "xunlei"):
        assert should_encrypt_drive_credentials(dt) is True, f"{dt} should be encrypted by default in v2.33.0"

    # 加密写 + 兼容读旧明文
    ct = encrypt_secret("COOKIE_TEST=1")
    assert is_encrypted(ct)
    assert decrypt_secret(ct) == "COOKIE_TEST=1"
    assert decrypt_secret("LEGACY_PLAINTEXT_COOKIE=1") == "LEGACY_PLAINTEXT_COOKIE=1"


def test_dl_compat_route_and_auto_drive_resolution(db_session):
    from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

    dl2_redirect.dl2_link_cache.clear()
    dl2_redirect.dl2_adapter_cache.clear()
    dl2_redirect.invalidate_dl2_routing_policy_cache()

    cfg = load_dl302_config(get_or_create_dl302_setting(db_session))
    db_session.commit()
    dl2_token = str(cfg.get("dl2_url_token") or "")
    q_params = {"token": dl2_token} if dl2_token else {}

    acc = DriveAccount(
        name="天翼主号",
        drive_type="cloud189",
        cookie="COOKIE_LOGIN_USER=ok",
        config_json='{"cookie": "COOKIE_LOGIN_USER=ok"}',
        enabled=True,
        is_default=True,
    )
    db_session.add(acc)
    db_session.commit()
    db_session.refresh(acc)

    db_session.add(
        DriveAccountLsdirCache(
            account_id=acc.id,
            full_path="/媒体库/电影/测试.mkv",
            name="测试.mkv",
            fid="fid_auto_1",
            is_dir=False,
            size=104857600,
        )
    )
    db_session.commit()

    cdn_url = "https://m189.ctyunxs.cn/file/test.mkv?Expires=4000000000"
    fake_189 = MagicMock()
    fake_189.get_download_url_by_fid.return_value = cdn_url

    app.dependency_overrides[get_db] = lambda: db_session
    try:
        client = TestClient(app, raise_server_exceptions=False)
        with (
            patch.object(AdapterFactory, "create_adapter", return_value=fake_189),
            patch.object(dl2_redirect, "_resolve_189_final_cdn_url", return_value=(cdn_url, 1.0, 200)),
        ):
            # 1) 旧 /dl/189/... 路由直达 Python 引擎
            r1 = client.get(
                "/dl/189/%E5%AA%92%E4%BD%93%E5%BA%93/%E7%94%B5%E5%BD%B1/%E6%B5%8B%E8%AF%95.mkv",
                params=q_params,
                follow_redirects=False,
            )
            assert r1.status_code == 302
            assert r1.headers["location"] == cdn_url
            assert r1.headers["x-dl2-drive"] == "189"

            # 2) 旧 /dl/auto/... 智能匹配到 189 并返回 307 / HEAD 200
            r2 = client.head(
                "/dl/auto/%E5%AA%92%E4%BD%93%E5%BA%93/%E7%94%B5%E5%BD%B1/%E6%B5%8B%E8%AF%95.mkv",
                params=q_params,
                follow_redirects=False,
            )
            assert r2.status_code == 200
            assert r2.headers["content-length"] == "104857600"
    finally:
        app.dependency_overrides.pop(get_db, None)
        dl2_redirect.dl2_link_cache.clear()
        dl2_redirect.dl2_adapter_cache.clear()
        dl2_redirect.invalidate_dl2_routing_policy_cache()


def test_optional_python_reverse_proxy_default_off_and_helpers(tmp_path, monkeypatch):
    # v2.60.0 Stage 2: 默认 auto（零有效 proxy_targets 时零线程零端口）；显式设 0 强制关闭
    monkeypatch.delenv("REVERSE_PROXY_302_ENABLED", raising=False)
    assert dl2_reverse_proxy.get_reverse_proxy_env_mode() == "auto"
    assert dl2_reverse_proxy.is_reverse_proxy_enabled() is True
    st_auto = dl2_reverse_proxy.reload_reverse_proxy()
    assert st_auto["enabled"] is True
    assert st_auto["running"] is False
    assert st_auto["listeners"] == []

    monkeypatch.setenv("REVERSE_PROXY_302_ENABLED", "0")
    assert dl2_reverse_proxy.is_reverse_proxy_enabled() is False
    st = dl2_reverse_proxy.reload_reverse_proxy()
    assert st["enabled"] is False
    assert st["running"] is False
    assert st["listeners"] == []

    # reload_dl302 零报错，不再尝试连接 dead gRPC 9001
    ok, msg = reload_dl302()
    assert ok is True
    assert msg

    # CIDR 内网检测
    nets = dl2_reverse_proxy._parse_cidrs(["192.168.0.0/16", "10.0.0.0/8", "invalid"])
    assert dl2_reverse_proxy.is_client_intranet("192.168.9.10", nets) is True
    assert dl2_reverse_proxy.is_client_intranet("8.8.8.8", nets) is False

    # .strm 路径提取
    strm = tmp_path / "demo.strm"
    strm.write_text("http://192.168.9.117:5116/dl2/189/%E7%94%B5%E8%A7%86%E5%89%A7/ep1.mkv\n", encoding="utf-8")
    target = dl2_reverse_proxy.extract_dl_target_from_strm_file(str(strm))
    assert target == ("189", "电视剧/ep1.mkv")
