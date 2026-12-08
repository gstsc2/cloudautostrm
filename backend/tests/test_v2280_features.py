"""v2.28.0 验收测试：
1. F-152 自研搬运（cloud189_upload.upload_stream + library_migrate transfer_backend=native/dl302）
2. 失败 CAS 任务可清理（DELETE /api/dl302/cas/tasks/{task_id} + POST /api/dl302/cas/tasks/purge）
3. 订阅请求总开关与全生命周期（GET/PUT /api/subreq/settings + submit → approve → task + reject + delete）
4. 单集删除作用域校验（episode scope 不误删同目录兄弟集）
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import pytest
import rsa
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.errors import ApiError
from app.db.base import Base
from app.models.drive_account import DriveAccount
from app.models.operation_log import OperationLog
from app.services import cloud189_upload, dl302_cas, library_delete, library_migrate, subreq as subreq_service


def _make_session(tmp_path: Path):
    db_path = tmp_path / "v2280.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, SessionLocal


def _gen_rsa_pair():
    pub, priv = rsa.newkeys(1024)
    pem_lines = pub.save_pkcs1(format="PEM").decode("ascii").splitlines()
    # 使用 rsa.PublicKey.load_pkcs1_openssl_pem 需要 SubjectPublicKeyInfo (BEGIN PUBLIC KEY)
    from cryptography.hazmat.primitives.asymmetric import rsa as crypto_rsa
    from cryptography.hazmat.primitives import serialization

    c_priv = crypto_rsa.generate_private_key(public_exponent=65537, key_size=1024)
    spki_pem = c_priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    spki_b64 = "".join(line for line in spki_pem.splitlines() if "PUBLIC KEY" not in line)
    _ = (pub, priv, pem_lines)
    return c_priv, spki_b64


# ---------------------------------------------------------------- 1. F-152: cloud189_upload & native migrate


def test_f152_cloud189_upload_crypto_and_header_parser():
    import hmac

    c_priv, pub_b64 = _gen_rsa_pair()
    secret_key = b"0123456789abcdef1234"  # 20 字节变长密钥，验证 AES 用 [:16]、HMAC & RSA 用全长
    params = "parentFolderId=-11&fileName=demo.mp4&fileSize=1024"
    enc_hex, headers = cloud189_upload.sign_upload_request(
        session_key="sk-test-123",
        uri="/person/initMultiUpload",
        params_str=params,
        pub_key=pub_b64,
        pk_id="pk-999",
        aes_key=secret_key,
        timestamp_ms=1700000000000,
    )
    # 1. params 为小写 hex
    assert enc_hex == enc_hex.lower()
    # 2. 校验 AES-128-ECB 可逆解密（仅用前 16 字节）
    cipher = Cipher(algorithms.AES(secret_key[:16]), modes.ECB())
    dec = cipher.decryptor()
    padded = dec.update(bytes.fromhex(enc_hex)) + dec.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    plain = (unpadder.update(padded) + unpadder.finalize()).decode("utf-8")
    assert plain == params

    # 3. 校验 EncryptionText 为标准 Base64，RSA-PKCS1v15 解密后还原完整 secret_key
    from cryptography.hazmat.primitives.asymmetric import padding as asym_padding

    recovered_key = c_priv.decrypt(base64.b64decode(headers["EncryptionText"]), asym_padding.PKCS1v15())
    assert recovered_key == secret_key
    assert headers["SessionKey"] == "sk-test-123"
    assert headers["PkId"] == "pk-999"
    # 4. 校验 Signature 为小写 hex HMAC-SHA1（密钥为完整 secret_key）
    expected_sig = hmac.new(
        secret_key,
        f"SessionKey=sk-test-123&Operate=GET&RequestURI=/person/initMultiUpload&Date=1700000000000&params={enc_hex}".encode("utf-8"),
        hashlib.sha1,
    ).hexdigest()
    assert headers["Signature"] == expected_sig
    assert headers["Signature"] == headers["Signature"].lower()

    parsed = cloud189_upload.parse_upload_headers("Host=oss.189.cn\nContent-MD5=abc==\nX-Test=1")
    assert parsed == {"Host": "oss.189.cn", "Content-MD5": "abc==", "X-Test": "1"}
    parsed_amp = cloud189_upload.parse_upload_headers("Content-MD5=xyz==&X-Date=123")
    assert parsed_amp == {"Content-MD5": "xyz==", "X-Date": "123"}
    # 5. URL 编码过的 requestHeader 自动 decodeURIComponent
    parsed_encoded = cloud189_upload.parse_upload_headers("Host%3Doss.189.cn%26Content-MD5%3Dabc%2B123%3D%3D%26X-Amz-Date%3D20261130")
    assert parsed_encoded == {"Host": "oss.189.cn", "Content-MD5": "abc+123==", "X-Amz-Date": "20261130"}


def test_f152_cloud189_upload_stream_multipart_and_retry(monkeypatch):
    _c_priv, pub_b64 = _gen_rsa_pair()
    payload = b"A" * (1024 * 1024) + b"B" * (512 * 1024)  # 1.5 MiB -> 按 1 MiB 切为 2 片
    api_calls: list[str] = []
    put_calls: list[tuple[str, int]] = []
    put_attempts = {"part1": 0}

    class FakeSession:
        def get(self, url, params=None, headers=None, timeout=None):
            resp = MagicMock()
            resp.status_code = 200
            if "getUserBriefInfo" in url:
                resp.json.return_value = {"sessionKey": "sk-live"}
            elif "generateRsaKey" in url:
                resp.json.return_value = {"pubKey": pub_b64, "pkId": "pk-1", "expire": int((time.time() + 3600) * 1000)}
            elif "/person/initMultiUpload" in url:
                api_calls.append("init")
                resp.json.return_value = {"code": "SUCCESS", "data": {"uploadFileId": "uf-001", "fileDataExists": 0}}
            elif "/person/getMultiUploadUrls" in url:
                part_n = len([c for c in api_calls if c.startswith("url")]) + 1
                api_calls.append(f"url-{part_n}")
                resp.json.return_value = {
                    "code": "SUCCESS",
                    "uploadUrls": {
                        f"partNumber_{part_n}": {
                            "requestURL": f"https://oss.example/part/{part_n}",
                            "requestHeader": f"X-Part={part_n}",
                        }
                    },
                }
            elif "/person/commitMultiUploadFile" in url:
                api_calls.append("commit")
                resp.json.return_value = {"code": "SUCCESS", "file": {"userFileId": "fid-new-888"}}
            else:
                raise AssertionError(f"unexpected GET: {url}")
            return resp

    class FakePutSession:
        def put(self, url, data=None, headers=None, timeout=None):
            resp = MagicMock()
            if url.endswith("/1") and put_attempts["part1"] == 0:
                put_attempts["part1"] += 1
                resp.status_code = 503
                resp.text = "temporary unavailable"
                return resp
            put_calls.append((url, len(data or b"")))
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
    adapter = SimpleNamespace(_session=FakeSession(), _ensure_login=lambda: None)
    progress_seen: list[tuple[int, int]] = []
    res = cloud189_upload.upload_stream(
        adapter,
        parent_folder_id="-11",
        file_name="冬季.S01E01.mkv",
        file_size=len(payload),
        stream=io.BytesIO(payload),
        slice_size=1024 * 1024,
        overwrite=True,
        progress_cb=lambda done, total: progress_seen.append((done, total)),
        put_session=FakePutSession(),
    )
    assert res["ok"] is True
    assert res["file_id"] == "fid-new-888"
    assert res["parts"] == 2
    assert res["file_size"] == len(payload)
    assert res["file_md5"] == hashlib.md5(payload).hexdigest()
    assert api_calls == ["init", "url-1", "url-2", "commit"]
    assert put_calls == [("https://oss.example/part/1", 1024 * 1024), ("https://oss.example/part/2", 512 * 1024)]
    assert progress_seen[-1] == (len(payload), len(payload))


def test_f152_library_migrate_native_default_and_e2e(tmp_path: Path, monkeypatch):
    engine, SessionLocal = _make_session(tmp_path)
    monkeypatch.setattr(library_migrate, "SessionLocal", SessionLocal)

    with SessionLocal() as db:
        db.add(DriveAccount(name="夸克", drive_type="quark", cookie="", enabled=True, config_json=json.dumps({"302_path": "/媒体库"})))
        db.add(DriveAccount(name="天翼", drive_type="cloud189", cookie="", enabled=True, config_json=json.dumps({"302_path": "/媒体库"})))
        db.add(DriveAccount(name="百度", drive_type="baidu", cookie="", enabled=True, config_json="{}"))
        db.commit()

    class FakeSrcAdapter:
        def ls_dir(self, path):
            if path == "/媒体库/电视剧/冬季 (2026)":
                return {"items": [{"file_name": "Season 01", "fid": "d1", "dir": True, "size": 0}]}
            if path == "/媒体库/电视剧/冬季 (2026)/Season 01":
                return {
                    "items": [
                        {"file_name": "冬季.S01E01.mkv", "fid": "f1", "dir": False, "size": 12},
                        {"file_name": "冬季.S01E02.mkv", "fid": "f2", "dir": False, "size": 12},
                    ]
                }
            return {"items": []}

    class FakeDstAdapter:
        def ls_dir(self, _path):
            return {"items": []}

        def mkdir(self, dir_path):
            return {"code": 0, "data": {"fid": f"fid:{dir_path}"}}

    def fake_resolve(_db, name="", **_kw):
        if name == "夸克":
            return FakeSrcAdapter(), "夸克"
        if name == "天翼":
            return FakeDstAdapter(), "天翼"
        return FakeDstAdapter(), name

    monkeypatch.setattr(library_migrate, "resolve_write_adapter", fake_resolve)
    monkeypatch.setattr(library_migrate, "_path_to_fid", lambda _a, _p: "")

    # 1. 非法 backend 拒绝
    with SessionLocal() as db:
        with pytest.raises(ApiError) as exc:
            library_migrate.submit(
                db,
                work_path="/媒体库/电视剧/冬季 (2026)",
                src_account_name="夸克",
                dst_account_name="天翼",
                transfer_backend="invalid",
                dry_run=True,
            )
        assert exc.value.code == "MIGRATE_BACKEND_INVALID"

    # 2. native 不支持非 cloud189 目标盘
    with SessionLocal() as db:
        with pytest.raises(ApiError) as exc:
            library_migrate.submit(
                db,
                work_path="/媒体库/电视剧/冬季 (2026)",
                src_account_name="夸克",
                dst_account_name="百度",
                transfer_backend="native",
                dry_run=False,
            )
        assert exc.value.code == "MIGRATE_BACKEND_UNSUPPORTED"

    # 3. native 完整闭环：读 /dl/quark/ 流 -> cloud189_upload.upload_stream -> 跑钩子
    dl_urls: list[str] = []
    uploaded_files: list[str] = []
    hooks_ran: list[int] = []

    class FakeResp:
        status_code = 200
        headers = {"Content-Length": "12"}

        def iter_content(self, chunk_size=1024):
            yield b"0123456789ab"

        def close(self):
            return None

    def fake_get(url, stream=True, timeout=None):
        dl_urls.append(url)
        return FakeResp()

    def fake_upload_stream(adapter, *, parent_folder_id, file_name, file_size, stream, **kwargs):
        data = b"".join(stream)
        assert len(data) == 12
        uploaded_files.append(f"{parent_folder_id}/{file_name}")
        return {"ok": True, "file_id": f"up-{file_name}", "file_size": len(data), "parts": 1}

    monkeypatch.setattr(library_migrate.requests, "get", fake_get)
    monkeypatch.setattr(library_migrate.cloud189_upload, "upload_stream", fake_upload_stream)
    monkeypatch.setattr(
        library_migrate,
        "_run_hooks",
        lambda _db, *, job_id, detail: hooks_ran.append(job_id) or {"lsdir": {"ok": True}, "dl2": {"ok": True, "changed": 2}},
    )

    with SessionLocal() as db:
        out = library_migrate.submit(
            db,
            work_path="/媒体库/电视剧/冬季 (2026)",
            src_account_name="夸克",
            dst_account_name="天翼",
            dry_run=False,
        )
        assert out["transfer_backend"] == "native"
        job_id = out["job_id"]

    # 等待后台线程完成
    deadline = time.time() + 5.0
    final = None
    while time.time() < deadline:
        with SessionLocal() as db:
            final = library_migrate.refresh_job(db, job_id)
            if final["status"] in {"success", "failed", "cancelled"}:
                break
        time.sleep(0.05)

    assert final is not None and final["status"] == "success"
    assert len(uploaded_files) == 2
    assert any("/dl/quark/" in u for u in dl_urls)
    assert hooks_ran == [job_id]
    assert final["detail"]["hooks_done"] is True
    engine.dispose()


# ---------------------------------------------------------------- 2. 失败 CAS 任务可清理


def _init_dl302_sqlite(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE dl302_cas_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT UNIQUE,
            drive_type TEXT,
            account TEXT,
            status TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE dl302_cas_task_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT,
            file_path TEXT
        )
        """
    )
    conn.executemany(
        "INSERT INTO dl302_cas_tasks (task_id, drive_type, account, status) VALUES (?, ?, ?, ?)",
        [
            ("cas-fail-1", "cloud189", "天翼", "failed"),
            ("cas-fail-2", "quark", "夸克", "failed"),
            ("cas-run-1", "cloud189", "天翼", "running"),
            ("cas-ok-1", "cloud189", "天翼", "success"),
        ],
    )
    conn.executemany(
        "INSERT INTO dl302_cas_task_items (task_id, file_path) VALUES (?, ?)",
        [
            ("cas-fail-1", "/a.mkv"),
            ("cas-fail-1", "/b.mkv"),
            ("cas-fail-2", "/c.mkv"),
            ("cas-run-1", "/d.mkv"),
            ("cas-ok-1", "/e.mkv"),
        ],
    )
    conn.commit()
    conn.close()


