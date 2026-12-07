"""External Edge Protocol v1 — 黑盒验收与安全回归测试套件。

严格对齐 SPEC.md §3 R5.2 覆盖 9 大验收域：
1. Alembic 双库幂等迁移（upgrade -> upgrade -> downgrade -> upgrade + compare_metadata 零差异）与 EdgeGatewayNode 密钥加密及坏密文 fail-closed
2. 配对流程：POST /api/dl2/edge/pair（TASK_WRITE RBAC、origin_url 校验与可信代理推导、Base64 pairing_token）、POST /api/dl2/edge/register 一次性消费与越权提权拦截
3. 节点 CRUD 与密钥生命周期：列表/详情绝不泄露密文/明文密钥、404 探测、PATCH 局部更新保留未改字段、rotate-secret 即时失效旧密钥、DELETE 吊销阻断后续 /resolve
4. HMAC-SHA256 防重放：合法签名通过、篡改 body/path/method/sig 报 401、时间窗外 401、120s Nonce 重放 401（含 ThreadPoolExecutor 并发 TOCTOU 竞争测试）、禁用节点 403、allowed_cidrs 与 ::ffff: IPv4-mapped IPv6 放行/拦截
5. 锚点 IDOR 防护：合法 sign_dl2_anchor 走快路径，篡改/缺失 sig 静默回退 DB 路径查表，绝不越权泄露其他文件 fid
6. scope 权限隔离：redirect_only 即使 want_stream_headers=True 也完全省略 upstream_headers/headers_ttl；stream_headers 仅在 want_stream_headers=True 且 mode=="proxy" 时返回 upstream_headers；redirect 盘永不返回 upstream_headers
7. 多账号 Failover（exclude_account_ids）：排除主号切换备号并准确计算 failover_available，验证 nocache=True 逐出旧缓存以及 CAS / auto 分支 Failover
8. SSRF 防护与缓存失效 Webhook：拒绝内网/回环/元数据/高危端口 URL、allow_redirects=False 逐跳拦截 302 跳向内网、跨源重定向剥离敏感头、验证出站 HMAC 签名、更新 diagnostics edge_gateway 遥测且异常不阻塞
9. 备份脱敏：_scrub_sqlite_snapshot_secrets(include_secrets=False) 清空 edge_gateway_nodes.secret_encrypted
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import inspect
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

os.environ.setdefault("XXM_TESTING", "1")

import pytest
from fastapi.testclient import TestClient
from requests.structures import CaseInsensitiveDict
from sqlalchemy import create_engine, inspect as sa_inspect, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.crypto import verify_encrypted_secret
from app.core.deps import CurrentUser, get_current_user
from app.core.permissions import TASK_READ, TASK_WRITE
from app.core.settings import settings
from app.db.base import Base
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.main import app
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache


BACKEND_DIR = Path(__file__).resolve().parents[1]


class _ClientIpAsgiWrapper:
    """ASGI 包装器：黑盒注入真实客户端 TCP Peer IP，用于验证 allowed_cidrs 与可信代理头。"""

    def __init__(self, asgi_app, client_ip: str) -> None:
        self._app = asgi_app
        self._client_ip = client_ip

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            scope = dict(scope)
            scope["client"] = (self._client_ip, 54321)
        await self._app(scope, receive, send)


def _make_user(*perms: str, user_id: int = 1, username: str = "edge_tester") -> CurrentUser:
    return CurrentUser(
        user=SimpleNamespace(id=user_id, username=username, is_active=True),
        roles=["tester"],
        permissions=set(perms),
    )


def _sign_edge_request(
    *,
    node_id: str,
    node_secret: str,
    method: str,
    url_path: str,
    raw_body: bytes,
    ts: int | str | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    ts_str = str(int(time.time()) if ts is None else ts)
    nonce_str = nonce if nonce is not None else f"n_{int(time.time() * 1000)}_{os.urandom(8).hex()}"
    body_hash = hashlib.sha256(raw_body).hexdigest()
    canonical = f"{method.upper()}\n{url_path}\n{ts_str}\n{nonce_str}\n{body_hash}"
    sig = hmac.new(node_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "X-Edge-Node": node_id,
        "X-Edge-Ts": ts_str,
        "X-Edge-Nonce": nonce_str,
        "X-Edge-Sig": sig,
        "Content-Type": "application/json",
    }


def _verify_edge_hmac(
    *,
    node_secret: str,
    method: str,
    url_path: str,
    ts_str: str,
    nonce: str,
    raw_body: bytes,
    provided_sig: str,
) -> bool:
    body_hash = hashlib.sha256(raw_body).hexdigest()
    canonical = f"{method.upper()}\n{url_path}\n{ts_str}\n{nonce}\n{body_hash}"
    expected = hmac.new(node_secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(str(provided_sig or "").strip().lower(), expected)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch):
    """为每个用例提供完全隔离的文件型 SQLite 数据库与临时 APP_DATA_DIR，不污染默认库或 secrets.json。"""
    from app.db.session import get_db
    from app.services import dl2_redirect, dl302_settings

    db_path = tmp_path / "edge_isolated.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 15.0},
        future=True,
    )
    Base.metadata.create_all(engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)

    monkeypatch.setattr(settings, "app_data_dir", str(tmp_path))
    dl2_redirect.dl2_link_cache.clear()
    dl2_redirect.dl2_adapter_cache.clear()
    dl2_redirect.invalidate_dl2_routing_policy_cache()

    # 初始化空 dl2_url_token，测试内按需再覆盖
    with TestingSession() as sdb:
        dl302_settings.update_dl302_setting(sdb, payload={"dl2_url_token": ""})
        sdb.commit()
    dl2_redirect.invalidate_dl2_routing_policy_cache()

    def _override_get_db():
        s = TestingSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = lambda: _make_user(TASK_READ, TASK_WRITE)

    try:
        yield SimpleNamespace(
            tmp_path=tmp_path,
            db_path=db_path,
            engine=engine,
            SessionLocal=TestingSession,
            client=TestClient(app, raise_server_exceptions=False),
        )
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
        dl2_redirect.dl2_link_cache.clear()
        dl2_redirect.dl2_adapter_cache.clear()
        dl2_redirect.invalidate_dl2_routing_policy_cache()
        engine.dispose()


def _create_node_via_api(
    client: TestClient,
    *,
    name: str = "edge-gw-1",
    scope: str = "redirect_only",
    invalidate_webhook_url: str | None = None,
    allowed_cidrs: str | None = None,
    enabled: bool = True,
) -> dict:
    payload: dict = {"name": name, "scope": scope, "enabled": enabled}
    if invalidate_webhook_url is not None:
        payload["invalidate_webhook_url"] = invalidate_webhook_url
    if allowed_cidrs is not None:
        payload["allowed_cidrs"] = allowed_cidrs
    resp = client.post("/api/dl2/edge/nodes", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _seed_189_media(SessionLocal, *, name: str = "c189-main", fid: str = "FID_189_DEFAULT", priority: int = 1, is_default: bool = True, media_path: str = "/Movies/Demo.mkv", size: int = 4096) -> int:
    with SessionLocal() as db:
        acc = DriveAccount(
            name=name,
            drive_type="cloud189",
            cookie="COOKIE_LOGIN_USER=test",
            config_json=json.dumps({"cookie": "COOKIE_LOGIN_USER=test", "strm_scan_path": "/Movies", "lsdir_cache_path": "/Movies"}),
            enabled=True,
            is_default=is_default,
            priority=priority,
        )
        db.add(acc)
        db.commit()
        db.refresh(acc)
        acc_id = int(acc.id)
        db.add(
            DriveAccountLsdirCache(
                account_id=acc_id,
                drive_type="cloud189",
                parent_fid="0",
                fid=fid,
                full_path=media_path,
                name=media_path.rsplit("/", 1)[-1],
                is_dir=False,
                size=size,
            )
        )
        db.commit()
        return acc_id


# ---------------------------------------------------------------------------
# 1. Alembic 双库幂等迁移 + compare_metadata 零差异 + 密钥落库加密 & fail-closed
# ---------------------------------------------------------------------------
def test_alembic_edge_migration_idempotent_and_metadata_zero_diff(tmp_path: Path):
    db_file = tmp_path / "mig_edge.db"
    env = os.environ.copy()
    env["APP_DATA_DIR"] = str(tmp_path)
    env["SQLITE_PATH"] = str(db_file)
    env["DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"
    env["XXM_TESTING"] = "1"
    env["PYTHONPATH"] = str(BACKEND_DIR)

    def _run_py(code: str) -> str:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(BACKEND_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        return proc.stdout

    def _run_alembic(*args: str) -> str:
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=str(BACKEND_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"alembic {args} failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
        return proc.stdout

    # 1) 单一 Alembic head（且迁移历史包含 20261207_edge_gateway_v11）
    heads_out = _run_alembic("heads").strip().splitlines()
    assert len(heads_out) == 1, heads_out
    history_out = _run_alembic("history")
    assert "20261207_edge_gateway_v11" in history_out

    # 2) upgrade -> 幂等二次 upgrade
    _run_alembic("upgrade", "head")
    _run_alembic("upgrade", "head")

    # 3) compare_metadata 零差异 + 结构红线校验（Text 无 server_default、索引 String<=512、无重复唯一约束）
    _run_py(
        """
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from app.db.base import Base
from app.db.runtime import engine
import app.models

with engine.connect() as conn:
    mc = MigrationContext.configure(conn, opts={"compare_type": True})
    diffs = compare_metadata(mc, Base.metadata)
    assert not diffs, f"metadata diffs: {diffs}"
    insp = sa.inspect(conn)
    assert "edge_gateway_nodes" in set(insp.get_table_names())
    cols = {c["name"]: c for c in insp.get_columns("edge_gateway_nodes")}
    expected_cols = {
        "id", "node_id", "name", "secret_encrypted", "scope",
        "invalidate_webhook_url", "allowed_cidrs", "enabled",
        "last_seen_at", "last_ip", "created_at", "updated_at",
        "group_name", "admin_url", "allowed_drives", "max_resolve_qps",
        "prev_secret_encrypted", "prev_secret_expires_at",
        "last_heartbeat_at", "last_heartbeat_meta_json",
        "last_webhook_at", "last_webhook_status", "last_webhook_latency_ms",
        "last_webhook_error", "consecutive_webhook_failures", "offline_alerted_at",
    }
    assert expected_cols.issubset(cols.keys()), cols.keys()
    assert cols["secret_encrypted"]["default"] is None
    assert cols["prev_secret_encrypted"]["default"] is None
    assert cols["last_heartbeat_meta_json"]["default"] is None
    assert cols["node_id"]["type"].length <= 512
    assert cols["group_name"]["type"].length <= 512
    idxs = insp.get_indexes("edge_gateway_nodes")
    assert any(ix["name"] == "ix_edge_gateway_nodes_node_id" and ix["unique"] for ix in idxs), idxs
    assert any(ix["name"] == "ix_edge_gateway_nodes_group_name" for ix in idxs), idxs
    uqs = insp.get_unique_constraints("edge_gateway_nodes")
    assert not any(uq.get("column_names") == ["node_id"] for uq in uqs), uqs
