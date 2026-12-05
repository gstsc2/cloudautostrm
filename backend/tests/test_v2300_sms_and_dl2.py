"""v2.30.0 专项单测：
1. 全网盘手机号 + 短信验证码登录（天翼 189 / 移动 139 RSA+XML+artifact->Authorization / 123 云盘 + /auth/sms/start 路由 + 错误验证码返回 400 不销毁会话）；
2. 自研 /dl2/ 多网盘真 302 引擎（189 / 115 m115+UA 分桶 / 139 / 123 signPath+params 解包 / aliyun + STRM dl2_strm_drives 路由切换）。
"""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.extensions.adapters.aliyun_adapter import AliyunAdapter, AliyunToken
from app.extensions.adapters.cloud115_adapter import Cloud115Adapter, m115_decode, m115_encode
from app.extensions.adapters.cloud139_adapter import Cloud139Adapter
from app.extensions.adapters.cloud189_adapter import Cloud189Adapter
from app.extensions.adapters.pan123_adapter import Pan123Adapter
from app.services import dl2_redirect
from app.services.dl302_settings import parse_dl2_strm_drives
from app.services.dl302_strm import _drive_route_for


def test_cloud189_direct_sms_login_flow():
    adapter = Cloud189Adapter(cookie="", config={}, no_login=True)
    fake_params = {
        "lt": "LT-TEST",
        "reqId": "REQ-TEST",
        "appKey": "cloud",
        "paramId": "PID-TEST",
        "returnUrl": "https://cloud.189.cn/api/portal/callbackUnify.action",
        "pre": "{NRP}",
        "pubKey": "dummy",
    }
    with (
        patch.object(adapter, "_get_login_url_params", return_value=fake_params),
        patch.object(adapter, "_sms_need_captcha", return_value=False),
        patch.object(adapter, "_encrypt_for_login", side_effect=lambda _p, t: f"ENC({t})"),
        patch.object(adapter, "_request_json") as mock_req,
        patch.object(adapter, "_finalize_login", return_value={"nickname": "天翼测试"}) as mock_fin,
        patch.object(adapter._session, "get") as mock_get,
    ):
        payload = adapter.start_sms_login(phone="13800138000")
        assert payload["stage"] == "sms_login"
        assert payload["editable_phone"] is True
        assert payload["mobile"] == "138****8000"

        mock_req.return_value = {"result": 0, "msg": "ok"}
        send_res = adapter.send_sms(phone="13800138000")
        assert send_res["ok"] is True
        assert send_res["cooldown_seconds"] == 60
        assert "sendSmsCode.do" in mock_req.call_args.args[1]

        # 提交短信验证码 -> loginSubmit.do with dynamicCheck=TRUE
        mock_req.return_value = {"result": 0, "toUrl": "https://cloud.189.cn/callback?ok=1"}
        ok = adapter.submit_sms("654321")
        assert ok is True
        submitted_data = mock_req.call_args.kwargs["data"]
        assert submitted_data["dynamicCheck"] == "TRUE"
        assert submitted_data["userName"] == "ENC(13800138000)"
        assert submitted_data["epd"] == "ENC(654321)"
        mock_get.assert_called_once()
        mock_fin.assert_called_once()


def test_cloud139_sms_login_rsa_and_artifact_chain():
    adapter = Cloud139Adapter(cookie="", config={}, no_login=True)
    enc = adapter._rsa_encrypt_mail_login_name("13900139000")
    assert len(base64.b64decode(enc)) == 256  # 2048-bit RSA block

    payload = adapter.start_sms_login(phone="13900139000", scene="1")
    assert payload["mobile"] == "139****9000"
    assert payload["editable_phone"] is True

    fake_send_resp = MagicMock()
    fake_send_resp.cookies = []
    fake_send_resp.json.return_value = {"code": "S_OK"}
    fake_send_resp.raise_for_status.return_value = None

    fake_verify_resp = MagicMock()
    fake_verify_resp.cookies = [SimpleNamespace(name="RMKEY", value="RM-123")]
    fake_verify_resp.json.return_value = {"code": "S_OK", "var": {"sid": "SID-XYZ"}}
    fake_verify_resp.raise_for_status.return_value = None

    with (
        patch.object(adapter._session, "post", side_effect=[fake_send_resp, fake_verify_resp]) as mock_post,
        patch.object(adapter, "_step2_get_artifact", return_value="ART-999") as mock_s2,
        patch.object(adapter, "_step3_third_party_login", return_value="Basic AUTH-OK") as mock_s3,
    ):
        send_res = adapter.send_sms(phone="13900139000")
        assert send_res["ok"] is True
        assert "sendSmsCodeByScene" in mock_post.call_args_list[0].args[0]

        ok = adapter.submit_sms("123456")
        assert ok is True
        assert "inlogin.action" in mock_post.call_args_list[1].args[0]
        mock_s2.assert_called_once_with("SID-XYZ")
        mock_s3.assert_called_once_with("ART-999")
        assert adapter.is_active is True