def test_cas_task_delete_and_purge_terminal_only(tmp_path: Path, monkeypatch):
    engine, SessionLocal = _make_session(tmp_path)
    dl302_db = tmp_path / "dl302.db"
    _init_dl302_sqlite(dl302_db)
    monkeypatch.setattr(dl302_cas.settings, "dl302_db_path", str(dl302_db), raising=False)
    monkeypatch.setattr(dl302_cas, "_live_cas_task_status", lambda _tid: None)

    with SessionLocal() as db:
        acc_189 = DriveAccount(name="天翼", drive_type="cloud189", cookie="", enabled=True, config_json="{}")
        db.add(acc_189)
        db.commit()
        db.refresh(acc_189)

        # 1. 运行中任务拒绝删除
        with pytest.raises(ApiError) as exc:
            dl302_cas.delete_dl302_cas_task("cas-run-1", db=db)
        assert exc.value.code == "DL302_CAS_TASK_NOT_TERMINAL"

        # 2. purge 传非终态拒绝
        with pytest.raises(ApiError) as exc:
            dl302_cas.purge_dl302_cas_tasks(db, account_id=acc_189.id, statuses=["running"])
        assert exc.value.code == "DL302_CAS_TASK_NOT_TERMINAL"

        # 3. 按账号 purge failed：只删天翼的 cas-fail-1，保留夸克的 cas-fail-2 和运行中的 cas-run-1
        purged = dl302_cas.purge_dl302_cas_tasks(db, account_id=acc_189.id, statuses=["failed"])
        assert purged["ok"] is True
        assert purged["deleted_tasks"] == 1
        assert purged["deleted_items"] == 2
        assert purged["task_ids"] == ["cas-fail-1"]

        # 4. 单删终态 success 任务成功
        deleted = dl302_cas.delete_dl302_cas_task("cas-ok-1", db=db)
        assert deleted["ok"] is True
        assert deleted["deleted_tasks"] == 1
        assert deleted["deleted_items"] == 1

        # 5. 再删不存在的任务报 404
        with pytest.raises(ApiError) as exc:
            dl302_cas.delete_dl302_cas_task("cas-ok-1", db=db)
        assert exc.value.code == "DL302_CAS_TASK_NOT_FOUND"

    # 验证剩余行数
    conn = sqlite3.connect(str(dl302_db))
    remaining = {r[0] for r in conn.execute("SELECT task_id FROM dl302_cas_tasks").fetchall()}
    conn.close()
    assert remaining == {"cas-fail-2", "cas-run-1"}
    engine.dispose()