"""
    )

    # 4) downgrade 至 20261206_edge_gateway_nodes（回退 v1.1 列保留主表）-> downgrade 至 monitor_source_mode（删表）-> 再 upgrade head 并验证零差异
    _run_alembic("downgrade", "20261206_edge_gateway_nodes")
    _run_py(
        """
import sqlalchemy as sa
from app.db.runtime import engine
with engine.connect() as conn:
    insp = sa.inspect(conn)
    assert "edge_gateway_nodes" in set(insp.get_table_names())
    col_names = {c["name"] for c in insp.get_columns("edge_gateway_nodes")}
    assert "last_heartbeat_at" not in col_names
    assert "group_name" not in col_names
"""
    )
    _run_alembic("downgrade", "20261206_monitor_source_mode")
    _run_py(
        """
import sqlalchemy as sa
from app.db.runtime import engine
with engine.connect() as conn:
    assert "edge_gateway_nodes" not in set(sa.inspect(conn).get_table_names())
"""
    )
    _run_alembic("upgrade", "head")
    _run_py(
        """
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from app.db.base import Base
from app.db.runtime import engine
import app.models

with engine.connect() as conn:
    mc = MigrationContext.configure(conn, opts={"compare_type": True})
    diffs = compare_metadata(mc, Base.metadata)
    assert not diffs, f"metadata diffs after re-upgrade: {diffs}"
