"""v2.28.3 专项回归测试：
1. F-152 天翼自研上传协议对齐 OpenList drivers/189（Base64 EncryptionText、小写 hex params/Signature、
   partInfo 不二次转义、requestHeader URL 解码、_request_with_retry 参数顺序、RSA 公钥 403 自动刷新重试）
2. v2.28.2 同步：天翼 .strm 默认走 /dl2/189 + STRM_CLOUD189_VIA_DL2 开关
3. v2.28.2 同步：R2-161 单集删除 sidecar 前缀清理（含 -poster.jpg/-thumb.jpg/-mediainfo.json 及含 [] 字符名）
4. P2 §6.3：天翼短信二次校验错码返回 400 DRIVE_ACCOUNT_AUTH_SMS_FAILED 且保留 auth_session 可重试
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

from cryptography.hazmat.primitives import padding as sym_padding, serialization
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding, rsa as crypto_rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fastapi import HTTPException
import pytest

from app.api.routes import drive_accounts as drive_accounts_route
from app.core.errors import ApiError
from app.schemas.drive_account_auth import DriveAccountSmsSubmitIn
from app.services import cloud189_upload, dl302_strm, library_delete
from app.services.drive_account_auth_sessions import create_auth_session, delete_auth_session, get_auth_session


def _gen_rsa_pair():
    c_priv = crypto_rsa.generate_private_key(public_exponent=65537, key_size=1024)
    spki_pem = c_priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    spki_b64 = "".join(line for line in spki_pem.splitlines() if "PUBLIC KEY" not in line)
    return c_priv, spki_b64


def _server_decrypt_and_verify(c_priv, url: str, headers: dict[str, str]) -> str:
    """模拟天翼 upload.cloud.189.cn 服务端验签与解密，严格校验 OpenList 协议。"""
    parsed = urlparse(url)
    params_hex = parse_qs(parsed.query)["params"][0]
    assert params_hex == params_hex.lower(), "params must be lowercase hex"
    # 1. Base64 decode EncryptionText + RSA-PKCS1v15 decrypt -> secret l
    secret = c_priv.decrypt(base64.b64decode(headers["EncryptionText"]), asym_padding.PKCS1v15())
    assert 16 <= len(secret) <= 31
    # 2. Verify HMAC-SHA1 Signature (lowercase hex)
    sign_str = (
        f"SessionKey={headers['SessionKey']}&Operate=GET&RequestURI={parsed.path}"
        f"&Date={headers['X-Request-Date']}&params={params_hex}"
    )
    expected_sig = hmac.new(secret, sign_str.encode("utf-8"), hashlib.sha1).hexdigest()
    assert headers["Signature"] == expected_sig
    # 3. AES-128-ECB decrypt params with secret[:16]
    cipher = Cipher(algorithms.AES(secret[:16]), modes.ECB())
    dec = cipher.decryptor()
    padded = dec.update(bytes.fromhex(params_hex)) + dec.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    return (unpadder.update(padded) + unpadder.finalize()).decode("utf-8")


def test_v2283_cloud189_upload_full_server_decrypt_and_retry_order(monkeypatch):
    """端到端模拟服务端私钥解密每个上传请求，验证 _request_with_retry 参数顺序与 RSA 403 刷新重试。"""
    c_priv_old, pub_old = _gen_rsa_pair()
    c_priv_new, pub_new = _gen_rsa_pair()
    payload = b"X" * (1024 * 1024) + b"Y" * 12345  # 2 分片
    rsa_fetches = {"count": 0}
    decrypted_params: list[tuple[str, str]] = []
    put_headers_seen: list[dict[str, str]] = []
    retry_call_signatures: list[tuple[str, str]] = []

    class FakeSession:
        def get(self, url, params=None, headers=None, timeout=None):
            resp = MagicMock()
            resp.status_code = 200
            if "getUserBriefInfo" in url:
                resp.json.return_value = {"sessionKey": "sk-live-2283"}
                return resp
            if "generateRsaKey" in url:
                rsa_fetches["count"] += 1
                if rsa_fetches["count"] == 1:
                    resp.json.return_value = {"pubKey": pub_old, "pkId": "pk-old", "expire": int((time.time() + 3600) * 1000)}
                else:
                    resp.json.return_value = {"pubKey": pub_new, "pkId": "pk-new", "expire": int((time.time() + 3600) * 1000)}
                return resp
            raise AssertionError(f"direct session.get should not be called for upload api when _request_with_retry exists: {url}")

    class FakeAdapter:
        def __init__(self):
            self._session = FakeSession()

        def _ensure_login(self):
            return None

        def _request_with_retry(self, method: str, url: str, *, session=None, headers=None, timeout=None):
            # 严格校验与 BaseCloudDriveAdapter._request_with_retry(self, method, url, *, session=None, ...) 一致
            assert method == "GET"
            assert session is self._session
            retry_call_signatures.append((method, urlparse(url).path))
            resp = MagicMock()
            if headers["PkId"] == "pk-old":
                # 首次模拟旧公钥失效 403 -> 验证自动 force_refresh 并重试一次
                _server_decrypt_and_verify(c_priv_old, url, headers)
                resp.status_code = 403
                resp.text = '{"code":"InvalidArgument","msg":"pkId expired"}'
                return resp
            plain = _server_decrypt_and_verify(c_priv_new, url, headers)
            path = urlparse(url).path
            decrypted_params.append((path, plain))
            resp.status_code = 200
            if path == "/person/initMultiUpload":
                assert "lazyCheck=1" in plain
                assert "parentFolderId=-11" in plain
                resp.json.return_value = {"code": "SUCCESS", "data": {"uploadFileId": "uf-2283"}}
            elif path == "/person/getMultiUploadUrls":
                # 验证 partInfo 中的 Base64 未被 URL 二次编码（无 %2B / %2F / %3D）
                assert "%2B" not in plain and "%2F" not in plain and "%3D" not in plain
                part_n = 1 if "partInfo=1-" in plain else 2
                resp.json.return_value = {
                    "code": "SUCCESS",
                    "uploadUrls": {
                        f"partNumber_{part_n}": {
                            "requestURL": f"https://oss.example/2283/{part_n}",
                            "requestHeader": f"Host%3Doss.example%26Content-MD5%3Dabc%2B{part_n}%3D%3D",
                        }
                    },
                }
            elif path == "/person/commitMultiUploadFile":
                resp.json.return_value = {"code": "SUCCESS", "file": {"userFileId": "fid-2283"}}
            else:
                raise AssertionError(f"unexpected path: {path}")
            return resp

    class FakePutSession:
        def put(self, url, data=None, headers=None, timeout=None):
            put_headers_seen.append(dict(headers or {}))
            resp = MagicMock()
            resp.status_code = 200
            resp.text = ""
            return resp

        def close(self):
            return None

    import socket as _socket
    from app.core import net_safety as _net_safety

    monkeypatch.setattr(
        _net_safety.socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))],
    )
    monkeypatch.setattr(cloud189_upload.time, "sleep", lambda _s: None)
    adapter = FakeAdapter()
    res = cloud189_upload.upload_stream(
        adapter,
        parent_folder_id="-11",
        file_name="冬季 (2026) S01E01.mkv",
        file_size=len(payload),
        stream=io.BytesIO(payload),
        slice_size=1024 * 1024,
        overwrite=True,
        put_session=FakePutSession(),
    )
    assert res["ok"] is True
    assert res["file_id"] == "fid-2283"
    assert res["parts"] == 2
    assert rsa_fetches["count"] == 2  # 首次 + 403 自动刷新
    assert put_headers_seen[0]["Host"] == "oss.example"
    assert put_headers_seen[0]["Content-MD5"] == "abc+1=="
    assert put_headers_seen[1]["Content-MD5"] == "abc+2=="
    # 校验最终 commit 的 sliceMd5 为两片大写 hex 换行拼接后再 md5 的小写 hex
    p1_md5 = hashlib.md5(payload[: 1024 * 1024]).hexdigest().upper()
    p2_md5 = hashlib.md5(payload[1024 * 1024 :]).hexdigest().upper()
    expected_slice = hashlib.md5(f"{p1_md5}\n{p2_md5}".encode("utf-8")).hexdigest()
    assert res["slice_md5"] == expected_slice
    assert res["file_md5"] == hashlib.md5(payload).hexdigest()
    assert any(path == "/person/commitMultiUploadFile" and f"sliceMd5={expected_slice}" in plain for path, plain in decrypted_params)


def test_v2283_strm_cloud189_via_dl2_toggle(monkeypatch):
    """v2.28.2 同步：天翼 .strm 默认走 /dl2/189，STRM_CLOUD189_VIA_DL2=0 回退 /dl/189，其它盘不受影响。"""
    monkeypatch.delenv("STRM_CLOUD189_VIA_DL2", raising=False)
    url_default = dl302_strm.render_account_strm_url("http://nas:5116", "cloud189", "电信网盘", "/电视剧/A/S01E01.mkv")
    assert url_default.startswith("http://nas:5116/dl2/189/")

    monkeypatch.setenv("STRM_CLOUD189_VIA_DL2", "0")
    url_fallback = dl302_strm.render_account_strm_url("http://nas:5116", "cloud189", "电信网盘", "/电视剧/A/S01E01.mkv")
    assert url_fallback.startswith("http://nas:5116/dl/189/")

    monkeypatch.setenv("STRM_CLOUD189_VIA_DL2", "1")
    url_quark = dl302_strm.render_account_strm_url("http://nas:5116", "quark", "夸克", "/电视剧/A/S01E01.mkv")
    assert url_quark.startswith("http://nas:5116/dl/quark/")


def test_v2283_episode_sidecar_prefix_cleanup_r2_161(tmp_path: Path):
    """v2.28.2 R2-161：单集删除清理 -poster.jpg/-thumb.jpg/-mediainfo.json/.nfo/.strm，不动同目录其它集且支持特殊字符。"""
    season = tmp_path / "电视剧" / "综艺" / "后会友期 (2026)" / "Season 01"
    season.mkdir(parents=True)
    ep1 = season / "后会友期.S01E03.[1080p].抢鲜版.strm"
    ep1.write_text("http://nas:5116/dl/quark/后会友期.S01E03.[1080p].抢鲜版.mp4\n", encoding="utf-8")
    (season / "后会友期.S01E03.[1080p].抢鲜版.nfo").write_text("<ep/>", encoding="utf-8")
    (season / "后会友期.S01E03.[1080p].抢鲜版-poster.jpg").write_bytes(b"jpg")
    (season / "后会友期.S01E03.[1080p].抢鲜版-thumb.jpg").write_bytes(b"jpg")
    (season / "后会友期.S01E03.[1080p].抢鲜版-mediainfo.json").write_text("{}", encoding="utf-8")
    # 兄弟集必须完好保留
    (season / "后会友期.S01E04.strm").write_text("http://nas:5116/dl/quark/后会友期.S01E04.mp4\n", encoding="utf-8")
    (season / "后会友期.S01E04-poster.jpg").write_bytes(b"jpg")

    stats = library_delete._cleanup_episode_sidecars([ep1])
    assert stats["removed_files"] == 5  # .strm + .nfo + -poster.jpg + -thumb.jpg + -mediainfo.json
    assert stats["removed_dirs"] == 0
    remaining = sorted(p.name for p in season.iterdir())
    assert remaining == ["后会友期.S01E04-poster.jpg", "后会友期.S01E04.strm"]


def test_v2283_sms_submit_wrong_code_returns_400_and_keeps_session(monkeypatch):
    """§6.3 修复：短信验证码输错时返回 400 DRIVE_ACCOUNT_AUTH_SMS_FAILED（非 500），且保留会话允许重输。"""
    class FakeSmsAdapter:
        def submit_sms(self, code: str):
            raise RuntimeError(f"短信验证码错误（code={code}）")

    sess = create_auth_session(account_id=9, drive_type="cloud189", method="sms", adapter=FakeSmsAdapter(), payload={})
    sid = sess.session_id
    fake_req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={"user-agent": "pytest"})
    fake_user = SimpleNamespace(user=SimpleNamespace(id=1))
    fake_db = MagicMock()
    monkeypatch.setattr(drive_accounts_route.audit, "write_audit_log", lambda *a, **k: None)
    try:
        with pytest.raises(ApiError) as exc_info:
            drive_accounts_route.post_account_auth_sms_submit(
                request=fake_req,
                session_id=sid,
                payload=DriveAccountSmsSubmitIn(code="000000"),
                current=fake_user,
                db=fake_db,
            )
        assert exc_info.value.http_status == 400
        assert exc_info.value.code == "DRIVE_ACCOUNT_AUTH_SMS_FAILED"
        assert "短信验证失败" in exc_info.value.message
        # 会话仍保留，用户可直接重输正确验证码
        assert get_auth_session(sid) is not None
    finally:
        delete_auth_session(sid)


def test_v2284_cloud189_download_url_falls_back_to_get_file_info_on_file_too_large():
    """v2.28.4：天翼 >1GB 文件 getFileDownloadUrl 报 HTTP 400 FileTooLarge 时自动回退 getFileInfo.action。"""
    import requests
    from app.extensions.adapters.cloud189_adapter import Cloud189Adapter

    ad = Cloud189Adapter.__new__(Cloud189Adapter)
    ad.HOST_URL = "https://cloud.189.cn"
    ad._ensure_login = lambda: None
    ad._has_api_error = lambda j: str(j.get("res_code") or "0") not in {"0", ""}
    calls: list[str] = []

    def fake_request_json(method, url, params=None, headers=None, timeout=20):
        calls.append(url)
        if "getFileDownloadUrl.action" in url:
            raise requests.HTTPError("400 Client Error: Bad Request (FileTooLarge)")
        if "getFileInfo.action" in url:
            return {"res_code": 0, "fileDownloadUrl": "https://download.cloud.189.cn/file/downloadFile.action?ufi=123"}
        raise AssertionError(url)

    ad._request_json = fake_request_json
    got = ad.get_download_url_by_fid("825031289860647655")
    assert got == "https://download.cloud.189.cn/file/downloadFile.action?ufi=123"
    assert len(calls) == 2
    assert "getFileDownloadUrl.action" in calls[0]
    assert "getFileInfo.action" in calls[1]


def test_v2284_migrate_rewrite_dl2_prefix_switches_source_quark_prefix(tmp_path: Path, monkeypatch):
    """v2.28.4：delete_src=false 保留夸克源时，switch_strm 同样把 /dl/quark/ 切换为 /dl2/189/。"""
    from app.services import library_migrate

    work_dir = tmp_path / "电视剧" / "韩剧" / "冬季 (2026)" / "Season 01"
    work_dir.mkdir(parents=True)
    strm = work_dir / "冬季.S01E01.strm"
    strm.write_text("http://nas:5116/dl/quark/电视剧/韩剧/冬季%20%282026%29/Season%2001/冬季.S01E01.mkv\n", encoding="utf-8")

    monkeypatch.setattr(library_migrate, "load_effective_strm_config", lambda _db: {"strm_root_dir": str(tmp_path)})
    res = library_migrate._rewrite_dl2_prefix(
        None,
        rel_dir="/电视剧/韩剧/冬季 (2026)",
        drive_type="cloud189",
        dst_account="",
        src_drive_type="quark",
    )
    assert res["ok"] is True
    assert res["changed"] == 1
    assert "/dl2/189/" in strm.read_text(encoding="utf-8")