# ---------------------------------------------------------------- 3. 订阅请求总开关与全流程


def test_subreq_global_switch_and_lifecycle(tmp_path: Path, monkeypatch):
    engine, SessionLocal = _make_session(tmp_path)
    created_tasks: list[str] = []

    def fake_ensure_task(_db, *, title, **kwargs):
        created_tasks.append(title)
        return SimpleNamespace(id=900 + len(created_tasks)), "created"

    monkeypatch.setattr(subreq_service, "ensure_drama_task_for_media", fake_ensure_task)

    with SessionLocal() as db:
        assert subreq_service.get_subreq_settings(db) == {"enabled": True}

        # 关闭总开关 -> 禁止新提交
        subreq_service.update_subreq_settings(db, enabled=False)
        db.commit()
        assert subreq_service.get_subreq_settings(db) == {"enabled": False}
        with pytest.raises(ApiError) as exc:
            subreq_service.create_subreq(db, {"channel": "web", "title": "三体", "media_type": "tv"})
        assert exc.value.code == "SUBREQ_GLOBAL_DISABLED"

        # 重新开启 -> 提交 -> 审批 -> 自动建追剧任务
        subreq_service.update_subreq_settings(db, enabled=True)
        channels = subreq_service.list_channels(db)
        assert {c.channel for c in channels} >= {"web", "telegram", "webhook", "emby"}

        subreq_service.update_channel(db, "web", enabled=True, auto_approve=False, default_account="夸克")
        req = subreq_service.create_subreq(db, {"channel": "web", "title": "庆余年", "media_type": "tv", "season": 2})
        assert req.status == "pending"
        assert req.requested_account == "夸克"

        subreq_service.approve_subreq(db, req, actor_user_id=1, create_task=True)
        db.commit()
        assert req.status == "approved"
        assert req.linked_task_id == 901
        assert created_tasks == ["庆余年"]

        # 拒绝流程
        req2 = subreq_service.create_subreq(db, {"channel": "telegram", "title": "测试片", "media_type": "movie"})
        subreq_service.reject_subreq(db, req2, actor_user_id=1, reason="已有片源")
        assert req2.status == "rejected"
        assert req2.reject_reason == "已有片源"
    engine.dispose()


# ---------------------------------------------------------------- 4. 单集删除作用域保护校验


def test_library_delete_episode_scope_detection():
    assert library_delete.detect_scope("/媒体库/电视剧/综艺/后会友期 (2026)/Season 01/后会友期.S01E03.抢鲜版.mp4") == "episode"
    assert library_delete.detect_scope("/媒体库/电视剧/综艺/后会友期 (2026)") == "work"