"""
    )


def test_secret_encryption_and_fail_closed_on_corrupted_secret(isolated_env, monkeypatch):
    from app.models.edge_gateway_node import EdgeGatewayNode
    from app.services import dl2_redirect

    _seed_189_media(isolated_env.SessionLocal)
    created = _create_node_via_api(isolated_env.client, name="secret-check-node")
    node_id = created["node_id"]
    node_secret = created["node_secret"]
    assert len(node_secret) == 64

    with isolated_env.SessionLocal() as db:
        row = db.scalar(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == node_id))
        assert row is not None
        assert row.secret_encrypted.startswith("enc:v1:")
        assert node_secret not in row.secret_encrypted
        assert verify_encrypted_secret(row.secret_encrypted) == "encrypted_ok"

        # 破坏密文 -> /resolve 必须 fail-closed 返回 500 EDGE_SECRET_UNAVAILABLE（绝不降级空串）
        row.secret_encrypted = "enc:v1:CORRUPTED_CIPHERTEXT_XYZ"
        db.commit()

    body = json.dumps({"drive": "189", "path": "/Movies/Demo.mkv"}).encode("utf-8")
    headers = _sign_edge_request(
        node_id=node_id,
        node_secret=node_secret,
        method="POST",
        url_path="/api/dl2/edge/resolve",
        raw_body=body,
    )
    fake_189 = MagicMock()
    fake_189.get_download_url_by_fid.return_value = "https://cdn.example.invalid/demo.mkv"
    with (
        patch.object(AdapterFactory, "create_adapter", return_value=fake_189),
        patch.object(dl2_redirect, "_resolve_189_final_cdn_url", side_effect=lambda u, **kw: (u, 1.0, 200)),
    ):
        r_corrupt = isolated_env.client.post("/api/dl2/edge/resolve", content=body, headers=headers)
        assert r_corrupt.status_code == 500, r_corrupt.text
        assert r_corrupt.json()["code"] == "EDGE_SECRET_UNAVAILABLE"

        # 空密文同样 fail-closed 500 EDGE_SECRET_UNAVAILABLE
        with isolated_env.SessionLocal() as db:
            row = db.scalar(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == node_id))
            row.secret_encrypted = ""
            db.commit()
        headers2 = _sign_edge_request(
            node_id=node_id,
            node_secret=node_secret,
            method="POST",
            url_path="/api/dl2/edge/resolve",
            raw_body=body,
        )
        r_empty = isolated_env.client.post("/api/dl2/edge/resolve", content=body, headers=headers2)
        assert r_empty.status_code == 500, r_empty.text
        assert r_empty.json()["code"] == "EDGE_SECRET_UNAVAILABLE"


# ---------------------------------------------------------------------------
# 2. 配对流程（pair RBAC、origin_url 校验、register 一次性消费与防提权）
# ---------------------------------------------------------------------------
def test_pairing_flow_rbac_onetime_and_privilege_escalation_rejected(isolated_env, monkeypatch):
    from app.models.edge_gateway_node import EdgeGatewayNode

    # 1) RBAC: 仅 TASK_READ 无法 /pair（403），未认证返回 401
    app.dependency_overrides[get_current_user] = lambda: _make_user(TASK_READ)
    r_forbidden = isolated_env.client.post("/api/dl2/edge/pair", json={})
    assert r_forbidden.status_code == 403

    saved_override = app.dependency_overrides.pop(get_current_user, None)
    try:
        r_unauth = isolated_env.client.post("/api/dl2/edge/pair", json={})
        assert r_unauth.status_code == 401
    finally:
        if saved_override is not None:
            app.dependency_overrides[get_current_user] = lambda: _make_user(TASK_READ, TASK_WRITE)

    # 2) origin_url 校验与尾部斜杠规整
    r_bad_origin = isolated_env.client.post(
        "/api/dl2/edge/pair",
        json={"origin_url": "ftp://invalid-scheme.example.com"},
    )
    assert r_bad_origin.status_code in (400, 422)

    r_ctrl_origin = isolated_env.client.post(
        "/api/dl2/edge/pair",
        json={"origin_url": "https://edge.example.com\r\nX-Inject: 1"},
    )
    assert r_ctrl_origin.status_code in (400, 422)

    r_userinfo_origin = isolated_env.client.post(
        "/api/dl2/edge/pair",
        json={"origin_url": "https://user:pass@edge.example.com"},
    )
    assert r_userinfo_origin.status_code == 400, r_userinfo_origin.text
    assert r_userinfo_origin.json()["code"] == "EDGE_INVALID_ORIGIN_URL"

    # 非可信对端发送 X-Forwarded-* 必须被忽略；可信代理 127.0.0.1 发送有效转发头则采信
    untrusted_client = TestClient(_ClientIpAsgiWrapper(app, "198.51.100.77"), raise_server_exceptions=False)
    r_untrusted_fwd = untrusted_client.post(
        "/api/dl2/edge/pair",
        json={},
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "spoofed.evil.com"},
    )
    assert r_untrusted_fwd.status_code == 200
    assert "spoofed.evil.com" not in r_untrusted_fwd.json()["origin_url"]

    trusted_client = TestClient(_ClientIpAsgiWrapper(app, "127.0.0.1"), raise_server_exceptions=False)
    r_trusted_fwd = trusted_client.post(
        "/api/dl2/edge/pair",
        json={},
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "edge.trusted.local:8443"},
    )
    assert r_trusted_fwd.status_code == 200
    assert r_trusted_fwd.json()["origin_url"] == "https://edge.trusted.local:8443"

    # 3) 正常签发 redirect_only 配对码并校验 Base64 pairing_token
    r_pair = isolated_env.client.post(
        "/api/dl2/edge/pair",
        json={"origin_url": "https://master.example.com/", "scope": "redirect_only"},
    )
    assert r_pair.status_code == 200, r_pair.text
    pair_data = r_pair.json()
    assert pair_data["ok"] is True
    assert pair_data["protocol"] == "edge-v1"
    assert pair_data["pair_code"].startswith("cas_pair_")
    assert pair_data["origin_url"] == "https://master.example.com"
    assert pair_data["scope"] == "redirect_only"
    assert pair_data["expires_in"] == 600
    assert str(pair_data["expires_at"]).endswith("Z")

    decoded_tok = json.loads(base64.b64decode(pair_data["pairing_token"]).decode("utf-8"))
    assert decoded_tok == {
        "protocol": "edge-v1",
        "origin_url": "https://master.example.com",
        "pair_code": pair_data["pair_code"],
    }

    # 4) 未登录节点调用 /register：即使在请求体恶意夹带 scope="stream_headers" 也绝不能提权！
    app.dependency_overrides.pop(get_current_user, None)
    try:
        r_reg = isolated_env.client.post(
            "/api/dl2/edge/register",
            json={
                "pair_code": pair_data["pair_code"],
                "node_name": "edge-hk-01",
                "scope": "stream_headers",
            },
        )
        assert r_reg.status_code == 200, r_reg.text
        reg_data = r_reg.json()
        assert reg_data["ok"] is True
        assert reg_data["protocol"] == "edge-v1"
        assert reg_data["node_id"].startswith("edge_")
        assert len(reg_data["node_secret"]) == 64
        assert reg_data["name"] == "edge-hk-01"
        assert reg_data["scope"] == "redirect_only"
        assert reg_data["enabled"] is True

        with isolated_env.SessionLocal() as db:
            row = db.scalar(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == reg_data["node_id"]))
            assert row is not None
            assert row.scope == "redirect_only"

        # 5) 同一 pair_code 二次消费必须拒绝（400 EDGE_PAIR_CODE_INVALID）
        r_reuse = isolated_env.client.post(
            "/api/dl2/edge/register",
            json={"pair_code": pair_data["pair_code"], "node_name": "edge-hk-02"},
        )
        assert r_reuse.status_code == 400
        assert r_reuse.json()["code"] == "EDGE_PAIR_CODE_INVALID"

        # 不存在的 pair_code 拒绝
        r_bogus = isolated_env.client.post(
            "/api/dl2/edge/register",
            json={"pair_code": "cas_pair_nonexistent_12345", "node_name": "edge-hk-03"},
        )
        assert r_bogus.status_code == 400
        assert r_bogus.json()["code"] == "EDGE_PAIR_CODE_INVALID"
    finally:
        app.dependency_overrides[get_current_user] = lambda: _make_user(TASK_READ, TASK_WRITE)

    # 6) 过期 pair_code 必须拒绝
    real_mono = time.monotonic
    base_mono = real_mono()
    with patch("app.services.edge_gateway.time.monotonic", side_effect=lambda: base_mono):
        r_pair_exp = isolated_env.client.post("/api/dl2/edge/pair", json={"scope": "stream_headers"})
        assert r_pair_exp.status_code == 200
        exp_code = r_pair_exp.json()["pair_code"]

    with patch("app.services.edge_gateway.time.monotonic", side_effect=lambda: base_mono + 601.0):
        r_reg_exp = isolated_env.client.post(
            "/api/dl2/edge/register",
            json={"pair_code": exp_code, "node_name": "edge-expired"},
        )
        assert r_reg_exp.status_code == 400
        assert r_reg_exp.json()["code"] == "EDGE_PAIR_CODE_INVALID"


# ---------------------------------------------------------------------------
# 3. 节点 CRUD、零密钥泄露、PATCH 保全字段、轮换与吊销
# ---------------------------------------------------------------------------
def test_node_crud_no_secret_leak_rotate_and_revoke(isolated_env, monkeypatch):
    from app.services import dl2_redirect

    monkeypatch.setattr("app.core.net_safety.socket.getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))])
    _seed_189_media(isolated_env.SessionLocal)

    created = _create_node_via_api(
        isolated_env.client,
        name="node-alpha",
        scope="stream_headers",
        invalidate_webhook_url="https://edge.example.com/hook",
        allowed_cidrs="203.0.113.0/24",
        enabled=True,
    )
    node_id = created["node_id"]
    old_secret = created["node_secret"]

    # 1) GET 列表与详情绝不泄露 secret_encrypted 或 node_secret
    r_list = isolated_env.client.get("/api/dl2/edge/nodes")
    assert r_list.status_code == 200
    list_body = r_list.json()
    assert list_body["total"] == 1
    assert len(list_body["items"]) == 1
    assert old_secret not in r_list.text
    assert "secret_encrypted" not in list_body["items"][0]
    assert "node_secret" not in list_body["items"][0]
    assert list_body["items"][0]["has_secret"] is True
    assert list_body["items"][0]["secret_status"] == "encrypted_ok"

    r_get = isolated_env.client.get(f"/api/dl2/edge/nodes/{node_id}")
    assert r_get.status_code == 200
    assert old_secret not in r_get.text
    assert "secret_encrypted" not in r_get.json()
    assert "node_secret" not in r_get.json()

    # 2) 不存在节点返回 404（契合 OpenAPI GET smoke test bogus-selfcheck-id 契约）
    r_404 = isolated_env.client.get("/api/dl2/edge/nodes/bogus-selfcheck-id")
    assert r_404.status_code == 404
    assert r_404.json()["code"] == "EDGE_NODE_NOT_FOUND"
    assert isolated_env.client.patch("/api/dl2/edge/nodes/bogus-selfcheck-id", json={"enabled": False}).status_code == 404
    assert isolated_env.client.delete("/api/dl2/edge/nodes/bogus-selfcheck-id").status_code == 404

    # 3) PATCH 局部更新必须保留未触碰字段
    r_patch = isolated_env.client.patch(f"/api/dl2/edge/nodes/{node_id}", json={"enabled": False})
    assert r_patch.status_code == 200
    patched = r_patch.json()
    assert patched["enabled"] is False
    assert patched["name"] == "node-alpha"
    assert patched["scope"] == "stream_headers"
    assert patched["invalidate_webhook_url"] == "https://edge.example.com/hook"
    assert patched["allowed_cidrs"] == "203.0.113.0/24"
    assert "node_secret" not in patched

    # 恢复启用并清空 allowed_cidrs，测试 rotate-secret 与 delete
    r_patch2 = isolated_env.client.patch(
        f"/api/dl2/edge/nodes/{node_id}",
        json={"enabled": True, "allowed_cidrs": ""},
    )
    assert r_patch2.status_code == 200
    assert r_patch2.json()["scope"] == "stream_headers"
    assert r_patch2.json()["invalidate_webhook_url"] == "https://edge.example.com/hook"

    # RBAC: 仅 TASK_READ 不可写
    app.dependency_overrides[get_current_user] = lambda: _make_user(TASK_READ)
    assert isolated_env.client.post("/api/dl2/edge/nodes", json={"name": "nope"}).status_code == 403
    assert isolated_env.client.patch(f"/api/dl2/edge/nodes/{node_id}", json={"name": "nope"}).status_code == 403
    assert isolated_env.client.post(f"/api/dl2/edge/nodes/{node_id}/rotate-secret").status_code == 403
    assert isolated_env.client.delete(f"/api/dl2/edge/nodes/{node_id}").status_code == 403
    app.dependency_overrides[get_current_user] = lambda: _make_user(TASK_READ, TASK_WRITE)

    # 4) rotate-secret：旧密钥立即失效，新密钥立刻生效
    fake_189 = MagicMock()
    fake_189.get_download_url_by_fid.return_value = "https://cdn.example.invalid/demo.mkv"
    req_body = json.dumps({"drive": "189", "path": "/Movies/Demo.mkv"}).encode("utf-8")

    with (
        patch.object(AdapterFactory, "create_adapter", return_value=fake_189),
        patch.object(dl2_redirect, "_resolve_189_final_cdn_url", side_effect=lambda u, **kw: (u, 1.0, 200)),
    ):
        hdrs_before = _sign_edge_request(
            node_id=node_id, node_secret=old_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=req_body
        )
        assert isolated_env.client.post("/api/dl2/edge/resolve", content=req_body, headers=hdrs_before).status_code == 200

        r_rot = isolated_env.client.post(f"/api/dl2/edge/nodes/{node_id}/rotate-secret")
        assert r_rot.status_code == 200
        rot_data = r_rot.json()
        new_secret = rot_data["node_secret"]
        assert rot_data["ok"] is True
        assert new_secret != old_secret
        assert len(new_secret) == 64

        hdrs_old = _sign_edge_request(
            node_id=node_id, node_secret=old_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=req_body
        )
        r_old_fail = isolated_env.client.post("/api/dl2/edge/resolve", content=req_body, headers=hdrs_old)
        assert r_old_fail.status_code == 401
        assert r_old_fail.json()["code"] == "EDGE_AUTH_INVALID"

        hdrs_new = _sign_edge_request(
            node_id=node_id, node_secret=new_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=req_body
        )
        assert isolated_env.client.post("/api/dl2/edge/resolve", content=req_body, headers=hdrs_new).status_code == 200

        # 5) DELETE 吊销后 404 且阻断未来 /resolve
        r_del = isolated_env.client.delete(f"/api/dl2/edge/nodes/{node_id}")
        assert r_del.status_code == 200
        assert r_del.json()["ok"] is True
        assert isolated_env.client.get(f"/api/dl2/edge/nodes/{node_id}").status_code == 404

        hdrs_after_del = _sign_edge_request(
            node_id=node_id, node_secret=new_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=req_body
        )
        r_revoked = isolated_env.client.post("/api/dl2/edge/resolve", content=req_body, headers=hdrs_after_del)
        assert r_revoked.status_code == 401
        assert r_revoked.json()["code"] == "EDGE_AUTH_INVALID"


# ---------------------------------------------------------------------------
# 4. HMAC-SHA256 防重放、并发 TOCTOU、禁用节点、allowed_cidrs & ::ffff: IPv6
# ---------------------------------------------------------------------------
def test_hmac_auth_replay_concurrent_toctou_and_cidrs(isolated_env):
    from app.models.edge_gateway_node import EdgeGatewayNode
    from app.services import dl2_redirect

    _seed_189_media(isolated_env.SessionLocal)
    created = _create_node_via_api(isolated_env.client, name="hmac-node")
    node_id = created["node_id"]
    node_secret = created["node_secret"]

    body = json.dumps({"drive": "189", "path": "/Movies/Demo.mkv"}).encode("utf-8")
    fake_189 = MagicMock()
    fake_189.get_download_url_by_fid.return_value = "https://cdn.example.invalid/demo.mkv"

    with (
        patch.object(AdapterFactory, "create_adapter", return_value=fake_189),
        patch.object(dl2_redirect, "_resolve_189_final_cdn_url", side_effect=lambda u, **kw: (u, 1.0, 200)),
    ):
        # 1) 合法签名通过，且更新 last_seen_at / last_ip
        ok_hdrs = _sign_edge_request(
            node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=body
        )
        r_ok = isolated_env.client.post("/api/dl2/edge/resolve", content=body, headers=ok_hdrs)
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json()["ok"] is True
        assert r_ok.json()["protocol"] == "edge-v1"
        with isolated_env.SessionLocal() as db:
            row = db.scalar(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == node_id))
            assert row.last_seen_at is not None

        # 2) 篡改 body -> 401
        bad_body = json.dumps({"drive": "189", "path": "/Movies/Other.mkv"}).encode("utf-8")
        hdrs_for_body = _sign_edge_request(
            node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=body
        )
        assert isolated_env.client.post("/api/dl2/edge/resolve", content=bad_body, headers=hdrs_for_body).status_code == 401

        # 3) 篡改 path / method / sig -> 401
        hdrs_bad_path = _sign_edge_request(
            node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/other", raw_body=body
        )
        assert isolated_env.client.post("/api/dl2/edge/resolve", content=body, headers=hdrs_bad_path).status_code == 401

        hdrs_bad_method = _sign_edge_request(
            node_id=node_id, node_secret=node_secret, method="GET", url_path="/api/dl2/edge/resolve", raw_body=body
        )
        assert isolated_env.client.post("/api/dl2/edge/resolve", content=body, headers=hdrs_bad_method).status_code == 401

        # 4) 错签名不得污染 nonce（防未认证 nonce-flooding）
        flood_nonce = "flood_guard_nonce_123456"
        hdrs_bad_sig = _sign_edge_request(
            node_id=node_id,
            node_secret=node_secret,
            method="POST",
            url_path="/api/dl2/edge/resolve",
            raw_body=body,
            nonce=flood_nonce,
        )
        hdrs_bad_sig["X-Edge-Sig"] = "0" * 64
        assert isolated_env.client.post("/api/dl2/edge/resolve", content=body, headers=hdrs_bad_sig).status_code == 401

        hdrs_good_same_nonce = _sign_edge_request(
            node_id=node_id,
            node_secret=node_secret,
            method="POST",
            url_path="/api/dl2/edge/resolve",
            raw_body=body,
            nonce=flood_nonce,
        )
        assert isolated_env.client.post("/api/dl2/edge/resolve", content=body, headers=hdrs_good_same_nonce).status_code == 200

        # 5) 120s 内重复 nonce 重放 -> 401
        hdrs_replay = _sign_edge_request(
            node_id=node_id,
            node_secret=node_secret,
            method="POST",
            url_path="/api/dl2/edge/resolve",
            raw_body=body,
            nonce=flood_nonce,
        )
        r_rep = isolated_env.client.post("/api/dl2/edge/resolve", content=body, headers=hdrs_replay)
        assert r_rep.status_code == 401
        assert r_rep.json()["code"] == "EDGE_AUTH_INVALID"

        # 非法短 nonce -> 401
        hdrs_short_nonce = _sign_edge_request(
            node_id=node_id,
            node_secret=node_secret,
            method="POST",
            url_path="/api/dl2/edge/resolve",
            raw_body=body,
            nonce="short",
        )
        assert isolated_env.client.post("/api/dl2/edge/resolve", content=body, headers=hdrs_short_nonce).status_code == 401

        # 6) 时间窗 ±60s 外拒绝
        now_s = int(time.time())
        for bad_ts in (now_s - 65, now_s + 65):
            hdrs_ts = _sign_edge_request(
                node_id=node_id,
                node_secret=node_secret,
                method="POST",
                url_path="/api/dl2/edge/resolve",
                raw_body=body,
                ts=bad_ts,
            )
            assert isolated_env.client.post("/api/dl2/edge/resolve", content=body, headers=hdrs_ts).status_code == 401

        # 7) 并发重放 TOCTOU 防护：12 个线程用完全相同的有效签名+nonce 同时撞击，有且仅有 1 次成功
        workers = 12
        barrier = threading.Barrier(workers)
        race_hdrs = _sign_edge_request(
            node_id=node_id,
            node_secret=node_secret,
            method="POST",
            url_path="/api/dl2/edge/resolve",
            raw_body=body,
            nonce="race_toctou_nonce_0123456789",
        )

        def _hit_once() -> int:
            c = TestClient(app, raise_server_exceptions=False)
            barrier.wait(timeout=5.0)
            resp = c.post("/api/dl2/edge/resolve", content=body, headers=race_hdrs)
            return resp.status_code

        with ThreadPoolExecutor(max_workers=workers) as pool:
            statuses = list(pool.map(lambda _: _hit_once(), range(workers)))
        assert statuses.count(200) == 1, statuses
        assert statuses.count(401) == workers - 1, statuses

        # 8) allowed_cidrs：精确放行 + ::ffff: IPv4-mapped IPv6 展开放行 + 越界 403
        assert isolated_env.client.patch(
            f"/api/dl2/edge/nodes/{node_id}",
            json={"allowed_cidrs": "203.0.113.0/24, 198.51.100.10/32"},
        ).status_code == 200

        for allowed_ip in ("203.0.113.42", "::ffff:203.0.113.42", "198.51.100.10"):
            c_allow = TestClient(_ClientIpAsgiWrapper(app, allowed_ip), raise_server_exceptions=False)
            h_allow = _sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=body
            )
            r_allow = c_allow.post("/api/dl2/edge/resolve", content=body, headers=h_allow)
            assert r_allow.status_code == 200, f"ip={allowed_ip}: {r_allow.text}"

        for blocked_ip in ("192.0.2.99", "::ffff:192.0.2.99"):
            c_blk = TestClient(_ClientIpAsgiWrapper(app, blocked_ip), raise_server_exceptions=False)
            h_blk = _sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=body
            )
            r_blk = c_blk.post("/api/dl2/edge/resolve", content=body, headers=h_blk)
            assert r_blk.status_code == 403, f"ip={blocked_ip}: {r_blk.text}"
            assert r_blk.json()["code"] == "EDGE_IP_FORBIDDEN"

        # 9) 禁用节点 -> 403 EDGE_NODE_DISABLED
        assert isolated_env.client.patch(
            f"/api/dl2/edge/nodes/{node_id}",
            json={"enabled": False, "allowed_cidrs": ""},
        ).status_code == 200
        h_dis = _sign_edge_request(
            node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=body
        )
        r_dis = isolated_env.client.post("/api/dl2/edge/resolve", content=body, headers=h_dis)
        assert r_dis.status_code == 403
        assert r_dis.json()["code"] == "EDGE_NODE_DISABLED"


# ---------------------------------------------------------------------------
# 5. Anchor IDOR 防护（合法签名走快路径；篡改或缺失签名静默回退 DB 路径查表）
# ---------------------------------------------------------------------------
def test_anchor_idor_prevention(isolated_env):
    from app.services import dl2_redirect
    from app.services.dl2_redirect_parts.primitives import sign_dl2_anchor
    from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

    acc_id = _seed_189_media(isolated_env.SessionLocal, fid="REAL_PUBLIC_FID", media_path="/Movies/Public.mkv", size=4096)
    node = _create_node_via_api(isolated_env.client, name="anchor-node")
    node_id, node_secret = node["node_id"], node["node_secret"]

    with isolated_env.SessionLocal() as db:
        url_token = str(load_dl302_config(get_or_create_dl302_setting(db)).get("dl2_url_token") or "")

    fake_189 = MagicMock()
    fake_189.get_download_url_by_fid.side_effect = lambda fid, **kw: f"https://cdn.example.invalid/files/{fid}"

    with (
        patch.object(AdapterFactory, "create_adapter", return_value=fake_189),
        patch.object(dl2_redirect, "_resolve_189_final_cdn_url", side_effect=lambda u, **kw: (u, 1.0, 200)),
    ):
        # 1) 伪造篡改 sig 的 anchor -> 静默回退 DB 查表（返回 REAL_PUBLIC_FID，绝不泄露 PRIVATE_TAX_FID）
        forged_body = json.dumps(
            {
                "drive": "189",
                "path": "/Movies/Public.mkv",
                "anchor": {
                    "fid": "PRIVATE_TAX_FID",
                    "aid": acc_id,
                    "sz": 4096,
                    "sig": "00000000000000000000",
                },
            }
        ).encode("utf-8")
        r_forged = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=forged_body,
            headers=_sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=forged_body
            ),
        )
        assert r_forged.status_code == 200, r_forged.text
        assert "PRIVATE_TAX_FID" not in r_forged.json()["url"]
        assert r_forged.json()["fid"] == "REAL_PUBLIC_FID"

        # 2) 缺失 sig 的 anchor -> 同样静默回退 DB 查表
        dl2_redirect.dl2_link_cache.clear()
        nosig_body = json.dumps(
            {
                "drive": "189",
                "path": "/Movies/Public.mkv",
                "anchor": {"fid": "PRIVATE_TAX_FID", "aid": acc_id, "sz": 4096},
            }
        ).encode("utf-8")
        r_nosig = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=nosig_body,
            headers=_sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=nosig_body
            ),
        )
        assert r_nosig.status_code == 200
        assert "PRIVATE_TAX_FID" not in r_nosig.json()["url"]
        assert r_nosig.json()["fid"] == "REAL_PUBLIC_FID"

        # 3) 合法 sign_dl2_anchor 签名 -> 走快路径使用签名 fid
        dl2_redirect.dl2_link_cache.clear()
        valid_sig = sign_dl2_anchor(
            drive_key="189",
            clean_path="Movies/Public.mkv",
            fid="FAST_ANCHOR_FID",
            account_id=acc_id,
            file_size=4096,
            url_token=url_token,
        )
        valid_body = json.dumps(
            {
                "drive": "189",
                "path": "/Movies/Public.mkv",
                "anchor": {
                    "fid": "FAST_ANCHOR_FID",
                    "aid": acc_id,
                    "sz": 4096,
                    "sig": valid_sig,
                },
            }
        ).encode("utf-8")
        r_valid = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=valid_body,
            headers=_sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=valid_body
            ),
        )
        assert r_valid.status_code == 200, r_valid.text
        assert r_valid.json()["fid"] == "FAST_ANCHOR_FID"
        assert "FAST_ANCHOR_FID" in r_valid.json()["url"]


# ---------------------------------------------------------------------------
# 6. scope 严格隔离（upstream_headers 与 headers_ttl 仅在授权且 proxy 时下发）
# ---------------------------------------------------------------------------
def test_scope_isolation_for_upstream_headers(isolated_env):
    from app.services import dl2_redirect

    _seed_189_media(isolated_env.SessionLocal, name="c189-scope", fid="FID_189_SCOPE", media_path="/Movies/R.mkv")
    with isolated_env.SessionLocal() as db:
        q_acc = DriveAccount(
            name="quark-secret-name",
            drive_type="quark",
            cookie="__pus=secret_quark_cookie",
            config_json=json.dumps({"cookie": "__pus=secret_quark_cookie", "strm_scan_path": "/Movies", "lsdir_cache_path": "/Movies"}),
            enabled=True,
            is_default=True,
        )
        db.add(q_acc)
        db.commit()
        db.refresh(q_acc)
        db.add(
            DriveAccountLsdirCache(
                account_id=int(q_acc.id),
                drive_type="quark",
                parent_fid="0",
                fid="FID_QUARK_1",
                full_path="/Movies/Q.mkv",
                name="Q.mkv",
                is_dir=False,
                size=123456,
            )
        )
        db.commit()

    node_redir = _create_node_via_api(isolated_env.client, name="gw-redir", scope="redirect_only")
    node_hdr = _create_node_via_api(isolated_env.client, name="gw-hdr", scope="stream_headers")

    fake_quark = MagicMock()
    fake_quark.get_download_info_by_fid.return_value = {
        "url": "https://quark-cdn.example.invalid/stream.mkv",
        "headers": {"Referer": "https://pan.quark.cn/", "Cookie": "__pus=secret_quark_cookie", "User-Agent": "QuarkUA"},
        "mode": "proxy",
        "size": 123456,
    }
    fake_189 = MagicMock()
    fake_189.get_download_url_by_fid.return_value = "https://cdn189.example.invalid/r.mkv"

    def _create_adapter(dtype, *args, **kwargs):
        if dtype == "quark":
            return fake_quark
        return fake_189

    with (
        patch.object(AdapterFactory, "create_adapter", side_effect=_create_adapter),
        patch.object(dl2_redirect, "_resolve_189_final_cdn_url", side_effect=lambda u, **kw: (u, 1.0, 200)),
    ):
        # Case 1: redirect_only + quark(proxy) + want_stream_headers=True -> 严禁返回 upstream_headers/headers_ttl
        b1 = json.dumps({"drive": "quark", "path": "/Movies/Q.mkv", "want_stream_headers": True}).encode("utf-8")
        r1 = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b1,
            headers=_sign_edge_request(
                node_id=node_redir["node_id"],
                node_secret=node_redir["node_secret"],
                method="POST",
                url_path="/api/dl2/edge/resolve",
                raw_body=b1,
            ),
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()
        assert d1["mode"] == "proxy"
        assert "upstream_headers" not in d1
        assert "headers_ttl" not in d1
        assert d1["url"] == d1["proxy_fallback_url"]
        assert d1["proxy_fallback_url"].startswith("/dl2/quark/")
        assert "quark-secret-name" not in r1.text
        assert "__pus=secret_quark_cookie" not in r1.text

        # Case 2: stream_headers + quark(proxy) + want_stream_headers=False -> 不返回 upstream_headers
        b2 = json.dumps({"drive": "quark", "path": "/Movies/Q.mkv", "want_stream_headers": False}).encode("utf-8")
        r2 = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b2,
            headers=_sign_edge_request(
                node_id=node_hdr["node_id"],
                node_secret=node_hdr["node_secret"],
                method="POST",
                url_path="/api/dl2/edge/resolve",
                raw_body=b2,
            ),
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert "upstream_headers" not in d2
        assert "headers_ttl" not in d2
        assert d2["url"] == d2["proxy_fallback_url"]

        # Case 3: stream_headers + quark(proxy) + want_stream_headers=True -> 下发 upstream_headers & headers_ttl
        b3 = json.dumps({"drive": "quark", "path": "/Movies/Q.mkv", "want_stream_headers": True}).encode("utf-8")
        r3 = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b3,
            headers=_sign_edge_request(
                node_id=node_hdr["node_id"],
                node_secret=node_hdr["node_secret"],
                method="POST",
                url_path="/api/dl2/edge/resolve",
                raw_body=b3,
            ),
        )
        assert r3.status_code == 200
        d3 = r3.json()
        assert d3["mode"] == "proxy"
        assert d3["url"] == "https://quark-cdn.example.invalid/stream.mkv"
        assert d3["upstream_headers"] == {
            "Referer": "https://pan.quark.cn/",
            "Cookie": "__pus=secret_quark_cookie",
            "User-Agent": "QuarkUA",
        }
        assert isinstance(d3["headers_ttl"], int) and 1 <= d3["headers_ttl"] <= 180
        assert "account_name" not in d3
        assert "quark-secret-name" not in r3.text

        # Case 4: stream_headers + 189(redirect) + want_stream_headers=True -> redirect 模式永不返回 upstream_headers
        b4 = json.dumps({"drive": "189", "path": "/Movies/R.mkv", "want_stream_headers": True}).encode("utf-8")
        r4 = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b4,
            headers=_sign_edge_request(
                node_id=node_hdr["node_id"],
                node_secret=node_hdr["node_secret"],
                method="POST",
                url_path="/api/dl2/edge/resolve",
                raw_body=b4,
            ),
        )
        assert r4.status_code == 200
        d4 = r4.json()
        assert d4["mode"] == "redirect"
        assert "upstream_headers" not in d4
        assert "headers_ttl" not in d4
        assert d4["url"] == "https://cdn189.example.invalid/r.mkv"


# ---------------------------------------------------------------------------
# 7. Failover（exclude_account_ids + nocache + CAS / auto 多源切换）
# ---------------------------------------------------------------------------
def test_failover_exclude_account_ids_and_cas_auto(isolated_env):
    from app.services import dl2_redirect, native_cas

    acc1_id = _seed_189_media(
        isolated_env.SessionLocal,
        name="c189-primary",
        fid="FID_ACC1",
        priority=1,
        is_default=True,
        media_path="/Movies/Failover.mkv",
    )
    acc2_id = _seed_189_media(
        isolated_env.SessionLocal,
        name="c189-backup",
        fid="FID_ACC2",
        priority=2,
        is_default=False,
        media_path="/Movies/Failover.mkv",
    )

    node = _create_node_via_api(isolated_env.client, name="failover-node")
    node_id, node_secret = node["node_id"], node["node_secret"]

    call_count = {"n": 0}

    def _fake_get_dl_url(fid, **kw):
        call_count["n"] += 1
        return f"https://cdn.example.invalid/v{call_count['n']}/{fid}.mkv"

    fake_189 = MagicMock()
    fake_189.get_download_url_by_fid.side_effect = _fake_get_dl_url

    with (
        patch.object(AdapterFactory, "create_adapter", return_value=fake_189),
        patch.object(dl2_redirect, "_resolve_189_final_cdn_url", side_effect=lambda u, **kw: (u, 1.0, 200)),
    ):
        # 1) 初始解析命中主号 acc1，failover_available=True
        b1 = json.dumps({"drive": "189", "path": "/Movies/Failover.mkv"}).encode("utf-8")
        r1 = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b1,
            headers=_sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=b1
            ),
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()
        assert d1["account_id"] == acc1_id
        assert "FID_ACC1" in d1["url"]
        assert d1["failover_available"] is True

        # 2) exclude_account_ids=[acc1_id] + nocache=True -> 切换到备号 acc2，且清除 acc1 旧缓存，failover_available=False
        b2 = json.dumps(
            {
                "drive": "189",
                "path": "/Movies/Failover.mkv",
                "exclude_account_ids": [acc1_id],
                "nocache": True,
            }
        ).encode("utf-8")
        r2 = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b2,
            headers=_sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=b2
            ),
        )
        assert r2.status_code == 200, r2.text
        d2 = r2.json()
        assert d2["account_id"] == acc2_id
        assert "FID_ACC2" in d2["url"]
        assert d2["failover_available"] is False

        # 验证 nocache=True 已把 acc1 的旧直链缓存清掉，同时若清掉 acc2 缓存后再不带 exclude 请求应重新触发 acc1 解析（v3）
        assert not dl2_redirect.dl2_link_cache.has_valid((acc1_id, "Movies/Failover.mkv", "FID_ACC1"))
        dl2_redirect.dl2_link_cache.evict_account_path(acc2_id, "Movies/Failover.mkv")
        b1_retry = json.dumps({"drive": "189", "path": "/Movies/Failover.mkv"}).encode("utf-8")
        r1_retry = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b1_retry,
            headers=_sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=b1_retry
            ),
        )
        assert r1_retry.status_code == 200
        assert r1_retry.json()["account_id"] == acc1_id
        assert r1_retry.json()["cache_state"] == "miss"
        assert "/v3/FID_ACC1" in r1_retry.json()["url"]

        # 3) 排除全部可用账号 -> 503 DL2_NO_ACCOUNT
        b_none = json.dumps(
            {"drive": "189", "path": "/Movies/Failover.mkv", "exclude_account_ids": [acc1_id, acc2_id]}
        ).encode("utf-8")
        r_none = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b_none,
            headers=_sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=b_none
            ),
        )
        assert r_none.status_code == 503
        assert r_none.json()["code"] == "DL2_NO_ACCOUNT"

        # 4) auto 路由下的 failover_available 计算准确
        b_auto = json.dumps(
            {"drive": "auto", "path": "/Movies/Failover.mkv", "exclude_account_ids": [acc1_id]}
        ).encode("utf-8")
        r_auto = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b_auto,
            headers=_sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=b_auto
            ),
        )
        assert r_auto.status_code == 200
        assert r_auto.json()["account_id"] == acc2_id
        assert r_auto.json()["failover_available"] is False

        # 4b) auto 跨网盘 Failover：cloud189 (acc1, acc2) 全被排除时自动切换至 115 (acc3)，并准确计算跨盘 failover_available
        with isolated_env.SessionLocal() as db:
            acc3 = DriveAccount(
                name="p115-cross-failover",
                drive_type="115",
                cookie="UID=test_115",
                config_json=json.dumps({"cookie": "UID=test_115", "strm_scan_path": "/Movies", "lsdir_cache_path": "/Movies"}),
                enabled=True,
                is_default=True,
                priority=1,
            )
            acc4 = DriveAccount(
                name="p115-cross-backup",
                drive_type="115",
                cookie="UID=test_115_b",
                config_json=json.dumps({"cookie": "UID=test_115_b", "strm_scan_path": "/Movies", "lsdir_cache_path": "/Movies"}),
                enabled=True,
                is_default=False,
                priority=2,
            )
            db.add_all([acc3, acc4])
            db.commit()
            db.refresh(acc3)
            db.refresh(acc4)
            acc3_id, acc4_id = int(acc3.id), int(acc4.id)
            db.add_all(
                [
                    DriveAccountLsdirCache(
                        account_id=acc3_id,
                        drive_type="115",
                        parent_fid="0",
                        fid="FID_115_3",
                        full_path="/Movies/Failover.mkv",
                        name="Failover.mkv",
                        is_dir=False,
                        size=4096,
                    ),
                    DriveAccountLsdirCache(
                        account_id=acc4_id,
                        drive_type="115",
                        parent_fid="0",
                        fid="FID_115_4",
                        full_path="/Movies/Failover.mkv",
                        name="Failover.mkv",
                        is_dir=False,
                        size=4096,
                    ),
                ]
            )
            db.commit()

        b_cross1 = json.dumps(
            {
                "drive": "auto",
                "path": "/Movies/Failover.mkv",
                "exclude_account_ids": [acc1_id, acc2_id],
            }
        ).encode("utf-8")
        r_cross1 = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b_cross1,
            headers=_sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=b_cross1
            ),
        )
        assert r_cross1.status_code == 200, r_cross1.text
        d_cross1 = r_cross1.json()
        assert d_cross1["drive"] == "auto"
        assert d_cross1["account_id"] == acc3_id
        assert "FID_115_3" in d_cross1["url"]
        assert d_cross1["failover_available"] is True

        b_cross2 = json.dumps(
            {
                "drive": "auto",
                "path": "/Movies/Failover.mkv",
                "exclude_account_ids": [acc1_id, acc2_id, acc4_id],
                "nocache": True,
            }
        ).encode("utf-8")
        r_cross2 = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b_cross2,
            headers=_sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=b_cross2
            ),
        )
        assert r_cross2.status_code == 200, r_cross2.text
        d_cross2 = r_cross2.json()
        assert d_cross2["drive"] == "auto"
        assert d_cross2["account_id"] == acc3_id
        assert "FID_115_3" in d_cross2["url"]
        assert d_cross2["failover_available"] is False

        b_cross_none = json.dumps(
            {
                "drive": "auto",
                "path": "/Movies/Failover.mkv",
                "exclude_account_ids": [acc1_id, acc2_id, acc3_id, acc4_id],
            }
        ).encode("utf-8")
        r_cross_none = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b_cross_none,
            headers=_sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=b_cross_none
            ),
        )
        assert r_cross_none.status_code == 503
        assert r_cross_none.json()["code"] == "DL2_NO_ACCOUNT"

        # 5) CAS 多源聚合清单 Failover 与缓存隔离
        dl2_redirect.dl2_link_cache.clear()
        cas_dir = native_cas.get_local_cas_store_dir(create=True) / "cas" / "Movies"
        cas_dir.mkdir(parents=True, exist_ok=True)
        (cas_dir / "Multi.mkv.cas").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "Multi.mkv",
                    "rel_path": "Movies/Multi.mkv",
                    "size": 4096,
                    "sources": [
                        {"drive": "189", "account_id": acc1_id, "fid": "CAS_FID_1", "path": "/Movies/Multi.mkv"},
                        {"drive": "189", "account_id": acc2_id, "fid": "CAS_FID_2", "path": "/Movies/Multi.mkv"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        b_cas1 = json.dumps({"drive": "cas", "path": "/Movies/Multi.mkv.cas"}).encode("utf-8")
        r_cas1 = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b_cas1,
            headers=_sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=b_cas1
            ),
        )
        assert r_cas1.status_code == 200, r_cas1.text
        assert r_cas1.json()["account_id"] == acc1_id
        assert "CAS_FID_1" in r_cas1.json()["url"]
        assert r_cas1.json()["failover_available"] is True

        # 不带 nocache 时也必须隔离排除集合缓存键，准确切到 acc2 且 failover_available=False
        b_cas2 = json.dumps(
            {"drive": "cas", "path": "/Movies/Multi.mkv.cas", "exclude_account_ids": [acc1_id]}
        ).encode("utf-8")
        r_cas2 = isolated_env.client.post(
            "/api/dl2/edge/resolve",
            content=b_cas2,
            headers=_sign_edge_request(
                node_id=node_id, node_secret=node_secret, method="POST", url_path="/api/dl2/edge/resolve", raw_body=b_cas2
            ),
        )
        assert r_cas2.status_code == 200, r_cas2.text
        assert r_cas2.json()["account_id"] == acc2_id
        assert "CAS_FID_2" in r_cas2.json()["url"]
        assert r_cas2.json()["failover_available"] is False


# ---------------------------------------------------------------------------
# 8. SSRF 防护与缓存失效 Webhook 签名推送、逐跳重定向剥离与遥测
# ---------------------------------------------------------------------------
def test_webhook_ssrf_blocking_redirect_stripping_hmac_and_telemetry(isolated_env, monkeypatch):
    import socket as _socket
    from app.services import diagnostics, edge_gateway

    def _fake_getaddrinfo(host, port, **kwargs):
        h = str(host or "").lower().strip("[]")
        if h in ("edge.example.com", "other.example.net"):
            return [(2, 1, 6, "", ("93.184.216.34", int(port or 443)))]
        if h == "internal.evil.test":
            return [(2, 1, 6, "", ("127.0.0.1", int(port or 80)))]
        raise _socket.gaierror(f"unresolvable test host: {h}")

    monkeypatch.setattr("app.core.net_safety.socket.getaddrinfo", _fake_getaddrinfo)

    # 1) 创建/注册节点及 validate_outbound_url 对危险 invalidate_webhook_url 一律 SSRF 拦截（含十进制/十六进制/八进制/溢出 IPv4）
    from app.core.net_safety import validate_outbound_url

    dangerous_urls = [
        "http://127.0.0.1:9000/hook",
        "http://169.254.169.254/latest/meta-data",
        "http://100.100.100.200/latest/meta-data",
        "http://[::ffff:127.0.0.1]:8080/hook",
        "http://edge.example.com:6379/hook",
        "http://edge.example.com:2375/hook",
        "http://2130706433/hook",
        "http://2852039166/hook",
        "http://0x7f000001/hook",
        "http://0177.0.0.1/hook",
        "http://999999999999/hook",
        "http://0xdeadbeef00/hook",
    ]
    r_pair_ssrf = isolated_env.client.post("/api/dl2/edge/pair", json={})
    assert r_pair_ssrf.status_code == 200
    ssrf_pair_code = r_pair_ssrf.json()["pair_code"]

    for bad_url in dangerous_urls:
        with pytest.raises(ValueError):
            validate_outbound_url(bad_url)

        r_bad = isolated_env.client.post(
            "/api/dl2/edge/nodes",
            json={"name": "ssrf-bad", "invalidate_webhook_url": bad_url},
        )
        assert r_bad.status_code == 400, f"nodes url={bad_url} resp={r_bad.text}"
        assert r_bad.json()["code"] == "EDGE_INVALID_WEBHOOK_URL"

        r_reg_bad = isolated_env.client.post(
            "/api/dl2/edge/register",
            json={"pair_code": ssrf_pair_code, "node_name": "ssrf-reg-bad", "invalidate_webhook_url": bad_url},
        )
        assert r_reg_bad.status_code == 400, f"register url={bad_url} resp={r_reg_bad.text}"
        assert r_reg_bad.json()["code"] == "EDGE_INVALID_WEBHOOK_URL"

    node = _create_node_via_api(
        isolated_env.client,
        name="webhook-node",
        invalidate_webhook_url="https://edge.example.com/hooks/invalidate?v=1",
    )
    node_id, node_secret = node["node_id"], node["node_secret"]

    @contextmanager
    def _isolated_session_scope(*args, **kwargs):
        with isolated_env.SessionLocal() as sdb:
            yield sdb

    if hasattr(edge_gateway, "session_scope"):
        monkeypatch.setattr(edge_gateway, "session_scope", _isolated_session_scope)

    def _call_dispatch(**kwargs) -> None:
        sig = inspect.signature(edge_gateway.dispatch_edge_invalidation)
        if "db" in sig.parameters:
            with isolated_env.SessionLocal() as sdb:
                edge_gateway.dispatch_edge_invalidation(db=sdb, **kwargs)
        else:
            edge_gateway.dispatch_edge_invalidation(**kwargs)

    # 2) 正常推送：验证 allow_redirects=False、负载、可验证 HMAC、与 diagnostics.edge_gateway 遥测
    recorded_calls: list[dict] = []

    class _FakeResponse:
        def __init__(self, status_code: int, headers: dict | None = None, text: str = "ok") -> None:
            self.status_code = status_code
            self.headers = CaseInsensitiveDict(headers or {})
            self.text = text

        def close(self) -> None:
            pass

    def _install_fake_session(handler):
        class _FakeSession:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def request(self, method, url, **kwargs):
                recorded_calls.append({"method": method, "url": url, **kwargs})
                return handler(method, url, **kwargs)

            def post(self, url, **kwargs):
                return self.request("POST", url, **kwargs)

            def close(self):
                pass

        monkeypatch.setattr("requests.Session", _FakeSession)

    _install_fake_session(lambda m, u, **kw: _FakeResponse(200))
    _call_dispatch(
        event="path_mutated",
        drive_type="115",
        account_id=2,
        paths=["/电影/沙丘2 (2024)"],
        clear_all=False,
    )
    assert len(recorded_calls) == 1
    call0 = recorded_calls[0]
    assert call0.get("allow_redirects") is False
    raw_body = call0.get("data")
    if isinstance(raw_body, str):
        raw_body = raw_body.encode("utf-8")
    assert isinstance(raw_body, (bytes, bytearray))
    body_json = json.loads(raw_body.decode("utf-8"))
    assert body_json["event"] == "path_mutated"
    assert body_json["drive"] == "115"
    assert body_json["account_id"] == 2
    assert body_json["paths"] == ["/电影/沙丘2 (2024)"]
    assert body_json["clear_all"] is False
    assert isinstance(body_json["ts"], int)

    hdrs = {k.lower(): v for k, v in (call0.get("headers") or {}).items()}
    assert hdrs["x-edge-node"] == node_id
    assert _verify_edge_hmac(
        node_secret=node_secret,
        method="POST",
        url_path=urlsplit(call0["url"]).path or "/",
        ts_str=hdrs["x-edge-ts"],
        nonce=hdrs["x-edge-nonce"],
        raw_body=bytes(raw_body),
        provided_sig=hdrs["x-edge-sig"],
    )

    with isolated_env.SessionLocal() as db:
        diag = diagnostics.get_diagnostic_status(db)
        assert "edge_gateway" in diag
        assert diag["edge_gateway"]["webhooks_sent"] >= 1
        sent_before = diag["edge_gateway"]["webhooks_sent"]
        failed_before = diag["edge_gateway"]["webhooks_failed"]

    # 3) 302 重定向到元数据/回环地址：必须逐跳阻断，第二跳绝不发出且记入 failed 遥测而不抛异常
    recorded_calls.clear()
    _install_fake_session(
        lambda m, u, **kw: _FakeResponse(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})
    )
    _call_dispatch(event="policy_changed", drive_type="", account_id=0, paths=[], clear_all=True)
    assert len(recorded_calls) == 1  # 仅发了第一跳，302 指向元数据直接被阻断

    with isolated_env.SessionLocal() as db:
        eg_stat = diagnostics.get_diagnostic_status(db)["edge_gateway"]
        assert eg_stat["webhooks_failed"] == failed_before + 1
        assert eg_stat["last_webhook_error"]
        assert "缺少 Location" not in eg_stat["last_webhook_error"]

    # 4) 跨源 302 重定向到合法公网 URL：第二跳必须剥离 X-Edge-* / Cookie / Authorization / Referer
    recorded_calls.clear()

    def _cross_origin_handler(m, u, **kw):
        if "edge.example.com" in u:
            return _FakeResponse(302, headers={"Location": "https://other.example.net/new-hook"})
        return _FakeResponse(200)

    _install_fake_session(_cross_origin_handler)
    _call_dispatch(event="account_changed", drive_type="189", account_id=1, paths=[], clear_all=True)
    assert len(recorded_calls) == 2
    hop2_hdrs = {k.lower(): v for k, v in (recorded_calls[1].get("headers") or {}).items()}
    for stripped_h in ("x-edge-node", "x-edge-ts", "x-edge-nonce", "x-edge-sig", "cookie", "authorization", "referer"):
        assert stripped_h not in hop2_hdrs, f"cross-origin redirect leaked header {stripped_h}"

    with isolated_env.SessionLocal() as db:
        eg_stat2 = diagnostics.get_diagnostic_status(db)["edge_gateway"]
        assert eg_stat2["webhooks_sent"] == sent_before + 1

    # 5) 上游网络超时异常：不抛异常、更新 webhooks_failed
    import requests as _requests

    def _timeout_handler(m, u, **kw):
        raise _requests.Timeout("read timed out from edge.example.com")

    _install_fake_session(_timeout_handler)
    _call_dispatch(event="path_mutated", drive_type="115", account_id=1, paths=["/a.mkv"], clear_all=False)
    with isolated_env.SessionLocal() as db:
        eg_stat3 = diagnostics.get_diagnostic_status(db)["edge_gateway"]
        assert eg_stat3["webhooks_failed"] >= failed_before + 2

    # 6) cache_freshness_coordinator 与 playback_sync 集成钩子触发异步调度
    from app.services.background_jobs import background_job_manager
    from app.services.cache_freshness_coordinator import ChangeEvent, emit_change_event
    from app.services.playback_sync import notify_playback_sync

    inv_presence = getattr(edge_gateway, "invalidate_edge_webhook_presence_cache", None)
    if callable(inv_presence):
        inv_presence()
    scheduled: list[str] = []

    def _spy_submit(fn, *args, name="", **kwargs):
        scheduled.append(str(name))
        return None

    with patch.object(background_job_manager, "submit_ephemeral", side_effect=_spy_submit):
        emit_change_event(
            ChangeEvent(
                account_id=1,
                account_name="acc1",
                drive_type="115",
                affected_paths=["/Movies/New.mkv"],
                source="test_hook",
                write_through_done=True,
                invalidate_adapter_cache=False,
                wake_monitor=False,
            )
        )
        notify_playback_sync(clear_dl2_cache=True)

    assert scheduled.count("edge-webhook-invalidate") >= 2


# ---------------------------------------------------------------------------
# 9. 备份脱敏：_scrub_sqlite_snapshot_secrets 清空 edge_gateway_nodes.secret_encrypted
# ---------------------------------------------------------------------------
def test_backup_scrub_clears_edge_node_secrets(tmp_path: Path):
    from app.services.backup_restore import _scrub_sqlite_snapshot_secrets

    snap_db = tmp_path / "snap.sqlite3"
    conn = sqlite3.connect(str(snap_db))
    try:
        conn.execute(
            """
            CREATE TABLE edge_gateway_nodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                node_id TEXT NOT NULL,
                name TEXT NOT NULL,
                secret_encrypted TEXT NOT NULL,
                prev_secret_encrypted TEXT,
                prev_secret_expires_at TEXT,
                scope TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO edge_gateway_nodes (node_id, name, secret_encrypted, prev_secret_encrypted, prev_secret_expires_at, scope) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "edge_1234567890abcdef12345678",
                "gw-backup",
                "enc:v1:SENSITIVE_CIPHERTEXT",
                "enc:v1:PREV_CIPHERTEXT",
                "2026-12-07T00:00:00Z",
                "stream_headers",
            ),
        )
        conn.commit()

        _scrub_sqlite_snapshot_secrets(conn)

        row = conn.execute(
            "SELECT node_id, name, secret_encrypted, prev_secret_encrypted, prev_secret_expires_at, scope FROM edge_gateway_nodes"
        ).fetchone()
        assert row is not None
        assert row[0] == "edge_1234567890abcdef12345678"
        assert row[1] == "gw-backup"
        assert row[2] == ""
        assert row[3] is None
        assert row[4] is None
        assert row[5] == "stream_headers"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 10. 鉴权握手探针（__ping__）与双进程遥测聚合