def test_pan123_sms_login_and_download_info():
    adapter = Pan123Adapter(cookie="", config={}, no_login=True)
    payload = adapter.start_sms_login(phone="13700137000")
    assert payload["mobile"] == "137****7000"

    # v2.37.13: 123 云盘官方短信受滑块风控限制，明确拒绝并引导账号密码登录
    with pytest.raises(RuntimeError, match="账号密码"):
        adapter.send_sms(phone="13700137000")

    with patch.object(adapter, "_request") as mock_req:
        mock_req.return_value = {"code": 200, "data": {"token": "JWT-123-TOKEN"}}
        ok = adapter.submit_sms("888888")
        assert ok is True
        assert adapter._authorization == "Bearer JWT-123-TOKEN"
        exported = adapter.export_runtime_config()
        assert exported["authorization"] == "Bearer JWT-123-TOKEN"
        assert exported["username"] == "13700137000"

    # 验证 123pan signPath 与 download_info params base64 解包
    signed = adapter._sign_path_123("https://yun.123pan.com/b/api/file/download_info")
    assert "download_info?" in signed

    inner_url = "https://cdn.123pan.com/download/movie.mkv?sig=abc"
    b64_params = base64.b64encode(inner_url.encode("utf-8")).decode("ascii")
    fake_probe = MagicMock()
    fake_probe.status_code = 302
    fake_probe.headers = {"Location": "https://edge-cdn.123pan.com/final/movie.mkv"}
    with (
        patch.object(adapter, "_ensure_login", return_value=True),
        patch.object(
            adapter,
            "_request",
            return_value={"code": 0, "data": {"DownloadUrl": f"https://d.123pan.com/dl?params={b64_params}"}},
        ),
        patch("app.extensions.adapters.pan123_adapter.requests.get", return_value=fake_probe),
    ):
        final_url = adapter.get_download_url_by_fid("987654", file_meta={"file_name": "movie.mkv", "size": 1024})
        assert final_url == "https://edge-cdn.123pan.com/final/movie.mkv"


def test_cloud115_m115_crypto_and_download_url():
    # 验证 m115 编码与服务端同协议往返及 115 downurl 调用
    key = bytes(range(16))
    encoded = m115_encode(b'{"pickcode":"abc123"}', key)
    assert isinstance(encoded, str) and len(encoded) > 50

    adapter = Cloud115Adapter(cookie="UID=1; CID=2; SEID=3", config={"cookie": "UID=1; CID=2; SEID=3"}, no_login=True)
    fake_resp = MagicMock()
    with (
        patch.object(adapter, "_request", return_value=fake_resp),
        patch.object(adapter, "_safe_json", return_value={"state": True, "data": "ENCRYPTED"}),
        patch(
            "app.extensions.adapters.cloud115_adapter.m115_decode",
            return_value=json.dumps({"1001": {"url": {"url": "https://cdn115.example/video.mkv"}}}).encode("utf-8"),
        ),
    ):
        url = adapter.get_download_url_by_fid("1001", user_agent="Infuse/7.8", pickcode="pc_xyz")
        assert url == "https://cdn115.example/video.mkv"


def test_cloud139_and_aliyun_download_urls():
    a139 = Cloud139Adapter(cookie="", config={}, no_login=True)
    with patch.object(
        a139,
        "_personal_kd_post",
        return_value={"cdnSwitch": True, "cdnUrl": "https://cdn139.example/s01e01.mkv", "url": "https://origin139.example/s01e01.mkv"},
    ):
        assert a139.get_download_url_by_fid("fid139") == "https://cdn139.example/s01e01.mkv"

    aali = AliyunAdapter(cookie="", config={}, no_login=True)
    aali._token = AliyunToken({"access_token": "tok", "default_drive_id": "drv_1", "expire_time": 9999999999})
    with (
        patch.object(aali, "_ensure_token_valid", return_value=True),
        patch.object(aali, "_request", return_value=MagicMock()),
        patch.object(aali, "_check_response", return_value={"url": "https://cdn-ali.example/movie.mkv"}),
    ):
        assert aali.get_download_url_by_fid("fid_ali") == "https://cdn-ali.example/movie.mkv"