# ---------------------------------------------------------------------------
def test_edge_ping_handshake_and_dual_process_telemetry_merge(isolated_env):
    from app.services import edge_gateway

    edge_gateway.reset_edge_gateway_state()
    created = _create_node_via_api(isolated_env.client, name="gw-ping-test", scope="stream_headers")
    node_id = created["node_id"]
    node_secret = created["node_secret"]

    raw_body = json.dumps({"drive": "__ping__", "path": "/__handshake__", "nocache": True}).encode("utf-8")
    headers = _sign_edge_request(
        node_id=node_id,
        node_secret=node_secret,
        method="POST",
        url_path="/api/dl2/edge/resolve",
        raw_body=raw_body,
    )
    resp = isolated_env.client.post("/api/dl2/edge/resolve", content=raw_body, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["protocol"] == "edge-v1"
    assert body["drive"] == "__ping__"
    assert body["mode"] == "ping"
    assert body["pong"] is True
    assert body["node_id"] == node_id
    assert body["scope"] == "stream_headers"
    assert isinstance(body["ts"], int)

    # 握手后必须刷新 last_seen_at 且绝不污染 resolves_failed
    node_detail = isolated_env.client.get(f"/api/dl2/edge/nodes/{node_id}")
    assert node_detail.status_code == 200
    assert node_detail.json()["last_seen_at"] is not None

    snap = edge_gateway.snapshot_edge_gateway_telemetry()
    assert snap["resolves_failed"] == 0

    # 重放同一 Nonce 依然被 401 拦截
    replay = isolated_env.client.post("/api/dl2/edge/resolve", content=raw_body, headers=headers)
    assert replay.status_code == 401

    # 双进程遥测合并校验
    merged = edge_gateway.merge_edge_gateway_telemetry(
        {
            "webhooks_sent": 2,
            "webhooks_failed": 0,
            "last_webhook_at": "2026-12-06T15:00:00Z",
            "last_webhook_error": None,
            "resolves_total": 0,
            "resolves_failed": 0,
            "auth_failures": 0,
            "last_resolve_at": None,
            "active_pair_codes": 0,
            "nonce_cache_size": 0,
        },
        {
            "webhooks_sent": 1,
            "webhooks_failed": 1,
            "last_webhook_at": "2026-12-06T15:05:00Z",
            "last_webhook_error": "HTTP 502",
            "resolves_total": 12,
            "resolves_failed": 1,
            "auth_failures": 3,
            "last_resolve_at": "2026-12-06T15:06:00Z",
            "active_pair_codes": 1,
            "nonce_cache_size": 7,
        },
    )
    assert merged["webhooks_sent"] == 3
    assert merged["webhooks_failed"] == 1
    assert merged["last_webhook_at"] == "2026-12-06T15:05:00Z"
    assert merged["last_webhook_error"] == "HTTP 502"
    assert merged["resolves_total"] == 12
    assert merged["resolves_failed"] == 1
    assert merged["auth_failures"] == 3
    assert merged["last_resolve_at"] == "2026-12-06T15:06:00Z"
    assert merged["active_pair_codes"] == 1
    assert merged["nonce_cache_size"] == 7


# ---------------------------------------------------------------------------
# 11. edge-v1.1: 心跳遥测、Webhook ping 探活、一键全节点清缓存与 admin_url 校验
# ---------------------------------------------------------------------------
def test_edge_v11_heartbeat_webhook_ping_invalidate_all_and_admin_url(isolated_env):
    from datetime import timedelta
    from app.models.edge_gateway_node import EdgeGatewayNode
    from app.services import edge_gateway

    edge_gateway.reset_edge_gateway_state()

    # 1) admin_url 校验拦截 javascript: 与空白
    bad_admin = isolated_env.client.post(
        "/api/dl2/edge/nodes",
        json={"name": "bad-admin", "admin_url": "javascript:alert(1)"},
    )
    assert bad_admin.status_code == 400
    assert bad_admin.json()["code"] == "EDGE_INVALID_ADMIN_URL"

    # 2) 创建含 group_name / admin_url 的节点，初始在线状态为 never_connected
    create_resp = isolated_env.client.post(
        "/api/dl2/edge/nodes",
        json={
            "name": "hk-edge-01",
            "scope": "redirect_only",
            "group_name": "香港 BGP",
            "admin_url": "https://edge-hk.example.com:8098/",
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    node_data = create_resp.json()
    node_id = node_data["node_id"]
    node_secret = node_data["node_secret"]
    assert node_data["online_status"] == "never_connected"
    assert node_data["group_name"] == "香港 BGP"
    assert node_data["admin_url"] == "https://edge-hk.example.com:8098"

    # 未配置 Webhook 时探测必须返回 400 EDGE_WEBHOOK_NOT_CONFIGURED
    no_wh = isolated_env.client.post(f"/api/dl2/edge/nodes/{node_id}/test-webhook")
    assert no_wh.status_code == 400
    assert no_wh.json()["code"] == "EDGE_WEBHOOK_NOT_CONFIGURED"

    # 3) 发送 HMAC 签名心跳 POST /api/dl2/edge/heartbeat
    hb_body = json.dumps(
        {
            "agent_version": "1.1.0",
            "active_sessions": 12,
            "active_302_sessions": 9,
            "active_proxy_sessions": 3,
            "proxy_mbps": 48.25,
            "redirect_estimated_mbps": 180.5,
            "l1_hit_rate": 0.875,
            "l2_hit_rate": 0.625,
            "failovers_total": 1,
            "uptime_sec": 3600,
            "unknown_future_field": "ignored",
        }
    ).encode("utf-8")
    hb_headers = _sign_edge_request(
        node_id=node_id,
        node_secret=node_secret,
        method="POST",
        url_path="/api/dl2/edge/heartbeat",
        raw_body=hb_body,
    )
    hb_resp = isolated_env.client.post("/api/dl2/edge/heartbeat", content=hb_body, headers=hb_headers)
    assert hb_resp.status_code == 200, hb_resp.text
    hb_json = hb_resp.json()
    assert hb_json["ok"] is True
    assert hb_json["protocol"] == "edge-v1.1"
    assert hb_json["node_id"] == node_id
    assert hb_json["node_enabled"] is True
    assert hb_json["key_rotation_grace_active"] is False

    # 重放同一心跳 Nonce 返回 401
    hb_replay = isolated_env.client.post("/api/dl2/edge/heartbeat", content=hb_body, headers=hb_headers)
    assert hb_replay.status_code == 401

    # 节点详情实时呈现 online 与 heartbeat_meta
    detail = isolated_env.client.get(f"/api/dl2/edge/nodes/{node_id}").json()
    assert detail["online_status"] == "online"
    assert detail["last_heartbeat_at"] is not None
    assert detail["heartbeat_meta"]["agent_version"] == "1.1.0"
    assert detail["heartbeat_meta"]["active_sessions"] == 12
    assert detail["heartbeat_meta"]["proxy_mbps"] == 48.25
    assert "unknown_future_field" not in detail["heartbeat_meta"]
    assert edge_gateway.snapshot_edge_gateway_telemetry()["heartbeats_total"] == 1

    # 将 last_heartbeat_at 拨回 5 分钟前 -> 必须判定为 offline
    with isolated_env.SessionLocal() as sdb:
        row = sdb.scalar(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == node_id))
        assert row is not None
        stale = datetime.now(timezone.utc) - timedelta(seconds=300)
        row.last_heartbeat_at = stale
        row.last_seen_at = stale
        sdb.commit()
    stale_detail = isolated_env.client.get(f"/api/dl2/edge/nodes/{node_id}").json()
    assert stale_detail["online_status"] == "offline"

    # 4) 配置 Webhook 后测试 /test-webhook（校验 event="ping" 与签名）及 /invalidate-all（验证瞬断 502 重试一次后成功）
    with patch.object(edge_gateway, "validate_outbound_url", side_effect=lambda u: u):
        patch_resp = isolated_env.client.patch(
            f"/api/dl2/edge/nodes/{node_id}",
            json={"invalidate_webhook_url": "https://edge-hk.example.com:8098/api/edge/invalidate"},
        )
        assert patch_resp.status_code == 200, patch_resp.text
        # PATCH 不得破坏未触碰的 group_name 与 admin_url
        assert patch_resp.json()["group_name"] == "香港 BGP"
        assert patch_resp.json()["admin_url"] == "https://edge-hk.example.com:8098"

        ping_calls: list[dict] = []

        def _fake_post_ping(self, url, data=None, headers=None, **kwargs):
            ping_calls.append({"url": url, "body": json.loads(data.decode("utf-8")), "headers": dict(headers or {})})
            assert _verify_edge_hmac(
                node_secret=node_secret,
                method="POST",
                url_path="/api/edge/invalidate",
                ts_str=headers["X-Edge-Ts"],
                nonce=headers["X-Edge-Nonce"],
                raw_body=data,
                provided_sig=headers["X-Edge-Sig"],
            )
            r = MagicMock()
            r.status_code = 200
            r.headers = CaseInsensitiveDict()
            r.text = json.dumps({"ok": True, "pong": True, "evicted": 0})
            r.iter_content = lambda chunk_size=4096, _raw=r.text.encode("utf-8"): [_raw]
            return r

        with patch("requests.Session.post", new=_fake_post_ping):
            test_wh = isolated_env.client.post(f"/api/dl2/edge/nodes/{node_id}/test-webhook")
            assert test_wh.status_code == 200, test_wh.text
            t_body = test_wh.json()
            assert t_body["ok"] is True
            assert t_body["http_status"] == 200
            assert t_body["pong"] is True
            assert t_body["evicted"] == 0
            assert len(ping_calls) == 1
            assert ping_calls[0]["body"]["event"] == "ping"
            assert ping_calls[0]["body"]["clear_all"] is False

        # 核对单节点 Webhook 回执落库
        after_ping = isolated_env.client.get(f"/api/dl2/edge/nodes/{node_id}").json()
        assert after_ping["last_webhook_status"] == "ok"
        assert after_ping["consecutive_webhook_failures"] == 0

        # /invalidate-all 模拟首次 502、第二次重试 200 成功
        attempt_counter = {"n": 0}

        def _fake_post_retry(self, url, data=None, headers=None, **kwargs):
            attempt_counter["n"] += 1
            r = MagicMock()
            r.headers = CaseInsensitiveDict()
            if attempt_counter["n"] == 1:
                r.status_code = 502
                r.text = "bad gateway"
            else:
                r.status_code = 200
                r.text = json.dumps({"ok": True, "evicted": 7})
            r.iter_content = lambda chunk_size=4096, _raw=r.text.encode("utf-8"): [_raw]
            return r

        with (
            patch("requests.Session.post", new=_fake_post_retry),
            patch.object(edge_gateway.time, "sleep", return_value=None),
        ):
            inv_resp = isolated_env.client.post(
                "/api/dl2/edge/invalidate-all",
                json={"group_name": "香港 BGP", "clear_all": True},
            )
            assert inv_resp.status_code == 200, inv_resp.text
            inv_body = inv_resp.json()
            assert inv_body["ok"] is True
            assert inv_body["sent"] == 1
            assert inv_body["failed"] == 0
            assert attempt_counter["n"] == 2
            assert inv_body["results"][0]["evicted"] == 7


# ---------------------------------------------------------------------------
# 12. Phase 2: 网盘白名单、单节点 QPS 令牌桶限流、双密钥宽限轮换、批量启停与离线/Webhook 告警
# ---------------------------------------------------------------------------
def test_edge_v11_phase2_guardrails_grace_rotation_batch_and_alerts(isolated_env):
    from datetime import timedelta
    from app.models.edge_gateway_node import EdgeGatewayNode
    from app.services import edge_gateway

    edge_gateway.reset_edge_gateway_state()
    _seed_189_media(isolated_env.SessionLocal, media_path="/Movies/Phase2.mkv", size=8192)

    # 1) 非法 allowed_drives 返回 400 EDGE_INVALID_ALLOWED_DRIVES
    bad_drive = isolated_env.client.post(
        "/api/dl2/edge/nodes",
        json={"name": "bad-drive-node", "allowed_drives": "189,unknown_cloud"},
    )
    assert bad_drive.status_code == 400
    assert bad_drive.json()["code"] == "EDGE_INVALID_ALLOWED_DRIVES"

    # 2) 创建带 allowed_drives="189" 与 max_resolve_qps=2 的节点
    create_resp = isolated_env.client.post(
        "/api/dl2/edge/nodes",
        json={
            "name": "fleet-hk-01",
            "scope": "redirect_only",
            "group_name": "香港 BGP",
            "allowed_drives": "189",
            "max_resolve_qps": 2,
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    created = create_resp.json()
    node_id = created["node_id"]
    old_secret = created["node_secret"]
    assert created["allowed_drives"] == "189"
    assert created["max_resolve_qps"] == 2

    fake_189 = MagicMock()
    fake_189.get_download_url_by_fid.return_value = "https://cdn.example.invalid/phase2.mkv"

    with patch.object(AdapterFactory, "create_adapter", return_value=fake_189):
        # 2a) 非白名单网盘返回 403 EDGE_DRIVE_FORBIDDEN
        body_115 = json.dumps({"drive": "115", "path": "/Movies/Phase2.mkv"}).encode("utf-8")
        hdr_115 = _sign_edge_request(
            node_id=node_id,
            node_secret=old_secret,
            method="POST",
            url_path="/api/dl2/edge/resolve",
            raw_body=body_115,
        )
        r_forbid = isolated_env.client.post("/api/dl2/edge/resolve", content=body_115, headers=hdr_115)
        assert r_forbid.status_code == 403
        assert r_forbid.json()["code"] == "EDGE_DRIVE_FORBIDDEN"

        # 2b) 白名单内网盘连续调用（冻结 monotonic 时钟消除 CI 耗时抖动）：前 2 次 200，第 3 次撞 max_resolve_qps=2 返回 429 EDGE_RATE_LIMITED
        body_189 = json.dumps({"drive": "189", "path": "/Movies/Phase2.mkv"}).encode("utf-8")
        codes = []
        with patch.object(edge_gateway.time, "monotonic", return_value=5000.0):
            for _ in range(3):
                hdr = _sign_edge_request(
                    node_id=node_id,
                    node_secret=old_secret,
                    method="POST",
                    url_path="/api/dl2/edge/resolve",
                    raw_body=body_189,
                )
                rr = isolated_env.client.post("/api/dl2/edge/resolve", content=body_189, headers=hdr)
                codes.append((rr.status_code, rr.json().get("code")))
        assert codes[0][0] == 200 and codes[1][0] == 200, codes
        assert codes[2] == (429, "EDGE_RATE_LIMITED"), codes
        assert edge_gateway.snapshot_edge_gateway_telemetry()["rate_limited_total"] >= 1

        # 2c) __ping__ 探活不受白名单与 QPS 限流阻断
        body_ping = json.dumps({"drive": "__ping__", "path": "/__handshake__"}).encode("utf-8")
        hdr_ping = _sign_edge_request(
            node_id=node_id,
            node_secret=old_secret,
            method="POST",
            url_path="/api/dl2/edge/resolve",
            raw_body=body_ping,
        )
        r_ping = isolated_env.client.post("/api/dl2/edge/resolve", content=body_ping, headers=hdr_ping)
        assert r_ping.status_code == 200 and r_ping.json()["pong"] is True

    # 3) 双密钥宽限期无感轮换（grace_seconds=300）
    rot_resp = isolated_env.client.post(
        f"/api/dl2/edge/nodes/{node_id}/rotate-secret",
        json={"grace_seconds": 300},
    )
    assert rot_resp.status_code == 200, rot_resp.text
    rot = rot_resp.json()
    new_secret = rot["node_secret"]
    assert new_secret != old_secret
    assert rot["grace_seconds"] == 300
    assert rot["prev_secret_expires_at"] is not None

    # 宽限期内：旧密钥与新密钥均可通过 HMAC 鉴权，且心跳绝不泄露明文新密钥
    hb_body = json.dumps({"agent_version": "1.1.0", "active_sessions": 3}).encode("utf-8")
    hdr_old_hb = _sign_edge_request(
        node_id=node_id,
        node_secret=old_secret,
        method="POST",
        url_path="/api/dl2/edge/heartbeat",
        raw_body=hb_body,
    )
    r_old_hb = isolated_env.client.post("/api/dl2/edge/heartbeat", content=hb_body, headers=hdr_old_hb)
    assert r_old_hb.status_code == 200, r_old_hb.text
    assert r_old_hb.json()["key_rotation_grace_active"] is True
    assert new_secret not in r_old_hb.text

    hdr_new_hb = _sign_edge_request(
        node_id=node_id,
        node_secret=new_secret,
        method="POST",
        url_path="/api/dl2/edge/heartbeat",
        raw_body=hb_body,
    )
    r_new_hb = isolated_env.client.post("/api/dl2/edge/heartbeat", content=hb_body, headers=hdr_new_hb)
    assert r_new_hb.status_code == 200, r_new_hb.text

    # 将宽限期拨至已过期 -> 旧密钥立即 401，新密钥鉴权成功并自动清理 prev_secret_encrypted
    with isolated_env.SessionLocal() as sdb:
        row = sdb.scalar(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == node_id))
        assert row is not None
        row.prev_secret_expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
        sdb.commit()

    hdr_expired_old = _sign_edge_request(
        node_id=node_id,
        node_secret=old_secret,
        method="POST",
        url_path="/api/dl2/edge/heartbeat",
        raw_body=hb_body,
    )
    assert isolated_env.client.post("/api/dl2/edge/heartbeat", content=hb_body, headers=hdr_expired_old).status_code == 401

    hdr_clean_new = _sign_edge_request(
        node_id=node_id,
        node_secret=new_secret,
        method="POST",
        url_path="/api/dl2/edge/heartbeat",
        raw_body=hb_body,
    )
    r_clean = isolated_env.client.post("/api/dl2/edge/heartbeat", content=hb_body, headers=hdr_clean_new)
    assert r_clean.status_code == 200
    assert r_clean.json()["key_rotation_grace_active"] is False
    with isolated_env.SessionLocal() as sdb:
        row = sdb.scalar(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == node_id))
        assert row is not None and row.prev_secret_encrypted is None and row.prev_secret_expires_at is None

    # 4) 批量启停 POST /api/dl2/edge/nodes/batch-toggle
    n2 = _create_node_via_api(isolated_env.client, name="fleet-hk-02")
    bt_off = isolated_env.client.post(
        "/api/dl2/edge/nodes/batch-toggle",
        json={"node_ids": [node_id, n2["node_id"]], "enabled": False},
    )
    assert bt_off.status_code == 200 and bt_off.json()["updated"] == 2
    bt_on = isolated_env.client.post(
        "/api/dl2/edge/nodes/batch-toggle",
        json={"node_ids": [node_id, n2["node_id"]], "enabled": True},
    )
    assert bt_on.status_code == 200 and bt_on.json()["updated"] == 2

    # 5) 离线去重告警 + 心跳恢复通知 + 连续 3 次 Webhook 失败告警与恢复通知
    dispatched_alerts: list[dict] = []

    def _capture_alert(*, event_key: str, title: str, reason: str, bind=None):
        dispatched_alerts.append({"event_key": event_key, "title": title, "reason": reason})

    with patch.object(edge_gateway, "_dispatch_edge_alert_async", side_effect=_capture_alert):
        # 模拟节点超过 180s 无心跳
        with isolated_env.SessionLocal() as sdb:
            row = sdb.scalar(select(EdgeGatewayNode).where(EdgeGatewayNode.node_id == node_id))
            assert row is not None
            row.last_heartbeat_at = datetime.now(timezone.utc) - timedelta(seconds=240)
            row.offline_alerted_at = None
            sdb.commit()

        with isolated_env.SessionLocal() as sdb:
            res1 = edge_gateway.check_edge_nodes_offline_alerts(db=sdb)
            res2 = edge_gateway.check_edge_nodes_offline_alerts(db=sdb)
        assert res1["checked_alerted"] == 1
        assert res2["checked_alerted"] == 0
        assert len(dispatched_alerts) == 1
        assert dispatched_alerts[0]["event_key"] == "edge_node_offline"
        assert "离线" in dispatched_alerts[0]["title"]

        # 收到新心跳 -> 触发恢复在线通知
        hdr_rec = _sign_edge_request(
            node_id=node_id,
            node_secret=new_secret,
            method="POST",
            url_path="/api/dl2/edge/heartbeat",
            raw_body=hb_body,
        )
        assert isolated_env.client.post("/api/dl2/edge/heartbeat", content=hb_body, headers=hdr_rec).status_code == 200
        assert len(dispatched_alerts) == 2
        assert "恢复在线" in dispatched_alerts[1]["title"]

        # 连续 3 次 Webhook 失败 -> 第 3 次触发告警；随后 1 次成功 -> 触发恢复通知
        with patch.object(edge_gateway, "validate_outbound_url", side_effect=lambda u: u):
            isolated_env.client.patch(
                f"/api/dl2/edge/nodes/{node_id}",
                json={"invalidate_webhook_url": "https://edge-alert.example.com:8098/api/edge/invalidate"},
            )
            fail_resp = MagicMock()
            fail_resp.status_code = 502
            fail_resp.headers = CaseInsensitiveDict()
            fail_resp.text = "down"
            fail_resp.iter_content = lambda chunk_size=4096: [b"down"]
            with patch("requests.Session.post", return_value=fail_resp):
                for _ in range(3):
                    r_tw = isolated_env.client.post(f"/api/dl2/edge/nodes/{node_id}/test-webhook")
                    assert r_tw.status_code == 200 and r_tw.json()["ok"] is False
            wh_fails = [a for a in dispatched_alerts if a["event_key"] == "edge_webhook_failed"]
            assert len(wh_fails) == 1 and "连续失败 3 次" in wh_fails[0]["title"]

            ok_resp = MagicMock()
            ok_resp.status_code = 200
            ok_resp.headers = CaseInsensitiveDict()
            ok_resp.text = json.dumps({"ok": True, "pong": True, "evicted": 0})
            ok_resp.iter_content = lambda chunk_size=4096, _raw=ok_resp.text.encode("utf-8"): [_raw]
            with patch("requests.Session.post", return_value=ok_resp):
                r_tw_ok = isolated_env.client.post(f"/api/dl2/edge/nodes/{node_id}/test-webhook")
                assert r_tw_ok.status_code == 200 and r_tw_ok.json()["ok"] is True
            wh_alerts = [a for a in dispatched_alerts if a["event_key"] == "edge_webhook_failed"]
            assert len(wh_alerts) == 2 and "恢复正常" in wh_alerts[1]["title"]