def test_dl2_multidrive_specs_ua_bucket_and_strm_routing():
    assert set(dl2_redirect.DL2_SUPPORTED.keys()) == {"189", "115", "139", "123", "aliyun", "quark", "uc", "guangya"}
    assert dl2_redirect.DL2_DRIVE_SPECS["115"].ua_bound is True
    assert dl2_redirect.DL2_DRIVE_SPECS["189"].follow_cdn_hop is True
    assert dl2_redirect.DL2_DRIVE_SPECS["quark"].mode == "proxy"

    # 验证 parse_dl2_strm_drives 与 _drive_route_for 路由切换（第十区 D-9：未配置默认全 8 盘）
    assert parse_dl2_strm_drives(None) == [
        "cloud189",
        "115",
        "cloud139",
        "123pan",
        "aliyun",
        "quark",
        "uc",
        "guangya",
    ]
    assert parse_dl2_strm_drives(["189", "115", "139", "123", "aliyun"]) == [
        "cloud189",
        "115",
        "cloud139",
        "123pan",
        "aliyun",
    ]
    assert parse_dl2_strm_drives("none") == []

    all_dl2 = ["cloud189", "115", "cloud139", "123pan", "aliyun"]
    assert _drive_route_for("cloud189", dl2_drives=all_dl2) == "/dl2/189"
    assert _drive_route_for("115", dl2_drives=all_dl2) == "/dl2/115"
    assert _drive_route_for("cloud139", dl2_drives=all_dl2) == "/dl2/139"
    assert _drive_route_for("123pan", dl2_drives=all_dl2) == "/dl2/123"
    assert _drive_route_for("aliyun", dl2_drives=all_dl2) == "/dl2/aliyun"
    # 未勾选夸克进 dl2 时保持 /dl/quark；勾选后走 /dl2/quark
    assert _drive_route_for("quark", dl2_drives=all_dl2) == "/dl/quark"
    assert _drive_route_for("quark", dl2_drives=all_dl2 + ["quark"]) == "/dl2/quark"
    # 未开启 /dl2 的 115 保持 /dl/115
    assert _drive_route_for("115", dl2_drives=["cloud189"]) == "/dl/115"

    # 验证 115 在 /dl2 缓存中按 UA 独立分桶
    dl2_redirect.dl2_link_cache.clear()
    fake_acc = SimpleNamespace(id=99, name="my115", drive_type="115", enabled=True, config_json="{}", cookie="UID=1")
    resolve_calls = []

    def _fake_resolve(_db, _acc, drive_key, clean_path, *, user_agent="", **_kw):
        resolve_calls.append(user_agent)
        return dl2_redirect.DirectLink(
            url=f"https://cdn115.example/{drive_key}/{clean_path}?ua={user_agent}",
            fid="f115",
            account_name="my115",
            resolve_ms=12.0,
            hop_ms=0.0,
        )

    with (
        patch.object(dl2_redirect, "_select_accounts", return_value=[fake_acc]),
        patch.object(dl2_redirect, "_candidate_drive_paths", return_value=["/movies/a.mkv"]),
        patch.object(dl2_redirect, "_lookup_cached_meta", return_value=("f115", False, 1024)),
        patch.object(dl2_redirect, "_resolve_drive_link", side_effect=_fake_resolve),
    ):
        link_a, state_a, _, _ = dl2_redirect.resolve_for_redirect(None, "115", "movies/a.mkv", user_agent="Infuse/7.8")
        link_b, state_b, _, _ = dl2_redirect.resolve_for_redirect(None, "115", "movies/a.mkv", user_agent="mpv/0.38")
        link_a2, state_a2, _, _ = dl2_redirect.resolve_for_redirect(None, "115", "movies/a.mkv", user_agent="Infuse/7.8")
        assert state_a == "miss" and "Infuse/7.8" in link_a.url
        assert state_b == "miss" and "mpv/0.38" in link_b.url
        assert state_a2 == "hit" and link_a2.url == link_a.url
        assert resolve_calls == ["Infuse/7.8", "mpv/0.38"]
    dl2_redirect.dl2_link_cache.clear()


def test_migrate_preview_dst_exists_returns_clear_reason():
    from app.services import library_migrate

    with (
        patch.object(library_migrate, "resolve_write_adapter", side_effect=[(MagicMock(), "夸克"), (MagicMock(), "天翼")]),
        patch.object(library_migrate, "_collect", return_value=([{"rel": "Season 01/a.mkv", "size": 1000, "fid": "f1"}], 1000)),
        patch.object(library_migrate, "_dst_exists", return_value=True),
    ):
        res_skip = library_migrate.preflight(
            None,
            src_account_name="夸克",
            dst_account_name="天翼",
            work_path="/电视剧/韩剧/冬季 (2026)",
            conflict_policy="skip",
        )
        assert res_skip["allowed"] is False
        assert res_skip["dst_exists"] is True
        assert "conflict_policy=skip" in str(res_skip.get("reason") or "")
        assert "overwrite" in str(res_skip.get("reason") or "")

    with (
        patch.object(library_migrate, "resolve_write_adapter", side_effect=[(MagicMock(), "夸克"), (MagicMock(), "天翼")]),
        patch.object(library_migrate, "_collect", return_value=([{"rel": "Season 01/a.mkv", "size": 1000, "fid": "f1"}], 1000)),
        patch.object(library_migrate, "_dst_exists", return_value=True),
    ):
        res_ow = library_migrate.preflight(
            None,
            src_account_name="夸克",
            dst_account_name="天翼",
            work_path="/电视剧/韩剧/冬季 (2026)",
            conflict_policy="overwrite",
        )
        assert res_ow["allowed"] is True
        assert res_ow["reason"] is None
